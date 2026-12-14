"""Fenced PG delivery to project/build-scoped rows in the shared Milvus index."""
from __future__ import annotations

import logging
import threading
import time
from itertools import islice
from uuid import uuid4

from ..domain.search_projection import version_vector_id
from ..repository.core import drain_projection_cleanups
from ..repository.projection_store import ProjectionEncodingRetry, ProjectionLeaseLost, ProjectionRebuildRequired
from ..integrations.milvus_store import MilvusIndexesPending, MilvusSchemaMismatch, UPSERT_BATCH_ROWS


LOG = logging.getLogger('knowledge_service.projection_runtime')


class ProjectedRows:
    """Rebuild rows rehydrate the captured PG version pages on each pass."""

    def __init__(self, inputs, catalog, state, count):
        self.inputs, self.catalog = inputs, catalog
        self.state, self.count = state.copy(), count

    def __len__(self):
        return self.count

    def __iter__(self):
        from ..domain.search_projection import build_generation_projections
        for value in self.inputs:
            yield from build_generation_projections(value, self.catalog, self.state)


# 外部索引写入耗时可能超过租约周期，独立续租让执行者能在继续写入前发现接管。
class LeaseHeartbeat:
    """Renew a maintenance lease while encoding or an external RPC blocks."""

    def __init__(self, renew, *, interval_seconds=10.0, waiter=None):
        self.renew = renew
        self.interval_seconds = min(10.0, max(0.01, float(interval_seconds)))
        self._stop = threading.Event()
        self._lost = threading.Event()
        self._waiter = waiter or self._stop.wait
        self._thread = None

    def __enter__(self):
        if not self.renew():
            self._lost.set()
            return self
        self._thread = threading.Thread(
            target=self._run, name='projection-maintenance-heartbeat',
            daemon=True)
        self._thread.start()
        return self

    def _run(self):
        while not self._waiter(self.interval_seconds):
            try:
                if not self.renew():
                    self._lost.set()
                    return
            except Exception:
                self._lost.set()
                return

    def check(self):
        return not self._lost.is_set()

    def __exit__(self, exc_type, exc, tb):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.interval_seconds + 1.0)


