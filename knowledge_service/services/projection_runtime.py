"""Fenced PG delivery to project/build-scoped rows in the shared Milvus index."""
from __future__ import annotations

import logging
import threading
import time
from itertools import islice
from uuid import uuid4

from ..repository.core import drain_projection_cleanups
from ..repository.projection_store import ProjectionLeaseLost, ProjectionRebuildRequired
from ..integrations.milvus_store import MilvusSchemaMismatch


LOG = logging.getLogger('knowledge_service.projection_runtime')


class ProjectedRows:
    """Rebuild rows rehydrate the captured PG version pages on each pass."""

    def __init__(self, inputs, catalog, index_version, count):
        self.inputs, self.catalog = inputs, catalog
        self.index_version, self.count = index_version, count

    def __len__(self):
        return self.count

    def __iter__(self):
        from ..domain.search_projection import build_projections
        for value in self.inputs:
            yield from build_projections(value,self.catalog,index_version=self.index_version)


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
        vectors = self._encoder.encode([row['text'] for row in rows])
        if len(vectors) != len(rows):
            raise RuntimeError('embedding output count mismatch')
        return [dict(row, embedding=vector) for row, vector in zip(rows, vectors)]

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
        with self._lock:
            current()
            if event['operation'] == 'tombstone':
                self._store().delete_records([record_id], **scope)
            else:
                # Missing/incompatible storage must fail before loading or
                # invoking a potentially expensive semantic model.
                self._store().check_collection(catalog=catalog)
                current()
                first = self._encode(rows[:self.BATCH_SIZE])
                current()
                if record_id is not None:
                    self._store().delete_records([record_id], **scope)
                for start in range(0, len(rows), self.BATCH_SIZE):
                    prepared = first if start == 0 else self._encode(rows[start:start + self.BATCH_SIZE])
                    current()
                    self._store().upsert_rows(prepared, **scope)
            current()
            return True

    def apply_batch(self, project_id, events, *, fence, index_version, catalog, lease_is_current):
        """Group independent changes from one contiguous claim for rebuild catch-up."""
        scope = dict(project_id=project_id, index_version=index_version, catalog=catalog)
        sequences, delete_ids, rows = [], [], []
        records = set()
        has_upsert = False

        def current():
            if not lease_is_current():
                raise ProjectionLeaseLost('Milvus projection heartbeat was lost')
            # The authority protects a contiguous interval. Checking both ends
            # covers every event in the group even if some have no indexed rows.
            self._check(project_id, sequences[0], fence)
            if sequences[0] != sequences[-1]:
                self._check(project_id, sequences[-1], fence)

        def flush():
            nonlocal has_upsert
            if not sequences:
                return
            current()
            if has_upsert:
                self._store().check_collection(catalog=catalog)
                current()
            prepared = self._encode(rows)
            current()
            if delete_ids:
                self._store().delete_records(tuple(delete_ids), **scope)
                current()
            if prepared:
                self._store().upsert_rows(prepared, **scope)
                current()
            sequences.clear()
            delete_ids.clear()
            rows.clear()
            records.clear()
            has_upsert = False

        with self._lock:
            for event in events:
                change = self._event_change(project_id, event, index_version, catalog)
                if change is None:
                    continue
                record_id, event_rows = change
                if len(event_rows) > self.BATCH_SIZE:
                    flush()
                    if self.apply(project_id, event, fence=fence, index_version=index_version,
                                  catalog=catalog, lease_is_current=lease_is_current) is False:
                        raise ProjectionLeaseLost('Milvus projection lease was lost')
                    continue
                touched = {row['record_id'] for row in event_rows}
                if record_id is not None:
                    touched.add(record_id)
                # Keep the order of operations on the same record, including
                # legacy single-row envelopes and empty replacement envelopes.
                if (records & touched or len(rows) + len(event_rows) > self.BATCH_SIZE
                        or len(sequences) == self.BATCH_SIZE):
                    flush()
                records.update(touched)
                sequences.append(int(event['seq']))
                if record_id is not None:
                    delete_ids.append(record_id)
                rows.extend(event_rows)
                has_upsert = has_upsert or event['operation'] == 'upsert'
            flush()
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
        from ..domain.search_projection import build_projections
        configuration = self.index_configuration()
        if any(key in state and state[key] != value for key, value in configuration.items()):
            raise MilvusSchemaMismatch('项目构建模型已改变，需要新构建版本重新向量化')
        catalog = default_catalog()
        if state.get('catalog') and state['catalog'] != catalog.to_dict():
            raise MilvusSchemaMismatch('旧扩展字段构建不能继续，请显式重新向量化当前项目')
        from ..integrations.milvus_store import row_bytes
        if iter(inputs) is inputs:
            raise ValueError('构建输入需要可重复读取的 PG 快照页')
        count = 0
        for value in inputs:
            for row in build_projections(value,catalog,index_version=state['index_version']):
                if row_bytes(row) + int(self._store().dim) * 4 + 128 > 24 * 1024 * 1024:
                    raise ValueError('平铺投影单行超过 RPC 字节预算')
                count += 1
        if self._encoder is None:
            raise RuntimeError('Milvus projection encoder is unavailable')
        state.update(catalog=catalog.to_dict(), **configuration, destination='knowledge_vectors')
        state['search_capabilities']=['attributes_v1','attribute_windows_v1','source_contexts_v1',
                                    'entity_source_contexts_v1','relation_source_contexts_v1','entity_fact_contexts_v1']
        # All type/capacity checks above complete before any encoder or write RPC.
        self._store().ensure_collection(project_id=project_id,
                                        index_version=state['index_version'], catalog=catalog)
        return catalog, ProjectedRows(inputs, catalog, state['index_version'], count)

    # 重建按批编码、写入并登记可核验的结果，避免一次在内存中持有整套索引。
    def load_rows(self, project_id, rows, state, catalog, *, lease_is_current,
                  receipt_page=None):
        def check_lease():
            if not lease_is_current():
                raise ProjectionLeaseLost('Milvus rebuild lease was lost')
        indexed = 0
        iterator = iter(rows)
        while True:
            check_lease()
            page = list(islice(iterator, self.BATCH_SIZE))
            if not page:
                break
            prepared = self._encode(page)
            check_lease()
            self._store().upsert_rows(prepared, project_id=project_id,
                                     index_version=state['index_version'], catalog=catalog)
            check_lease()
            if receipt_page is not None:
                receipt_page(page)
            indexed += len(prepared)
        return indexed

    def validate(self, project_id, state, catalog, *, expected):
        return self._store().validate_projection(expected,
                  project_id=project_id, index_version=state['index_version'], catalog=catalog)

    def validate_subset(self,project_id,state,catalog,*,expected):
        return self._store().validate_projection_subset(expected,project_id=project_id,
            index_version=state['index_version'],catalog=catalog)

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
            result=audit_milvus_authority(self.repository,project_id,state,FilterCatalog.from_dict(state['catalog']),adapter,current,
                after=position.get('after'),previous_count=position.get('count',0),max_records=128)
            if result is not None and not result['complete']:
                self._milvus_audit_positions[project_id]={'signature':(generation,sequence),
                    'after':result['after'],'count':result['authority_vectors']}
            else:self._milvus_audit_positions.pop(project_id,None)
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
                    changed = model and model != adapter._encoder.identity
                    if state in {'not_built','requires_rebuild'} or (changed and state != 'building'):
                        self.auto_rebuild(project['id'])
                delivered += self.drain_project(project['id'])
            except Exception:
                LOG.exception('投影投递失败，项目=%s', project['id'])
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
