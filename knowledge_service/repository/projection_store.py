"""Durable ordering, fenced delivery, rebuild recovery, and readiness."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import os
from itertools import islice
from uuid import uuid4

from ..core.time import normalize_time, utc_now


class ProjectionGap(RuntimeError):
    pass


class ProjectionLeaseLost(RuntimeError):
    pass


class ProjectionEncodingRetry(RuntimeError):
    """Encoding failed before the remaining Milvus writes could be confirmed."""

    completed_through: int | None = None
    failed_through: int | None = None


class ProjectionRebuildRequired(RuntimeError):
    """A normal delivery cannot cross a projection schema boundary."""

    requires_rebuild = True
    state = 'requires_rebuild'

    def __init__(self, project_id, target, *, current_schema, required_schema):
        self.project_id = project_id
        self.target = target
        self.current_schema = current_schema
        self.required_schema = required_schema
        super().__init__(
            f'projection rebuild required for {project_id}/{target}: '
            f'schema {current_schema} -> {required_schema}')


@dataclass
class ClaimedBatch:
    events: tuple
    owner: str
    token: str
    expires_at: str
    from_seq: int
    to_seq: int
    project_id: str = ''
    target: str = ''
    schema_version: int = 0
    build_id: str | None = None
    active_destination: str | None = None
    previous_destination: str | None = None
    rollback_until: str | None = None
    index_version: int | None = None
    catalog: dict | None = None

    def assert_matches(self, cursor, now=None):
        now = now or utc_now()
        if not claim_matches(cursor, self, now):
            raise ProjectionLeaseLost('projection claim lease was lost')


# 投影是从主库数据生成的外部索引或图谱。每个项目的事件有连续序号，游标表示已经应用到哪一条。
# 收到的范围必须从游标下一号开始且没有空洞，接收方才能安全推进进度。
def contiguous_end(applied_seq, events):
    expected = applied_seq + 1
    for event in events:
        actual = int(event['seq'])
        if actual != expected:
            raise ProjectionGap(f'projection gap: expected {expected}, got {actual}')
        expected += 1
    return expected - 1


def projection_is_ready(watermark, cursor, schema_version):
    return bool(cursor and cursor.get('status') == 'ready'
                and cursor.get('schema_version') == schema_version
                and cursor.get('applied_seq') == watermark)


def claim_is_available(claim_token, claim_until, now):
    return (not claim_token or not claim_until
            or normalize_time(claim_until, allow_none=False)
            <= normalize_time(now, allow_none=False))


def _expired_rebuild_checkpoint_is_resumable(cursor, now):
    """Recover a frozen build when the old lease has no unconfirmed delta range."""
    state = cursor.get('rebuild_state') or {}
    applied = cursor.get('applied_seq')
    snapshot = state.get('snapshot_seq')
    return (
        bool(cursor.get('claim_token') and cursor.get('claim_until'))
        and claim_is_available(cursor['claim_token'], cursor['claim_until'], now)
        and bool(state.get('build_id') and state.get('index_version'))
        and state.get('phase') in {'snapshot_loading', 'catchup', 'validating'}
        and not state.get('uncertain_write') and not state.get('requires_new_snapshot')
        and type(snapshot) is int and type(applied) is int and 0 <= snapshot <= applied
        and state.get('applied_seq') == applied
        and cursor.get('claimed_from_seq') == applied + 1
        and cursor.get('claimed_to_seq') == applied
    )


# 增量同步和搜索都依赖明确激活且可以继续维护的向量代际。
# 配置结构不兼容、构建未完成、领取未结束或旧外部写入结果不明时，提供方进入等待或重建状态。
def milvus_delivery_state(cursor, schema_version=None, now=None):
    """Only an explicitly activated, healthy generation accepts incremental work."""
    if cursor is None:
        return 'not_built'
    if cursor.get('status') in {'failed', 'requires_rebuild'}:
        return 'requires_rebuild'
    if (schema_version is not None
            and int(cursor.get('schema_version') or 0) != int(schema_version)):
        return 'requires_rebuild'
    now = now or utc_now()
    leased = not claim_is_available(
        cursor.get('claim_token'), cursor.get('claim_until'), now)
    rebuild = cursor.get('rebuild_state') or {}
    if (rebuild.get('catalog') or {}).get('fields'):
        return 'requires_rebuild'
    if (cursor.get('status') in {'rebuilding', 'validating', 'switching'}
            or (rebuild.get('build_id') and rebuild.get('phase') != 'ready')):
        return 'building' if leased else 'requires_rebuild'
    if not cursor.get('active_destination') or not rebuild.get('index_version'):
        return 'not_built'
    if leased:
        return 'leased'
    if (cursor.get('claim_token')
            and cursor.get('claimed_from_seq') is not None
            and cursor.get('claimed_to_seq') is not None
            and int(cursor['claimed_from_seq']) <= int(cursor['claimed_to_seq'])):
        # The previous RPC may still complete. An ordinary claim must never
        # adopt this generation or turn a new token into a new generation.
        return 'requires_rebuild'
    if cursor.get('status') not in {'ready', 'pending'}:
        return 'requires_rebuild'
    return 'available'


# 租约包含执行者、每次领取唯一的令牌、连续事件范围和截止时间。
# 所有条件都要匹配，执行者重启、更换令牌或超时时，上一轮工作无法推进新的游标。
def claim_matches(cursor, claimed, now):
    return bool(
        cursor
        and cursor.get('claim_owner') == claimed.owner
        and cursor.get('claim_token') == claimed.token
        and int(cursor.get('claimed_from_seq') or 0) == claimed.from_seq
        and int(cursor.get('claimed_to_seq') or 0) == claimed.to_seq
        and cursor.get('claim_until')
        and normalize_time(cursor['claim_until'], allow_none=False)
        > normalize_time(now, allow_none=False)
    )


def rebuild_matches(cursor, claimed, schema_version, now):
    state = (cursor or {}).get('rebuild_state') or {}
    return bool(claimed.build_id and claim_matches(cursor, claimed, now)
                and int(cursor.get('schema_version') or 0) == int(schema_version)
                and cursor.get('status') in {
                    'rebuilding', 'validating', 'switching', 'failed'}
                and state.get('build_id') == claimed.build_id)


def rebuild_needs_capture(state):
    return not state or 'snapshot_seq' not in state


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'))


def _frozen_projection_input(value):
    from dataclasses import asdict
    from ..utils.filters import encode_filter_json
    body=asdict(value);body['source_contexts']=list(body.get('source_contexts') or [])
    return encode_filter_json(body)


def _decode_row(row):
    result = dict(row)
    # The shared row factory hides legacy internal ordering columns named seq.
    # Outbox sequence numbers are part of the internal delivery contract.
    if 'outbox_seq' in result:
        result['seq'] = result.pop('outbox_seq')
    for name in ('payload', 'rebuild_state'):
        if isinstance(result.get(name), str):
            result[name] = json.loads(result[name])
    return result


class ProjectionStore:
    def __init__(self, repository):
        self.repository = repository
        self._db = repository._db
        self.delivery_lease_seconds = int(os.getenv('KG_PROJECTION_LEASE_SECONDS', '30'))
        if self.delivery_lease_seconds <= 0:
            raise ValueError('KG_PROJECTION_LEASE_SECONDS must be positive')

    def has_indexable_records(self, project_id):
        return self._db.execute("""SELECT 1 FROM record_versions WHERE project_id=?
            AND superseded_at IS NULL AND read_kind IN ('chunk','entity','relation','attribute')
            AND COALESCE(payload::jsonb#>>'{metadata,_deleted}','false')<>'true'
            AND COALESCE(payload::jsonb#>>'{metadata,_quarantined}','false')<>'true'
            AND COALESCE(payload::jsonb#>>'{metadata,_audit}','false')<>'true' LIMIT 1""",
            (project_id,)).fetchone() is not None

    def _latest_index_job(self, project_id, kind='semantic_index'):
        row = self._db.execute("""SELECT payload FROM artifacts WHERE kind='job' AND project_id=?
            AND payload::jsonb->>'kind'=?
            ORDER BY CASE WHEN payload::jsonb->>'status' IN ('queued','running','retry_wait') THEN 0 ELSE 1 END,
            payload::jsonb->>'created_at' DESC,id DESC LIMIT 1""", (project_id, kind)).fetchone()
        return json.loads(row['payload']) if row and isinstance(row['payload'], str) else row['payload'] if row else None

    def index_job(self, project_id):
        with self.repository._lock:
            job = self._latest_index_job(project_id)
        if job:
            from ..utils.diagnostics import redact
            job = {key: job[key] for key in ('id','status','stage','progress','error','created_at','updated_at') if key in job}
            if job.get('error'):
                job['error'] = redact(job['error'])
        return job

    def reconciliation_job(self, project_id):
        with self.repository._lock:
            job = self._latest_index_job(project_id, 'index_reconciliation')
        if job:
            return {key: job[key] for key in ('id', 'status', 'stage', 'progress', 'error',
                                             'created_at', 'completed_at', 'result') if key in job}

    def enqueue_reconciliation(self, job):
        project = job['project_id']
        with self.repository._transaction():
            self.repository.get_project(project)
            self._db.execute('SELECT pg_advisory_xact_lock(hashtextextended(?,0))',
                             ('search-index-check:' + project,))
            previous = self._latest_index_job(project, job['kind']) or {}
            if previous.get('status') in {'queued', 'running', 'retry_wait'}:
                return previous
            self.repository.save_artifact('job', job)
        return job

    def index_summary(self, project_id, index_version):
        with self.repository._lock:
            counts = self._db.execute("""SELECT read_kind AS kind,count(*) AS count FROM record_versions
                WHERE project_id=? AND superseded_at IS NULL AND read_kind IN ('chunk','entity','relation','attribute')
                AND COALESCE(payload::jsonb#>>'{metadata,_deleted}','false')<>'true'
                AND COALESCE(payload::jsonb#>>'{metadata,_quarantined}','false')<>'true'
                AND COALESCE(payload::jsonb#>>'{metadata,_audit}','false')<>'true' GROUP BY read_kind""", (project_id,)).fetchall()
            indexed = [] if not index_version else self._db.execute("""SELECT r.read_kind AS kind,
                count(*) AS count FROM milvus_projection_receipts m
                JOIN record_versions r ON r.project_id=m.project_id AND r.version_id=m.version_id
                WHERE m.project_id=? AND m.index_version=? GROUP BY r.read_kind""", (project_id,index_version)).fetchall()
            job = self.index_job(project_id)
        return {'record_counts':{r['kind']:r['count'] for r in counts},
                'indexed_record_counts':{r['kind']:r['count'] for r in indexed},'job':job}

    def enqueue_index_job(self, job, *, automatic=False):
        """Serialize manual/automatic rebuild requests and persist retry backoff."""
        project = job['project_id']
        with self.repository._transaction():
            self.repository.get_project(project)
            self._db.execute('SELECT pg_advisory_xact_lock(hashtextextended(?,0))',
                             ('search-index-job:' + project,))
            previous = self._latest_index_job(project) or {}
            if previous.get('status') in {'queued','running','retry_wait'}:
                return previous
            job['payload']['watermark'] = self.project_watermark(project)
            if automatic:
                exists = self.has_indexable_records(project)
                cursor = self.cursor(project, 'milvus') or {}
                if not exists and not (cursor.get('rebuild_state') or {}).get('index_version'):
                    return None
                if previous.get('status')=='cancelled' and (previous.get('payload') or {}).get('watermark')==job['payload']['watermark']:
                    return None
                attempt = int((previous.get('payload') or {}).get('automatic_attempt', 0))
                if previous.get('status') in {'failed','cancelled','interrupted'}:
                    stamp = previous.get('updated_at') or previous.get('created_at')
                    elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(stamp.replace('Z', '+00:00'))).total_seconds()
                    if elapsed < min(300, 5 * 2 ** min(attempt, 6)):
                        return None
                    attempt += 1
                else:
                    attempt = 0
                job['payload'].update(automatic=True, automatic_attempt=attempt)
            self.repository.save_artifact('job', job)
            return job

    @property
    def receipts(self):
        from .projection_receipts import ProjectionReceipts
        return ProjectionReceipts(self)

    @property
    def encoding_failures(self):
        from .projection_encoding_failures import ProjectionEncodingFailures
        return ProjectionEncodingFailures(self)

    @property
    def generation_cleanups(self):
        from .generation_cleanup import GenerationCleanupStore
        return GenerationCleanupStore(self)

    def authority_bundle(self, project_id, record_id):
        """Current target, incident facts and endpoints for projection repair."""
        with self.repository._lock:
            rows = self._db.execute(
                '''WITH current_rows AS (
                     SELECT * FROM record_versions
                     WHERE project_id=? AND superseded_at IS NULL
                   ), incident AS (
                     SELECT payload::jsonb AS doc FROM current_rows
                     WHERE (payload::jsonb->>'kind'='relation' AND
                            (payload::jsonb->>'id'=? OR
                             payload::jsonb->>'subject_id'=? OR
                             payload::jsonb->>'object_id'=?))
                        OR (payload::jsonb->>'kind'='attribute' AND
                            (payload::jsonb->>'id'=? OR
                             payload::jsonb->>'subject_id'=?))
                   ), wanted AS (
                     SELECT ?::text AS id
                     UNION SELECT doc->>'id' FROM incident
                     UNION SELECT doc->>'subject_id' FROM incident
                     UNION SELECT doc->>'object_id' FROM incident
                   )
                   SELECT current_rows.* FROM current_rows
                   WHERE id IN (SELECT id FROM wanted WHERE id IS NOT NULL)
                   ORDER BY id''',
                (project_id, record_id, record_id, record_id, record_id,
                 record_id, record_id)).fetchall()
        return [self.repository._record(row) for row in rows]

    @staticmethod
    def rollback_deadline(switched_at=None):
        return (switched_at or datetime.now(timezone.utc)) + timedelta(days=7)

    # outbox 是与知识写入一并提交的待投递事件表。upsert 表示写入当前版本，tombstone 表示让旧版本退出投影。
    # 项目序号在同一事务内递增，失败时编号和数据一起回滚，消费者可按连续序号补齐。
    def enqueue(self, project_id, operation, version_id, payload):
        if operation not in {'upsert', 'tombstone'}:
            raise ValueError('projection operation must be upsert or tombstone')
        if not self._db.in_transaction:
            raise RuntimeError('projection outbox writes require repository transaction')
        # Keep allocation transactional: rolling back the outbox event must also
        # roll back its number. The upsert serializes writers on the project row.
        row = self._db.execute(
            '''INSERT INTO project_projection_sequences(project_id,projection_seq)
               VALUES (?,1) ON CONFLICT(project_id) DO UPDATE
               SET projection_seq=project_projection_sequences.projection_seq+1
               RETURNING projection_seq''', (project_id,)).fetchone()
        seq = int(row['projection_seq'])
        payload = {key: value for key, value in payload.items() if key != 'embedding'}
        envelope = self._milvus_envelope(project_id, operation, version_id, payload)
        if envelope is not None:
            payload['_milvus_projection'] = envelope
        self._db.execute(
            '''INSERT INTO projection_outbox
               (project_id,seq,operation,version_id,payload,created_at)
               VALUES (?,?,?,?,?,?)''',
            (project_id, seq, operation, version_id, _json(payload), utc_now()))
        return seq

    def enqueue_scope_revisions(self, project_id, revisions):
        """Queue the tombstone/upsert pairs for disjoint document and chunk revisions."""
        from .projection_inputs import ProjectionInputs

        events, version_ids = [], []
        for previous, saved in revisions:
            events.append(('tombstone', previous['version_id'],
                           {'record_id': previous['id'], 'version_id': previous['version_id']}))
            if any(saved['metadata'].get(key) for key in ('_deleted', '_audit')):
                continue
            events.append(('upsert', saved['version_id'], saved))
            if saved['kind'] == 'chunk':
                version_ids.append(saved['version_id'])
        inputs = None
        if self.cursor(project_id, 'milvus') is not None:
            # Chunk projections do not use entity context capabilities. Hydrate
            # once before taking the shared event sequence row lock.
            collector = ProjectionInputs(self.repository)
            inputs = {
                item.record['version_id']: item
                for offset in range(0, len(version_ids), 128)
                for item in collector.collect(project_id, version_ids=version_ids[offset:offset + 128])
            }
        return self._enqueue_batch(project_id, events, projection_inputs=inputs)

    def _enqueue_batch(self, project_id, events, *, projection_inputs=None):
        # The surrounding write owns the transaction. Reserving a contiguous
        # range once keeps consumer ordering and rolls back with the outbox rows.
        row = self._db.execute(
            '''INSERT INTO project_projection_sequences(project_id,projection_seq)
               VALUES (?,?) ON CONFLICT(project_id) DO UPDATE
               SET projection_seq=project_projection_sequences.projection_seq
                                  + EXCLUDED.projection_seq
               RETURNING projection_seq''', (project_id, len(events))).fetchone()
        last = int(row['projection_seq'])
        first = last - len(events) + 1
        cursor = self.cursor(project_id, 'milvus')
        if projection_inputs is None:
            state = self._active_milvus_generation(cursor)
            if state is not None:
                version_ids = list(dict.fromkeys(version for operation, version, _ in events
                                                if operation == 'upsert'))
                if len(version_ids) > 1:
                    projection_inputs = self._batch_milvus_inputs(project_id, state, version_ids)
        created_at = utc_now()
        rows = []
        for operation, version_id, payload in events:
            payload = {key: value for key, value in payload.items() if key != 'embedding'}
            if cursor is not None:
                if projection_inputs is None:
                    envelope = self._milvus_envelope(project_id, operation, version_id, payload)
                else:
                    envelope = self._milvus_envelope(project_id, operation, version_id, payload,
                                                     cursor=cursor, projection_inputs=projection_inputs)
                    if envelope is None:
                        cursor = self.cursor(project_id, 'milvus')
                if envelope is not None:
                    payload['_milvus_projection'] = envelope
            rows.append({'operation': operation, 'version_id': version_id, 'payload': payload})
        self._db.execute(
            '''INSERT INTO projection_outbox
               (project_id,seq,operation,version_id,payload,created_at)
               SELECT ?,? + ordinal,item->>'operation',item->>'version_id',item->'payload',?
               FROM jsonb_array_elements(?::jsonb) WITH ORDINALITY AS batch(item,ordinal)
               ORDER BY ordinal''',
            (project_id, first - 1, created_at, _json(rows)))
        return list(range(first, last + 1))

    @staticmethod
    def _active_milvus_generation(cursor):
        if not cursor or cursor.get('status') not in {
                'ready', 'pending', 'applying', 'rebuilding', 'validating', 'switching'}:
            return None
        state = cursor.get('rebuild_state') or {}
        if not state.get('index_version') or not state.get('catalog') or state['catalog'].get('fields'):
            return None
        return state

    def _batch_milvus_inputs(self, project_id, state, version_ids):
        from ..domain.search_projection import supports_material_incident_contexts
        from .projection_inputs import ProjectionInputs

        collector = ProjectionInputs(self.repository,
            material_incident_contexts=supports_material_incident_contexts(state))
        try:
            return {item.record['version_id']: item
                    for start in range(0, len(version_ids), 128)
                    for item in collector.collect(project_id, version_ids=version_ids[start:start + 128])}
        except ValueError:
            # Let the existing per-record path identify the failing event and
            # set the same rebuild status it would set without preloading.
            return None

    # 在代际和筛选字段配置允许增量更新时，冻结事件写向哪个索引版本，以及所用模型和筛选定义。
    # 处理者重放时可核对原事件的输入。生成新投影行校验失败会标记需要重建，避免继续写入不匹配的代际。
    def _milvus_envelope(self, project_id, operation, version_id, payload, *, cursor=None, projection_inputs=None):
        from ..domain.search_filter_catalog import FilterCatalog
        from ..domain.search_projection import build_generation_projections, supports_material_incident_contexts
        from .projection_inputs import ProjectionInputs
        if cursor is None:
            cursor = self.cursor(project_id, 'milvus')
        state = self._active_milvus_generation(cursor)
        if state is None:
            return None
        catalog = FilterCatalog.from_dict(state['catalog'])
        envelope = {'index_version': state['index_version'], 'catalog_fingerprint': catalog.fingerprint,
                    'embedding_model': state['embedding_model']}
        if operation == 'tombstone':
            return {**envelope, 'record_id': payload['record_id']}
        try:
            if projection_inputs is None:
                collector = ProjectionInputs(self.repository,
                    material_incident_contexts=supports_material_incident_contexts(state))
                inputs = collector.collect(project_id, version_ids=[version_id])
                value = inputs[0] if inputs else None
            else:
                value = projection_inputs.get(version_id)
            if value is None:
                return {**envelope, 'row': None}
            rows = list(build_generation_projections(value, catalog, state))
            return {**envelope, 'rows': rows, 'row': rows[0] if rows else None,
                    'record_id': value.record['id']}
        except ValueError as exc:
            self._db.execute("""UPDATE projection_cursors SET status='requires_rebuild',
                last_error=?,updated_at=? WHERE project_id=? AND target='milvus'""",
                (str(exc), utc_now(), project_id))
            return None

    # 记录修订按顺序先撤下旧版本，再投递符合条件的新版本。删除和仅用于审计的记录不加入新投影。
    # 文档标题等会派生到分块上，相关字段变化时还补投分块更新，使搜索显示跟上来源信息。
    def enqueue_record_change(self, project_id, old_record, new_record, *, defer_upsert=False):
        sequences = []
        if old_record is not None:
            sequences.append(self.enqueue(
                project_id, 'tombstone', old_record['version_id'], {
                    'record_id': old_record['id'],
                    'version_id': old_record['version_id']}))
        if not defer_upsert and not any((new_record.get('metadata') or {}).get(key) for key in ('_deleted', '_audit')):
            sequences.append(self.enqueue(
                project_id, 'upsert', new_record['version_id'], new_record))
        if new_record.get('kind') == 'document':
            old_metadata = (old_record or {}).get('metadata') or {}
            new_metadata = new_record.get('metadata') or {}
            heading_fields = ('title', 'source_file', '_deleted', '_audit', '_quarantined')
            if any(old_metadata.get(key) != new_metadata.get(key) for key in heading_fields):
                sequences.extend(self._enqueue_document_chunk_changes(project_id, new_record['id']))
        return sequences

    def _enqueue_document_chunk_changes(self, project_id, document_id):
        """Refresh derived headings without revising the authoritative chunks."""
        sequences, after = [], ''
        while True:
            rows = self._db.execute('''SELECT * FROM record_versions WHERE project_id=?
                AND superseded_at IS NULL AND read_kind='chunk'
                AND payload::jsonb->>'source_id'=? AND id>?
                AND read_visible AND NOT read_quarantined ORDER BY id LIMIT 500''',
                (project_id, document_id, after)).fetchall()
            if not rows:
                return sequences
            for raw in rows:
                record = self.repository._record(raw)
                sequences.extend(self.enqueue_record_change(project_id, record, record))
            after = rows[-1]['id']

    def enqueue_source_context_changes(self, project_id, record_ids, *, unprojected_versions=()):
        """Freeze supported bodies only after the formal assertion actions finish."""
        if not self._db.in_transaction:
            raise RuntimeError('source projection changes require repository transaction')
        ids = sorted(set(record_ids))
        if not ids:
            return []
        unprojected_versions = set(unprojected_versions)
        emitted = set()

        # Each branch produces distinct IDs, so its first page suffices for
        # finding the first page of the union. Fetch one extra ID for lookahead.
        page_size = 500
        lookahead = page_size + 1
        statement = f'''WITH changed AS MATERIALIZED (
                SELECT id, read_kind, read_subject_id, read_object_id
                FROM record_versions
                WHERE project_id=? AND superseded_at IS NULL AND id=ANY(?::text[])
            ), direct AS (
                SELECT id FROM changed WHERE id>?
                  AND (?::boolean IS NULL OR (read_kind='entity')=?::boolean)
                ORDER BY id LIMIT {lookahead}
            ), attributes AS (
                SELECT id FROM record_versions
                WHERE project_id=? AND superseded_at IS NULL AND read_kind='attribute'
                  AND read_subject_id=ANY(?::text[]) AND id>? AND ?::boolean IS NOT TRUE
                ORDER BY id LIMIT {lookahead}
            ), endpoints AS (
                SELECT DISTINCT entity.id FROM changed
                CROSS JOIN LATERAL (VALUES (changed.read_subject_id), (changed.read_object_id)) endpoint(id)
                JOIN record_versions entity ON entity.project_id=? AND entity.id=endpoint.id
                    AND entity.superseded_at IS NULL AND entity.read_kind='entity'
                WHERE changed.read_kind IN ('relation', 'attribute') AND entity.id>?
                  AND ?::boolean IS NOT FALSE
                ORDER BY entity.id LIMIT {lookahead}
            ), page AS (
                SELECT id FROM (
                    SELECT id FROM direct UNION SELECT id FROM attributes UNION SELECT id FROM endpoints
                ) affected ORDER BY id LIMIT {lookahead}
            )
            SELECT record.* FROM page
            JOIN record_versions record ON record.project_id=? AND record.id=page.id
                AND record.superseded_at IS NULL
            ORDER BY record.id'''
        sequences = []

        def affected_pages(entity_only):
            for start in range(0, len(ids), page_size):
                selected = ids[start:start + page_size]
                after = ''
                while True:
                    rows = self._db.execute(statement, (
                        project_id, selected, after, entity_only, entity_only,
                        project_id, selected, after, entity_only,
                        project_id, after, entity_only, project_id)).fetchall()
                    yield rows[:page_size]
                    if len(rows) <= page_size:
                        break
                    after = rows[page_size - 1]['id']

        # Put endpoint nodes before their facts for Neo4j. Two passes let us
        # preserve that order without buffering record bodies across pages.
        passes = (True, False) if unprojected_versions else (None,)
        for entity_only in passes:
            for rows in affected_pages(entity_only):
                events = []
                for raw in rows:
                    record = self.repository._record(raw)
                    if record['kind'] not in {'entity', 'relation', 'attribute'}:
                        continue
                    version_id = record['version_id']
                    if version_id in emitted:
                        continue
                    emitted.add(version_id)
                    # A newly written version has no indexed rows of its own.
                    # Its prior version, if any, was already tombstoned by the write.
                    if version_id not in unprojected_versions:
                        tombstone = {'record_id': record['id'], 'version_id': version_id}
                        if record['kind'] == 'entity' and raw['read_visible']:
                            # Milvus replaces context rows; Neo4j keeps the node's edges.
                            tombstone['source_context_refresh'] = True
                        events.append(('tombstone', version_id, tombstone))
                    if raw['read_visible']:
                        events.append(('upsert', version_id, record))
                for offset in range(0, len(events), page_size):
                    sequences.extend(self._enqueue_batch(project_id, events[offset:offset + page_size]))
        return sequences

    # 水位是主库中该项目已分配的最新事件序号。对比目标游标可以知道外部数据是否追到这个位置。
    def project_watermark(self, project_id):
        row = self._db.execute(
            '''SELECT projection_seq FROM project_projection_sequences
               WHERE project_id=?''', (project_id,)).fetchone()
        return 0 if row is None else int(row['projection_seq'])

    def reconciliation_record_ids(self, project_id, scope, identifier, watermark):
        with self.repository._lock:
            if scope == 'recent':
                rows = self._db.execute('''
                    SELECT DISTINCT COALESCE(payload->>'record_id',payload->>'id') AS id
                    FROM projection_outbox WHERE project_id=? AND seq>? AND seq<=?
                    ORDER BY id''', (project_id, max(0, watermark - 512), watermark)).fetchall()
            else:
                documents = [identifier]
                if scope == 'batch':
                    if not self._db.execute('SELECT 1 FROM ingest_batches WHERE project_id=? AND id=?',
                                            (project_id, identifier)).fetchone():
                        raise KeyError('未找到该上传批次')
                    items = self._db.execute('''
                        SELECT document_id,source_document_id FROM ingest_batch_items
                        WHERE project_id=? AND batch_id=?''', (project_id, identifier)).fetchall()
                    documents = list({value for item in items
                                      for value in (item['document_id'], item['source_document_id']) if value})
                rows = self._db.execute('''
                    SELECT DISTINCT id FROM record_versions WHERE project_id=? AND read_kind='chunk'
                    AND payload::jsonb->>'source_id'=ANY(?::text[]) ORDER BY id LIMIT 4097''',
                    (project_id, documents)).fetchall()
                if not rows and scope == 'document' and not self._db.execute('''
                    SELECT 1 FROM record_versions WHERE project_id=? AND id=? AND read_kind='document'
                    LIMIT 1''', (project_id, identifier)).fetchone():
                    raise KeyError('未找到该项目的文档')
        if len(rows) > 4096:
            raise ValueError('该范围超过 4096 条记录，请按文档校验')
        return [row['id'] for row in rows if row['id']]

    def enqueue_milvus_repairs(self, project_id, schema_version, index_version, watermark, events):
        """Submit confirmed discrepancies as ordinary fenced projection writes."""
        with self.repository._transaction():
            sequence = self._db.execute('''
                SELECT projection_seq FROM project_projection_sequences WHERE project_id=? FOR UPDATE''',
                (project_id,)).fetchone()
            row = self._db.execute('''
                SELECT * FROM projection_cursors WHERE project_id=? AND target='milvus' FOR UPDATE''',
                (project_id,)).fetchone()
            cursor = _decode_row(row) if row is not None else None
            state = (cursor or {}).get('rebuild_state') or {}
            if (sequence is None or int(sequence['projection_seq']) != watermark
                    or not projection_is_ready(watermark, cursor, schema_version)
                    or state.get('index_version') != index_version or state.get('phase') != 'ready'):
                raise RuntimeError('项目索引已经变化，请重新校验后补齐')
            return self._enqueue_batch(project_id, events)[-1]

    def _ensure_cursor(self, project_id, target, schema_version):
        self._db.execute(
            '''INSERT INTO projection_cursors
               (project_id,target,schema_version,applied_seq,status,updated_at)
               VALUES (?,?,?,0,'pending',?)
               ON CONFLICT(project_id,target) DO NOTHING''',
            (project_id, target, schema_version, utc_now()))

    def cursor(self, project_id, target):
        row = self._db.execute(
            'SELECT * FROM projection_cursors WHERE project_id=? AND target=?',
            (project_id, target)).fetchone()
        return None if row is None else _decode_row(row)

    @staticmethod
    def _expiry(seconds):
        return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(
            timespec='microseconds').replace('+00:00', 'Z')

    def _delivery_expiry(self, lease_seconds=None):
        return self._expiry(self.delivery_lease_seconds if lease_seconds is None else lease_seconds)

    # 按项目和外部目标锁定游标，决定本轮能同步的事件范围。
    # 普通消费从确认过的进度接续。构建可以从指定的已处理位置追赶，前提是构建租约仍有效。
    # 领取时持久化序号区间、令牌和过期时间，外部请求结束回来时据此确认同一批。
    def claim_contiguous_batch(self, project_id, target, schema_version,
                               limit=100, after_seq=None, owner=None,
                               lease_seconds=None, build=None):
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('projection batch limit must be 1..1000')
        owner = owner or target
        with self.repository._transaction():
            if target != 'milvus' or build is not None:
                self._ensure_cursor(project_id, target, schema_version)
            row = self._db.execute(
                '''SELECT * FROM projection_cursors
                   WHERE project_id=? AND target=? FOR UPDATE''',
                (project_id, target)).fetchone()
            cursor = None if row is None else _decode_row(row)
            now = utc_now()
            if build is None:
                if target == 'milvus':
                    state = self._milvus_delivery_state_locked(
                        project_id, target, cursor, schema_version, now)
                    if state != 'available':
                        return None
                current_schema = int(cursor.get('schema_version') or 0)
                if current_schema != int(schema_version):
                    raise ProjectionRebuildRequired(
                        project_id, target, current_schema=current_schema,
                        required_schema=int(schema_version))
                rebuild_state = cursor.get('rebuild_state') or {}
                if (cursor['status'] in {'rebuilding', 'validating', 'switching'}
                        or (rebuild_state.get('build_id')
                            and rebuild_state.get('phase') != 'ready')):
                    return None
                if not claim_is_available(
                        cursor.get('claim_token'), cursor.get('claim_until'), now):
                    return None
                base = int(cursor['applied_seq'])
                retry = rebuild_state.get('delivery_retry') if target == 'milvus' else None
                if retry and base < retry['through']:
                    if normalize_time(retry['retry_at']) > normalize_time(now):
                        return None
                    limit = min(limit, retry['limit'], retry['through'] - base)
            else:
                if not rebuild_matches(cursor, build, schema_version, now):
                    raise ProjectionLeaseLost('projection rebuild lease was lost')
                base = int(after_seq if after_seq is not None else cursor['applied_seq'])
            rows = self._db.execute(
                '''SELECT project_id,seq AS outbox_seq,operation,version_id,payload,created_at
                   FROM projection_outbox WHERE project_id=? AND seq>?
                   ORDER BY seq LIMIT ?''', (project_id, base, limit)).fetchall()
            events = tuple(_decode_row(row) for row in rows)
            if not events:
                return None
            contiguous_end(base, events)
            token, expires = str(uuid4()), self._delivery_expiry(lease_seconds)
            start, end = int(events[0]['seq']), int(events[-1]['seq'])
            self._db.execute(
                '''UPDATE projection_cursors SET
                       status=CASE WHEN status IN ('rebuilding','validating','switching')
                                   THEN status ELSE 'applying' END,
                       last_error=NULL,claim_owner=?,claim_token=?,claim_until=?,
                       claimed_from_seq=?,claimed_to_seq=?,updated_at=?
                   WHERE project_id=? AND target=?''',
                (owner, token, expires, start, end, now, project_id, target))
            return ClaimedBatch(
                events, owner, token, expires, start, end, project_id, target,
                schema_version, build.build_id if build else None,
                cursor.get('active_destination'), cursor.get('previous_destination'),
                cursor.get('rollback_until'),
                (cursor.get('rebuild_state') or {}).get('index_version'),
                (cursor.get('rebuild_state') or {}).get('catalog'))

    def renew_claim(self, claimed, lease_seconds=None):
        with self.repository._transaction():
            cursor = _decode_row(self._db.execute(
                '''SELECT * FROM projection_cursors
                   WHERE project_id=? AND target=? FOR UPDATE''',
                (claimed.project_id, claimed.target)).fetchone())
            claimed.assert_matches(cursor)
            expires = self._delivery_expiry(lease_seconds)
            result = self._db.execute(
                '''UPDATE projection_cursors SET claim_until=?,updated_at=?
                   WHERE project_id=? AND target=? AND claim_owner=?
                     AND claim_token=? AND claim_until>clock_timestamp()''',
                (expires, utc_now(), claimed.project_id, claimed.target,
                 claimed.owner, claimed.token))
            if result.rowcount != 1:
                raise ProjectionLeaseLost('projection claim renewal lost CAS')
            claimed.expires_at = expires
            return claimed

    def milvus_delivery_claim(self, claimed, *, renew=False):
        """Check an active generation's whole delivery range or renew its lease."""
        if claimed.target != 'milvus' or claimed.build_id or claimed.index_version is None:
            raise ValueError('Milvus delivery requires a published generation claim')
        matching = '''WHERE project_id=? AND target='milvus' AND status='applying'
            AND claim_owner=? AND claim_token=? AND claimed_from_seq=? AND claimed_to_seq=?
            AND claim_until>clock_timestamp() AND schema_version=?
            AND active_destination IS NOT DISTINCT FROM ?
            AND rebuild_state->>'phase'='ready' AND rebuild_state->>'index_version'=?'''
        params = (claimed.project_id, claimed.owner, claimed.token, claimed.from_seq, claimed.to_seq,
                  claimed.schema_version, claimed.active_destination, str(claimed.index_version))
        if renew:
            row = self._db.execute('''UPDATE projection_cursors
                 SET claim_until=clock_timestamp() + (? * interval '1 second'), updated_at=clock_timestamp()
                 ''' + matching + ' RETURNING claim_until', (self.delivery_lease_seconds, *params)).fetchone()
        else:
            row = self._db.execute('''SELECT claim_until > clock_timestamp() + (? * interval '1 second') AS has_margin
                 FROM projection_cursors ''' + matching, (self.delivery_lease_seconds / 2, *params)).fetchone()
        if row is None:
            raise ProjectionLeaseLost('Milvus published delivery claim lease was lost')
        if renew:
            claimed.expires_at = row['claim_until']
            return True
        return row['has_margin']

    def renew_milvus_catchup_claim(self, claimed):
        """Validate and renew the entire unpublished Milvus claim in one statement."""
        if claimed.target != 'milvus' or not claimed.build_id or claimed.index_version is None:
            raise ValueError('Milvus catch-up requires a claimed index generation')
        row = self._db.execute(
            '''UPDATE projection_cursors
               SET claim_until=clock_timestamp() + (? * interval '1 second'), updated_at=clock_timestamp()
               WHERE project_id=? AND target='milvus' AND claim_owner=? AND claim_token=?
                 AND claimed_from_seq=? AND claimed_to_seq=? AND claim_until>clock_timestamp()
                 AND schema_version=? AND status='rebuilding' AND rebuild_state->>'phase'='catchup'
                 AND rebuild_state->>'build_id'=? AND rebuild_state->>'index_version'=?
               RETURNING claim_until''',
            (self.delivery_lease_seconds, claimed.project_id, claimed.owner, claimed.token,
             claimed.from_seq, claimed.to_seq, claimed.schema_version, claimed.build_id,
             str(claimed.index_version))).fetchone()
        if row is None:
            raise ProjectionLeaseLost('Milvus catch-up claim lease was lost')
        claimed.expires_at = row['claim_until']
        return claimed

    def _locked_claim(self, claimed):
        cursor = _decode_row(self._db.execute(
            '''SELECT * FROM projection_cursors
               WHERE project_id=? AND target=? FOR UPDATE''',
            (claimed.project_id, claimed.target)).fetchone())
        claimed.assert_matches(cursor)
        if claimed.target == 'milvus' and cursor.get('status') == 'requires_rebuild':
            raise ProjectionLeaseLost('project index was invalidated while delivery was in flight')
        if claimed.build_id and not rebuild_matches(
                cursor, claimed, claimed.schema_version, utc_now()):
            raise ProjectionLeaseLost('projection rebuild lease was lost')
        return cursor

    # 确认处理结果时重新核对在库的事件范围与本次领取列表，Milvus 同时记录已投递清单。
    # 一般消费确认后归还租约。重建保留控制权，清空本批范围后可以继续追下一批。
    # 持久化游标只能推进到连续完成的序号，暂时失败的事件仍保留重投机会。
    def ack_contiguous(self, claimed, schema_version, *, validation_records=None, through=None,
                       rejected_vectors=None):
        with self.repository._transaction():
            cursor = self._locked_claim(claimed)
            if int(cursor['schema_version']) != int(schema_version):
                raise ProjectionGap('projection schema changed while acknowledging')
            end_seq = claimed.to_seq if through is None else through
            if not claimed.from_seq <= end_seq <= claimed.to_seq or through is not None and claimed.build_id:
                raise ProjectionGap('projection acknowledgement is outside the owned claim')
            events = tuple(event for event in claimed.events if int(event['seq']) <= end_seq)
            rows = self._db.execute(
                '''SELECT seq AS outbox_seq FROM projection_outbox
                   WHERE project_id=? AND seq BETWEEN ? AND ? ORDER BY seq''',
                (claimed.project_id, claimed.from_seq, end_seq)).fetchall()
            actual = [int(row['outbox_seq']) for row in rows]
            expected = [int(event['seq']) for event in events]
            if actual != expected:
                raise ProjectionGap('claimed events no longer match authoritative outbox')
            if claimed.target == 'milvus':
                state = dict(cursor.get('rebuild_state') or {})
                if validation_records is not None:
                    if (not claimed.build_id or state.get('verified_seq') != cursor['applied_seq']
                            or 'validation_records' in state):
                        raise ProjectionGap('Milvus delta validation checkpoint is not contiguous')
                    state['validation_records'] = list(validation_records)
                self.receipts.apply_events(claimed, events, cursor=cursor, rejected_vectors=rejected_vectors)
                state.pop('expected_projection', None)
                retry = state.get('delivery_retry')
                if retry and (end_seq >= retry['through'] or rejected_vectors):
                    state.pop('delivery_retry')
                state.update(applied_seq=end_seq)
                self._db.execute('UPDATE projection_cursors SET rebuild_state=? WHERE project_id=? AND target=? AND claim_token=?',
                                 (_json(state), claimed.project_id, claimed.target, claimed.token))
            end = contiguous_end(int(cursor['applied_seq']), events)
            watermark = self.project_watermark(claimed.project_id)
            rebuilding = claimed.build_id is not None
            status = ('rebuilding' if rebuilding else
                      'ready' if end == watermark else 'pending')
            previous = cursor.get('previous_destination')
            rollback_seq = end if previous else int(cursor.get('rollback_applied_seq') or 0)
            if rebuilding:
                empty_from, empty_to = end + 1, end
                self._db.execute(
                    '''UPDATE projection_cursors SET applied_seq=?,rollback_applied_seq=?,
                           status=?,claimed_from_seq=?,claimed_to_seq=?,updated_at=?
                       WHERE project_id=? AND target=? AND claim_token=?''',
                    (end, rollback_seq, status, empty_from, empty_to, utc_now(),
                     claimed.project_id, claimed.target, claimed.token))
                claimed.events = ()
                claimed.from_seq, claimed.to_seq = empty_from, empty_to
            else:
                self._db.execute(
                    '''UPDATE projection_cursors SET applied_seq=?,rollback_applied_seq=?,
                           status=?,claim_owner=NULL,claim_token=NULL,claim_until=NULL,
                           claimed_from_seq=NULL,claimed_to_seq=NULL,updated_at=?
                       WHERE project_id=? AND target=? AND claim_token=?''',
                    (end, rollback_seq, status, utc_now(), claimed.project_id,
                     claimed.target, claimed.token))
            return end

    def mark_encoding_retry(self, claimed, schema_version, error):
        """Confirm the successful prefix and narrow the next claim to the failed group."""
        from ..utils.diagnostics import redact

        with self.repository._transaction():
            cursor = self._locked_claim(claimed)
            if (claimed.target != 'milvus' or claimed.build_id
                    or cursor['schema_version'] != schema_version):
                raise ProjectionLeaseLost('projection encoding retry scope changed')
            base = int(cursor['applied_seq'])
            applied = base
            failed_through = error.failed_through or claimed.to_seq
            if not base < failed_through <= claimed.to_seq:
                raise ProjectionGap('failed encoding scope is outside the owned claim')
            if error.completed_through is not None:
                if not base < error.completed_through < failed_through:
                    raise ProjectionGap('completed prefix overlaps failed encoding')
                applied = self.ack_contiguous(claimed, schema_version, through=error.completed_through)
                cursor = self.cursor(claimed.project_id, 'milvus')
            state = dict(cursor.get('rebuild_state') or {})
            previous = state.get('delivery_retry') or {}
            attempt = previous.get('attempts', 0) + 1 if previous.get('from_seq') == applied + 1 else 1
            delay = min(60, 2 ** min(attempt, 6)) if failed_through - applied == 1 else 2
            state['delivery_retry'] = {
                'from_seq': applied + 1, 'through': max(failed_through, previous.get('through', 0)),
                'limit': max(1, (failed_through - applied) // 2), 'attempts': attempt,
                'retry_at': self._expiry(delay),
            }
            self._db.execute("""
                UPDATE projection_cursors SET status='pending',last_error=?,rebuild_state=?,
                    claim_owner=NULL,claim_token=NULL,claim_until=NULL,
                    claimed_from_seq=NULL,claimed_to_seq=NULL,updated_at=?
                WHERE project_id=? AND target='milvus'
            """, (redact(error), _json(state), utc_now(), claimed.project_id))
            return applied - base

    def mark_failed(self, claimed, error, schema_version=None):
        with self.repository._transaction():
            if claimed.target == 'milvus' and claimed.build_id:
                self._db.execute('SELECT projection_seq FROM project_projection_sequences WHERE project_id=? FOR UPDATE',
                                 (claimed.project_id,)).fetchone()
            cursor = self._locked_claim(claimed)
            if schema_version is not None and int(cursor['schema_version']) != int(schema_version):
                raise ProjectionLeaseLost('projection failure schema CAS failed')
            build = cursor.get('rebuild_state') or {}
            serving = build.get('serving_index') if claimed.build_id else None
            if serving is not None:
                self._restore_serving_index(claimed, build, serving, error)
                return
            if claimed.target == 'milvus' and claimed.build_id and getattr(error, 'requires_rebuild', False):
                state = dict(cursor.get('rebuild_state') or {})
                state['requires_new_snapshot'] = True
                self._db.execute('UPDATE projection_cursors SET rebuild_state=? WHERE project_id=? AND target=?', (_json(state), claimed.project_id, claimed.target))
            if claimed.target == 'milvus' and (isinstance(error, ProjectionLeaseLost) or getattr(error, 'uncertain_write', False)):
                state = dict(cursor.get('rebuild_state') or {})
                state['uncertain_write'] = True
                self._db.execute('UPDATE projection_cursors SET rebuild_state=? WHERE project_id=? AND target=?', (_json(state), claimed.project_id, claimed.target))
            status = ('requires_rebuild'
                      if claimed.target == 'milvus' and not claimed.build_id
                      else 'failed')
            result = self._db.execute(
                '''UPDATE projection_cursors SET status=?,last_error=?,
                       claim_owner=NULL,claim_token=NULL,claim_until=NULL,
                       claimed_from_seq=NULL,claimed_to_seq=NULL,updated_at=?
                   WHERE project_id=? AND target=? AND claim_owner=? AND claim_token=?''',
                (status, str(error), utc_now(), claimed.project_id, claimed.target,
                 claimed.owner, claimed.token))
            if result.rowcount != 1:
                raise ProjectionLeaseLost('projection failure lost CAS')

    def _restore_serving_index(self, claimed, build, serving, error):
        applied = int(serving['applied_seq'])
        watermark = self.project_watermark(claimed.project_id)
        # Events created during the abandoned build can carry its envelope.
        # Replay them against the restored generation before resuming new writes.
        state = {**serving, 'index_version_floor': build['index_version'],
                 'replay_projection_through': watermark}
        result = self._db.execute("""UPDATE projection_cursors SET status=?,applied_seq=?,
            rebuild_state=?,last_error=?,claim_owner=NULL,claim_token=NULL,claim_until=NULL,
            claimed_from_seq=NULL,claimed_to_seq=NULL,updated_at=?
            WHERE project_id=? AND target='milvus' AND claim_token=?""",
            ('ready' if applied == watermark else 'pending', applied, _json(state),
             str(error), utc_now(), claimed.project_id, claimed.token))
        if result.rowcount != 1:
            raise ProjectionLeaseLost('project index rollback lost CAS')
        self._db.execute('''DELETE FROM projection_rebuild_snapshots
            WHERE project_id=? AND target='milvus' AND build_id=?''', (claimed.project_id, claimed.build_id))
        self.generation_cleanups.enqueue(claimed.project_id, build['index_version'])

    def projection_ready(self, project_id, target, schema_version):
        cursor = self.cursor(project_id, target)
        if (target == 'milvus'
                and milvus_delivery_state(cursor, schema_version)
                not in {'available', 'leased'}):
            return False
        return projection_is_ready(self.project_watermark(project_id),
                                   cursor, schema_version)

    def _milvus_delivery_state_locked(self, project_id, target, cursor,
                                      schema_version, now):
        state = milvus_delivery_state(cursor, schema_version, now)
        if state == 'requires_rebuild' and cursor.get('status') != state:
            resumable = _expired_rebuild_checkpoint_is_resumable(cursor, now)
            if cursor.get('claim_token') and not resumable:
                frozen = dict(cursor.get('rebuild_state') or {})
                frozen['uncertain_write'] = True
                self._db.execute('UPDATE projection_cursors SET rebuild_state=? WHERE project_id=? AND target=?',
                                 (_json(frozen), project_id, target))
            self._db.execute(
                '''UPDATE projection_cursors SET status='requires_rebuild',last_error=?,
                       claim_owner=NULL,claim_token=NULL,claim_until=NULL,
                       claimed_from_seq=NULL,claimed_to_seq=NULL,updated_at=?
                   WHERE project_id=? AND target=?''',
                ('索引任务中断，等待从当前代际的已确认断点恢复' if resumable else
                 'Milvus generation is incomplete, incompatible, or has an unconfirmed write; '
                 'rebuild this project explicitly', now, project_id, target))
        return state

    def delivery_state(self, project_id, target, schema_version=None):
        cursor = self.cursor(project_id, target)
        if target == 'milvus':
            state = milvus_delivery_state(cursor, schema_version)
            return 'empty' if state == 'available' else state
        if cursor is None:
            return 'empty'
        if not claim_is_available(
                cursor.get('claim_token'), cursor.get('claim_until'), utc_now()):
            return 'leased'
        return 'empty'

    # 在同一只读快照中选择已发布的代际。审计和冻结读取要求水位追平，普通检索可以逐条核验候选。
    def search_index(self, project_id, schema_version, *, allow_pending=False):
        from ..domain.search_filter_catalog import FilterCatalog
        with self.repository.independent_read_view() as reader:
            store = reader.projections
            cursor = store.cursor(project_id, 'milvus')
            state = milvus_delivery_state(cursor, schema_version)
            frozen = (cursor or {}).get('rebuild_state') or {}
            serving = frozen.get('serving_index') if state != 'available' else None
            if serving is not None and cursor['schema_version'] != schema_version:
                serving = None
            published_lease = state == 'leased' and frozen.get('phase') == 'ready'
            if state != 'available' and serving is None and not (allow_pending and published_lease):
                error = RuntimeError('项目向量索引不可用: ' + state + '；请在项目页面向量化或等待同步')
                error.state = state
                raise error
            watermark = store.project_watermark(project_id)
            ready = (serving['applied_seq'] == watermark if serving is not None
                     else projection_is_ready(watermark, cursor, schema_version))
            if not ready and not allow_pending:
                error = RuntimeError('项目向量索引正在追平，请稍后重试')
                error.state = 'catching_up'
                raise error
            applied = int(serving['applied_seq'] if serving is not None else cursor['applied_seq'])
            if serving is not None:
                frozen = serving
            catalog = FilterCatalog.from_dict(frozen['catalog'])
            result = {'index_version': int(frozen['index_version']), 'catalog': catalog.to_dict(),
                    'embedding_model': frozen['embedding_model'], 'dim': int(frozen['dim']),
                    'watermark': watermark,'search_capabilities':list(frozen.get('search_capabilities') or [])}
            if allow_pending:
                result.update(applied_seq=applied, index_pending=not ready)
            return result

    def published_search_index(self, project_id, schema_version):
        return self.search_index(project_id, schema_version, allow_pending=True)

    def confirm_published_search_rows(self, project_id, schema_version, index, rows, *,
                                      require_vector=False, pending_coverage=None):
        """Fence results against the published generation and each record's changes."""
        with self.repository.independent_read_view() as reader:
            store = reader.projections
            current = store.published_search_index(project_id, schema_version)
            applied = index['applied_seq']
            if (current['index_version'] != index['index_version']
                    or current['embedding_model'] != index['embedding_model']
                    or current['applied_seq'] < applied):
                raise RuntimeError('检索期间项目索引已变化，请稍后重试')
            same_ready_snapshot = (not index['index_pending'] and not current['index_pending']
                                   and current['watermark'] == applied)
            if pending_coverage is not None and not same_ready_snapshot:
                pending_coverage.update(applied_seq=applied, watermark=current['watermark'])
            if not rows or same_ready_snapshot:
                return rows
            keys = [(row.get('record_id') or row.get('id'), row.get('version_id'), row.get('vector_id'))
                    for row in rows]
            candidates = [dict(record_id=record, version_id=version, vector_id=vector)
                          for record, version, vector in dict.fromkeys(keys)
                          if record and version and (vector or not require_vector)]
            confirmed = store._db.execute("""
                WITH pending AS MATERIALIZED (
                    SELECT version_id,payload,payload->'_milvus_projection' AS envelope
                    FROM projection_outbox WHERE project_id=? AND seq>? AND seq<=?
                ), dirty AS MATERIALIZED (
                    SELECT DISTINCT id FROM pending p
                    CROSS JOIN LATERAL (
                        VALUES (p.payload->>'id'), (p.payload->>'record_id'),
                               (p.envelope->>'record_id'), (p.envelope#>>'{row,record_id}')
                        UNION
                        SELECT value->>'record_id' FROM jsonb_array_elements(
                            CASE WHEN jsonb_typeof(p.envelope->'rows')='array'
                            THEN p.envelope->'rows' ELSE '[]'::jsonb END)
                    ) affected(id) WHERE id IS NOT NULL
                )
                SELECT c.record_id,c.version_id,c.vector_id
                FROM jsonb_to_recordset(?::jsonb) c(record_id text,version_id text,vector_id text)
                WHERE NOT EXISTS (SELECT 1 FROM dirty d WHERE d.id=c.record_id)
                  AND NOT EXISTS (SELECT 1 FROM pending p WHERE p.version_id=c.version_id)
                  AND EXISTS (
                      SELECT 1 FROM milvus_vector_receipts r
                      WHERE r.project_id=? AND r.index_version=? AND r.record_id=c.record_id
                        AND r.version_id=c.version_id AND (c.vector_id IS NULL OR r.vector_id=c.vector_id)
                  )
            """, (project_id, applied, current['watermark'], _json(candidates),
                  project_id, index['index_version'])).fetchall()
        allowed = {(row['record_id'], row['version_id'], row['vector_id']) for row in confirmed}
        return [row for row, key in zip(rows, keys) if key in allowed]

    def search_index_is_current(self, project_id, index_version, schema_version, watermark):
        try:
            selected = self.search_index(project_id, schema_version)
        except RuntimeError:
            return False
        return selected['index_version'] == index_version and selected['watermark'] == watermark

    def milvus_record_audit_is_current(self, project_id, schema_version, index, record_ids):
        """Fence a selected audit at its starting delivery point, even if delivery advances."""
        with self.repository.independent_read_view() as reader:
            store = reader.projections
            try:
                current = store.published_search_index(project_id, schema_version)
            except RuntimeError:
                return False
            applied, head = index['applied_seq'], current['watermark']
            for field in ('index_version', 'catalog', 'embedding_model', 'dim', 'search_capabilities'):
                if current[field] != index[field]:
                    return False
            if current['applied_seq'] < applied or head < index['watermark']:
                return False
            if not record_ids or head == applied:
                return True
            # The lower bound stays at the original applied sequence. Checking
            # only the remaining queue could miss a write delivered during the audit.
            relevant = store._db.execute("""
                WITH pending AS MATERIALIZED (
                    SELECT version_id, payload, payload->'_milvus_projection' AS envelope
                    FROM projection_outbox WHERE project_id=? AND seq>? AND seq<=?
                )
                SELECT EXISTS (
                    SELECT 1 FROM pending p
                    WHERE EXISTS (
                        SELECT 1 FROM (
                            VALUES (p.payload->>'id'), (p.payload->>'record_id'),
                                   (p.envelope->>'record_id'), (p.envelope#>>'{row,record_id}')
                            UNION ALL
                            SELECT item->>'record_id' FROM jsonb_array_elements(
                                CASE WHEN jsonb_typeof(p.envelope->'rows')='array'
                                THEN p.envelope->'rows' ELSE '[]'::jsonb END) item
                        ) affected(id) WHERE affected.id=ANY(?::text[])
                    )
                    OR EXISTS (
                        SELECT 1 FROM record_versions r WHERE r.project_id=?
                        AND r.version_id=p.version_id AND r.id=ANY(?::text[])
                    )
                ) AS relevant""", (project_id, applied, head, record_ids, project_id, record_ids)).fetchone()
            return not relevant['relevant']

    def flag_audit_failure(self,project_id,index_version,schema_version,watermark,reason):
        """Fence a read-only audit result without leasing the search generation."""
        with self.repository._transaction():
            return self._db.execute('''UPDATE projection_cursors SET status='requires_rebuild',last_error=?,updated_at=?
                WHERE project_id=? AND target='milvus' AND schema_version=? AND applied_seq=?
                  AND status='ready' AND claim_token IS NULL AND rebuild_state::jsonb->>'index_version'=?
                  AND (SELECT projection_seq FROM project_projection_sequences WHERE project_id=?)=?''',
                (reason,utc_now(),project_id,schema_version,watermark,str(index_version),project_id,watermark)).rowcount==1

    def claim_maintenance(self, project_id, target, schema_version, owner,
                          lease_seconds=60):
        token, expires, now = str(uuid4()), self._expiry(lease_seconds), utc_now()
        with self.repository._transaction():
            if target != 'milvus':
                self._ensure_cursor(project_id, target, schema_version)
            row = self._db.execute(
                '''SELECT * FROM projection_cursors
                   WHERE project_id=? AND target=? FOR UPDATE''',
                (project_id, target)).fetchone()
            cursor = None if row is None else _decode_row(row)
            if target == 'milvus':
                state = self._milvus_delivery_state_locked(
                    project_id, target, cursor, schema_version, now)
                if (state != 'available'
                        or not projection_is_ready(
                            self.project_watermark(project_id), cursor, schema_version)):
                    return None
            if (not claim_is_available(cursor.get('claim_token'),
                                       cursor.get('claim_until'), now)
                    or cursor.get('status') in {
                        'rebuilding', 'validating', 'switching'}):
                return None
            seq = int(cursor.get('applied_seq') or 0)
            self._db.execute(
                '''UPDATE projection_cursors SET claim_owner=?,claim_token=?,
                       claim_until=?,claimed_from_seq=?,claimed_to_seq=?,updated_at=?
                   WHERE project_id=? AND target=?''',
                (owner, token, expires, seq + 1, seq, now, project_id, target))
        return ClaimedBatch((), owner, token, expires, seq + 1, seq,
                            project_id, target, schema_version)

    def maintenance_is_current(self, claimed, watermark):
        cursor = self.cursor(claimed.project_id, claimed.target)
        try:
            claimed.assert_matches(cursor)
        except ProjectionLeaseLost:
            return False
        return (normalize_time(cursor.get('claim_until'), allow_none=False)
                > normalize_time(utc_now(), allow_none=False)
                and self.project_watermark(claimed.project_id) == int(watermark))

    def renew_maintenance(self, project_id, target, owner, token,
                          lease_seconds=60):
        expires = self._expiry(lease_seconds)
        with self.repository._transaction():
            result = self._db.execute(
                '''UPDATE projection_cursors SET claim_until=?,updated_at=?
                   WHERE project_id=? AND target=? AND claim_owner=?
                     AND claim_token=? AND claim_until>clock_timestamp()
                     AND claimed_from_seq>claimed_to_seq''',
                (expires, utc_now(), project_id, target, owner, token))
            return result.rowcount == 1

    def release_maintenance(self, claimed):
        with self.repository._transaction():
            self._db.execute(
                '''UPDATE projection_cursors SET claim_owner=NULL,claim_token=NULL,
                       claim_until=NULL,claimed_from_seq=NULL,claimed_to_seq=NULL,
                       updated_at=? WHERE project_id=? AND target=? AND claim_token=?''',
                (utc_now(), claimed.project_id, claimed.target, claimed.token))

    # 先登记构建状态并固定权威版本，后台即可边分页读取边写入新代际。
    # 重建从项目当前知识捕获全量输入，再追补快照之后的新变更。
    # 向量重建首先检查活动来源上下文能否用于索引。模型、维度变化或旧外部操作结果不明时创建新代际。
    # 能安全延续未完成构建时复用原 build_id。原租约释放或过期后，新的执行者才能接手。
    def begin_rebuild(self, project_id, target, schema_version, owner, *, lease_guard,
                      embedding_model=None, dim=None, keep_serving=False):
        if target=='milvus':
            support=self.repository.source_context_diagnostics(project_id)
            if support.get('missing_active',support.get('missing')) or support.get('invalid_active',support.get('invalid')):
                raise ValueError('来源上下文尚未完成回填或有无效的当前支撑，请先按批次回填并核对诊断，再重新向量化')
        token = str(uuid4())
        with self.repository._transaction():
            self._db.execute('INSERT INTO project_projection_sequences(project_id,projection_seq) VALUES (?,0) ON CONFLICT(project_id) DO NOTHING', (project_id,))
            self._ensure_cursor(project_id, target, schema_version)
            existing = _decode_row(self._db.execute(
                '''SELECT * FROM projection_cursors
                   WHERE project_id=? AND target=? FOR UPDATE''',
                (project_id, target)).fetchone())
            # Lock waits must not consume the lease we are about to issue.
            now, expires = utc_now(), self._delivery_expiry()
            state = existing.get('rebuild_state') or {}
            unfinished = state.get('build_id') and state.get('phase') != 'ready'
            available = claim_is_available(existing.get('claim_token'), existing.get('claim_until'), now)
            expired_unconfirmed = (existing.get('claim_token') and available
                                   and not _expired_rebuild_checkpoint_is_resumable(existing, now))
            if target == 'milvus' and ((state.get('catalog') or {}).get('fields') or
                    # An explicit schema upgrade needs a new frozen snapshot
                    # and generation; the lease check below still fences owners.
                    int(existing['schema_version']) != int(schema_version) or
                    state.get('uncertain_write') or state.get('requires_new_snapshot') or
                    (embedding_model is not None and state.get('embedding_model') != embedding_model) or
                    (dim is not None and state.get('dim') != dim) or
                    expired_unconfirmed):
                unfinished = False
            if not unfinished and not available:
                raise ProjectionLeaseLost(
                    'projection delivery or maintenance is already leased')
            if unfinished and int(existing['schema_version']) != int(schema_version):
                raise ProjectionLeaseLost('projection rebuild schema CAS failed')
            if unfinished and not available:
                raise ProjectionLeaseLost('projection rebuild is already leased')
            build_id = state['build_id'] if unfinished else str(uuid4())
            if not unfinished:
                previous_state = state
                state = {'build_id': build_id, 'phase': 'capturing'}
                if target == 'milvus':
                    version = max(previous_state.get('index_version') or 0,
                                  previous_state.get('index_version_floor') or 0) + 1
                    serving = previous_state.get('serving_index')
                    delivery = milvus_delivery_state(existing, schema_version, now)
                    if keep_serving and serving is None and delivery == 'available':
                        serving = {**previous_state, 'applied_seq': int(existing['applied_seq'])}
                    previous = serving['index_version'] if serving else previous_state.get('index_version')
                    for obsolete in {previous_state.get('index_version'), previous_state.get('previous_index_version')}:
                        if obsolete and obsolete < version and (serving is None or obsolete != previous):
                            self.generation_cleanups.enqueue(project_id, obsolete)
                    if serving is not None:
                        state['serving_index'] = serving
                    state.update(index_version=version, previous_index_version=previous)
                    if embedding_model is not None and dim is not None:
                        state.update(embedding_model=embedding_model, dim=dim)
            self._db.execute(
                '''UPDATE projection_cursors SET schema_version=?,applied_seq=?,
                       status='rebuilding',last_error=NULL,rebuild_state=?,
                       claim_owner=?,claim_token=?,claim_until=?,
                       claimed_from_seq=?,claimed_to_seq=?,updated_at=?
                   WHERE project_id=? AND target=?''',
                (schema_version, int(state.get('applied_seq', existing['applied_seq'])),
                 _json(state), owner, token, expires,
                 int(state.get('applied_seq', existing['applied_seq'])) + 1,
                 int(state.get('applied_seq', existing['applied_seq'])), now,
                 project_id, target))
        claimed = ClaimedBatch(
            (), owner, token, expires,
            int(state.get('applied_seq', existing['applied_seq'])) + 1,
            int(state.get('applied_seq', existing['applied_seq'])), project_id, target,
            schema_version, build_id, (existing or {}).get('active_destination'),
            (existing or {}).get('previous_destination'),
            (existing or {}).get('rollback_until'), state.get('index_version'), state.get('catalog'))
        # 使用独立快照同时确定输入数据和它对应的事件水位，使后续增量只需从该水位之后补齐。
        # 构建状态单独持久化，后续执行者可从完备的捕获结果继续。
        needs_capture = not unfinished or rebuild_needs_capture(state)
        try:
            with lease_guard(claimed) as lease_is_current:
                # Hydration may decode hundreds of thousands of versions. Its
                # private, consistent snapshot leaves the writer free to renew
                # this claim and to serve other projects while we read.
                with self.repository.independent_read_view() as reader:
                    if needs_capture:
                        # 分页写入快照回执时，读连接需要保留同一视图并等待写锁。
                        # 超时仅作用于这次捕获事务，普通读连接仍沿用默认值。
                        reader._db.execute("SET LOCAL idle_in_transaction_session_timeout = '5min'")
                        snapshot_seq = reader.projections.project_watermark(project_id)
                        if target == 'milvus':
                            from ..domain.search_projection import supports_material_incident_contexts
                            from .projection_inputs import ProjectionInputs
                            collector = ProjectionInputs(reader, material_incident_contexts=(
                                'search_capabilities' not in state or supports_material_incident_contexts(state)))
                            records = (value for batch in collector.batches(project_id) for value in batch)
                        else:
                            records = reader.current_records(project_id)
                        self._persist_rebuild_snapshot(
                            claimed, state, records, snapshot_seq, lease_is_current)
                    else:
                        snapshot_seq = int(state['snapshot_seq'])
                        if target != 'milvus':
                            ids = [row['version_id'] for row in reader._db.execute(
                                '''SELECT version_id FROM projection_rebuild_snapshots
                                   WHERE project_id=? AND target=? AND build_id=?
                                   ORDER BY ordinal''',
                                (project_id, target, build_id)).fetchall()]
                            records = reader.records_by_version_ids(project_id, ids)
                lease_is_current()
                if target == 'milvus':
                    from .projection_snapshot import CapturedProjectionInputs
                    records = CapturedProjectionInputs(self.repository, claimed)
        except Exception as exc:
            try:
                self.mark_failed(claimed, exc, schema_version)
            except ProjectionLeaseLost:
                pass
            raise
        return {'claim': claimed, 'snapshot_seq': snapshot_seq,
                'records': records, 'state': state}

    # 大项目按页落库快照，每页重新校验租约。完成全部捕获后再发布 snapshot_seq。
    # 进程中途退出时留下的是 capturing 状态，恢复流程会丢弃半份输入并重新捕获。
    def _persist_rebuild_snapshot(self, claimed, state, records, snapshot_seq,
                                  lease_is_current):
        project_id, target, build_id = claimed.project_id, claimed.target, claimed.build_id
        with self.repository._transaction():
            self._locked_claim(claimed)
            # This path is only for fresh captures. The locked cursor owns the
            # sole resumable build for this project and target. Discard partial
            # input for that build and any superseded captures together.
            self._db.execute(
                '''DELETE FROM projection_rebuild_snapshots
                   WHERE project_id=? AND target=?''',
                (project_id, target))
            lease_is_current()
        # A partial receipt remains in phase capturing and is discarded on
        # resume. Publish snapshot_seq only after every ordinal is durable.
        iterator, offset = iter(records), 0
        while True:
            page = list(islice(iterator, 500))
            if not page:
                break
            values = [(project_id, target, build_id, index,
                       (row.record if hasattr(row, 'record') else row)['version_id'],
                       _frozen_projection_input(row) if hasattr(row, 'record') else None)
                      for index, row in enumerate(page, offset)]
            lease_is_current()
            with self.repository._transaction():
                self._locked_claim(claimed)
                self._db.executemany(
                    '''INSERT INTO projection_rebuild_snapshots
                       (project_id,target,build_id,ordinal,version_id,projection_input)
                       VALUES (?,?,?,?,?,?)''',
                    values)
                lease_is_current()
            offset += len(page)
        with self.repository._transaction():
            self._locked_claim(claimed)
            state.update(phase='snapshot', snapshot_seq=snapshot_seq,
                         applied_seq=snapshot_seq)
            result = self._db.execute(
                '''UPDATE projection_cursors SET applied_seq=?,rebuild_state=?,
                       claimed_from_seq=?,claimed_to_seq=?,updated_at=?
                   WHERE project_id=? AND target=? AND claim_token=?''',
                (snapshot_seq, _json(state), snapshot_seq + 1, snapshot_seq,
                 utc_now(), project_id, target, claimed.token))
            if result.rowcount != 1:
                raise ProjectionLeaseLost('projection rebuild snapshot lost CAS')
            claimed.from_seq, claimed.to_seq = snapshot_seq + 1, snapshot_seq
            lease_is_current()

    def discard_preflight_capture(self, claimed, schema_version):
        """A rejected snapshot wrote no vectors; allow corrected PG data retry."""
        with self.repository._transaction():
            cursor = self._locked_claim(claimed)
            if not rebuild_matches(cursor, claimed, schema_version, utc_now()):
                raise ProjectionLeaseLost('project preflight capture lost CAS')
            previous = cursor.get('rebuild_state') or {}
            state = {key: previous[key] for key in
                     ('build_id', 'index_version', 'previous_index_version',
                      'embedding_model', 'dim', 'serving_index') if key in previous}
            state['phase'] = 'capturing'
            self._db.execute('UPDATE projection_cursors SET rebuild_state=? WHERE project_id=? AND target=? AND claim_token=?',
                             (_json(state), claimed.project_id, claimed.target, claimed.token))

    def freeze_milvus_events(self, claimed, events_and_envelopes):
        sequences = [event['seq'] for event, _ in events_and_envelopes]
        envelopes = [_json(envelope) for _, envelope in events_and_envelopes]
        with self.repository._transaction():
            self._locked_claim(claimed)
            result = self._db.execute("""UPDATE projection_outbox AS e SET payload=
                (e.payload || jsonb_build_object('_milvus_projection', input.envelope::jsonb))
                FROM unnest(?::bigint[], ?::text[]) AS input(seq, envelope)
                WHERE e.project_id=? AND e.seq=input.seq AND e.seq BETWEEN ? AND ?""",
                (sequences, envelopes, claimed.project_id, claimed.from_seq, claimed.to_seq))
            if result.rowcount != len(sequences):
                raise ProjectionGap('frozen events do not match the claimed range')
        for event, envelope in events_and_envelopes:
            event['payload'] = {**(event.get('payload') or {}), '_milvus_projection': envelope}

    def record_rebuild_progress(self, claimed, schema_version, state):
        with self.repository._transaction():
            cursor = self._locked_claim(claimed)
            if not rebuild_matches(cursor, claimed, schema_version, utc_now()):
                raise ProjectionLeaseLost('projection rebuild progress lost CAS')
            result = self._db.execute(
                '''UPDATE projection_cursors SET rebuild_state=?,status=?,updated_at=?
                   WHERE project_id=? AND target=? AND claim_token=?''',
                (_json(state), state['phase'] if state['phase'] in {
                    'rebuilding', 'validating', 'switching'} else 'rebuilding',
                 utc_now(), claimed.project_id, claimed.target, claimed.token))
            if result.rowcount != 1:
                raise ProjectionLeaseLost('projection rebuild progress lost CAS')

    # 图谱副本切换时锁定项目水位和构建租约，服务据此补齐剩余事件，再确认外部别名切换。
    # 写事务分配新序号需要同一水位行，避免在确认新目标就绪时插入未覆盖的变更。
    @contextmanager
    def alias_switch_guard(self, project_id, claimed, schema_version):
        with self.repository._transaction():
            cursor = self._locked_claim(claimed)
            if not rebuild_matches(cursor, claimed, schema_version, utc_now()):
                raise ProjectionLeaseLost('projection rebuild switch lost CAS')
            row = self._db.execute(
                '''SELECT projection_seq FROM project_projection_sequences
                   WHERE project_id=? FOR UPDATE''', (project_id,)).fetchone()
            yield int(row['projection_seq'])

    def finish_rebuild(self, claimed, schema_version, applied_seq,
                       rollback_until, state, previous_destination):
        with self.repository._transaction():
            cursor = self._locked_claim(claimed)
            if (not rebuild_matches(cursor, claimed, schema_version, utc_now())
                    or cursor['status'] != 'switching'):
                raise ProjectionLeaseLost('projection rebuild finish lost CAS')
            if int(applied_seq) != self.project_watermark(claimed.project_id):
                raise ProjectionGap('projection switch is stale')
            active = state['destination']
            result = self._db.execute(
                '''UPDATE projection_cursors SET status='ready',applied_seq=?,
                       active_destination=?,previous_destination=?,
                       rollback_until=?,rollback_applied_seq=?,rebuild_state=?,
                       last_error=NULL,claim_owner=NULL,claim_token=NULL,
                       claim_until=NULL,claimed_from_seq=NULL,claimed_to_seq=NULL,
                       updated_at=? WHERE project_id=? AND target=? AND claim_token=?''',
                (applied_seq, active, previous_destination, rollback_until,
                 applied_seq, _json(state), utc_now(), claimed.project_id,
                 claimed.target, claimed.token))
            if result.rowcount != 1:
                raise ProjectionLeaseLost('projection rebuild finish lost CAS')
            self._db.execute(
                '''DELETE FROM projection_rebuild_snapshots
                   WHERE project_id=? AND target=? AND build_id=?''',
                (claimed.project_id, claimed.target, claimed.build_id))

    # 向量构建完成外部写入和验证之后才进入这个短事务，锁定水位并核对构建者仍持有租约。
    # 若这期间主库有新事件，服务先回到事务外补齐数据并重新校验，等追平后才激活。
    @contextmanager
    def activation_guard(self, project_id, claimed, schema_version):
        with self.repository._transaction():
            row = self._db.execute('SELECT projection_seq FROM project_projection_sequences WHERE project_id=? FOR UPDATE', (project_id,)).fetchone()
            cursor = self._locked_claim(claimed)
            if not rebuild_matches(cursor, claimed, schema_version, utc_now()):
                raise ProjectionLeaseLost('project index activation lease was lost')
            yield int(row['projection_seq']) if row is not None else 0

    # 激活只发布已验证的代际并释放租约。构建快照由后台在短事务中分批回收。
    # 可见索引代际由 PostgreSQL 状态决定，激活操作需要通过本次构建的租约校验。
    def activate_index(self, claimed, schema_version, applied_seq, state):
        cursor = self._locked_claim(claimed)
        if not rebuild_matches(cursor, claimed, schema_version, utc_now()):
            raise ProjectionLeaseLost('project index activation CAS failed')
        if int(applied_seq) != self.project_watermark(claimed.project_id):
            raise ProjectionGap('project index activation is stale')
        checkpoint = cursor.get('rebuild_state') or {}
        if ('verified_seq' in checkpoint and
                (checkpoint['verified_seq'] != applied_seq or cursor['applied_seq'] != applied_seq
                 or 'validation_records' in checkpoint)):
            raise ProjectionGap('project index still has unverified writes')
        state = {**state, 'phase': 'ready'}
        state.pop('serving_index', None)
        previous = state.get('previous_index_version')
        if previous and previous < state['index_version']:
            self.generation_cleanups.enqueue(claimed.project_id, previous)
        self._db.execute("""UPDATE projection_cursors SET status='ready',applied_seq=?,
            active_destination='knowledge_vectors',previous_destination=NULL,rollback_until=NULL,
            rollback_applied_seq=0,rebuild_state=?,last_error=NULL,
            claim_owner=NULL,claim_token=NULL,claim_until=NULL,
            claimed_from_seq=NULL,claimed_to_seq=NULL,updated_at=?
            WHERE project_id=? AND target='milvus' AND claim_token=?""",
            (applied_seq, _json(state), utc_now(), claimed.project_id, claimed.token))

    def cleanup_ready_milvus_snapshots(self, *, limit=256):
        """Reclaim captured rows after publication, without locking the cursor or event watermark."""
        if type(limit) is not int or not 1 <= limit <= 512:
            raise ValueError('Milvus 快照清理页大小应为 1 至 512 条')
        with self.repository._transaction():
            result = self._db.execute("""
                DELETE FROM projection_rebuild_snapshots AS captured
                WHERE captured.ctid = ANY(ARRAY(
                    SELECT page.snapshot_tid
                    FROM projection_cursors AS current_index
                    CROSS JOIN LATERAL (
                        SELECT snapshot.ctid AS snapshot_tid
                        FROM projection_rebuild_snapshots AS snapshot
                        WHERE snapshot.project_id=current_index.project_id AND snapshot.target='milvus'
                        ORDER BY snapshot.build_id,snapshot.ordinal
                        LIMIT ? FOR UPDATE SKIP LOCKED
                    ) AS page
                    WHERE current_index.target='milvus' AND current_index.rebuild_state->>'phase'='ready'
                    LIMIT ?
                ))""", (limit, limit))
            return result.rowcount

    def list_incomplete_rebuilds(self, target=None):
        sql = "SELECT project_id,target FROM projection_cursors WHERE status IN ('rebuilding','validating','switching','failed') AND rebuild_state<>'{}'::jsonb"
        params = []
        if target is not None:
            sql += ' AND target=?'
            params.append(target)
        return [(row['project_id'], row['target'])
                for row in self._db.execute(sql, params).fetchall()]

    def clear_previous_destination(self, project_id, target, previous):
        with self.repository._transaction():
            self._db.execute(
                '''UPDATE projection_cursors SET previous_destination=NULL,
                       rollback_until=NULL,rollback_applied_seq=0,updated_at=?
                   WHERE project_id=? AND target=? AND previous_destination=?''',
                (utc_now(), project_id, target, previous))

    def list_expired_rollbacks(self, target=None):
        sql = '''SELECT project_id,target,previous_destination
                 FROM projection_cursors
                 WHERE previous_destination IS NOT NULL
                   AND rollback_until<=clock_timestamp()'''
        params = []
        if target is not None:
            sql += ' AND target=?'
            params.append(target)
        return [(row['project_id'], row['target'], row['previous_destination'])
                for row in self._db.execute(sql, params).fetchall()]


__all__ = [
    'ClaimedBatch', 'ProjectionGap', 'ProjectionLeaseLost',
    'ProjectionRebuildRequired', 'ProjectionStore', 'claim_is_available',
    'claim_matches', 'contiguous_end', 'projection_is_ready', 'rebuild_matches',
    'rebuild_needs_capture',
]