class MilvusProjectionAdapter:
    """Apply frozen PG projection envelopes to one project/build scope."""

    INDEXED_KINDS = frozenset({'entity', 'relation', 'attribute', 'chunk'})
    BATCH_SIZE = 64

    def __init__(self, store, *, fence_is_current=None, encoder=None):
        self._store_source = store
        self._fence_is_current = fence_is_current
        self._encoder = encoder
        self._lock = threading.RLock()

    def with_encoder(self, encoder):
        from copy import copy
        adapter = copy(self)
        adapter._encoder = encoder
        return adapter

    def _store(self):
        store = self._store_source() if callable(self._store_source) else self._store_source
        if store is None:
            raise RuntimeError('Milvus projection store is unavailable')
        return store

    def _check(self, project_id, seq, fence):
        if not isinstance(fence, str) or not fence:
            raise ValueError('Milvus projection apply requires a fence token')
        if self._fence_is_current is not None and not self._fence_is_current(project_id, seq, fence):
            raise ProjectionLeaseLost('Milvus projection lease was lost')

    def _encode(self, rows):
        if not rows:
            return []
        if self._encoder is None:
            raise RuntimeError('Milvus projection encoder is unavailable')
        try:
            vectors = self._encoder.encode([row['text'] for row in rows])
        except (ProjectionLeaseLost, ProjectionRebuildRequired, MilvusSchemaMismatch):
            raise
        except Exception as exc:
            raise ProjectionEncodingRetry(str(exc)) from exc
        if len(vectors) != len(rows):
            raise ProjectionEncodingRetry('embedding output count mismatch')
        return [dict(row, embedding=vector) for row, vector in zip(rows, vectors)]

    def _encode_isolating_failures(self, rows, prepared, rejected, check_lease, *, isolate=True):
        check_lease()
        try:
            prepared.extend(self._encode(rows))
        except ProjectionEncodingRetry as exc:
            if not isolate:
                raise
            if len(rows) == 1:
                rejected.append((rows[0], exc))
                return
            middle = len(rows) // 2
            self._encode_isolating_failures(rows[:middle], prepared, rejected, check_lease)
            self._encode_isolating_failures(rows[middle:], prepared, rejected, check_lease)

    def _event_change(self, project_id, event, index_version, catalog):
        # A never-built project's CRUD event contains no Milvus envelope.
        envelope = (event.get('payload') or {}).get('_milvus_projection')
        if envelope is None:
            return None
        if (envelope.get('index_version') != index_version or
                envelope.get('catalog_fingerprint') != catalog.fingerprint):
            raise ValueError('outbox 投影与冻结项目构建版本不符')
        if self._encoder is None or envelope.get('embedding_model') != self._encoder.identity:
            raise MilvusSchemaMismatch('项目构建模型与当前编码器不符，请重新向量化')
        if event['operation'] == 'tombstone':
            record_id = envelope['record_id']
            if not isinstance(record_id, str) or not record_id:
                raise ValueError('删除记录 ID 必须是非空字符串')
            return record_id, ()
        if event['operation'] != 'upsert':
            raise ValueError('unsupported projection operation')
        rows = envelope.get('rows')
        record_id = envelope.get('record_id') if rows is not None else None
        if rows is None:
            rows = [envelope['row']] if envelope.get('row') is not None else []
        if any(row['project_id'] != project_id or row['index_version'] != index_version for row in rows):
            raise ValueError('outbox 投影项目范围不符')
        return record_id or None, rows

    def apply(self, project_id, event, destination=None, fence=None, *, index_version, catalog,
              lease_is_current=None):
        change = self._event_change(project_id, event, index_version, catalog)
        if change is None:
            return True
        record_id, rows = change
        seq = int(event['seq'])

        def current():
            if lease_is_current is not None and not lease_is_current():
                raise ProjectionLeaseLost('Milvus projection heartbeat was lost')
            self._check(project_id, seq, fence)

        scope = dict(project_id=project_id, index_version=index_version, catalog=catalog)
        shared = None
        if len(rows) > self.BATCH_SIZE and all(row['text'] == rows[0]['text'] for row in rows):
            # One entity may project into hundreds of source contexts with the
            # same text. Encode once before holding the shared write lock.
            current()
            self._store().check_writable(catalog=catalog)
            current()
            shared = self._encode(rows[:1])[0]

        with self._lock:
            current()
            if event['operation'] == 'tombstone':
                self._store().delete_records([record_id], **scope)
            else:
                if shared is None:
                    # Validate storage before invoking the semantic model.
                    self._store().check_writable(catalog=catalog)
                    current()
                    first = self._encode(rows[:self.BATCH_SIZE])
                    current()
                if record_id is not None:
                    self._store().delete_records([record_id], **scope)
                for start in range(0, len(rows), self.BATCH_SIZE):
                    page = rows[start:start + self.BATCH_SIZE]
                    if shared is not None:
                        prepared = [dict(row, embedding=shared['embedding']) for row in page]
                    else:
                        prepared = first if start == 0 else self._encode(page)
                    current()
                    self._store().upsert_rows(prepared, **scope)
            current()
            return True

    def isolate_failed_event(self, project_id, event, error, *, fence, index_version, catalog, lease_is_current):
        record_id, rows = self._event_change(project_id, event, index_version, catalog)
        ids = {row['record_id'] for row in rows}
        if record_id is not None:
            ids.add(record_id)
        seq = int(event['seq'])

        def current():
            if not lease_is_current():
                raise ProjectionLeaseLost('Milvus projection heartbeat was lost')
            self._check(project_id, seq, fence)

        prepared, rejected = [], []
        if len(rows) == 1:
            rejected.append((rows[0], error))
        else:
            for start in range(0, len(rows), self.BATCH_SIZE):
                self._encode_isolating_failures(rows[start:start + self.BATCH_SIZE],
                                                prepared, rejected, current)
        scope = dict(project_id=project_id, index_version=index_version, catalog=catalog)
        with self._lock:
            current()
            self._store().delete_records(sorted(ids), **scope)
            current()
            if prepared:
                self._store().upsert_rows(prepared, **scope)
                current()
        return rejected

    def _reusable_chunk_embeddings(self, changes, scope, check_lease):
        # A contiguous claim can contain both the retirement and replacement.
        # Read the exact previous rows before any retirement reaches Milvus.
        retired, replacements = {}, {}
        for event, (record_id, rows) in changes:
            if event['operation'] == 'tombstone':
                retired[record_id] = event.get('version_id')
                continue
            previous = retired.pop(record_id, None)
            if previous is None or len(rows) != 1 or len(replacements) >= 128:
                continue
            row = rows[0]
            if (row['kind'] != 'chunk' or row.get('support_context_id') is not None
                    or row.get('window_index', 0) != 0 or row['record_id'] != record_id):
                continue
            identity = version_vector_id(scope['project_id'], scope['index_version'], previous)
            replacements[identity] = (previous, row)
        if not replacements:
            return {}
        read = getattr(self._store(), 'read_projection_embeddings', None)
        if read is None:
            return {}
        check_lease()
        matched = {}
        for source in read(replacements, **scope):
            pair = replacements.get(source['vector_id'])
            if pair is None:
                continue
            previous, target = pair
            if (source['version_id'], source['record_id'], source['text']) == (
                    previous, target['record_id'], target['text']):
                matched[target['vector_id']] = source['embedding']
        check_lease()
        return matched

    def apply_batch(self, project_id, events, *, fence, index_version, catalog, lease_is_current,
                    claimed_range=None):
        """Group independent changes from one contiguous, fenced claim."""
        if claimed_range is not None:
            start, end = claimed_range
            if any(not start <= int(event['seq']) <= end for event in events):
                raise ProjectionLeaseLost('Milvus batch contains events outside the active claim')
        scope = dict(project_id=project_id, index_version=index_version, catalog=catalog)
        sequences, delete_ids, rows = [], [], []
        records = set()
        has_upsert = False
        completed_through = None
        encoding_seconds = milvus_seconds = large_event_seconds = 0.0

        def check_claim(first, last):
            if not lease_is_current():
                raise ProjectionLeaseLost('Milvus projection heartbeat was lost')
            if claimed_range is None:
                self._check(project_id, first, fence)
                if first != last:
                    self._check(project_id, last, fence)

        def current():
            check_claim(sequences[0], sequences[-1])

        changes = [(event, change) for event in events
                   if (change := self._event_change(project_id, event, index_version, catalog)) is not None]
        reused = self._reusable_chunk_embeddings(
            changes, scope, lambda: check_claim(int(changes[0][0]['seq']), int(changes[-1][0]['seq'])))

        def flush():
            nonlocal has_upsert, encoding_seconds, milvus_seconds, completed_through
            if not sequences:
                return
            current()
            if has_upsert:
                started = time.perf_counter()
                self._store().check_writable(catalog=catalog)
                milvus_seconds += time.perf_counter() - started
                current()
            # 编码可能等待远程接口。只在提交这一组 Milvus 变更时持有共享锁。
            started = time.perf_counter()
            try:
                if reused:
                    misses = self._encode([row for row in rows if row['vector_id'] not in reused])
                    by_id = {row['vector_id']: row['embedding'] for row in misses}
                    by_id.update(reused)
                    prepared = [dict(row, embedding=by_id[row['vector_id']]) for row in rows]
                else:
                    prepared = self._encode(rows)
            except ProjectionEncodingRetry as exc:
                exc.completed_through = completed_through
                exc.failed_through = sequences[-1]
                raise
            encoding_seconds += time.perf_counter() - started
            started = time.perf_counter()
            with self._lock:
                current()
                if delete_ids:
                    self._store().delete_records(tuple(delete_ids), **scope)
                    current()
                if prepared:
                    self._store().upsert_rows(prepared, **scope)
                    current()
            milvus_seconds += time.perf_counter() - started
            completed_through = sequences[-1]
            sequences.clear()
            delete_ids.clear()
            rows.clear()
            records.clear()
            has_upsert = False

        last_tombstone = None
        for event, (record_id, event_rows) in changes:
            seq = int(event['seq'])
            if len(event_rows) > self.BATCH_SIZE:
                flush()
                started = time.perf_counter()
                try:
                    written = self.apply(project_id, event, fence=fence, index_version=index_version,
                                         catalog=catalog, lease_is_current=lease_is_current)
                except ProjectionEncodingRetry as exc:
                    exc.completed_through = completed_through
                    exc.failed_through = int(event['seq'])
                    raise
                if written is False:
                    raise ProjectionLeaseLost('Milvus projection lease was lost')
                completed_through = int(event['seq'])
                large_event_seconds += time.perf_counter() - started
                last_tombstone = None
                continue
            touched = {row['record_id'] for row in event_rows}
            if record_id is not None:
                touched.add(record_id)
            # A matched metadata replacement already has the embedding. Fold its
            # adjacent retirement into the same delete/upsert, like distinct rows.
            paired_replacement = (sequences and seq == sequences[-1] + 1
                and record_id is not None and record_id == last_tombstone
                and len(event_rows) == 1 and event_rows[0]['vector_id'] in reused)
            if ((records & touched and not paired_replacement) or len(rows) + len(event_rows) > self.BATCH_SIZE
                    or len(sequences) == self.BATCH_SIZE):
                flush()
            records.update(touched)
            sequences.append(seq)
            if record_id is not None and record_id not in delete_ids:
                delete_ids.append(record_id)
            rows.extend(event_rows)
            has_upsert = has_upsert or event['operation'] == 'upsert'
            last_tombstone = record_id if event['operation'] == 'tombstone' else None
        flush()
        LOG.info('索引变更投递完成 · 事件=%d · 编码=%.1f ms · Milvus提交（含锁和校验）=%.1f ms · 大事件单独处理=%.1f ms',
                 len(events), encoding_seconds * 1000, milvus_seconds * 1000, large_event_seconds * 1000)
        return True

    def index_configuration(self):
        from ..integrations.milvus_store import VectorDimensionMismatch
        if self._encoder is None:
            raise RuntimeError('Milvus projection encoder is unavailable')
        dimension = int(self._store().dim)
        declared = getattr(self._encoder, 'dimension', None)
        if declared is not None and int(declared) != dimension:
            raise VectorDimensionMismatch('knowledge_vectors', dimension, int(declared), self._encoder.identity)
        return {'embedding_model': self._encoder.identity, 'dim': dimension}

    def preflight(self, project_id, state, inputs):
        from ..domain.search_filter_catalog import default_catalog
        from ..domain.search_projection import (
            MATERIAL_CONTEXT_CAPABILITY, build_generation_projections, supports_material_incident_contexts,
        )
        configuration = self.index_configuration()
        if any(key in state and state[key] != value for key, value in configuration.items()):
            raise MilvusSchemaMismatch('项目构建模型已改变，需要新构建版本重新向量化')
        catalog = default_catalog()
        if state.get('catalog') and state['catalog'] != catalog.to_dict():
            raise MilvusSchemaMismatch('旧扩展字段构建不能继续，请显式重新向量化当前项目')
        from ..integrations.milvus_store import row_bytes
        if iter(inputs) is inputs:
            raise ValueError('构建输入需要可重复读取的 PG 快照页')
        material_contexts = 'search_capabilities' not in state or supports_material_incident_contexts(state)
        state['search_capabilities'] = ['attributes_v1', 'attribute_windows_v1', 'source_contexts_v1',
                                        'entity_source_contexts_v1', 'relation_source_contexts_v1', 'entity_fact_contexts_v1']
        if material_contexts:
            state['search_capabilities'].append(MATERIAL_CONTEXT_CAPABILITY)
        count = 0
        for value in inputs:
            for row in build_generation_projections(value, catalog, state):
                if row_bytes(row) + int(self._store().dim) * 4 + 128 > 24 * 1024 * 1024:
                    raise ValueError('平铺投影单行超过 RPC 字节预算')
                count += 1
        if self._encoder is None:
            raise RuntimeError('Milvus projection encoder is unavailable')
        state.update(catalog=catalog.to_dict(), **configuration, destination='knowledge_vectors')
        # All type/capacity checks above complete before any encoder or write RPC.
        self._store().ensure_collection(project_id=project_id,
                                        index_version=state['index_version'], catalog=catalog)
        return catalog, ProjectedRows(inputs, catalog, state, count)

    # 重建按批编码、写入并登记可核验的结果，避免一次在内存中持有整套索引。
    def load_rows(self, project_id, rows, state, catalog, *, lease_is_current,
                  receipt_page=None, remaining_rows=None, isolate_encoding_failures=False):
        def check_lease():
            if not lease_is_current():
                raise ProjectionLeaseLost('Milvus rebuild lease was lost')

        indexed = 0
        iterator = iter(rows) if remaining_rows is None else remaining_rows
        while True:
            check_lease()
            page = list(islice(iterator, UPSERT_BATCH_ROWS))
            if not page:
                break
            prepared, rejected = [], []
            for start in range(0, len(page), self.BATCH_SIZE):
                self._encode_isolating_failures(page[start:start + self.BATCH_SIZE],
                    prepared, rejected, check_lease, isolate=isolate_encoding_failures)
            check_lease()
            if rejected and remaining_rows is not None:
                # A previous worker could have written this page before its PG receipt committed.
                self._store().delete_vectors([row['vector_id'] for row, _ in rejected],
                    project_id=project_id, index_version=state['index_version'], catalog=catalog)
                check_lease()
            if prepared:
                self._store().upsert_rows(prepared, project_id=project_id,
                                         index_version=state['index_version'], catalog=catalog)
            check_lease()
            if receipt_page is not None:
                if rejected:
                    rejected_ids = {row['vector_id'] for row, _ in rejected}
                    receipt_page([row for row in page if row['vector_id'] not in rejected_ids], rejected)
                else:
                    receipt_page(page)
            indexed += len(prepared)
        return indexed

    def validate(self, project_id, state, catalog, *, expected):
        return self._store().validate_projection(expected,
                  project_id=project_id, index_version=state['index_version'], catalog=catalog)

    def validate_subset(self,project_id,state,catalog,*,expected):
        return self._store().validate_projection_subset(expected,project_id=project_id,
            index_version=state['index_version'],catalog=catalog)

    def validate_records(self, project_id, state, catalog, *, record_ids, expected):
        return self._store().validate_projection_records(record_ids, expected, project_id=project_id,
            index_version=state['index_version'], catalog=catalog)

    def read_records(self, project_id, index_version, catalog, record_ids):
        return self._store().projection_record_rows(record_ids, project_id=project_id,
            index_version=index_version, catalog=catalog)

    def validate_count(self,project_id,state,catalog,*,expected_count):
        return self._store().validate_projection_count(expected_count,project_id=project_id,
            index_version=state['index_version'],catalog=catalog)

    def retire_versions(self, project_id, versions):
        return self._store().delete_versions(project_id, versions)


