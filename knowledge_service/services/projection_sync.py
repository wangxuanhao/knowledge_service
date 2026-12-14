"""Fenced projection delivery and recoverable rebuild orchestration.

Adapters receive the opaque claim token as ``fence`` on every external write.
Task 4/6 adapters must persist the highest sequence/fence and reject late writes.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from collections.abc import Mapping
from datetime import datetime, timezone
from dataclasses import dataclass, replace
import hashlib
import json
import logging
from itertools import islice
from time import perf_counter, sleep
from uuid import uuid4

from ..core.logging import failure_location, log_context, log_operation, project_operation
from ..core.time import normalize_time
from ..domain.applicability import normalize_applicability, scope_identity
from ..domain.search_projection import projection_fingerprint
from ..integrations.milvus_store import MilvusIndexesPending
from ..repository.projection_store import (
    ProjectionEncodingRetry, ProjectionLeaseLost, ProjectionRebuildRequired,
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

    def __init__(self, store, adapters, *, schema_version, embedding_models=None, milvus_lease_store=None):
        self.store = store
        self.embedding_models = embedding_models
        self.milvus_lease_store = milvus_lease_store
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
            if payload.get('_milvus_repair') is True:
                continue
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
            if payload.get('_milvus_repair') is True:
                continue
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
            if (event.get('payload') or {}).get('_milvus_repair') is True:
                continue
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
                if claimed.target == 'milvus' and isinstance(exc, ProjectionEncodingRetry):
                    if len(claimed.events) == 1:
                        event = claimed.events[0]
                        try:
                            rejected = self._isolate_failed_encoding(adapter, claimed, event, exc)
                        except Exception as cleanup_error:
                            self.store.mark_failed(claimed, cleanup_error, schema_version)
                            if getattr(cleanup_error, 'requires_rebuild', False):
                                raise
                            return DrainResult('requires_rebuild', 0, False)
                        self.store.ack_contiguous(claimed, schema_version,
                                                  rejected_vectors={int(event['seq']): rejected})
                        return DrainResult('applied_with_failures' if rejected else 'applied', 1, False)
                    confirmed = self.store.mark_encoding_retry(claimed, schema_version, exc)
                    return DrainResult('retry_wait', confirmed, False)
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
    def _rebuild_lease_guard(self, claimed, *, catchup_lease_store=None):
        """Keep the owned claim alive across slow reads and external phases."""
        from .projection_runtime import LeaseHeartbeat

        renew_claim = (catchup_lease_store.renew_milvus_catchup_claim
                       if catchup_lease_store is not None else self.store.renew_claim)

        def renew():
            renew_claim(claimed)
            return True

        with LeaseHeartbeat(renew, interval_seconds=self.REBUILD_HEARTBEAT_SECONDS) as heartbeat:
            def current():
                if not heartbeat.check():
                    raise ProjectionLeaseLost('projection rebuild lease was lost during external work')
                return renew()

            yield current
            # A blocked/delayed heartbeat cannot authorize the next phase.
            current()

    def _rebuild_external(self, claimed, operation, *args, _with_lease_check=False, **kwargs):
        with self._rebuild_lease_guard(claimed) as current:
            if _with_lease_check:
                kwargs['lease_is_current'] = current
            return operation(*args, **kwargs)

    @contextmanager
    def _milvus_delivery_lease_guard(self, claimed):
        from .projection_runtime import LeaseHeartbeat

        lease_store = self.milvus_lease_store

        def renew():
            return lease_store.milvus_delivery_claim(claimed, renew=True)

        interval = min(self.REBUILD_HEARTBEAT_SECONDS, lease_store.delivery_lease_seconds / 3)
        with LeaseHeartbeat(renew, interval_seconds=interval) as heartbeat:
            def current():
                if not heartbeat.check():
                    raise ProjectionLeaseLost('Milvus delivery heartbeat was lost')
                return lease_store.milvus_delivery_claim(claimed) or renew()

            yield current
            current()

    def _wait_for_milvus_readiness(self, claimed, operation, *args, progress, percent, **kwargs):
        with self._rebuild_lease_guard(claimed) as current:
            while True:
                current()
                try:
                    return operation(*args, **kwargs)
                except MilvusIndexesPending as pending:
                    if progress:
                        progress(f'等待 Milvus 完成索引构建（{", ".join(pending.names)}）', percent)
                    sleep(5)

    def _confirmed_snapshot_prefix(self, project_id, index_version, rows, *, lease_is_current):
        manifest = self.store.receipts.manifest(project_id, index_version)
        failures = self.store.encoding_failures
        confirmed = len(manifest) + failures.vector_count(project_id, index_version)
        if not 0 < confirmed <= len(rows):
            return 0, None
        remaining = iter(rows)
        for start in range(0, confirmed, 512):
            lease_is_current()
            size = min(512, confirmed - start)
            expected = {
                row['vector_id']: {'version_id': row['version_id'],
                                   'fingerprint': projection_fingerprint(row)}
                for row in islice(remaining, size)
            }
            vectors = manifest.lookup_vectors(list(expected))
            rejected = failures.versions(project_id, index_version, expected.keys() - vectors.keys())
            if len(expected) != size or vectors | rejected != expected:
                return 0, None
        return confirmed, remaining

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

    def _prepare_milvus_events(self, project_id, claimed, state, catalog):
        """Prepare unfrozen events from the exact versions named by the claim."""
        replay_through = state.get('replay_projection_through', -1)

        def needs_envelope(event):
            envelope = (event.get('payload') or {}).get('_milvus_projection')
            may_replay = claimed.build_id or int(event['seq']) <= replay_through
            return (envelope is None or (may_replay and
                    envelope.get('index_version') != state['index_version']))

        missing = [event for event in claimed.events if needs_envelope(event)]
        if not missing:
            return
        if not claimed.build_id and any(int(event['seq']) > replay_through for event in missing):
            raise ProjectionRebuildRequired(project_id, 'milvus',
                current_schema=claimed.schema_version, required_schema=self.schema_for('milvus'))

        from ..domain.search_projection import build_generation_projections, supports_material_incident_contexts
        from ..repository.projection_inputs import ProjectionInputs
        version_ids = list(dict.fromkeys(event['version_id'] for event in missing
                                        if event['operation'] != 'tombstone'))
        collector = ProjectionInputs(self.store.repository,
                                     material_incident_contexts=supports_material_incident_contexts(state))
        inputs = collector.snapshot_versions(project_id, version_ids)
        by_version = {value.record['version_id']: value for value in inputs}
        envelopes = []
        for event in missing:
            payload = event.get('payload') or {}
            envelope = {'index_version': state['index_version'],
                        'catalog_fingerprint': catalog.fingerprint,
                        'embedding_model': state['embedding_model']}
            if event['operation'] == 'tombstone':
                envelope['record_id'] = payload['record_id']
            else:
                value = by_version.get(event['version_id'])
                rows = list(build_generation_projections(value, catalog, state)) if value else []
                envelope.update(rows=rows, row=rows[0] if rows else None, record_id=payload.get('id'))
            envelopes.append((event, envelope))
        self.store.freeze_milvus_events(claimed, envelopes)

    def _apply_milvus_claimed(self, adapter, project_id, claimed):
        from ..domain.search_filter_catalog import FilterCatalog
        state = self.store.cursor(project_id, 'milvus')['rebuild_state']
        catalog = FilterCatalog.from_dict(state['catalog'])
        if state['index_version'] != claimed.index_version:
            raise ProjectionLeaseLost('project index version changed during delivery')

        if not claimed.build_id and self.embedding_models is not None:
            adapter = adapter.with_encoder(self.embedding_models.encoder(project_id, document=True))
        kwargs = {'fence': claimed.token, 'index_version': claimed.index_version, 'catalog': catalog}
        apply_batch = getattr(adapter, 'apply_batch', None)
        if claimed.build_id:
            lease_store = self.milvus_lease_store if state.get('phase') == 'catchup' else None
            with self._rebuild_lease_guard(claimed, catchup_lease_store=lease_store) as current:
                with log_operation(LOG, '批量准备索引变更', level=logging.INFO):
                    self._prepare_milvus_events(project_id, claimed, state, catalog)
                if len(claimed.events) > 1 and callable(apply_batch):
                    if lease_store is not None:
                        kwargs['claimed_range'] = (claimed.from_seq, claimed.to_seq)
                    applied = apply_batch(project_id, claimed.events, lease_is_current=current, **kwargs)
                    if applied is False:
                        raise ProjectionLeaseLost('project index lease was lost during delivery')
                    return
        else:
            self._prepare_milvus_events(project_id, claimed, state, catalog)
            envelopes = [(event.get('payload') or {}).get('_milvus_projection') or {}
                         for event in claimed.events]
            modern_rows = all(envelope.get('row') is None or envelope.get('rows') is not None
                              for envelope in envelopes)
            if len(claimed.events) > 1 and callable(apply_batch) and modern_rows:
                # Search already fences the full claim through acknowledgement.
                # Batch distinct records and preserve write order for repeated IDs.
                if self.milvus_lease_store is not None:
                    with self._milvus_delivery_lease_guard(claimed) as current:
                        applied = apply_batch(project_id, claimed.events, lease_is_current=current,
                                              claimed_range=(claimed.from_seq, claimed.to_seq), **kwargs)
                else:
                    applied = self._rebuild_external(
                        claimed, apply_batch, project_id, claimed.events, _with_lease_check=True, **kwargs)
                if applied is False:
                    raise ProjectionLeaseLost('project index lease was lost during delivery')
                return

        completed_through = None
        for event in claimed.events:
            # Cold encoding can outlive the claim even during ordinary delivery.
            # The same guard fences both incremental and explicit build writes.
            try:
                applied = self._rebuild_external(claimed, adapter.apply, project_id, event,
                                                 _with_lease_check=True, **kwargs)
            except ProjectionEncodingRetry as exc:
                exc.completed_through = completed_through
                exc.failed_through = int(event['seq'])
                raise
            if applied is False:
                raise ProjectionLeaseLost('project index lease was lost during delivery')
            completed_through = int(event['seq'])

    def _isolate_failed_encoding(self, adapter, claimed, event, error):
        from ..domain.search_filter_catalog import FilterCatalog

        if not claimed.build_id and self.embedding_models is not None:
            adapter = adapter.with_encoder(self.embedding_models.encoder(claimed.project_id, document=True))
        return self._rebuild_external(claimed, adapter.isolate_failed_event, claimed.project_id,
            event, error, fence=claimed.token, index_version=claimed.index_version,
            catalog=FilterCatalog.from_dict(claimed.catalog), _with_lease_check=True)

    def _apply_milvus_build_delta(self, adapter, claimed):
        errors = {}

        def deliver(events):
            if not events:
                return
            try:
                self._apply_milvus_claimed(adapter, claimed.project_id, replace(claimed, events=events))
            except ProjectionEncodingRetry as exc:
                completed = exc.completed_through or claimed.from_seq - 1
                failed = exc.failed_through or int(events[-1]['seq'])
                group = tuple(event for event in events if completed < int(event['seq']) <= failed)
                if not group:
                    raise
                if len(group) == 1:
                    rejected = self._isolate_failed_encoding(adapter, claimed, group[0], exc)
                    errors[int(group[0]['seq'])] = rejected
                else:
                    middle = len(group) // 2
                    deliver(group[:middle])
                    deliver(group[middle:])
                deliver(tuple(event for event in events if int(event['seq']) > failed))

        deliver(claimed.events)
        return errors

    @staticmethod
    def _milvus_manifest(rows):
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
    @staticmethod
    def _milvus_validation_records(events):
        records = set()
        for event in events:
            envelope = event['payload']['_milvus_projection']
            if envelope.get('record_id'):
                records.add(envelope['record_id'])
            rows = envelope.get('rows')
            if rows is None:
                rows = [envelope['row']] if envelope.get('row') is not None else ()
            records.update(row['record_id'] for row in rows)
        return sorted(records)

    def _rebuild_milvus(self, project_id, *, progress=None):
        adapter = self._adapter('milvus')
        models = self.embedding_models
        current = self.store.cursor(project_id, 'milvus') or {}
        keep_serving = bool(current.get('active_destination'))
        if models is None:
            return self._build_milvus_index(project_id, adapter, None, progress, keep_serving=keep_serving)
        candidate, encoder = models.resolve(project_id, pending=True, document=True)
        reuse_http_client = getattr(encoder, 'reuse_http_client', nullcontext)
        with models.profiles.using(candidate), reuse_http_client():
            return self._build_milvus_index(project_id, adapter.with_encoder(encoder), candidate,
                                            progress, keep_serving=keep_serving)

    def _build_milvus_index(self, project_id, adapter, candidate, progress, *, keep_serving=False):
        schema_version = self.schema_for('milvus')
        claimed = None
        preflight_finished = False
        try:
            options = {'keep_serving': True} if keep_serving else {}
            rebuild = self.store.begin_rebuild(project_id, 'milvus', schema_version,
                         self.owner, lease_guard=self._rebuild_lease_guard,
                         **adapter.index_configuration(), **options)
            claimed, state = rebuild['claim'], dict(rebuild['state'])
            # Pure preflight checks every row before encoding any text.
            catalog, rows = self._wait_for_milvus_readiness(claimed, adapter.preflight,
                    project_id, state, rebuild['records'], progress=progress, percent=10)
            preflight_finished = True
            claimed.index_version, claimed.catalog = state['index_version'], state['catalog']
            self.store.record_rebuild_progress(claimed, schema_version, state)
            phase = state.get('phase')
            if phase in {'snapshot', 'capturing', 'snapshot_loading'}:
                state['phase'] = 'snapshot_loading'
                self.store.record_rebuild_progress(claimed, schema_version, state)
                loaded = 0
                remaining_rows = None
                if phase == 'snapshot_loading':
                    loaded, remaining_rows = self._rebuild_external(
                        claimed, self._confirmed_snapshot_prefix, project_id,
                        state['index_version'], rows, _with_lease_check=True)
                if remaining_rows is None:
                    self._rebuild_external(claimed, adapter._store().delete_records, None,
                        project_id=project_id, index_version=state['index_version'], catalog=catalog)
                    self._rebuild_external(claimed, self.store.receipts.reset, claimed)
                elif progress:
                    progress(f'从已确认的快照断点续跑 {loaded}/{len(rows)} 条',
                             15 + int(70 * loaded / max(1, len(rows))))
                failure_count = self.store.encoding_failures.vector_count(project_id, state['index_version'])
                retained = loaded - failure_count
                resume_options = {'remaining_rows': remaining_rows} if remaining_rows is not None else {}

                def receipt_page(page, failures=()):
                    nonlocal loaded, failure_count
                    self.store.receipts.replace_page(claimed, page, failures)
                    loaded += len(page) + len(failures)
                    failure_count += len(failures)
                    if progress:
                        detail = f'编码与索引写入 {loaded - failure_count}/{len(rows)} 条'
                        if failure_count:
                            detail += f'（{failure_count} 条向量化失败）'
                        progress(detail, 15 + int(70 * loaded / max(1, len(rows))))
                indexed = self._rebuild_external(claimed, adapter.load_rows,
                    project_id, rows, state, catalog, _with_lease_check=True,
                    receipt_page=receipt_page, isolate_encoding_failures=True, **resume_options)
                state.update(phase='catchup', applied_seq=rebuild['snapshot_seq'],
                             indexed=retained + indexed)
                state.pop('expected_projection', None)
                self.store.record_rebuild_progress(claimed, schema_version, state)
            applied = int(state.get('applied_seq', rebuild['snapshot_seq']))
            verified = state.get('verified_seq')
            pending_validation = 'validation_records' in state
            if ((verified is None and pending_validation) or
                    (verified is not None and (type(verified) is not int or
                     not _validation_ok(state.get('validation')) or verified > applied or
                     (verified < applied) != pending_validation))):
                raise RuntimeError('Milvus 索引校验断点与写入水位不一致')
            progress_percent = 86

            def validate_delta():
                nonlocal verified
                record_ids = state['validation_records']
                if progress:
                    progress(f'核对索引变更 {verified + 1}–{applied}（{len(record_ids)} 条记录）', progress_percent)
                for start in range(0, len(record_ids), 128):
                    ids = record_ids[start:start + 128]
                    expected = self.store.receipts.vectors_for_records(project_id, state['index_version'], ids)
                    result = self._wait_for_milvus_readiness(claimed, adapter.validate_records,
                        project_id, state, catalog, record_ids=ids, expected=expected,
                        progress=progress, percent=progress_percent)
                    if not _validation_ok(result):
                        raise RuntimeError('Milvus 增量对账不一致，已保留待核对断点')
                state.pop('validation_records')
                verified = state['verified_seq'] = applied
                self.store.record_rebuild_progress(claimed, schema_version, state)

            def catch_up(watermark):
                nonlocal claimed, applied
                if applied < watermark and state['phase'] != 'catchup':
                    state['phase'] = 'catchup'
                    self.store.record_rebuild_progress(claimed, schema_version, state)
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
                    errors = self._apply_milvus_build_delta(adapter, claimed)
                    options = {}
                    if verified is not None:
                        options['validation_records'] = self._milvus_validation_records(claimed.events)
                    with log_operation(LOG, '批量提交索引回执', level=logging.INFO):
                        applied = self.store.ack_contiguous(claimed, schema_version,
                                                           rejected_vectors=errors, **options)
                    state.update(applied_seq=applied, **options)
                    if verified is not None:
                        validate_delta()

            if pending_validation:
                progress_percent = 94
                validate_delta()
            if verified is None:
                catch_up(self.store.project_watermark(project_id))
                progress_percent = 94
                if progress:
                    progress('核对已写入的索引与投影回执', progress_percent)
                state['phase'] = 'validating'
                self.store.record_rebuild_progress(claimed, schema_version, state)
                validation = self._wait_for_milvus_readiness(claimed, adapter.validate,
                    project_id, state, catalog, progress=progress, percent=progress_percent,
                    expected=self.store.receipts.manifest(project_id, state['index_version']))
                if not _validation_ok(validation):
                    raise RuntimeError('project index validation failed')
                verified = state['verified_seq'] = applied
                state['validation'] = validation
                self.store.record_rebuild_progress(claimed, schema_version, state)

            progress_percent = 94
            watermark = applied
            while True:
                catch_up(watermark)
                if verified != applied:
                    raise RuntimeError('Milvus 索引仍有未核验的写入')
                if progress:
                    progress('核对索引切换水位', progress_percent)
                # The short PG guard contains only a watermark comparison and
                # activation CAS. Encoding and Milvus RPCs always happen outside.
                with self.store.activation_guard(project_id, claimed, schema_version) as current_watermark:
                    watermark = current_watermark
                    if verified == applied == watermark:
                        if candidate is not None:
                            self.embedding_models.profiles.promote_embedding(project_id, candidate.id)
                        self.store.activate_index(claimed, schema_version, applied, state)
                        break
            return {'ready': True, 'applied_seq': applied, 'destination': 'knowledge_vectors',
                    'index_version': state['index_version'],
                    'embedding_model': state['embedding_model'],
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

    def maintain_milvus_snapshots(self):
        if 'milvus' not in self.adapters:
            return 0
        return self.store.cleanup_ready_milvus_snapshots()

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
