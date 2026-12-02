"""Fenced projection delivery and recoverable rebuild orchestration.

Adapters receive the opaque claim token as ``fence`` on every external write.
Task 4/6 adapters must persist the highest sequence/fence and reject late writes.
"""
from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Mapping
from datetime import datetime, timezone
from dataclasses import dataclass
import hashlib
import json
import logging
from time import perf_counter
from uuid import uuid4

from ..core.logging import failure_location, log_context, project_operation
from ..core.time import normalize_time
from ..domain.applicability import normalize_applicability, scope_identity
from ..repository.projection_store import (
    ProjectionLeaseLost, ProjectionRebuildRequired,
)

LOG = logging.getLogger(__name__)


def _validation_ok(result):
    return result is True or (isinstance(result, dict)
                              and result.get('ok') is True)


@dataclass(frozen=True)
class DrainResult:
    status: str
    count: int = 0
    active_lease: bool = False

    def __int__(self):
        return self.count

    def __eq__(self, other):
        if isinstance(other, int):
            return self.count == other
        return super().__eq__(other)


class ProjectionSync:
    REBUILD_HEARTBEAT_SECONDS = 10.0

    def __init__(self, store, adapters, *, schema_version):
        self.store = store
        self.adapters = dict(adapters)
        self._schema_versions = dict(schema_version) if isinstance(schema_version, Mapping) else None
        # Keep the legacy Milvus-only audit interface while each delivery target
        # uses its own capability version. Integer callers retain one version.
        self.schema_version = (self._schema_versions.get('milvus')
                               if self._schema_versions is not None else schema_version)
        self.owner = str(uuid4())

    def schema_for(self, target):
        if self._schema_versions is None:
            return self.schema_version
        try:
            return self._schema_versions[target]
        except KeyError:
            raise ValueError(f'projection schema is not configured: {target}') from None

    def _adapter(self, target):
        try:
            return self.adapters[target]
        except KeyError:
            raise ValueError(f'projection target is not configured: {target}') from None

    @staticmethod
    def _rollback_active(claimed):
        return bool(claimed.previous_destination and claimed.rollback_until
                    and normalize_time(claimed.rollback_until, allow_none=False)
                    > normalize_time(datetime.now(timezone.utc).isoformat(),
                                     allow_none=False))

    @staticmethod
    def _expected_from_records(records):
        return {
            str(row['id']): str(row['version_id']) for row in records
            if row.get('kind') in {'entity', 'relation', 'chunk'}
            and not (row.get('metadata') or {}).get('_deleted')}

    @staticmethod
    def _projection_value(row):
        applicability = normalize_applicability(
            (row.get('metadata') or {}).get('applicability'))
        def instant(value):
            normalized = normalize_time(value)
            if normalized is None:
                return [False, 0]
            return [True, int(datetime.fromisoformat(
                normalized.replace('Z', '+00:00')).timestamp() * 1000)]
        return {
            'version_id': str(row['version_id']),
            'platform': applicability['platforms'],
            'business': applicability['businesses'],
            'audience': applicability['audiences'],
            'scope_identity': scope_identity(
                (row.get('metadata') or {}).get('applicability')),
            'valid_from': instant(row.get('valid_from')),
            'valid_until': instant(row.get('valid_until')),
        }

    @classmethod
    def _projection_from_records(cls, records):
        return {str(row['id']): cls._projection_value(row) for row in records
                if row.get('kind') in {'entity', 'relation', 'chunk'}
                and not (row.get('metadata') or {}).get('_deleted')}

    @staticmethod
    def _advance_expected(expected, events):
        for event in events:
            payload = event.get('payload') or {}
            record_id = payload.get('id') or payload.get('record_id')
            if not record_id:
                continue
            if event.get('operation') == 'tombstone':
                expected.pop(str(record_id), None)
            elif (payload.get('kind') in {'entity', 'relation', 'chunk'}
                  and not (payload.get('metadata') or {}).get('_deleted')):
                expected[str(record_id)] = str(
                    payload.get('version_id') or event.get('version_id'))

    @classmethod
    def _advance_projection(cls, expected, events):
        for event in events:
            payload = event.get('payload') or {}
            record_id = payload.get('id') or payload.get('record_id')
            if not record_id:
                continue
            if event.get('operation') == 'tombstone':
                expected.pop(str(record_id), None)
            elif (payload.get('kind') in {'entity', 'relation', 'chunk'}
                  and not (payload.get('metadata') or {}).get('_deleted')):
                expected[str(record_id)] = cls._projection_value(payload)

    @staticmethod
    def _expected_digest(expected):
        return hashlib.sha256(
            json.dumps(expected, sort_keys=True, ensure_ascii=False,
                       separators=(',', ':')).encode()).hexdigest()

    def _apply_claimed(self, adapter, project_id, claimed, destination=None,
                       *, renew_in_background=False):
        if claimed.target == 'milvus':
            return self._apply_milvus_claimed(adapter, project_id, claimed)
        active = destination if destination is not None else claimed.active_destination
        rollback = self._rollback_active(claimed)
        destinations = [active]
        if rollback:
            destinations.append(claimed.previous_destination)
        elif claimed.previous_destination:
            adapter.retire(project_id, claimed.previous_destination)
            self.store.clear_previous_destination(
                project_id, claimed.target, claimed.previous_destination)
            claimed.previous_destination = None
        for event in claimed.events:
            for selected in destinations:
                if renew_in_background:
                    applied = self._rebuild_external(claimed, adapter.apply,
                        project_id, event, destination=selected, fence=claimed.token)
                else:
                    self.store.renew_claim(claimed)
                    applied = adapter.apply(
                        project_id, event, destination=selected, fence=claimed.token)
                if applied is False:
                    raise ProjectionLeaseLost(
                        'projection fence was lost during external write')

    def drain_once(self, project_id, target, *, destination=None, after_seq=None,
                   limit=100):
        adapter = self._adapter(target)
        schema_version = self.schema_for(target)
        claimed = self.store.claim_contiguous_batch(
            project_id, target, schema_version, limit=limit,
            after_seq=after_seq, owner=self.owner)
        if claimed is None:
            state = (self.store.delivery_state(project_id, target, schema_version)
                     if hasattr(self.store, 'delivery_state') else 'empty')
            return DrainResult(state, 0, state == 'leased')
        with log_context(project_id=project_id):
            return self._deliver_claimed(project_id, target, adapter, claimed, schema_version, destination)

    def _deliver_claimed(self, project_id, target, adapter, claimed, schema_version, destination):
        started = perf_counter()
        LOG.debug('开始投递外部投影 · 目标=%s 事件数=%d', target, len(claimed.events))
        try:
            self._apply_claimed(adapter, project_id, claimed, destination)
            self.store.ack_contiguous(claimed, schema_version)
            LOG.debug('外部投影投递完成 · 目标=%s 事件数=%d 耗时=%.1f ms',
                      target, len(claimed.events), (perf_counter()-started)*1000)
            return DrainResult('applied', len(claimed.events), False)
        except Exception as exc:
            LOG.warning('外部投影投递失败 · 目标=%s 耗时=%.1f ms · %s',
                        target, (perf_counter()-started)*1000, failure_location(exc))
            try:
                self.store.mark_failed(claimed, exc, schema_version)
            except ProjectionLeaseLost:
                pass
            if getattr(exc, 'requires_rebuild', False):
                raise
            return DrainResult(
                'requires_rebuild' if target == 'milvus' else 'failed', 0, False)

    def _fail_rebuild(self, claimed, exc):
        try:
            self.store.mark_failed(claimed, exc, self.schema_for(claimed.target))
        except ProjectionLeaseLost:
            pass

    @contextmanager
    def _rebuild_lease_guard(self, claimed):
        """Keep the owned claim alive across slow reads and external phases."""
        from .projection_runtime import LeaseHeartbeat

        def renew():
            self.store.renew_claim(claimed)
            return True

        with LeaseHeartbeat(renew, interval_seconds=self.REBUILD_HEARTBEAT_SECONDS) as heartbeat:
            def current():
                if not heartbeat.check():
                    raise ProjectionLeaseLost('projection rebuild lease was lost during external work')
                self.store.renew_claim(claimed)
                return True

            yield current
            # A blocked/delayed heartbeat cannot authorize the next phase.
            current()

    def _rebuild_external(self, claimed, operation, *args, _with_lease_check=False, **kwargs):
        with self._rebuild_lease_guard(claimed) as current:
            if _with_lease_check:
                kwargs['lease_is_current'] = current
            return operation(*args, **kwargs)

    @project_operation(LOG, '重建外部投影')
    def rebuild(self, project_id, target, *, progress=None):
        if target == 'milvus':
            return self._rebuild_milvus(project_id, progress=progress)
        adapter = self._adapter(target)
        schema_version = self.schema_for(target)
        claimed = None
        try:
            rebuild = self.store.begin_rebuild(
                project_id, target, schema_version, self.owner,
                lease_guard=self._rebuild_lease_guard)
            claimed = rebuild['claim']
            state = dict(rebuild['state'])
            destination = state.get('destination')
            if destination is None:
                destination = self._rebuild_external(claimed, adapter.begin_rebuild,
                    project_id, schema_version, state, fence=claimed.token)
                state.update(destination=destination, phase='snapshot_loading')
                self.store.record_rebuild_progress(
                    claimed, schema_version, state)
            phase = state.get('phase')
            if (phase in {'snapshot_loaded', 'catchup', 'validating'}
                    and ('expected_versions' not in state
                         or 'expected_projection' not in state)):
                # Pre-receipt/incomplete builds cannot be safely validated.
                # Reload the captured snapshot and replay its outbox tail.
                phase = state['phase'] = 'snapshot_loading'
                state['applied_seq'] = rebuild['snapshot_seq']
                self.store.record_rebuild_progress(
                    claimed, schema_version, state)
            if phase in {'snapshot', 'snapshot_loading', 'capturing'}:
                if phase == 'snapshot_loading':
                    self._rebuild_external(claimed, adapter.reset_rebuild,
                        project_id, destination, state['build_id'],
                        fence=claimed.token)
                state['phase'] = 'snapshot_loading'
                self.store.record_rebuild_progress(
                    claimed, schema_version, state)
                self._rebuild_external(claimed, adapter.load_snapshot,
                    project_id, destination, rebuild['records'],
                    rebuild['snapshot_seq'], fence=claimed.token,
                    _with_lease_check=True)
                expected = self._expected_from_records(rebuild['records'])
                projection = self._projection_from_records(rebuild['records'])
                state.update(phase='snapshot_loaded',
                             applied_seq=rebuild['snapshot_seq'],
                             expected_versions=expected,
                             expected_projection=projection,
                             expected_digest=self._expected_digest(projection))
                self.store.record_rebuild_progress(
                    claimed, schema_version, state)
                state['phase'] = 'catchup'
                self.store.record_rebuild_progress(
                    claimed, schema_version, state)
            applied = int(state.get('applied_seq', rebuild['snapshot_seq']))

            while applied < self.store.project_watermark(project_id):
                next_claim = self.store.claim_contiguous_batch(
                    project_id, target, schema_version, after_seq=applied,
                    owner=self.owner, build=claimed)
                if next_claim is None:
                    raise RuntimeError('projection rebuild cannot reach watermark')
                claimed = next_claim
                self._apply_claimed(adapter, project_id, claimed, destination,
                    renew_in_background=True)
                expected = dict(state.get('expected_versions') or {})
                self._advance_expected(expected, claimed.events)
                projection = dict(state.get('expected_projection') or {})
                self._advance_projection(projection, claimed.events)
                applied = self.store.ack_contiguous(
                    claimed, schema_version)
                state.update(phase='catchup', applied_seq=applied,
                             expected_versions=expected,
                             expected_projection=projection,
                             expected_digest=self._expected_digest(projection))
                self.store.record_rebuild_progress(
                    claimed, schema_version, state)

            if state.get('phase') != 'switching':
                state['phase'] = 'validating'
                self.store.record_rebuild_progress(
                    claimed, schema_version, state)
                # A resumed build owns a new claim token even when its snapshot
                # and outbox prefix were already loaded by the previous owner.
                self._rebuild_external(claimed, adapter.seal_rebuild,
                    project_id, destination, applied, fence=claimed.token)
                validation = self._rebuild_external(claimed, adapter.validate_rebuild,
                    project_id, destination, fence=claimed.token, state=state)
                state['validation'] = validation
                if not _validation_ok(validation):
                    raise RuntimeError('projection rebuild validation failed')
                self.store.record_rebuild_progress(
                    claimed, schema_version, state)

            with self.store.alias_switch_guard(
                    project_id, claimed, schema_version) as locked_watermark:
                while applied < locked_watermark:
                    next_claim = self.store.claim_contiguous_batch(
                        project_id, target, schema_version,
                        after_seq=applied, owner=self.owner, build=claimed)
                    if next_claim is None:
                        raise RuntimeError('projection changed before alias switch')
                    claimed = next_claim
                    self._apply_claimed(adapter, project_id, claimed, destination)
                    expected = dict(state.get('expected_versions') or {})
                    self._advance_expected(expected, claimed.events)
                    projection = dict(state.get('expected_projection') or {})
                    self._advance_projection(projection, claimed.events)
                    applied = self.store.ack_contiguous(
                        claimed, schema_version)
                    state.update(expected_versions=expected,
                                 expected_projection=projection,
                                 expected_digest=self._expected_digest(projection))
                self.store.renew_claim(claimed)
                adapter.seal_rebuild(project_id, destination, applied, fence=claimed.token)
                locked_validation = adapter.validate_rebuild(
                    project_id, destination, fence=claimed.token, state=state)
                if not _validation_ok(locked_validation):
                    raise RuntimeError(
                        'projection rebuild locked validation failed')
                state['validation'] = locked_validation
                if 'previous_destination' in state:
                    previous = state['previous_destination']
                else:
                    self.store.renew_claim(claimed)
                    previous = adapter.current_destination(project_id)
                    state.update(phase='switching', applied_seq=applied,
                                 previous_destination=previous)
                    self.store.record_rebuild_progress(
                        claimed, schema_version, state)
                self.store.renew_claim(claimed)
                adapter.switch_alias(
                    project_id, destination, build_id=state['build_id'],
                    fence=claimed.token)
                rollback_until = self.store.rollback_deadline(
                    datetime.now(timezone.utc))
                state['phase'] = 'ready'
                self.store.finish_rebuild(
                    claimed, schema_version, applied, rollback_until,
                    state, previous)
            return {'ready': True, 'applied_seq': applied,
                    'rollback_until': rollback_until,
                    'destination': destination,
                    'previous_destination': previous}
        except Exception as exc:
            if claimed is not None:
                self._fail_rebuild(claimed, exc)
            raise

    def _freeze_build_event(self, project_id, claimed, event, state, catalog):
        """Complete only the brief capture-window events before first delivery."""
        from ..domain.search_projection import build_projections
        from ..repository.projection_inputs import ProjectionInputs
        payload = event.get('payload') or {}
        envelope = payload.get('_milvus_projection')
        if envelope is not None:
            return envelope
        envelope = {'index_version': state['index_version'],
                    'catalog_fingerprint': catalog.fingerprint,
                    'embedding_model': state['embedding_model']}
        if event['operation'] == 'tombstone':
            envelope['record_id'] = payload['record_id']
        else:
            inputs = ProjectionInputs(self.store.repository).snapshot_versions(project_id, [event['version_id']])
            rows=list(build_projections(inputs[0],catalog,index_version=state['index_version'])) if inputs else []
            envelope.update(rows=rows,row=rows[0] if rows else None,record_id=payload.get('id'))
        self.store.freeze_milvus_event(claimed, event, envelope)
        return envelope

    def _apply_milvus_claimed(self, adapter, project_id, claimed):
        from ..domain.search_filter_catalog import FilterCatalog
        state = self.store.cursor(project_id, 'milvus')['rebuild_state']
        catalog = FilterCatalog.from_dict(state['catalog'])
        if state['index_version'] != claimed.index_version:
            raise ProjectionLeaseLost('project index version changed during delivery')

        def freeze(event):
            envelope = (event.get('payload') or {}).get('_milvus_projection')
            if envelope is None and claimed.build_id:
                envelope = self._freeze_build_event(project_id, claimed, event, state, catalog)
            if envelope is None:
                raise ProjectionRebuildRequired(project_id, 'milvus',
                    current_schema=claimed.schema_version, required_schema=self.schema_for('milvus'))

        kwargs = {'fence': claimed.token, 'index_version': claimed.index_version, 'catalog': catalog}
        apply_batch = getattr(adapter, 'apply_batch', None)
        # Only an unpublished generation can group writes across different records.
        if claimed.build_id and len(claimed.events) > 1 and callable(apply_batch):
            with self._rebuild_lease_guard(claimed) as current:
                for event in claimed.events:
                    freeze(event)
                applied = apply_batch(project_id, claimed.events, lease_is_current=current, **kwargs)
                if applied is False:
                    raise ProjectionLeaseLost('project index lease was lost during delivery')
            return

        for event in claimed.events:
            freeze(event)
            # Cold encoding can outlive the claim even during ordinary delivery.
            # The same guard fences both incremental and explicit build writes.
            applied = self._rebuild_external(claimed, adapter.apply, project_id, event,
                                             _with_lease_check=True, **kwargs)
            if applied is False:
                raise ProjectionLeaseLost('project index lease was lost during delivery')

    @staticmethod
    def _milvus_manifest(rows):
        from ..domain.search_projection import projection_fingerprint
        rows=list(rows)
        multiple=len({row['record_id'] for row in rows})!=len(rows)
        return {row['vector_id'] if multiple else row['record_id']: {'version_id': row['version_id'],
                                  'fingerprint': projection_fingerprint(row)} for row in rows}

    @classmethod
    def _advance_milvus_manifest(cls, expected, events):
        for event in events:
            envelope = (event.get('payload') or {}).get('_milvus_projection') or {}
            if event['operation'] == 'tombstone':
                expected.pop(envelope.get('record_id'), None)
            elif envelope.get('row') is not None:
                expected.update(cls._milvus_manifest([envelope['row']]))

    # 先在独立代际装载固定快照，再补齐快照之后的提交，核验通过后切换可见版本。
    def _rebuild_milvus(self, project_id, *, progress=None):
        adapter = self._adapter('milvus')
        schema_version = self.schema_for('milvus')
        claimed = None
        preflight_finished = False
        try:
            rebuild = self.store.begin_rebuild(project_id, 'milvus', schema_version,
                         self.owner, lease_guard=self._rebuild_lease_guard,
                         **adapter.index_configuration())
            claimed, state = rebuild['claim'], dict(rebuild['state'])
            # Pure preflight checks every row before encoding any text.
            catalog, rows = self._rebuild_external(claimed, adapter.preflight,
                                                  project_id, state, rebuild['records'])
            preflight_finished = True
            claimed.index_version, claimed.catalog = state['index_version'], state['catalog']
            self.store.record_rebuild_progress(claimed, schema_version, state)
            phase = state.get('phase')
            if phase in {'snapshot', 'capturing', 'snapshot_loading'}:
                state['phase'] = 'snapshot_loading'
                self.store.record_rebuild_progress(claimed, schema_version, state)
                # Clean explicit retries reuse this version; no collection drop.
                self._rebuild_external(claimed, adapter._store().delete_records, None,
                    project_id=project_id, index_version=state['index_version'], catalog=catalog)
                self._rebuild_external(claimed, self.store.receipts.reset, claimed)
                loaded = 0
                def receipt_page(page):
                    nonlocal loaded
                    self.store.receipts.replace_page(claimed, page)
                    loaded += len(page)
                    if progress:
                        progress(f'编码与索引写入 {loaded}/{len(rows)} 条', 15 + int(70 * loaded / max(1, len(rows))))
                indexed = self._rebuild_external(claimed, adapter.load_rows,
                    project_id, rows, state, catalog, _with_lease_check=True,
                    receipt_page=receipt_page)
                state.update(phase='catchup', applied_seq=rebuild['snapshot_seq'],
                             indexed=indexed)
                state.pop('expected_projection', None)
                self.store.record_rebuild_progress(claimed, schema_version, state)
            applied = int(state.get('applied_seq', rebuild['snapshot_seq']))
            progress_percent = 86

            def catch_up(watermark):
                nonlocal claimed, applied, state
                while applied < watermark:
                    if progress:
                        done = applied - rebuild['snapshot_seq']
                        total = watermark - rebuild['snapshot_seq']
                        progress(f'补齐快照后的变更 {done}/{total} 个事件', progress_percent)
                    next_claim = self.store.claim_contiguous_batch(project_id, 'milvus',
                        schema_version, after_seq=applied, owner=self.owner, build=claimed)
                    if next_claim is None:
                        raise RuntimeError('project index cannot reach watermark')
                    claimed = next_claim
                    self._apply_milvus_claimed(adapter, project_id, claimed)
                    applied = self.store.ack_contiguous(claimed, schema_version)
                    state.update(phase='catchup', applied_seq=applied)
                    self.store.record_rebuild_progress(claimed, schema_version, state)

            activated = False
            for _attempt in range(3):
                catch_up(self.store.project_watermark(project_id))
                progress_percent = 94
                if progress:
                    progress('核对已写入的索引与投影回执', progress_percent)
                state['phase'] = 'validating'
                self.store.record_rebuild_progress(claimed, schema_version, state)
                validation = self._rebuild_external(claimed, adapter.validate, project_id, state, catalog,
                    expected=self.store.receipts.manifest(project_id, state['index_version']))
                if not _validation_ok(validation):
                    raise RuntimeError('project index validation failed')
                if progress:
                    progress('核对索引切换水位', progress_percent)
                # The short PG guard contains only a watermark comparison and
                # activation CAS. Encoding and Milvus RPCs always happen outside.
                with self.store.activation_guard(project_id, claimed, schema_version) as watermark:
                    if watermark == applied:
                        state['validation'] = validation
                        self.store.activate_index(claimed, schema_version, applied, state)
                        activated = True
                if activated:
                    break
            if not activated:
                raise RuntimeError('项目持续变更，3轮追平后仍有新写入；请稍后重试向量化')
            return {'ready': True, 'applied_seq': applied, 'destination': 'knowledge_vectors',
                    'index_version': state['index_version'],
                    'indexed': self.store.receipts.count(project_id, state['index_version'])}
        except Exception as exc:
            if claimed is not None:
                if not preflight_finished and isinstance(exc, ValueError):
                    try:
                        self.store.discard_preflight_capture(claimed, schema_version)
                    except ProjectionLeaseLost:
                        pass
                self._fail_rebuild(claimed, exc)
            raise

    def maintain_generations(self):
        adapter = self.adapters.get('milvus')
        if adapter is None:
            return {'claimed': 0, 'cleaned': 0, 'failed': 0}
        return self.store.generation_cleanups.drain(self.owner, adapter.retire_versions)

    def maintain_rollbacks(self, target=None):
        retired = 0
        for project_id, selected_target, previous in self.store.list_expired_rollbacks(
                target):
            adapter = self._adapter(selected_target)
            adapter.retire(project_id, previous)
            self.store.clear_previous_destination(
                project_id, selected_target, previous)
            retired += 1
        return retired


__all__ = ['DrainResult', 'ProjectionRebuildRequired', 'ProjectionSync']