class ProjectionWorker:
    """One bounded, lease-safe loop shared by startup and write-through nudges."""

    def __init__(self, repository, sync, *, cleanup_handlers,
                 interval_seconds=2.0, max_batches_per_project=10,
                 reconnect=None, audit_interval_seconds=60.0):
        self.repository = repository
        self.sync = sync
        self.cleanup_handlers = dict(cleanup_handlers)
        self.interval_seconds = float(interval_seconds)
        self.max_batches_per_project = int(max_batches_per_project)
        self.reconnect = reconnect
        self.audit_interval_seconds = float(audit_interval_seconds)
        self._next_audit = 0.0
        self._milvus_audit_positions={}
        self.owner = f'projection-worker:{uuid4()}'
        self._stop = threading.Event()
        self._wake = threading.Event()
        self.auto_rebuild = None
        self.after_delivery = None
        self._lock = threading.RLock()
        self.thread = None

    @property
    def targets(self):
        return tuple(self.sync.adapters)

    def drain_project(self, project_id):
        delivered = 0
        for target in self.targets:
            for _ in range(self.max_batches_per_project):
                try:
                    result = self.sync.drain_once(project_id, target)
                except (ProjectionRebuildRequired, MilvusSchemaMismatch):
                    log = LOG.debug if callable(self.auto_rebuild) else LOG.warning
                    log('检索索引等待后台重建，项目=%s，目标=%s', project_id, target)
                    break
                except Exception:
                    if self.reconnect is not None:
                        self.reconnect(force=True)
                    raise
                count = int(result)
                delivered += count
                if count == 0:
                    break
        return delivered

    def wake(self, project_id=None):
        """Writers only signal; encoding always executes outside their thread."""
        self._wake.set()

    def audit_project(self, project_id):
        for target, adapter in self.sync.adapters.items():
            if target=='milvus':
                self._audit_milvus(project_id,adapter)
                continue
            audit = getattr(adapter, 'audit_authority', None)
            if audit is None:
                continue
            schema_version = self.sync.schema_for(target)
            claim = self.repository.projections.claim_maintenance(
                project_id, target, schema_version, self.owner)
            if claim is None:
                continue
            try:
                compact = getattr(adapter, 'audit_authority_manifest', None)
                manifest_reader = getattr(self.repository, 'projection_authority_manifest', None)
                if compact is not None and manifest_reader is not None:
                    sequence, expected = manifest_reader(project_id, adapter.INDEXED_KINDS)
                else:
                    with self.repository.read_snapshot():
                        sequence = self.repository.projections.project_watermark(project_id)
                        records = self.repository.current_records(project_id)
                def current():
                    renewed = self.repository.projections.renew_maintenance(
                        project_id, target, claim.owner, claim.token)
                    return bool(renewed and
                                self.repository.projections.maintenance_is_current(
                                    claim, sequence))
                with LeaseHeartbeat(current) as heartbeat:
                    if compact is not None and manifest_reader is not None:
                        compact(project_id, expected, sequence, heartbeat.check,
                            load_records=lambda versions: self.repository.projection_authority_records(project_id, versions),
                            before_write=lambda: heartbeat.check() and current())
                    else:
                        audit(project_id, records, sequence, heartbeat.check)
            except Exception as exc:
                try:
                    self.repository.projections.mark_failed(
                        claim, exc, schema_version)
                except ProjectionLeaseLost:
                    pass
                raise
            finally:
                self.repository.projections.release_maintenance(claim)

    def _audit_milvus(self,project_id,adapter):
        from ..domain.search_filter_catalog import FilterCatalog
        from .projection_audit import audit_milvus_authority
        projections=self.repository.projections
        schema_version=self.sync.schema_version
        try:index=projections.search_index(project_id,schema_version)
        except RuntimeError:return
        sequence=index['watermark'];generation=index['index_version']
        def current():
            return not self._stop.is_set() and projections.search_index_is_current(
                project_id,generation,schema_version,sequence)
        try:
            cursor=projections.cursor(project_id,'milvus') or {}
            state=cursor.get('rebuild_state') or {}
            if state.get('phase')!='ready' or not state.get('catalog') or not state.get('index_version'):return
            position=self._milvus_audit_positions.get(project_id,{})
            if position.get('signature')!=(generation,sequence):position={}
            started = time.perf_counter()
            result=audit_milvus_authority(self.repository,project_id,state,FilterCatalog.from_dict(state['catalog']),adapter,current,
                after=position.get('after'),previous_count=position.get('count',0),max_records=128)
            LOG.info('Milvus 定时巡检 · 项目=%s · 代际=%s · 水位=%s · 状态=%s · 耗时=%.1f ms',
                     project_id, generation, sequence,
                     '已变化' if result is None else '完成' if result['complete'] else '待续',
                     (time.perf_counter()-started)*1000)
            if result is not None and not result['complete']:
                self._milvus_audit_positions[project_id]={'signature':(generation,sequence),
                    'after':result['after'],'count':result['authority_vectors']}
            else:self._milvus_audit_positions.pop(project_id,None)
        except MilvusIndexesPending as pending:
            LOG.debug('Milvus 索引正在构建，本轮对账延后 · 项目=%s · 索引=%s',
                      project_id, ', '.join(pending.names))
        except Exception as exc:
            if current():projections.flag_audit_failure(project_id,generation,schema_version,sequence,str(exc))
            self._milvus_audit_positions.pop(project_id,None)
            raise

    def run_once(self):
        delivered = 0
        if self.reconnect is not None:
            try:
                self.reconnect()
            except Exception:
                LOG.exception('Milvus 重连失败，后台循环稍后重试')
        projects = self.repository.list_project_directory()
        retained={project['id'] for project in projects}
        self._milvus_audit_positions={key:value for key,value in self._milvus_audit_positions.items() if key in retained}
        for project in projects:
            try:
                if callable(self.auto_rebuild) and 'milvus' in self.targets:
                    state = self.repository.projections.delivery_state(project['id'], 'milvus', self.sync.schema_for('milvus'))
                    cursor = self.repository.projections.cursor(project['id'], 'milvus') or {}
                    model = (cursor.get('rebuild_state') or {}).get('embedding_model')
                    adapter = self.sync.adapters['milvus']
                    models = getattr(self.sync, 'embedding_models', None)
                    changed = False
                    if models is not None:
                        active = models.profiles.selected_id(project['id'], 'embedding')
                        pending = models.profiles.selected_id(project['id'], 'embedding', pending=True)
                        changed = active != pending
                    if model and not changed:
                        encoder = models.encoder(project['id']) if models else adapter._encoder
                        changed = encoder is not None and model != encoder.identity
                    if state in {'not_built','requires_rebuild'} or (changed and state != 'building'):
                        self.auto_rebuild(project['id'])
                delivered += self.drain_project(project['id'])
            except Exception:
                LOG.exception('投影投递失败，项目=%s', project['id'])
        if self.after_delivery is not None:
            try:
                self.after_delivery()
            except Exception:
                LOG.exception('投影投递后调度任务失败')
        now = time.monotonic()
        if now >= self._next_audit:
            for project in projects:
                try:
                    self.audit_project(project['id'])
                except Exception:
                    LOG.exception('投影权威审计失败，项目=%s', project['id'])
            self._next_audit = now + self.audit_interval_seconds
        cleanup = drain_projection_cleanups(
            self.repository, self.cleanup_handlers, self.owner)
        maintain_generations = getattr(self.sync, 'maintain_generations', None)
        if maintain_generations is not None:
            try:
                maintain_generations()
            except Exception:
                LOG.exception('清理退役 Milvus 代际失败，后台稍后重试')
        maintain_snapshots = getattr(self.sync, 'maintain_milvus_snapshots', None)
        if maintain_snapshots is not None:
            try:
                maintain_snapshots()
            except Exception:
                LOG.exception('清理已发布的 Milvus 构建快照失败，后台稍后重试')
        for target in self.targets:
            try:
                if target != 'milvus':
                    self.sync.maintain_rollbacks(target)
            except Exception:
                LOG.exception('维护 %s 投影回滚窗口失败', target)
        return {'delivered': delivered, 'cleanup': cleanup}

    def _run(self):
        while not self._stop.is_set():
            self._wake.wait(self.interval_seconds)
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                self.run_once()
            except Exception:
                LOG.exception('投影后台循环失败')

    def start(self):
        with self._lock:
            if self.thread is not None and self.thread.is_alive():
                return
            self._stop.clear()
            self.thread = threading.Thread(
                target=self._run, name='projection-worker', daemon=True)
            self.thread.start()

    def close(self):
        with self._lock:
            thread = self.thread
            if thread is None:
                return
            self._stop.set()
            self._wake.set()
        thread.join(timeout=max(1.0, min(self.interval_seconds + 1.0, 5.0)))
        with self._lock:
            if self.thread is thread:
                self.thread = None


__all__ = ['LeaseHeartbeat', 'MilvusProjectionAdapter', 'ProjectionWorker']
