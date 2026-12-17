"""基于 PostgreSQL 的事务性真值存储主域：项目、记录、本体、制品、FTS 检索与查询。

一次修订修正一整条稳定记录；现实世界的事实/策略需要各自独立的 ID，
修正从不拆分旧的业务区间；历史系统时间查询保留原始版本。

断言/摄取运行/消歧审核等独立生命周期域拆在 repository/ 包下的
assertions_store / ingest_store / review_store，Repository 在此组合它们并保持
方法名不变转发。
"""
import json
import hashlib
import math
import threading
from contextlib import closing, contextmanager, nullcontext
from copy import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4


from ..utils.assertions import ALLOWED_TRANSITIONS, ASSERTION_KINDS, ASSERTION_STATUSES
from ..utils.diagnostics import timed, warn_scan
from ..utils.filters import matches_filter, validate_filter
from ..utils.ingest_runs import merge_readiness, readiness
from ..core.time import normalize_time, utc_now
from ..utils.attributes import primitive_datatype
from ..domain.applicability import (
    DIMENSIONS, dimension_mode, dimension_values, normalize_applicability,
    scope_identity,
)
from ..domain.formal_facts import SOURCE_METADATA
from ..domain.ontology_publication import OntologyPublicationConflict
from .snapshot_validation import validate_restore_snapshot
from .source_directory_fields import source_directory_from, source_metadata
from .connection import (
    DeadlockDetected, LockNotAvailable, SerializationFailure)


def _json(value):
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise ValueError('载荷必须只含有限 JSON 值') from exc


def _epoch_ms(value):
    if value is None:
        return None
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    return math.floor(parsed.timestamp() * 1000)


def _native_record_fields(record):
    applicability = normalize_applicability(
        (record.get('metadata') or {}).get('applicability'))
    valid_from = record.get('valid_from')
    valid_until = record.get('valid_until')
    return (
        dimension_mode(applicability, 'platforms'),
        dimension_values(applicability, 'platforms'),
        dimension_mode(applicability, 'businesses'),
        dimension_values(applicability, 'businesses'),
        dimension_mode(applicability, 'audiences'),
        dimension_values(applicability, 'audiences'),
        scope_identity(applicability),
        valid_from is not None, 0 if valid_from is None else _epoch_ms(valid_from),
        valid_until is not None, 0 if valid_until is None else _epoch_ms(valid_until),
    )


class _RecordOperation:
    """由 Repository 签发的单次逻辑写入上下文。

    上下文的身份而非时间字符串本身授权多阶段写入共享系统时间点，
    避免不相干的调用方仅凭相同 recorded_at 意外合并历史。
    """
    __slots__ = ('_token', '_project_id', '_recorded_at')

    def __init__(self, token, project_id, recorded_at):
        self._token = token
        self._project_id = project_id
        self._recorded_at = recorded_at

    @property
    def token(self):
        return self._token

    @property
    def project_id(self):
        return self._project_id

    @property
    def recorded_at(self):
        return self._recorded_at


class OntologyNotPublished(Exception):
    """项目已存在，但还没有任何本体版本（例如 discovery/documents 模式）。"""
    def __init__(self, project_id):
        super().__init__(project_id)
        self.project_id = project_id


class FormalWriteConflict(ValueError):
    """Stable retryable conflict at the formal-write execution boundary."""

    def __init__(self, code, message, *, details=None):
        self.code = code
        self.details = dict(details or {})
        self.retryable = True
        super().__init__(message)


def drain_projection_cleanups(repository, handlers, owner, limit=100):
    """Drain leased projection cleanup events through caller-owned handlers."""
    if not isinstance(handlers, dict):
        raise ValueError('cleanup handlers must be a target mapping')
    events = repository.claim_projection_cleanups(owner, limit=limit)
    cleaned = failed = 0
    for event in events:
        project_id = event['project_id']
        target = event['target']
        token = event['claim_token']
        handler = handlers.get(target)
        try:
            if not callable(handler):
                raise RuntimeError(f'cleanup handler is not configured: {target}')
            handler(project_id)
        except Exception as exc:
            repository.release_projection_cleanup(
                project_id, target, owner, token, exc)
            failed += 1
            continue
        if repository.ack_projection_cleanup(
                project_id, target, owner, token):
            cleaned += 1
        else:
            failed += 1
    return {'claimed': len(events), 'cleaned': cleaned, 'failed': failed}


class Repository:
    # 如实标识底层存储：作业日志与健康检查都从这里取文案，避免**写死**导致
    # 「数据进了 A、日志却说 B」这种误导性输出。
    backend_label = 'PostgreSQL'

    def __init__(self, dsn, *, bootstrap=True):
        """按 PostgreSQL DSN 打开存储。

        schema 由编号迁移（`migrate.py` + `migrations/*.sql`）负责，这里**不建表**：
        应用内自建表/自迁移已整体删除，保留会让两套建表逻辑并存，而它们必然漂移。

        传入非 PostgreSQL DSN 会立即报错，不做静默回退 —— 静默回退到本地文件
        会让人以为数据写进了 PG，实际写到了别处。

        维护工具用 bootstrap=False 只连接、校验 schema 和绑定仓储；不初始化
        service_settings，也不把其他进程的摄取运行标记为 interrupted。
        """
        from .pg_engine import SqliteishConnection

        text = str(dsn or '').strip()
        if not text or text.startswith('sqlite') or text.endswith('.sqlite') \
                or text.endswith('.db') or text == ':memory:':
            raise ValueError(
                f'Repository 现在只接受 PostgreSQL DSN，收到 {text!r}。'
                'SQLite 后端已在 T03 移除；测试请用 tests/service/pg_support.target()。')
        self._db = SqliteishConnection(text)
        self._lock = threading.RLock()
        self._transaction_state = threading.local()
        self._is_read_view = False
        self.closed = False
        self._verify_schema()
        self._bind_stores()
        if not bootstrap:
            return
        with self._transaction():
            self._db.execute(
                'INSERT INTO service_settings VALUES (?,?) ON CONFLICT (key) DO NOTHING',
                ('storage_namespace', str(uuid4())))
            self._db.execute(
                '''UPDATE ingest_runs SET status='interrupted',failure=?,version=version+1,updated_at=?
                   WHERE status IN ('queued','running') AND NOT EXISTS (
                     SELECT 1 FROM record_versions r JOIN artifacts a
                       ON a.id=r.payload::jsonb#>>'{metadata,durable_task_id}'
                     WHERE r.project_id=ingest_runs.project_id
                       AND r.id=ingest_runs.document_id AND r.superseded_at IS NULL
                       AND a.kind='job' AND a.payload::jsonb->'payload' IS NOT NULL
                       AND a.payload::jsonb->>'status' IN ('queued','running','retry_wait'))
                   AND NOT EXISTS (
                     SELECT 1 FROM ingest_batch_items i JOIN ingest_batches b ON b.id=i.batch_id
                     WHERE i.project_id=ingest_runs.project_id AND i.document_id=ingest_runs.document_id
                       AND i.status='running' AND b.status='running' AND i.lease_until>clock_timestamp())''',
                (_json({'type': 'ProcessRestart', 'message': 'Ingest process restarted'}), utc_now()))

    def _bind_stores(self):
        """Bind each store to this repository's connection and transaction seam."""
        from .projection_store import ProjectionStore
        self.projections = ProjectionStore(self)
        from .assertions_store import AssertionStore
        from .ingest_store import IngestRunStore
        from .review_store import ReviewStore
        from .provenance_store import ProvenanceStore
        from .ontology_draft_store import OntologyDraftStore
        from .discovery_run_store import DiscoveryRunStore
        self._assertions = AssertionStore(self)
        self._ingest = IngestRunStore(self)
        self._reviews = ReviewStore(self)
        self._provenance = ProvenanceStore(self)
        self._ontology_drafts = OntologyDraftStore(self)
        self._discovery_runs = DiscoveryRunStore(self)
        from .ingest_batch_store import IngestBatchStore
        from .checkpoint_store import CheckpointStore
        from .source_store import SourceStore
        self.ingest_batches = IngestBatchStore(self)
        self.ingest_checkpoints = CheckpointStore(self)
        self.source_documents = SourceStore(self)
        from .qa_conversations_store import QaConversationsStore
        self.qa_conversations = QaConversationsStore(self)

    # 面向分页、详情和只读校验的复合读取：整组查询共享一个已提交快照，减少并发写入带来的前后不一致。
    # 独立连接及独立锁让普通查询无需排在写请求之后。已在写事务内的调用复用当前连接，以便看到自己的修改。
    @contextmanager
    def independent_read_view(self):
        """Keep a compound read on a private connection and one snapshot.

        A thread already inside this repository's transaction keeps its own
        connection, including uncommitted writes. Other threads never inspect
        or wait for the writer connection to select their read transaction.
        """
        if self._is_read_view or getattr(self._transaction_state, 'depth', 0):
            yield self
            return
        with self._db.independent_read_snapshot() as database:
            reader = copy(self)
            reader._db = database
            reader._lock = threading.RLock()
            reader._transaction_state = threading.local()
            reader._is_read_view = True
            # 存储对象构造时会记住连接和事务入口，复制仓储后重新绑定，避免下属查询意外走回写连接。
            reader._bind_stores()
            try:
                yield reader
            finally:
                reader.closed = True

    def _verify_schema(self):
        """确认迁移已应用到最新版本。

        没有这层检查，漏跑迁移会表现成"列不存在"之类的偶发错误，而且要等到
        某个无关用例上才暴露；在这里一次性说清楚要便宜得多。
        """
        from .migrate import discover_migrations
        expected = max((m.version for m in discover_migrations()), default=0)
        with self._db.execute(
                'SELECT COALESCE(MAX(version), 0) AS version FROM schema_migrations') as cursor:
            current = cursor.fetchone()['version']
        if current < expected:
            raise RuntimeError(
                f'schema 版本落后：库内={current}，代码期望={expected}。'
                '请先执行 `python -m knowledge_service.repository.migrate`')
        missing = self._db.execute('''
            SELECT t.name FROM (VALUES
                ('projects'),('record_versions'),('ontologies'),('artifacts'),
                ('service_settings'),('record_fts'),('ingest_runs')
            ) AS t(name)
            WHERE NOT EXISTS (
                SELECT 1 FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relname = t.name AND n.nspname = current_schema())''').fetchall()
        if missing:
            raise RuntimeError(
                '当前 schema 缺少表：' + '、'.join(row['name'] for row in missing)
                + '。请先执行迁移。')

    def export_projection(self, project_id):
        """Export project data from one committed SQL snapshot; no source files."""
        # All sections must see the same committed state even when a writer
        # commits between the records and assertion/artifact queries.
        with self._transaction(repeatable_read_only=True, require_outermost=True):
            project = self.get_project(project_id)
            namespace = self._db.execute('SELECT value FROM service_settings WHERE key=?', ('storage_namespace',)).fetchone()[0]
            rows = self._db.execute('SELECT * FROM record_versions WHERE project_id=? ORDER BY id,version', (project_id,)).fetchall()
            records = [self._record(row) for row in rows]
            assertions, assertion_events = self._assertions.export(project_id)
            ingest_runs = self._ingest.export(project_id)
            resolution_reviews = self._reviews.export(project_id)
            ontology_governance = self._ontology_drafts.export(project_id)
            fact_keys = [dict(row) for row in self._db.execute(
                'SELECT * FROM fact_keys WHERE project_id=? ORDER BY fact_key,created_at',(project_id,)).fetchall()]
            merge_operations = self.list_merge_operations(project_id)
            conflict_sets=[dict(row) for row in self._db.execute(
                'SELECT * FROM attribute_conflict_sets WHERE project_id=? ORDER BY id',(project_id,)).fetchall()]
            conflict_members=[dict(row) for row in self._db.execute(
                'SELECT * FROM attribute_conflict_members WHERE project_id=? ORDER BY set_id,record_id',(project_id,)).fetchall()]
            for item in conflict_sets:item['decisions']=json.loads(item['decisions'])
            for item in conflict_members:item['assertion_versions']=json.loads(item['assertion_versions'])
            artifacts = []
            for row in self._db.execute(
                    'SELECT id,kind,project_id,payload FROM artifacts WHERE project_id=? ORDER BY seq',
                    (project_id,)).fetchall():
                artifact = dict(row)
                artifact['payload'] = json.loads(artifact['payload'])
                artifacts.append(artifact)
            # 写**快照线格式版本**，不是数据库迁移编号 —— 见 snapshot_validation 的说明。
            # 两者编号体系不同，混用会让备份恢复整体失败。
            from .snapshot_validation import LATEST_FULL_SNAPSHOT_FORMAT
            ontologies = [{key: item[key] for key in (
                'id', 'project_id', 'turtle', 'summary', 'created_at', 'metadata')}
                for item in self.list_ontologies(project_id)]
            return {'namespace': namespace, 'schema_version': LATEST_FULL_SNAPSHOT_FORMAT,
                    'governance_history_included': True,
                    'project': project, 'records': records,
                    'ontologies': ontologies,
                    'artifacts': artifacts,
                    'provenance': {
                        'record_version_assertions': self.list_record_version_assertions(project_id),
                        'activities': self.list_provenance_activities(project_id),
                        'edges': self.list_provenance_edges(project_id)},
                    'governance': {'assertions': assertions, 'assertion_events': assertion_events,
                        'fact_keys': fact_keys, 'ingest_runs': ingest_runs,
                        'resolution_reviews': resolution_reviews, 'merge_operations': merge_operations,
                        'attribute_conflict_sets':conflict_sets,'attribute_conflict_members':conflict_members,
                        'ontology': ontology_governance}}

    def restore_projection(self, snapshot):
        """Restore a complete project snapshot while preserving stable audit IDs.

        The dependency order is deliberate: artifacts and ontology versions must
        exist before draft references; immutable draft history must exist before
        provenance can refer to it.
        """
        validated = validate_restore_snapshot(snapshot)
        governance = validated['governance']
        ontology_history = validated['ontology']
        provenance = validated['provenance']
        artifacts = validated['artifacts']
        project = snapshot['project']
        project_id = validated['project_id']

        def insert_rows(table, rows, json_fields=()):
            # 列清单查 information_schema。表名走参数而不是字符串插值
            # （插值是 S03 记录在案的隐患）。
            columns = {row['column_name'] for row in self._db.execute(
                'SELECT column_name FROM information_schema.columns'
                ' WHERE table_schema = current_schema() AND table_name = ?',
                (table,))}
            for exported in rows:
                values = {key: value for key, value in exported.items() if key in columns}
                for key in json_fields:
                    if key in values and values[key] is not None:
                        values[key] = _json(values[key])
                names = list(values)
                self._db.execute(
                    f"INSERT INTO {table} ({','.join(names)}) VALUES "
                    f"({','.join('?' for _ in names)})",
                    [values[name] for name in names])

        with self._project_write_transaction(project_id):
            if self._db.execute('SELECT 1 FROM projects WHERE id=?', (project_id,)).fetchone():
                raise ValueError('目标存储已存在同 ID 项目')
            self._db.execute(
                'INSERT INTO projects (id,name,metadata,created_at) VALUES (?,?,?,?)',
                (project_id, project['name'], _json(project.get('metadata', {})),
                 project['created_at']))
            self._db.execute(
                '''INSERT INTO project_projection_sequences(project_id,projection_seq)
                   VALUES (?,0)''', (project_id,))

            # Artifacts and immutable ontology versions precede draft references.
            insert_rows('artifacts', artifacts, ('payload',))
            insert_rows('ontologies', snapshot.get('ontologies', ()), ('summary', 'metadata'))
            self._ontology_drafts._restore(project_id, ontology_history)

            restored_current = []
            for record in snapshot.get('records', ()):
                payload = {key: value for key, value in record.items() if key not in {
                    'project_id', 'version', 'version_id', 'recorded_at',
                    'superseded_at', 'embedding'}}
                native = _native_record_fields(payload)
                self._db.execute(
                    '''INSERT INTO record_versions
                       (project_id,id,version,version_id,payload,recorded_at,superseded_at,
                        platform_mode,platform_values,business_mode,business_values,
                        audience_mode,audience_values,scope_identity,
                        valid_from_known,valid_from_epoch_ms,valid_until_known,valid_until_epoch_ms)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (project_id, record['id'], record['version'], record['version_id'],
                     _json(payload), record['recorded_at'], record.get('superseded_at'),
                     *native))
                if record.get('superseded_at') is None:
                    restored_current.append({
                        **payload, 'project_id': project_id,
                        'version': record['version'],
                        'version_id': record['version_id'],
                        'recorded_at': record['recorded_at'],
                        'superseded_at': None,
                    })
            for record in restored_current:
                self.projections.enqueue_record_change(project_id, None, record)
            if snapshot.get('records'):
                self.rebuild_fts(project_id)

            if isinstance(governance, dict):
                insert_rows('assertions', governance.get('assertions', ()), ('payload',))
                insert_rows('assertion_events', governance.get('assertion_events', ()))
                insert_rows('fact_keys', governance.get('fact_keys', ()))
                insert_rows(
                    'ingest_runs', governance.get('ingest_runs', ()),
                    ('readiness', 'counts', 'failure'))
                insert_rows(
                    'resolution_reviews', governance.get('resolution_reviews', ()),
                    ('payload',))
                insert_rows(
                    'merge_operations', governance.get('merge_operations', ()),
                    ('redirects', 'assertion_moves', 'before_state', 'after_state',
                     'expected_versions'))
                insert_rows('attribute_conflict_sets',governance.get('attribute_conflict_sets',()),('decisions',))
                insert_rows('attribute_conflict_members',governance.get('attribute_conflict_members',()),('assertion_versions',))

            insert_rows(
                'record_version_assertions',
                provenance.get('record_version_assertions', ()))
            insert_rows('provenance_activities', provenance.get('activities', ()), ('payload',))
            insert_rows('provenance_edges', provenance.get('edges', ()), ('payload',))
            if not self._db.execute(
                    'SELECT 1 FROM projects WHERE id<>? LIMIT 1', (project_id,)).fetchone():
                namespace = snapshot.get('namespace')
                if isinstance(namespace, str) and namespace:
                    self._db.execute(
                        '''INSERT INTO service_settings(key,value) VALUES ('storage_namespace',?)
                           ON CONFLICT(key) DO UPDATE SET value=excluded.value''',
                        (namespace,))
        return self.get_project(project_id)

    @contextmanager
    def _transaction_owner(self):
        depth = getattr(self._transaction_state, 'depth', 0)
        self._transaction_state.depth = depth + 1
        try:
            yield
        finally:
            self._transaction_state.depth = depth

    # 统一管理仓储写事务：连接的事务作用域和线程内深度帮助服务及子仓储复用同一次写入。
    # 最外层选择隔离级别并负责提交。子仓储可以用保存点把局部失败回退到进入前的状态。
    @contextmanager
    def _transaction(self, *, repeatable_read_only=False, repeatable_read=False, serializable=False,
                     require_outermost=False):
        with self._lock, self._db.transaction_scope(), self._transaction_owner():
            outer_isolation = getattr(self._transaction_state, 'isolation', None)
            if self._db.in_transaction:
                if require_outermost:
                    # A savepoint inherits the caller's isolation and uncommitted writes.
                    raise RuntimeError('This operation requires a top-level transaction')
                if serializable and outer_isolation != 'SERIALIZABLE':
                    raise RuntimeError(
                        'serializable transaction must be the outer transaction')
                if repeatable_read and outer_isolation not in {'REPEATABLE READ', 'SERIALIZABLE'}:
                    raise RuntimeError('project snapshot must be taken in the outer transaction')
                # 保存点在外层隔离级别下运行。调用方若需要全新的事务或更强的串行化行为，必须在外层声明。
                savepoint='nested_'+uuid4().hex
                self._db.execute(f'SAVEPOINT {savepoint}')
                try:
                    yield
                    self._db.execute(f'RELEASE SAVEPOINT {savepoint}')
                except BaseException:
                    self._db.execute(f'ROLLBACK TO SAVEPOINT {savepoint}')
                    self._db.execute(f'RELEASE SAVEPOINT {savepoint}')
                    raise
                return
            # 可重复读让相关查询读取同一快照。串行化让提交结果符合某个顺序执行的结果，
            # 并由数据库在无法保证该顺序时拒绝其中一次提交。普通单步事务用数据库默认隔离级别。
            isolation = (
                'REPEATABLE READ READ ONLY'
                if repeatable_read_only else
                'SERIALIZABLE' if serializable else
                'REPEATABLE READ' if repeatable_read else None)
            begin = f'BEGIN ISOLATION LEVEL {isolation}' if isolation else 'BEGIN'
            self._db.execute(begin)
            self._transaction_state.isolation = isolation
            try:
                yield
                self._db.commit()
            except BaseException:
                self._db.rollback()
                raise
            finally:
                self._transaction_state.isolation = outer_isolation

    # 应用服务在这里为完整业务流程划事务边界。例如一组主数据与审计写入可以在同一个工作单元内提交。
    # 这样下属存储方法保持可组合，任一环节失败可以由最外层一起回滚。
    def unit_of_work(self, *, serializable=False):
        """Return the public service-owned transaction seam.

        Store methods called inside it keep using repository savepoints, while
        the outer unit controls the single commit/rollback decision.
        """
        from .unit_of_work import UnitOfWork
        return UnitOfWork(self, serializable=serializable)

    @contextmanager
    def intake_transaction(self):
        """Selected intake shares SSI conflict semantics with publication."""
        try:
            with self._transaction(serializable=True):
                yield
        except (DeadlockDetected, LockNotAvailable, SerializationFailure) as exc:
            raise OntologyPublicationConflict(
                'revision_conflict', '候选加入依赖发生并发变化，请重试原请求',
                retryable=True) from exc

    def claim_task(self, kind, owner, *, lease_seconds=120, task_id=None):
        from .task_store import TaskStore
        return TaskStore(self).claim(kind, owner, lease_seconds=lease_seconds,
                                     task_id=task_id)

    def storage_readiness(self):
        with self._lock:
            self._verify_schema()
            self._db.execute('SELECT 1').fetchone()
        return {'database': 'ready', 'migrations': 'ready'}

    def projection_ready(self, project_id, target, schema_version):
        """Return whether a native projection exactly matches authority."""
        self.get_project(project_id)
        return self.projections.projection_ready(
            project_id, target, schema_version)

    # 项目主数据删除后，外部清理事件仍保留在 PostgreSQL。后台进程在这里批量领取到期或从未被领取的事件。
    # SKIP LOCKED 跳过其他处理者正在领取的事件。成功清理才确认删除，超时或故障允许后续处理者重试。
    def claim_projection_cleanups(self, owner, *, limit=100, lease_seconds=60):
        """Lease durable project-cleanup work without depending on projects."""
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError('cleanup claim owner is required')
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('cleanup claim limit must be 1..1000')
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 3600:
            raise ValueError('cleanup lease must be 1..3600 seconds')
        claim_until = (
            datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)
        ).isoformat(timespec='microseconds').replace('+00:00', 'Z')
        with self._transaction():
            rows = self._db.execute(
                '''SELECT project_id,target,created_at,attempts,last_error
                   FROM projection_cleanup_outbox
                   WHERE claim_until IS NULL OR claim_until<=clock_timestamp()
                   ORDER BY created_at,project_id,target
                   LIMIT ? FOR UPDATE SKIP LOCKED''', (limit,)).fetchall()
            claimed = []
            for row in rows:
                claim_token = str(uuid4())
                self._db.execute(
                    '''UPDATE projection_cleanup_outbox
                       SET claim_owner=?,claim_token=?,claim_until=?,
                           attempts=attempts+1
                       WHERE project_id=? AND target=?''',
                    (owner, claim_token, claim_until,
                     row['project_id'], row['target']))
                claimed.append({**dict(row), 'claim_owner': owner,
                                'claim_token': claim_token,
                                'claim_until': claim_until,
                                'attempts': int(row['attempts']) + 1})
            return claimed

    def claim_projection_cleanup(self, project_id, target, owner, *,
                                 lease_seconds=60):
        """Lease one known cleanup event without claiming unrelated projects."""
        if target not in {'milvus', 'neo4j'}:
            raise ValueError('unknown projection cleanup target')
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError('cleanup claim owner is required')
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 3600:
            raise ValueError('cleanup lease must be 1..3600 seconds')
        claim_until = (
            datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)
        ).isoformat(timespec='microseconds').replace('+00:00', 'Z')
        with self._transaction():
            row = self._db.execute(
                '''SELECT project_id,target,created_at,attempts,last_error
                   FROM projection_cleanup_outbox
                   WHERE project_id=? AND target=? AND
                         (claim_until IS NULL OR claim_until<=clock_timestamp())
                   FOR UPDATE''', (project_id, target)).fetchone()
            if row is None:
                return None
            claim_token = str(uuid4())
            self._db.execute(
                '''UPDATE projection_cleanup_outbox
                   SET claim_owner=?,claim_token=?,claim_until=?,
                       attempts=attempts+1
                   WHERE project_id=? AND target=?''',
                (owner, claim_token, claim_until, project_id, target))
            return {**dict(row), 'claim_owner': owner,
                    'claim_token': claim_token, 'claim_until': claim_until,
                    'attempts': int(row['attempts']) + 1}

    # 仅持有当前且未过期的同一领取令牌才能删除事件，防止较慢的旧执行者误确认新执行者刚领到的工作。
    def ack_projection_cleanup(self, project_id, target, owner, claim_token):
        """Remove a cleanup event after its external projection was deleted."""
        if target not in {'milvus', 'neo4j'}:
            raise ValueError('unknown projection cleanup target')
        if not all(isinstance(value, str) and value
                   for value in (owner, claim_token)):
            raise ValueError('cleanup acknowledgement requires owner and token')
        with self._transaction():
            return self._db.execute(
                '''DELETE FROM projection_cleanup_outbox
                   WHERE project_id=? AND target=?
                     AND claim_owner=? AND claim_token=?
                     AND claim_until>clock_timestamp()''',
                (project_id, target, owner, claim_token)).rowcount == 1

    def release_projection_cleanup(self, project_id, target, owner, claim_token,
                                   error):
        """Release failed cleanup work so a background worker can retry it."""
        if target not in {'milvus', 'neo4j'}:
            raise ValueError('unknown projection cleanup target')
        if not all(isinstance(value, str) and value
                   for value in (owner, claim_token)):
            raise ValueError('cleanup release requires owner and token')
        with self._transaction():
            return self._db.execute(
                '''UPDATE projection_cleanup_outbox
                   SET claim_owner=NULL,claim_token=NULL,claim_until=NULL,
                       last_error=?
                   WHERE project_id=? AND target=?
                     AND claim_owner=? AND claim_token=?
                     AND claim_until>clock_timestamp()''',
                (str(error), project_id, target, owner,
                 claim_token)).rowcount == 1

    def update_task(self, kind, task, updates):
        from .task_store import TaskStore
        return TaskStore(self).update(kind, task, updates)

    def control_task(self, kind, task_id, action):
        from .task_store import TaskStore
        return TaskStore(self).control(kind, task_id, action)

    def prepare_jobs_startup(self):
        from .task_store import TaskStore
        return TaskStore(self).prepare_jobs_startup()

    def insert_if_absent(self, project_id, record):
        """Insert a stable record only when it has no existing version."""
        with self._project_write_transaction(project_id):
            self.get_project(project_id)
            return self._put(project_id, record, 0)

    @contextmanager
    # 当外层开启只读事务时，分页总数、页面记录和展开依赖来自同一个可重复读快照。
    # 调用方可在需要时临时关闭 PostgreSQL 的查询即时编译，退出前恢复会话内该选项。
    # 复合读取使用同一个数据库快照，避免在翻页或补齐依赖时混入并发提交的结果。
    def read_snapshot(self, *, disable_jit=False):
        """Keep a compound read on one connection and transaction snapshot."""
        with self._transaction(repeatable_read_only=True):
            restore_jit = disable_jit and self._db.execute('SHOW jit').fetchone()[0] == 'on'
            if restore_jit:
                self._db.execute('SET LOCAL jit = off')
            yield
            if restore_jit:
                self._db.execute('SET LOCAL jit = on')

    @contextmanager
    def _project_snapshot_write(self, project_id, *, serializable=False):
        """Read a stable snapshot after any preceding write to this project."""
        with self._lock, self._db.transaction_scope():
            transaction = self._transaction(
                repeatable_read=not serializable, serializable=serializable)
            if self._db.in_transaction:
                with transaction:
                    self._lock_project_write(project_id)
                    yield
                return
            # Take the lock before BEGIN so the snapshot can see the preceding
            # writer's commit, including its idempotency receipt.
            key = (project_id,)
            self._db.execute('SELECT pg_advisory_lock(hashtextextended(?,0))', key)
            try:
                with transaction:
                    yield
            finally:
                self._db.execute('SELECT pg_advisory_unlock(hashtextextended(?,0))', key)

    @contextmanager
    def _publication_transaction(self, project_id=None):
        """Run publication under SSI and map retryable dependency races.

        Governed publication takes the project lock before rechecking its
        dependency snapshot. SSI also checks concurrent predicate changes.
        """
        transaction = (self._transaction(serializable=True) if project_id is None
                       else self._project_snapshot_write(project_id, serializable=True))
        try:
            with transaction:
                yield
        except (DeadlockDetected, LockNotAvailable,
                SerializationFailure) as exc:
            raise OntologyPublicationConflict(
                'stale_source',
                'ontology publication dependencies changed concurrently',
                retryable=True) from exc

    @contextmanager
    def _formal_write_transaction(self, project_id):
        """Run formal execution with stable retryable conflict semantics."""
        try:
            # Project writers share the advisory lock. A repeatable snapshot
            # avoids SSI conflicts on indexes also used by unrelated projects.
            with self._project_snapshot_write(project_id):
                from ..core.ingest_context import ingest_commit_guard
                guard = ingest_commit_guard.get()
                with guard() if guard else nullcontext():
                    yield
        except (DeadlockDetected, LockNotAvailable, SerializationFailure) as exc:
            raise FormalWriteConflict(
                'stale_snapshot',
                '版本冲突：正式写入依赖发生并发变更') from exc

    def _lock_project_write(self, project_id):
        """Protect formal dependencies and the record clock with one project key."""
        self._db.execute('SELECT pg_advisory_xact_lock(hashtextextended(?,0))', (project_id,))

    @contextmanager
    def _project_write_transaction(self, project_id):
        with self._transaction():
            self._lock_project_write(project_id)
            yield

    @contextmanager
    def _allow_ontology_history_delete(self):
        """Temporarily authorize immutable-ledger deletion inside a repo transaction."""
        with self._lock:
            if not self._db.in_transaction:
                raise RuntimeError('本体治理历史只能在 Repository 事务内删除')
            # 删除开关用**事务级 GUC** 表达，由 0001 的触发器读取。GUC 随事务结束
            # 自动失效，因此不需要手工配平深度 —— 一次开、本事务内一直有效，
            # 比进程内计数器更难用错。
            self._db.execute("SET LOCAL knowledge.ontology_history_delete_allowed = '1'")
            yield

    def close(self):
        with self._lock:
            self.closed = True
            self._db.close()

    def create_project(self, name, metadata=None):
        if not isinstance(name, str) or not name.strip():
            raise ValueError('缺少项目名称')
        metadata = {} if metadata is None else metadata
        if not isinstance(metadata, dict):
            raise ValueError('项目元数据必须是对象')
        project = {'id': str(uuid4()), 'name': name, 'metadata': json.loads(_json(metadata)), 'created_at': utc_now()}
        with self._transaction():
            self._db.execute('INSERT INTO projects VALUES (?,?,?,?)', (project['id'], name, _json(metadata), project['created_at']))
            self._db.execute(
                '''INSERT INTO project_projection_sequences(project_id,projection_seq)
                   VALUES (?,0)''', (project['id'],))
        return project

    def get_project(self, project_id):
        with self._lock:
            row = self._db.execute('SELECT * FROM projects WHERE id=?', (project_id,)).fetchone()
        if row is None:
            raise KeyError(project_id)
        return {**dict(row), 'metadata': json.loads(row['metadata'])}

    def rename_project(self, project_id, name):
        if not isinstance(name, str) or not name.strip():
            raise ValueError('缺少项目名称')
        with self._project_write_transaction(project_id):
            self.get_project(project_id)
            self._db.execute('UPDATE projects SET name=? WHERE id=?', (name.strip(), project_id))
        return self.get_project(project_id)

    # 先记录外部副本和已知向量代际的清理事件，再删除主库数据。这些步骤一起提交。
    # 即使项目已经查不到，清理进程仍可按项目 ID 处理 Milvus 或 Neo4j 中的残留。
    def delete_project_on_separate_connection(self, project_id):
        """Run a project purge without occupying the shared writer connection."""
        if getattr(self._transaction_state, 'depth', 0):
            return self.delete_project(project_id)
        with closing(self._db.separate_write_connection()) as database:
            writer = copy(self)
            writer._db = database
            writer._lock = threading.RLock()
            writer._transaction_state = threading.local()
            writer._bind_stores()
            return writer.delete_project(project_id)

    def delete_project(self, project_id):
        with self._project_write_transaction(project_id):
            self.get_project(project_id)
            # The whole-project cleanup may finish before an in-flight RPC.
            # Preserve every known generation before its cursor/receipts cascade
            # away, so the independent retirement worker can sweep late writes.
            self._db.execute('''WITH state AS MATERIALIZED (
                    SELECT rebuild_state FROM projection_cursors
                    WHERE project_id=? AND target='milvus' FOR UPDATE
                ), generations AS (
                    SELECT CASE WHEN rebuild_state->>'index_version' ~ '^[1-9][0-9]*$'
                           THEN (rebuild_state->>'index_version')::bigint END AS index_version FROM state
                    UNION
                    SELECT CASE WHEN rebuild_state->>'previous_index_version' ~ '^[1-9][0-9]*$'
                           THEN (rebuild_state->>'previous_index_version')::bigint END FROM state
                    UNION
                    SELECT index_version FROM milvus_projection_receipts WHERE project_id=?
                    UNION
                    SELECT CASE WHEN rebuild_state->>'index_version' ~ '^[1-9][0-9]*$'
                           THEN (rebuild_state->>'index_version')::bigint END FROM state
                    WHERE EXISTS (SELECT 1 FROM projection_rebuild_snapshots s
                        WHERE s.project_id=? AND s.target='milvus'
                          AND s.build_id=state.rebuild_state->>'build_id')
                ) INSERT INTO milvus_generation_cleanup_outbox(project_id,index_version)
                  SELECT ?,index_version FROM generations WHERE index_version>0
                  ON CONFLICT(project_id,index_version) DO NOTHING''',
                (project_id, project_id, project_id, project_id))
            for target in ('milvus', 'neo4j'):
                self._db.execute(
                    '''INSERT INTO projection_cleanup_outbox
                       (project_id,target,created_at)
                       VALUES (?,?,?)
                       ON CONFLICT(project_id,target) DO UPDATE SET
                           claim_owner=NULL,claim_token=NULL,claim_until=NULL,
                           last_error=NULL''',
                    (project_id, target, utc_now()))
            assertions_deleted = self._db.execute(
                'SELECT COUNT(*) FROM assertions WHERE project_id=?', (project_id,)
            ).fetchone()[0]
            # Delete dependants before their FK parents, preserving exact counts
            # before record/project cascades remove them.
            provenance_deleted = {
                table: self._db.execute(
                    f'DELETE FROM {table} WHERE project_id=?', (project_id,)).rowcount
                for table in ('provenance_edges', 'provenance_activities', 'record_version_assertions')
            }
            ontology_governance_deleted = self._ontology_drafts.delete_counts(project_id)
            self._db.execute('DELETE FROM attribute_conflict_sets WHERE project_id=?',(project_id,))
            r = self._db.execute('DELETE FROM record_versions WHERE project_id=?', (project_id,))
            records_deleted = r.rowcount
            # record_fts 是 FTS5 虚拟表，无外键不参与级联，必须显式删除，
            # 否则项目删除后全文索引残留（检索已按 project_id 隔离，但数据没删干净）
            self._db.execute('DELETE FROM record_fts WHERE project_id=?', (project_id,))
            o = self._db.execute('DELETE FROM ontologies WHERE project_id=?', (project_id,))
            ontologies_deleted = o.rowcount
            a = self._db.execute('DELETE FROM artifacts WHERE project_id=?', (project_id,))
            artifacts_deleted = a.rowcount
            self._db.execute('DELETE FROM projects WHERE id=?', (project_id,))
        return {'records': records_deleted, 'ontologies': ontologies_deleted,
                'artifacts': artifacts_deleted, 'assertions': assertions_deleted,
                **provenance_deleted, **ontology_governance_deleted}

    def list_project_directory(self):
        """Project picker identities without scanning knowledge inventories."""
        with self._lock:
            rows = self._db.execute(
                'SELECT id,name,created_at,metadata FROM projects ORDER BY created_at,id').fetchall()
        return [{**dict(row), 'metadata': json.loads(row['metadata'])} for row in rows]

    def project_has_documents(self, project_id):
        with self._lock:
            return self._db.execute("""SELECT EXISTS (
                SELECT 1 FROM record_versions
                WHERE project_id=? AND read_kind='document' AND superseded_at IS NULL
            )""", (project_id,)).fetchone()[0]

    def list_projects(self):
        with self._lock:
            rows = self._db.execute('SELECT * FROM projects ORDER BY created_at,id').fetchall()
            counts_rows = self._db.execute(
                "SELECT project_id, read_kind AS kind, COUNT(*) AS n "
                "FROM record_versions WHERE superseded_at IS NULL GROUP BY project_id, kind"
            ).fetchall()
            publication_counts = {row['project_id']: row['n'] for row in self._db.execute(
                'SELECT project_id,COUNT(*) AS n FROM ontologies GROUP BY project_id'
            ).fetchall()}
        counts_map = {}
        for cr in counts_rows:
            pid, kind, n = cr['project_id'], cr['kind'], cr['n']
            if pid not in counts_map:
                counts_map[pid] = {'documents': 0, 'entities': 0, 'relations': 0,
                                   'attributes': 0, 'chunks': 0}
            key = kind + 's' if kind != 'entity' else 'entities'
            if key in counts_map[pid]:
                counts_map[pid][key] = n
        return [{**dict(row), 'metadata': json.loads(row['metadata']),
                 'ontology_publications': publication_counts.get(row['id'], 0),
                 'counts': counts_map.get(row['id'], {'documents': 0, 'entities': 0,
                                                       'relations': 0, 'attributes': 0,
                                                       'chunks': 0})}
                for row in rows]

    def _validate_record(self, record):
        if not isinstance(record, dict):
            raise ValueError('记录必须是对象')
        if set(record) & {'version', 'version_id', 'recorded_at', 'superseded_at', 'project_id'}:
            raise ValueError('系统版本字段不能由客户端提供')
        record = json.loads(_json(record))
        if record.get('kind') not in {'document', 'entity', 'relation', 'attribute', 'chunk'} or not isinstance(record.get('text'), str):
            raise ValueError('记录需要受支持的 kind 和字符串文本')
        record.setdefault('id', str(uuid4()))
        if not isinstance(record['id'], str) or not record['id']:
            raise ValueError('记录 ID 必须是非空字符串')
        for key in ('type', 'source_id', 'subject_id', 'object_id', 'embedding_model',
                    'ontology_id', 'datatype'):
            if record.get(key) is not None and not isinstance(record[key], str):
                raise ValueError(f'{key} 必须是字符串')
        record.setdefault('metadata', {})
        if not isinstance(record['metadata'], dict) or ('properties' in record and not isinstance(record['properties'], dict)):
            raise ValueError('元数据和属性必须是对象')
        if record['kind'] == 'attribute':
            if (not record.get('subject_id') or not record.get('type') or
                    record.get('value') is None or not record.get('datatype')):
                raise ValueError('属性记录需要 subject_id、type、value 和 datatype')
            if record['datatype'] != primitive_datatype(record['value']):
                raise ValueError('属性 datatype 必须与值的原始类型一致')
        for key in ('valid_from', 'valid_until'):
            record[key] = normalize_time(record.get(key))
        if record['valid_from'] and record['valid_until'] and record['valid_from'] >= record['valid_until']:
            raise ValueError('业务区间必须具有正时长')
        embedding = record.get('embedding')
        if embedding is not None and (not isinstance(embedding, list) or not embedding or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in embedding)):
            raise ValueError('嵌入向量必须是非空有限数值列表')
        return record

    @staticmethod
    def _next_recorded_at(recorded_at):
        return normalize_time(
            datetime.fromisoformat(recorded_at.replace('Z', '+00:00'))
            + timedelta(microseconds=1))

    # 系统时间表示服务何时记录变更，与规则何时生效的业务时间分开。
    # 项目级事务锁下比较已有记录和已预留操作的最大时间，让同一批变更共享时间，彼此独立的操作保持顺序。
    # 统一保留本次正式写入的系统时间，使同一操作中的记录修订能用一致的时间追溯。
    def _reserve_record_operation(self, project_id, recorded_at=None):
        """预留严格晚于项目高水位的逻辑操作时间点。"""
        with self._project_write_transaction(project_id):
            self.get_project(project_id)
            now = normalize_time(recorded_at) if recorded_at is not None else utc_now()
            # Typed SQL ordering preserves timezone semantics without transferring
            # every historical version. Loading MIN too retains the timestamp
            # loader's fail-closed behavior for out-of-Python-range legacy values.
            bounds = self._db.execute(
                '''SELECT MIN(recorded_at) AS earliest,MAX(recorded_at) AS latest
                   FROM record_versions WHERE project_id=?''',
                (project_id,)).fetchone()
            stored = bounds['latest']
            reserved = self._db.execute(
                '''SELECT MAX(recorded_at) FROM record_operation_reservations
                   WHERE project_id=?''', (project_id,)).fetchone()[0]
            latest = max((value for value in (stored, reserved) if value is not None),
                         default=None)
            if latest and now <= latest:
                now = self._next_recorded_at(latest)
            token = str(uuid4())
            self._db.execute(
                '''INSERT INTO record_operation_reservations(token,project_id,recorded_at)
                   VALUES (?,?,?)''', (token, project_id, now))
            return _RecordOperation(token, project_id, now)

    def _record_operation_time(self, project_id, operation):
        if not isinstance(operation, _RecordOperation) or operation.project_id != project_id:
            raise ValueError('写入操作上下文无效')
        with self._lock:
            row = self._db.execute(
                '''SELECT recorded_at FROM record_operation_reservations
                   WHERE token=? AND project_id=?''',
                (operation.token, project_id)).fetchone()
        if row is None or row['recorded_at'] != operation.recorded_at:
            raise ValueError('写入操作上下文无效')
        return row['recorded_at']

    @staticmethod
    def formal_write_context(operation):
        """Return a JSON-safe snapshot of a reserved record operation."""
        if operation is None:
            return None
        if not isinstance(operation, _RecordOperation):
            raise ValueError('写入操作上下文无效')
        return {
            'token': operation.token,
            'project_id': operation.project_id,
            'recorded_at': operation.recorded_at,
        }

    @staticmethod
    def _restore_formal_write_context(snapshot):
        if snapshot is None:
            return None
        if (not isinstance(snapshot, dict)
                or set(snapshot) != {'token', 'project_id', 'recorded_at'}
                or not all(isinstance(snapshot[key], str) and snapshot[key]
                           for key in snapshot)):
            raise ValueError('写入操作上下文无效')
        return _RecordOperation(
            snapshot['token'], snapshot['project_id'], snapshot['recorded_at'])

    # 同一知识记录用稳定的 id 关联多个版本。version 递增，version_id 则唯一标识每个版本。
    # expected_version 让调用方基于它读到的版本更新，旧界面或并发任务提交时可及时发现变更。
    def _put(self, project_id, record, expected_version=None, recorded_at=None,
             operation=None, *, manual_actor=None, defer_new_projection=False):
        record = self._validate_record(record)
        record['metadata'].pop('_manual_actor', None)
        if manual_actor and record['kind'] in ('entity', 'relation', 'attribute'):
            record['metadata']['_manual_actor'] = manual_actor
        if expected_version is not None and (type(expected_version) is not int or expected_version < 0):
            raise ValueError('期望版本必须是非负整数')
        old = self._db.execute(
            '''SELECT version,recorded_at,id,version_id,
                      payload::jsonb->'metadata' AS metadata
               FROM record_versions
               WHERE project_id=? AND id=? AND superseded_at IS NULL''',
            (project_id, record['id'])).fetchone()
        version = old['version'] if old else 0
        if expected_version is not None and expected_version != version:
            raise ValueError('版本冲突：记录已变更')
        if operation is not None and recorded_at is not None:
            raise ValueError('写入操作上下文不能与 recorded_at 同时指定')
        now = (self._record_operation_time(project_id, operation) if operation is not None
               else normalize_time(recorded_at) if recorded_at is not None else utc_now())
        old_recorded_at = None
        if old:
            try:
                old_recorded_at = normalize_time(old['recorded_at'], allow_none=False)
            except ValueError as exc:
                raise ValueError(
                    '当前记录的旧系统时间戳无法解析，无法安全修订') from exc
        # 独立修订必须具有严格递增的系统时间。若两个独立版本共享 recorded_at，
        # 旧版会在该精确时间点同时满足 recorded_at<=known_at，又因
        # superseded_at==known_at 被严格上界排除，导致历史查询看不到任何版本。
        # 只有仓储签发的操作上下文可以在同一时间点内修订记录。
        # 独立写入的相等时间仍必须推进，精确 known_at 才不会出现空洞。
        if old and operation is not None and now < old_recorded_at:
            raise ValueError('写入操作时间点已被更新的修订超过')
        if old and operation is None and now <= old_recorded_at:
            now = self._next_recorded_at(old_recorded_at)
        # 关闭旧版本的系统时间区间并插入新版本。旧版本仍可供按时间回看，当前查询读取未被替换的版本。
        # 全文索引和外部投影事件在同一事务内更新，提交之后数据库与后台投影都有一致的变更依据。
        if old is not None:
            self._db.execute('UPDATE record_versions SET superseded_at=? WHERE project_id=? AND id=? AND superseded_at IS NULL', (now, project_id, record['id']))
        version_id = str(uuid4())
        # 向量交给投影 outbox，不写入 PostgreSQL 的记录 payload。
        embedding = record.pop('embedding', None)  # 向量只走 Milvus，不存 PostgreSQL
        native = _native_record_fields(record)
        self._insert_record_version_rows([
            (project_id, record['id'], version + 1, version_id, _json(record), now, *native)])
        self._refresh_fts_record(project_id, record)
        saved = {**record, 'project_id': project_id, 'version': version + 1, 'version_id': version_id, 'recorded_at': now, 'superseded_at': None}
        old_record = None
        if old is not None:
            # 投影消费方只需要旧版的 identity 与 metadata（文档标题类字段比较），
            # 不需要旧版正文；不再为每次写入反序列化整条旧记录。
            # 兼容未提供 metadata 列的读取形状：缺失时视为无元数据。
            raw_metadata = old['metadata'] if 'metadata' in old.keys() else None
            try:
                old_metadata = json.loads(raw_metadata) if raw_metadata else {}
            except (TypeError, ValueError):
                old_metadata = {}
            if not isinstance(old_metadata, dict):
                old_metadata = {}
            old_record = {
                'id': old['id'],
                'recorded_at': old['recorded_at'],
                'superseded_at': now,
                'version': old['version'],
                'version_id': old['version_id'],
                'metadata': old_metadata,
            }
        if old_record is not None or not defer_new_projection:
            self.projections.enqueue_record_change(
                project_id, old_record, saved, defer_upsert=defer_new_projection)
        if embedding is not None:
            saved['embedding'] = embedding
        return saved

    def _refresh_fts_record(self, project_id, record):
        if record['kind'] not in {'entity', 'chunk'} or record.get('metadata', {}).get('_deleted'):
            self._db.execute(
                'DELETE FROM record_fts WHERE project_id=? AND record_id=?',
                (project_id, record['id']))
            return
        # An authoritative revision can leave every indexed field unchanged.
        self._db.execute(
            '''INSERT INTO record_fts(project_id,record_id,kind,text,metadata) VALUES (?,?,?,?,?)
               ON CONFLICT (project_id,record_id) DO UPDATE
               SET kind=EXCLUDED.kind,text=EXCLUDED.text,metadata=EXCLUDED.metadata
               WHERE (record_fts.kind,record_fts.text,record_fts.metadata)
                     IS DISTINCT FROM (EXCLUDED.kind,EXCLUDED.text,EXCLUDED.metadata)''',
            (project_id, record['id'], record['kind'], record['text'],
             _json(record.get('metadata', {}))))

    def _write_scope_record_revisions(self, project_id, revisions):
        """Apply checked document/chunk revisions in the caller's locked transaction."""
        if not self._db.in_transaction:
            raise RuntimeError('资料批量修订需要写事务')
        saved, rows, previous, indexed, removed = [], [], [], [], []
        for old, incoming, version_id, recorded_at in revisions:
            record = self._validate_record(incoming)
            record['metadata'].pop('_manual_actor', None)
            record.pop('embedding', None)
            version = old['version'] + 1
            previous.append((old['id'], old['version_id'], old['version'], recorded_at))
            rows.append((project_id, record['id'], version, version_id, _json(record), recorded_at,
                         *_native_record_fields(record)))
            saved.append({**record, 'project_id': project_id, 'version': version, 'version_id': version_id,
                          'recorded_at': recorded_at, 'superseded_at': None})
            if record['kind'] == 'chunk' and not record['metadata'].get('_deleted'):
                indexed.append((project_id, record['id'], 'chunk', record['text'], _json(record['metadata'])))
            else:
                removed.append(record['id'])
        if len({row['id'] for row in saved}) != len(saved):
            raise ValueError('资料批次包含重复记录')
        ids, versions, expected, times = map(list, zip(*previous))
        retired = self._db.execute('''
            UPDATE record_versions AS actual SET superseded_at=requested.recorded_at
            FROM unnest(?::text[], ?::text[], ?::int[], ?::timestamptz[])
                 AS requested(id, version_id, version, recorded_at)
            WHERE actual.project_id=? AND actual.id=requested.id
              AND actual.version_id=requested.version_id AND actual.version=requested.version
              AND actual.superseded_at IS NULL AND actual.recorded_at < requested.recorded_at
            ''', (ids, versions, expected, times, project_id))
        if retired.rowcount != len(previous):
            raise ValueError('版本冲突：资料或片段已变更')
        for offset in range(0, len(rows), 256):
            self._insert_record_version_rows(rows[offset:offset + 256])
        if removed:
            self._db.execute('DELETE FROM record_fts WHERE project_id=? AND record_id=ANY(?::text[])',
                             (project_id, removed))
        for offset in range(0, len(indexed), 256):
            batch = indexed[offset:offset + 256]
            values = ','.join('(?,?,?,?,?)' for _ in batch)
            self._db.execute(f'''
                INSERT INTO record_fts(project_id,record_id,kind,text,metadata) VALUES {values}
                ON CONFLICT (project_id,record_id) DO UPDATE
                SET kind=EXCLUDED.kind,text=EXCLUDED.text,metadata=EXCLUDED.metadata
                WHERE (record_fts.kind,record_fts.text,record_fts.metadata)
                      IS DISTINCT FROM (EXCLUDED.kind,EXCLUDED.text,EXCLUDED.metadata)
                ''', [value for row in batch for value in row])
        return saved

    def _insert_record_version_rows(self, rows):
        values = ','.join('(?,?,?,?,?,?,NULL,?,?,?,?,?,?,?,?,?,?,?)' for _ in rows)
        self._db.execute(f'''INSERT INTO record_versions
            (project_id,id,version,version_id,payload,recorded_at,superseded_at,
             platform_mode,platform_values,business_mode,business_values,
             audience_mode,audience_values,scope_identity,
             valid_from_known,valid_from_epoch_ms,valid_until_known,valid_until_epoch_ms)
            VALUES {values}''', [value for row in rows for value in row])

    def _put_new_formal_records(self, project_id, records, operation):
        """Insert new formal versions within the executor's guarded write transaction."""
        now = self._record_operation_time(project_id, operation)
        saved = []
        for offset in range(0, len(records), 500):
            batch = [self._validate_record(record) for record in records[offset:offset + 500]]
            ids = [record['id'] for record in batch]
            if (len(set(ids)) != len(ids) or self._db.execute(
                    '''SELECT 1 FROM record_versions
                       WHERE project_id=? AND id=ANY(?::text[]) AND superseded_at IS NULL
                       LIMIT 1''', (project_id, ids)).fetchone() is not None):
                raise ValueError('版本冲突：记录已变更')
            versions = []
            indexed = []
            for record in batch:
                record['metadata'].pop('_manual_actor', None)
                embedding = record.pop('embedding', None)
                version_id = str(uuid4())
                versions.append((project_id, record['id'], 1, version_id, _json(record), now,
                                 *_native_record_fields(record)))
                if record['kind'] in {'entity', 'chunk'} and not record['metadata'].get('_deleted'):
                    indexed.append((project_id, record['id'], record['kind'], record['text'],
                                    _json(record['metadata'])))
                saved.append({**record, 'project_id': project_id, 'version': 1,
                              'version_id': version_id, 'recorded_at': now, 'superseded_at': None,
                              **({'embedding': embedding} if embedding is not None else {})})
            self._insert_record_version_rows(versions)
            if indexed:
                values = ','.join('(?,?,?,?,?)' for _ in indexed)
                self._db.execute(f'''INSERT INTO record_fts(project_id,record_id,kind,text,metadata)
                    VALUES {values}
                    ON CONFLICT (project_id,record_id) DO UPDATE
                    SET kind=EXCLUDED.kind,text=EXCLUDED.text,metadata=EXCLUDED.metadata
                    WHERE (record_fts.kind,record_fts.text,record_fts.metadata)
                          IS DISTINCT FROM (EXCLUDED.kind,EXCLUDED.text,EXCLUDED.metadata)
                    ''', [value for row in indexed for value in row])
            indexed_ids = {row[1] for row in indexed}
            excluded = [record_id for record_id in ids if record_id not in indexed_ids]
            if excluded:
                self._db.execute(
                    'DELETE FROM record_fts WHERE project_id=? AND record_id=ANY(?::text[])',
                    (project_id, excluded))
        return saved

    def rebuild_fts(self, project_id=None):
        with self._transaction():
            if project_id is not None:
                self.get_project(project_id)
                self._db.execute('DELETE FROM record_fts WHERE project_id=?', (project_id,))
                rows = self._db.execute(
                    '''SELECT project_id,id,payload FROM record_versions
                       WHERE project_id=? AND superseded_at IS NULL
                         AND (payload::jsonb->>'kind') IN ('entity','chunk')''',
                    (project_id,)).fetchall()
            else:
                self._db.execute('DELETE FROM record_fts')
                rows = self._db.execute(
                    '''SELECT project_id,id,payload FROM record_versions
                       WHERE superseded_at IS NULL
                         AND (payload::jsonb->>'kind') IN ('entity','chunk')''').fetchall()
            count = 0
            for row in rows:
                payload = json.loads(row['payload'])
                if payload.get('metadata', {}).get('_deleted'):
                    continue
                self._refresh_fts_record(row['project_id'], payload)
                count += 1
            return count

    def keyword_candidates(self, project_id, query, kinds=None, limit=200, candidate_ids=None,
                           records=None):
        self.get_project(project_id)
        if not isinstance(query, str) or not query.strip():
            raise ValueError('缺少关键词查询')
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('关键词候选数量上限必须在 1 到 1000 之间')
        kinds = ['entity', 'chunk'] if kinds is None else list(kinds)
        if any(kind not in {'entity', 'chunk'} for kind in kinds):
            raise ValueError('FTS 只支持 entity 和 chunk 内容')
        if not kinds:
            return []
        text = query.strip()
        # record_fts 是真表 + pg_trgm GIN，命中与打分这样设计：
        #   * 命中：子串出现（trgm 加速）或英文全文匹配（tsvector GIN）；
        #   * 打分：trgm 相似度与 ts_rank_cd 取大者，越大越相关。
        #
        # 为什么用 trgm：它按**字符 n-gram**匹配，对中文是合适的 —— 中文没有
        # 空格分词，英文全文检索的 tsvector 切不开中文，整串会被当成一个词元，
        # 只有完全相同的整串才命中；trgm 的子串匹配则能命中片段。
        #
        # 对外契约：`keyword_score` 越大越相关，`ORDER BY rank ASC` 即最优在前。
        escaped = text.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        pattern = f'%{escaped}%'
        clauses = [
            "(text LIKE ? ESCAPE '\\'"
            " OR to_tsvector('english', text) @@ plainto_tsquery('english', ?))",
            'project_id=?',
        ]
        values = [pattern, text, project_id]
        clauses.append('kind IN (' + ','.join('?' for _ in kinds) + ')')
        values.extend(kinds)
        if candidate_ids is not None:
            candidate_ids = list(dict.fromkeys(candidate_ids))
            if not candidate_ids:
                return []
            clauses.append('record_id IN (' + ','.join('?' for _ in candidate_ids) + ')')
            values.extend(candidate_ids)
        values.append(limit)
        with self._lock:
            # SELECT 里的两个占位符在文本上位于 WHERE 之前，因此参数要前置。
            # `rank` 取负，保持"升序即最优"的对外契约。
            hits = self._db.execute(
                f'''SELECT record_id,
                           -greatest(similarity(text, ?),
                                     ts_rank_cd(to_tsvector('english', text),
                                                plainto_tsquery('english', ?))) AS rank
                    FROM record_fts
                    WHERE {' AND '.join(clauses)} ORDER BY rank,record_id LIMIT ?''',
                [text, text] + values).fetchall()
            if not hits:
                return []
            by_id = ({row['id']: row for row in records} if records is not None else
                     {row['id']: self._record(row) for row in self._db.execute(
                         '''SELECT * FROM record_versions
                            WHERE project_id=? AND superseded_at IS NULL''', (project_id,)).fetchall()})
        return [{**by_id[row['record_id']], 'keyword_score': -float(row['rank'])}
                for row in hits if row['record_id'] in by_id]

    def list_fact_keys(self, project_id, include_retired=False):
        self.get_project(project_id)
        sql = 'SELECT * FROM fact_keys WHERE project_id=?'
        if not include_retired:
            sql += ' AND retired_at IS NULL'
        sql += ' ORDER BY fact_key,created_at'
        with self._lock:
            return [dict(row) for row in self._db.execute(sql, (project_id,)).fetchall()]

    def put_record(self, project_id, record, expected_version=None, recorded_at=None):
        """写单条记录；``recorded_at`` 可显式指定系统时间点，默认取当前时刻。

        多阶段操作由仓储签发的上下文复用时间点；普通调用无法仅凭
        相同 ``recorded_at`` 合并历史。
        """
        with self._project_write_transaction(project_id):
            self.get_project(project_id)
            return self._put(project_id, record, expected_version, recorded_at)

    def _put_record_for_operation(self, project_id, record, expected_version, operation):
        with self._project_write_transaction(project_id):
            self.get_project(project_id)
            return self._put(project_id, record, expected_version, operation=operation)

    # 批量提交先确认 ID 唯一且版本约束都指向本批记录，再为整批预留统一系统时间。
    # 任一记录写入失败都会回滚同批记录和相关投影事件，使调用方可按整批处理结果。
    def put_batch(self, project_id, records, expected_versions=None, formal_operation=None):
        if not isinstance(records, list):
            raise ValueError('记录必须是列表')
        if formal_operation is not None:
            raise ValueError(
                'formal operations must be prepared and executed by the service layer')
        expected_versions = {} if expected_versions is None else expected_versions
        if not isinstance(expected_versions, dict) or any(not isinstance(k, str) or type(v) is not int or v < 0 for k, v in expected_versions.items()):
            raise ValueError('期望版本必须把记录 ID 映射到非负整数')
        records = [self._validate_record(record) for record in records]
        ids = {record['id'] for record in records}
        if len(ids) != len(records):
            raise ValueError('批次记录 ID 必须唯一')
        if not set(expected_versions).issubset(ids):
            raise ValueError('期望版本引用了批次外的记录')
        operation = self._reserve_record_operation(project_id)
        with self._project_write_transaction(project_id):
            self.get_project(project_id)
            return [self._put(project_id, record, expected_versions.get(record['id']),
                              operation=operation) for record in records]

    def _validate_formal_write_plan(self, plan):
        required = {
            'operation', 'project_id', 'actions', 'result_refs',
            'assertion_result_ids', 'review_items', 'dependencies',
            'recorded_at', 'operation_context', 'fingerprint',
        }
        if not isinstance(plan, dict):
            raise ValueError('正式写入计划必须是对象')
        if missing := required - set(plan):
            raise ValueError(f'正式写入计划缺少字段：{sorted(missing)}')
        calculated = self._publish_fingerprint({
            key: value for key, value in plan.items() if key != 'fingerprint'})
        if calculated != plan['fingerprint']:
            raise ValueError('正式写入计划指纹无效')

    def _execute_formal_write_actions(self, plan):
        """Execute only after an authority scope has checked its dependencies."""
        from .formal_write_executor import FormalWriteExecutor
        operation_context = self._restore_formal_write_context(
            plan['operation_context'])
        if operation_context is None:
            operation_context = self._reserve_record_operation(
                plan['project_id'], plan['recorded_at'])
        elif plan['recorded_at'] is not None:
            raise ValueError('写入操作上下文不能与 recorded_at 同时指定')
        else:
            self._record_operation_time(
                plan['project_id'], operation_context)
        return FormalWriteExecutor(self).execute(
            plan, operation_context=operation_context)

    @staticmethod
    def _scoped_entity_reclassification(plan):
        """Allow the discovery read scope for audited revisions of existing entities."""
        if plan['operation'] != 'ontology_remap':
            return False
        actions = plan['actions']
        ledgers = [action for action in actions if action['kind'] == 'merge_ledger']
        if len(ledgers) != 1:
            return False
        ledger = ledgers[0]
        if ledger['operation'] != 'ontology_remap' or ledger['redirects'] or ledger['assertion_moves']:
            return False
        previous = {row['id']: row for row in ledger['before_state'] if row['kind'] == 'entity'}
        audit_id = f"audit:{ledger['id']}"
        if not previous or audit_id not in plan['discovery_record_ids']:
            return False
        updated = set()
        for action in actions:
            if action is ledger:
                continue
            if action['kind'] == 'identity_key_release' and set(action['record_ids']) <= previous.keys():
                continue
            if action['kind'] != 'record_put':
                return False
            row = action['record']
            rid = row['id']
            if rid == audit_id:
                meta = row.get('metadata') or {}
                if (row['kind'] != 'document' or action['expected_version'] != 0
                        or meta.get('_audit') is not True or meta.get('operation') != 'reclassify'
                        or meta.get('operation_id') != ledger['id']):
                    return False
            else:
                old = previous.get(rid)
                if (old is None or row['kind'] != 'entity' or (row.get('metadata') or {}).get('_deleted')
                        or action['expected_version'] != old['version'] or row['text'] != old['text']):
                    return False
            updated.add(rid)
        return updated == previous.keys() | {audit_id}

    # 执行前重新校验计划所依赖的版本，再在正式写入事务内应用动作。
    def execute_formal_write(self, plan):
        """CAS-check and mechanically execute a detached service-owned plan."""
        Repository._validate_formal_write_plan(self, plan)
        with self._formal_write_transaction(plan['project_id']):
            # 服务可在事务外根据快照准备正式动作。落库时再在锁内核对依赖，
            # 避免草拟期间变动的本体、事实或审核信息被过时计划覆盖。
            if plan.get('document_completion'):
                actions = plan['actions']
                if (plan['operation'] != 'extract' or not actions
                        or actions[0]['kind'] != 'record_put'
                        or any(action['kind'] not in {'record_put', 'assertion_create'} for action in actions)):
                    raise ValueError('资料完成计划只能保存文档、切片和待审断言')
                snapshot = self._document_completion_snapshot(
                    plan['project_id'], actions[0]['record'],
                    [action['record'] for action in actions[1:] if action['kind'] == 'record_put'],
                    [action['assertion'] for action in actions[1:] if action['kind'] == 'assertion_create'])
            elif 'ledger_record_ids' in plan:
                if plan['operation'] != 'manual_write':
                    raise ValueError('知识台账写入范围只用于手工写入')
                snapshot = self._formal_write_snapshot_data(
                    plan['project_id'], ledger_record_ids=plan['ledger_record_ids'])
            elif 'discovery_record_ids' in plan:
                if plan['operation'] != 'adopt_discovery' and not Repository._scoped_entity_reclassification(plan):
                    raise ValueError('候选事实写入范围需要开放发现接收或带审计的实体重分类')
                adoption_ids = plan.get('discovery_assertion_ids')
                if adoption_ids is not None:
                    allowed = set(adoption_ids)
                    if plan['operation'] != 'adopt_discovery' or any(
                            action['kind'] in {'assertion_create', 'assertion_move', 'assertion_transition'}
                            or (action['kind'] == 'assertion_accept' and action['assertion']['id'] not in allowed)
                            for action in plan['actions']):
                        raise ValueError('开放发现计划超出选定断言范围')
                snapshot = self._formal_write_snapshot_data(
                    plan['project_id'], discovery_record_ids=plan['discovery_record_ids'],
                    discovery_assertion_ids=adoption_ids,
                    adoption_validation='check' if 'assertion_fingerprints' in plan['dependencies'] else None)
            else:
                snapshot = self._formal_write_snapshot_data(plan['project_id'])
            if snapshot is None or self._formal_write_dependencies(snapshot) != plan['dependencies']:
                raise FormalWriteConflict('stale_snapshot', '版本冲突：正式写入依赖已变更')
            return self._execute_formal_write_actions(plan)

    def _document_completion_snapshot(self, project_id, document, chunks, pending_assertions=()):
        """Load the receipt and the chunk and candidate IDs touched by its completion."""
        document_id = document.get('id')
        metadata = document.get('metadata') or {}
        mode = metadata.get('extraction_mode')
        if (mode not in {'documents', 'discovery'} or not document_id
                or document.get('kind') != 'document' or document.get('source_id')
                or document.get('ontology_id') or metadata.get('_deleted')
                or (pending_assertions and mode != 'discovery')
                or any(item.get('document_id') != document_id
                       or not isinstance(item.get('id'), str) or not item['id']
                       for item in pending_assertions)
                or any(chunk.get('kind') != 'chunk' or chunk.get('source_id') != document_id
                       or not chunk.get('id') or chunk['id'] == document_id
                       or chunk.get('ontology_id') for chunk in chunks)):
            return None
        with self._lock:
            rows = self._db.execute(
                '''SELECT project_id,id,version,version_id,recorded_at,superseded_at,payload
                   FROM record_versions WHERE project_id=? AND superseded_at IS NULL
                     AND id=ANY(?::text[]) ORDER BY id''',
                (project_id, [document_id, *[chunk['id'] for chunk in chunks]])).fetchall()
        records = [self._record(row) for row in rows]
        # 历史 ID 冲突沿用完整校验，避免覆盖其他文档的切片或图谱事实。
        for row in records:
            if row['id'] == document_id:
                if row['kind'] != 'document' or row.get('source_id') or row.get('ontology_id'):
                    return None
            elif row['kind'] != 'chunk' or row.get('source_id') != document_id or row.get('ontology_id'):
                return None
        # Planning compares only candidate origins. Creation still enforces global
        # ID uniqueness and preserves any existing decision and its event history.
        assertions = self.get_assertions(project_id, [item['id'] for item in pending_assertions]) if pending_assertions else {}
        snapshot = {
            'project_id': project_id, 'storage_namespace': self.storage_namespace,
            'document_completion': True, 'records': records,
            'assertions': [assertions[key] for key in sorted(assertions)],
            'assertion_events': [], 'record_version_assertions': [], 'fact_keys': [],
            'resolution_reviews': [], 'merge_operations': [],
        }
        snapshot['fingerprint'] = self._publish_fingerprint(snapshot)
        return snapshot

    @contextmanager
    def entity_text_revision(self, project_id, record_id, expected_version):
        """Own a bounded text-revision authority scope through its actual commit."""
        from .text_revision import EntityTextRevision
        with self._lock:
            # The caller of a nested transaction owns the commit and projection
            # boundary. Keep those compound use cases on their existing path.
            if self._db.in_transaction:
                yield None
                return
            with self._formal_write_transaction(project_id):
                session = EntityTextRevision(
                    self, project_id, record_id, expected_version)
                try:
                    yield session
                finally:
                    session.close()

    def _formal_write_dependencies(self, snapshot):
        from .formal_adoption_snapshot import assertion_dependencies
        return {
            'snapshot_fingerprint': snapshot['fingerprint'],
            'ontology_id': snapshot.get('ontology_id'),
            'records': {row['id']: row['version_id'] for row in snapshot['records']},
            **assertion_dependencies(snapshot),
            'fact_keys': self._publish_fingerprint(snapshot['fact_keys']),
            'merge_operations': {
                row['id']: self._publish_fingerprint(row)
                for row in snapshot['merge_operations']},
            'resolution_reviews': {
                row['id']: row['decision_version']
                for row in snapshot['resolution_reviews']},
        }

    def _formal_write_snapshot_data(self, project_id, *, ledger_record_ids=None,
                                    discovery_record_ids=None, discovery_assertion_ids=None,
                                    adoption_validation=None):
        """Read the complete detached state consulted by formal-write planning."""
        self.get_project(project_id)
        record_ids = ledger_record_ids if ledger_record_ids is not None else discovery_record_ids
        if record_ids is not None:
            records = self._ledger_write_records(project_id, record_ids)
            # Legacy facts with no binding can put unbound documents in the
            # ontology validation context. Preserve the complete legacy read.
            if any(row['kind'] in ('entity', 'relation', 'attribute') and not row.get('ontology_id')
                   for row in records):
                return None
        if ledger_record_ids is not None:
            touched = set(ledger_record_ids)
            if any(row['id'] in touched and row['kind'] in ('entity', 'relation', 'attribute')
                   and (row.get('source_id') or SOURCE_METADATA.intersection(row.get('metadata') or {}))
                   for row in records):
                return None
        fingerprints_only = adoption_validation == 'check'
        if adoption_validation is None:
            assertions, events = self._assertions.export(project_id, adoption_ids=discovery_assertion_ids)
        else:
            assertions, events, assertion_summary, event_fingerprint = self._assertions.adoption_snapshot(
                project_id, discovery_assertion_ids, fingerprints_only=fingerprints_only)
        if fingerprints_only:
            entity_assertions = set(assertion_summary['entity_ids'] or ())
            assertion_releases = assertion_summary['releases'] or ()
        else:
            entity_assertions = {row['id'] for row in assertions if row['kind'] == 'entity'}
            assertion_releases = ((row.get('payload') or {}).get('ontology_id')
                                  for row in assertions if row['kind'] == 'entity')

        mappings_query = '''SELECT m.*,r.read_type AS mapped_type,
                                   r.payload::jsonb->>'ontology_id' AS mapped_ontology_id
                            FROM record_version_assertions m JOIN record_versions r
                              ON r.project_id=m.project_id AND r.version_id=m.record_version_id
                            WHERE m.project_id=?'''
        mappings_order = 'record_id,record_version_id,assertion_id,assertion_event_id'
        if adoption_validation is None:
            mappings = [dict(row) for row in self._db.execute(
                f'{mappings_query} ORDER BY {mappings_order}', (project_id,)).fetchall()]
        else:
            from .formal_adoption_snapshot import read_fingerprinted_rows
            mapping_columns = (
                'array_agg(DISTINCT mapped_ontology_id) FILTER (WHERE assertion_id=ANY(?::text[])) AS releases',
            )
            mappings, mapping_summary = read_fingerprinted_rows(
                self._db, mappings_query, (project_id,), mappings_order,
                summary=mapping_columns if fingerprints_only else None,
                summary_params=(sorted(entity_assertions),) if fingerprints_only else ())
        mapped_releases = ((mapping_summary['releases'] or ()) if fingerprints_only else
                           (row.get('mapped_ontology_id') for row in mappings
                            if row['assertion_id'] in entity_assertions))
        ontology_id = self._latest_ontology_id(project_id)
        snapshot = {
            'project_id': project_id,
            'storage_namespace': self.storage_namespace,
            'ontology_id': ontology_id,
            'ontology': (self.get_ontology(project_id, ontology_id)
                         if ontology_id is not None else None),
            'records': self.current_records(project_id) if record_ids is None else records,
            'assertions': assertions,
            'assertion_events': events,
            'record_version_assertions': mappings,
            'fact_keys': [dict(row) for row in self._db.execute(
                '''SELECT * FROM fact_keys WHERE project_id=?
                   ORDER BY fact_key,canonical_record_id''',
                (project_id,)).fetchall()],
            'resolution_reviews': self._reviews.export(project_id),
            'merge_operations': self.list_merge_operations(project_id),
        }
        # Retain only compact class aliases from releases referenced by this
        # detached identity state. Removed classes must resolve in their bound
        # publication, without loading every historical Turtle into the planner.
        releases={ontology_id} if ontology_id else set()
        releases.update(row.get('ontology_id') for row in snapshot['records'] if row.get('kind')=='entity')
        releases.update(assertion_releases)
        releases.update(mapped_releases)
        for ledger in snapshot['merge_operations']:
            releases.update(row.get('ontology_id') for row in [*ledger['before_state'],*ledger['after_state']]
                            if row.get('kind')=='entity')
        releases=sorted(value for value in releases if isinstance(value,str) and value)
        aliases={}
        for offset in range(0,len(releases),1000):
            rows=self._db.execute('''SELECT id,coalesce((SELECT jsonb_agg(
                    jsonb_build_object('id',term.value->'id','name',term.value->'name',
                        'active',coalesce(term.value->'active','true'::jsonb)) ORDER BY term.value->>'id')
                FROM jsonb_array_elements(CASE WHEN jsonb_typeof(summary::jsonb->'classes')='array'
                    THEN summary::jsonb->'classes' ELSE '[]'::jsonb END) term(value)),
                    '[]'::jsonb) AS classes FROM ontologies
                WHERE project_id=? AND id=ANY(?::text[]) ORDER BY id''',
                (project_id,releases[offset:offset+1000])).fetchall()
            aliases.update({row['id']:json.loads(row['classes']) for row in rows})
        snapshot['ontology_class_aliases']=aliases
        if ledger_record_ids is not None:
            snapshot['ledger_record_ids'] = ledger_record_ids
        if discovery_record_ids is not None:
            snapshot['discovery_record_ids'] = discovery_record_ids
        if discovery_assertion_ids is not None:
            snapshot['discovery_assertion_ids'] = discovery_assertion_ids
        if adoption_validation is None:
            snapshot['fingerprint'] = self._publish_fingerprint(snapshot)
        else:
            snapshot['assertion_fingerprints'] = {
                'assertions': assertion_summary['fingerprint'], 'events': event_fingerprint,
                'version_mappings': mapping_summary['fingerprint'],
            }
            snapshot['fingerprint'] = self._publish_fingerprint({
                key: value for key, value in snapshot.items()
                if key not in ('assertions', 'assertion_events', 'record_version_assertions')
            })
        return snapshot

    def _ledger_write_records(self, project_id, record_ids):
        """Preserve knowledge, ontology-bound inputs and any requested ID collision."""
        columns = 'project_id,id,version,version_id,recorded_at,superseded_at,payload'
        with timed('台账写入依赖读取') as stage:
            rows = self._db.execute(f'''
                SELECT {columns} FROM record_versions
                WHERE project_id=? AND superseded_at IS NULL
                  AND read_kind IN ('entity','relation','attribute')
                UNION ALL
                SELECT {columns} FROM record_versions
                WHERE project_id=? AND superseded_at IS NULL AND read_kind IN ('document','chunk')
                  AND payload::jsonb->>'ontology_id' IS NOT NULL
                UNION ALL
                SELECT {columns} FROM record_versions
                WHERE project_id=? AND superseded_at IS NULL AND id=ANY(?::text[])
                  AND read_kind IN ('document','chunk') AND payload::jsonb->>'ontology_id' IS NULL
                ORDER BY id
                ''', (project_id, project_id, project_id, record_ids)).fetchall()
            records = [self._record(row) for row in rows]
            stage['rows'] = len(records)
            return records

    def ledger_write_snapshot(self, project_id, record_ids):
        """Snapshot for a knowledge-only manual write with no raw-source bindings."""
        with self._transaction(repeatable_read_only=True):
            return self._formal_write_snapshot_data(project_id, ledger_record_ids=record_ids)

    def discovery_write_snapshot(self, project_id, record_ids, *, assertion_ids=None):
        """Retain all formal facts and the selected candidate sources at intake."""
        with self._transaction(repeatable_read_only=True):
            scoped = self._formal_write_snapshot_data(
                project_id, discovery_record_ids=record_ids, discovery_assertion_ids=assertion_ids,
                adoption_validation='prepare' if assertion_ids is not None else None)
            return scoped if scoped is not None else self._formal_write_snapshot_data(project_id)

    def formal_write_snapshot(self, project_id):
        """Return freshly detached state for service-owned write planning."""
        with self._transaction(repeatable_read_only=True):
            snapshot = self._formal_write_snapshot_data(project_id)
        return snapshot

    @staticmethod
    def _record(row):
        """从 PostgreSQL payload 与版本信封重建一条记录。"""
        return {**json.loads(row['payload']), **{key: row[key] for key in ('project_id', 'version', 'version_id', 'recorded_at', 'superseded_at')}}

    def history(self, project_id, record_id):
        self.get_project(project_id)
        with self._lock:
            rows = self._db.execute('SELECT * FROM record_versions WHERE project_id=? AND id=? ORDER BY version', (project_id, record_id)).fetchall()
        return [self._record(row) for row in rows]

    def latest_record_revision(self, project_id, record_id):
        """Read the last historical revision, even if it is no longer visible."""
        with self._lock:
            row = self._db.execute(
                '''SELECT revision.* FROM projects p
                   LEFT JOIN LATERAL (
                       SELECT * FROM record_versions
                       WHERE project_id=p.id AND id=?
                       ORDER BY version DESC LIMIT 1
                   ) revision ON TRUE WHERE p.id=?''',
                (record_id, project_id)).fetchone()
        if row is None:
            raise KeyError(project_id)
        if row['version'] is None:
            raise KeyError(record_id)
        return self._record(row)

    def latest_record_revision_numbers(self, project_id, record_ids):
        """Read revision numbers in one query, including retired records."""
        ids = list(dict.fromkeys(record_ids))
        if not ids:
            return {}
        with self._lock:
            rows = self._db.execute(
                '''SELECT requested.id, revision.version
                   FROM unnest(?::text[]) AS requested(id)
                   CROSS JOIN LATERAL (
                       SELECT version FROM record_versions
                       WHERE project_id=? AND id=requested.id
                       ORDER BY version DESC LIMIT 1
                   ) AS revision''', (ids, project_id)).fetchall()
        return {row['id']: row['version'] for row in rows}

    def ontology_record_history(self, project_id, ontology_id, current_rows):
        """Aggregate revisions for one published ontology without reading full payloads."""
        self.get_project(project_id)
        with self._lock:
            rows = self._db.execute(
                '''SELECT id,count(*) AS revision_count FROM record_versions
                   WHERE project_id=? AND payload::jsonb->'ontology_id'=to_jsonb(?::text)
                   GROUP BY id''',
                (project_id, ontology_id)).fetchall()
        current_ontology_ids = {
            row['id']: row.get('ontology_id') for row in current_rows
        }
        return {
            'revision_count': sum(row['revision_count'] for row in rows),
            'record_count': len(rows),
            'migrated_away': sum(
                row['id'] in current_ontology_ids
                and current_ontology_ids[row['id']] != ontology_id
                for row in rows
            ),
        }

    def get_record_version(self, project_id, version_id):
        """按项目和不可变 version_id 精确读取历史版本，不回退到当前版本。"""
        self.get_project(project_id)
        with self._lock:
            row = self._db.execute(
                'SELECT * FROM record_versions WHERE project_id=? AND version_id=?',
                (project_id, version_id)).fetchone()
        if row is None:
            raise KeyError(version_id)
        return self._record(row)

    def records_by_version_ids(self, project_id, version_ids):
        """Read only the requested immutable versions and preserve caller order."""
        if not isinstance(version_ids, (list, tuple)) or any(
                not isinstance(item, str) or not item for item in version_ids):
            raise ValueError('版本 ID 必须是字符串列表')
        self.get_project(project_id)
        if not version_ids:
            return []
        unique_ids = list(dict.fromkeys(version_ids))
        with self._lock:
            rows = self._db.execute(
                '''SELECT * FROM record_versions
                   WHERE project_id=? AND version_id = ANY(?::text[])''',
                (project_id, unique_ids)).fetchall()
        by_id = {row['version_id']: self._record(row) for row in rows}
        return [by_id[item] for item in version_ids if item in by_id]

    def records_at_knowledge_time(self, project_id, record_ids, known_at):
        """Read only each requested identity's system version at knowledge time."""
        self.get_project(project_id)
        if not record_ids:
            return []
        known_at = normalize_time(known_at)
        if known_at is None:
            raise ValueError('需要明确的系统知识时点')
        with self._lock:
            rows = self._db.execute('''SELECT * FROM record_versions
                WHERE project_id=? AND id = ANY(?::text[]) AND recorded_at<=?
                AND (superseded_at IS NULL OR superseded_at>?)''',
                (project_id, list(dict.fromkeys(record_ids)), known_at, known_at)).fetchall()
        return [self._record(row) for row in rows]

    def current_records_by_version_ids(self, project_id, version_ids):
        """Read requested versions only when they are still current.

        The current-version predicate belongs in SQL. Callers cannot infer it
        from a partially populated payload, and checking each record separately
        would turn bounded projection backfill into an N+1 query pattern.
        """
        if not isinstance(version_ids, (list, tuple)) or any(
                not isinstance(item, str) or not item for item in version_ids):
            raise ValueError('版本 ID 必须是字符串列表')
        self.get_project(project_id)
        if not version_ids:
            return []
        unique_ids = list(dict.fromkeys(version_ids))
        with self._lock:
            rows = self._db.execute(
                '''SELECT * FROM record_versions
                   WHERE project_id=? AND version_id = ANY(?::text[])
                     AND superseded_at IS NULL''',
                (project_id, unique_ids)).fetchall()
        by_id = {row['version_id']: self._record(row) for row in rows}
        return [by_id[item] for item in version_ids if item in by_id]

    def projection_authority_manifest(self, project_id, kinds):
        from .projection_authority import ProjectionAuthorityReads
        return ProjectionAuthorityReads(self).manifest(project_id, kinds)

    def projection_authority_records(self, project_id, version_ids):
        from .projection_authority import ProjectionAuthorityReads
        return ProjectionAuthorityReads(self).records(project_id, version_ids)

    def current_source_contexts(self, project_id, record_ids, *, known_at=None):
        from .source_contexts import SourceContexts
        return SourceContexts(self).current_source_contexts(project_id, record_ids, known_at=known_at)

    def source_identity_projection_readiness(self,project_id):
        from .identity_readiness import source_identity_projection_readiness
        return source_identity_projection_readiness(self,project_id)

    def backfill_source_contexts(self, project_id, **options):
        from .source_contexts import SourceContexts
        return SourceContexts(self).backfill(project_id, **options)

    def source_context_diagnostics(self, project_id):
        from .source_contexts import SourceContexts
        return SourceContexts(self).diagnostics(project_id)

    def distinct_applicability_values(self, project_id, *, material_category=None):
        """Return current values, restricted to visible documents for a material category."""
        self.get_project(project_id)
        params = [project_id]
        source = 'record_versions r'
        if material_category is None:
            # Keep the project dictionary available to the pages that include audit rows.
            visibility = """CASE WHEN r.read_visible THEN TRUE
                            ELSE r.payload::jsonb#>>'{metadata,_deleted}' IS DISTINCT FROM 'true'
                            END"""
        else:
            source = source_directory_from()
            category = source_metadata('r', 'material_category', 'directory')
            visibility = f"""r.read_visible AND NOT r.read_quarantined AND r.read_kind='document'
                AND COALESCE({category}, '"platform_rule"'::jsonb) = to_jsonb(?::text)"""
            params.append(material_category)
        with self._lock:
            rows = self._db.execute(f"""
                SELECT DISTINCT d.dimension, choice.value
                FROM {source}
                CROSS JOIN LATERAL (VALUES
                    ('platforms', r.platform_mode, r.platform_values),
                    ('businesses', r.business_mode, r.business_values),
                    ('audiences', r.audience_mode, r.audience_values)
                ) AS d(dimension, mode, choices)
                CROSS JOIN LATERAL unnest(d.choices) AS choice(value)
                WHERE r.project_id=? AND r.superseded_at IS NULL AND d.mode='specific'
                  AND {visibility}
            """, params).fetchall()
        values = {dimension: [] for dimension in DIMENSIONS}
        for row in rows:
            values[row['dimension']].append(row['value'])
        return {dimension: sorted(items) for dimension, items in values.items()}

    def document_chunks(self, project_id, document_id):
        """Current live chunks of one document, including all business dates."""
        self.get_project(project_id)
        with self._lock:
            # Read the requested source through its index before filtering by
            # kind. A single query can prefer the project-wide kind index to
            # satisfy ORDER BY, scanning every current chunk in the project.
            rows=self._db.execute("""WITH document_versions AS MATERIALIZED (
                SELECT project_id,id,version,version_id,recorded_at,superseded_at,payload,read_kind
                FROM record_versions WHERE project_id=? AND payload::jsonb->>'source_id'=?
                    AND superseded_at IS NULL
            ) SELECT project_id,id,version,version_id,recorded_at,superseded_at,payload
                FROM document_versions WHERE read_kind='chunk'
                    AND payload::jsonb#>>'{metadata,_deleted}' IS DISTINCT FROM 'true' ORDER BY id""",
                (project_id,document_id)).fetchall()
            return [self._record(row) for row in rows]

    def current_records(self, project_id, kinds=None):
        """读取当前活跃版本（含已过期和未来事实）。

        ``kinds`` 通过当前版本的类型索引过滤，避免调用方在 Python 侧过滤时
        先解码所有 payload——这是"读放大"优化：查 entity 就不解码 document/chunk 的
        payload，成本与目标类型成正比而非全项目。
        """
        if kinds is not None and (not isinstance(kinds, (list, tuple, set)) or any(
                k not in {'document', 'entity', 'relation', 'attribute', 'chunk'} for k in kinds)):
            raise ValueError('无效的记录类型')
        self.get_project(project_id)
        with timed('当前记录读取', kinds=len(kinds) if kinds else 0) as stage:
            with self._lock:
                statement = ('SELECT project_id,id,version,version_id,recorded_at,superseded_at,payload '
                             'FROM record_versions WHERE project_id=? AND superseded_at IS NULL')
                params = [project_id]
                if kinds:
                    statement += " AND read_kind IN (%s)" % ','.join('?' * len(kinds))
                    params.extend(kinds)
                statement += ' ORDER BY id'
                rows = self._db.execute(statement, tuple(params)).fetchall()
            stage['rows'] = len(rows)
            warn_scan('当前记录读取', len(rows))
            records = [self._record(row) for row in rows]
        return records

    def formal_snapshot_fingerprint(self, project_id):
        """Fingerprint exactly the current formal rows used by draft validation."""
        with self._lock:
            return self._db.execute('''
                SELECT encode(sha256(convert_to(COALESCE(string_agg(
                    version_id::text || ':' || xmin::text, ',' ORDER BY id), ''), 'UTF8')), 'hex') AS fingerprint
                FROM record_versions WHERE project_id=? AND superseded_at IS NULL
                    AND read_kind IN ('entity', 'relation', 'attribute')
            ''', (project_id,)).fetchone()['fingerprint']

    def ontology_impact_records(self, project_id, target_iris, candidate_names):
        """Read direct, linked and pending impact inputs for one set of terms."""
        self.get_project(project_id)
        with self._lock:
            rows = self._db.execute('''
                WITH targets AS (
                    SELECT ?::text[] AS iris, ?::text[] AS names
                ), direct AS MATERIALIZED (
                    SELECT id FROM record_versions CROSS JOIN targets
                    WHERE project_id=? AND superseded_at IS NULL
                      AND (read_type=ANY(iris)
                           OR jsonb_exists_any(payload::jsonb->'properties', iris)
                           OR jsonb_typeof(payload::jsonb->'properties')='string')
                )
                SELECT r.id, r.read_kind AS kind, r.read_type AS type,
                       r.read_subject_id AS subject_id, r.read_object_id AS object_id,
                       CASE WHEN hit.record_matches THEN r.payload::json->>'text'
                       END AS text,
                       CASE json_typeof(fields.properties)
                           WHEN 'object' THEN (
                               SELECT json_agg(key)::text
                               FROM json_object_keys(fields.properties) AS property(key)
                               WHERE key=ANY(targets.iris))
                           WHEN 'array' THEN fields.properties::text
                           WHEN 'string' THEN fields.properties::text
                       END AS property_keys,
                       pending.items
                FROM record_versions r CROSS JOIN targets
                CROSS JOIN LATERAL (SELECT r.payload::json->'properties' AS properties) fields
                CROSS JOIN LATERAL (
                    SELECT r.id IN (SELECT id FROM direct)
                       OR (r.read_kind='relation'
                           AND (r.read_subject_id IN (SELECT id FROM direct)
                                OR r.read_object_id IN (SELECT id FROM direct))) AS record_matches
                ) hit
                LEFT JOIN LATERAL (
                    SELECT json_agg(candidate)::text AS items
                    FROM (VALUES (r.payload::json#>'{metadata,review_candidates}'),
                                 (r.payload::json#>'{metadata,discovery_candidates}')) AS source(items)
                    CROSS JOIN LATERAL json_array_elements(
                        CASE WHEN json_typeof(source.items)='array' THEN source.items
                             ELSE '[]'::json END) AS item(candidate)
                    WHERE candidate->>'status'='pending'
                      AND (candidate->>'target_type'=ANY(targets.names)
                           OR candidate->>'proposed_type'=ANY(targets.names)
                           OR candidate->>'predicate'=ANY(targets.names))
                ) pending ON TRUE
                WHERE r.project_id=? AND r.superseded_at IS NULL
                  AND (hit.record_matches OR pending.items IS NOT NULL)
                ORDER BY r.id
            ''', (target_iris, candidate_names, project_id, project_id)).fetchall()
        records = []
        for row in rows:
            record = dict(row)
            if keys := record.pop('property_keys'):
                record['properties'] = json.loads(keys)
            # JSON preserves the numeric values used to fingerprint anonymous
            # candidates. Only the matched candidates are needed in this view.
            if items := record.pop('items'):
                record['metadata'] = {'review_candidates': json.loads(items)}
            records.append(record)
        return records

    def timeline_events(self, project_id, limit=100):
        """返回真实的系统时间变更点，而不是人为划分的时间桶。"""
        self.get_project(project_id)
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError('时间线事件数量上限必须在 1 到 200 之间')
        with self._lock:
            rows = self._db.execute('''
                SELECT recorded_at, COUNT(*) AS changed,
                       SUM(CASE WHEN version=1 THEN 1 ELSE 0 END) AS created,
                       SUM(CASE WHEN version>1 THEN 1 ELSE 0 END) AS revised
                FROM record_versions WHERE project_id=?
                GROUP BY recorded_at ORDER BY recorded_at DESC LIMIT ?
            ''', (project_id, limit + 1)).fetchall()
            # 只有确实被截断时才需要精确总数；常见项目远少于 limit 个
            # 时间点，此时 COUNT(DISTINCT) 是一次纯浪费的全表聚合。
            truncated = len(rows) > limit
            rows = rows[:limit]
            total = (self._db.execute(
                'SELECT COUNT(DISTINCT recorded_at) FROM record_versions WHERE project_id=?',
                (project_id,)).fetchone()[0] if truncated else len(rows))
        events = [{'known_at': row['recorded_at'], 'changed': row['changed'],
                   'created': row['created'], 'revised': row['revised']} for row in reversed(rows)]
        return {'events': events, 'total': total, 'truncated': total > len(events)}

    def query(self, project_id, filters=None, valid_at=None, known_at=None, kinds=None,
              include_unknown=True,
              applicability=None, _reference_mode=False, _reference_limit=501,
              _reference_terms=None):
        """读取 ``known_at`` 时刻可见的每个系统版本，并在 Python 侧过滤。

        PERF：未传 ``known_at`` 时使用 ``superseded_at IS NULL`` 的 current
        partial indexes；显式传入时使用 recorded/system-end 两组历史索引。
        业务时间、applicability 和 ``kinds`` 也在解码 payload 前下推。复杂的
        元数据 ``filters`` 仍在 Python 侧求值，因此宽泛过滤的成本取决于 SQL
        条件先缩小后的候选集。
        """
        validate_filter(filters)
        now = utc_now()
        historical = known_at is not None
        valid_at = normalize_time(valid_at)
        known_at = normalize_time(known_at) or now
        from .scoped_reads import applicability_predicates
        scope_clauses, scope_params = applicability_predicates(applicability)
        valid_at_epoch_ms = _epoch_ms(valid_at) if valid_at is not None else None
        if kinds is not None and (not isinstance(kinds, (list, tuple, set)) or any(k not in {'document', 'entity', 'relation', 'attribute', 'chunk'} for k in kinds)):
            raise ValueError('无效的记录类型')
        self.get_project(project_id)
        with timed('存储查询', kinds=len(kinds) if kinds else 0, filtered=bool(filters)) as stage:
            with self._lock:
                statement = '''SELECT project_id,id,version,version_id,recorded_at,superseded_at,
                    payload FROM record_versions WHERE project_id=?'''
                params = [project_id]
                if historical:
                    statement += (''' AND recorded_at<=?
                        AND (superseded_at IS NULL OR superseded_at>?)''')
                    params.extend((known_at, known_at))
                else:
                    statement += ' AND superseded_at IS NULL'
                if _reference_mode or valid_at is None:
                    pass  # Business validity is filtered only when explicitly selected.
                elif include_unknown:
                    statement += (' AND (NOT valid_from_known OR valid_from_epoch_ms<=?)'
                                  ' AND (NOT valid_until_known OR valid_until_epoch_ms>?)')
                else:
                    statement += (' AND valid_from_known AND valid_from_epoch_ms<=?'
                                  ' AND (NOT valid_until_known OR valid_until_epoch_ms>?)')
                if not _reference_mode and valid_at is not None:
                    params.extend((valid_at_epoch_ms, valid_at_epoch_ms))
                    from .business_status import status_clause
                    status, extra = status_clause('record_versions', known_at if historical else None,
                                                  valid_at, direct=True, kinds=kinds)
                    statement += ' AND ' + status
                    params.extend(extra)
                for clause in scope_clauses:
                    statement += ' AND ' + clause
                params.extend(scope_params)
                # `kinds` 现在总是下推：jsonb 取值在 470 条记录的项目上约耗 78 ms，
                # 但能省掉每个被排除行上的 json_remove 工作，实测解码量从
                # 3.55 MB 降到 1.20 MB、耗时从 119 ms 降到 98 ms。
                # chunk 密集的项目最多可借此跳过 44% 的行。
                if kinds:
                    statement += " AND (payload::jsonb->>'kind') IN (%s)" % ','.join('?' * len(kinds))
                    params.extend(kinds)
                if _reference_mode:
                    if type(_reference_limit) is not int or not 1 <= _reference_limit <= 1001:
                        raise ValueError('无效的参考读取预算')
                    if _reference_terms is not None:
                        if not isinstance(_reference_terms, (list, tuple)) or any(
                                not isinstance(term, str) or not term for term in _reference_terms):
                            raise ValueError('无效的参考检索词')
                        terms = list(dict.fromkeys(term.lower() for term in _reference_terms))
                        # The GIN prefilter is a necessary condition only. Always
                        # recheck the full substring to avoid bigram false positives.
                        if terms and all(len(term) >= 2 for term in terms):
                            pairs = sorted({term[i:i+2] for term in terms for i in range(len(term)-1)})
                            statement += " AND qa_text_bigrams(lower(COALESCE(payload::jsonb->>'text', ''))) && ?::text[]"
                            params.append(pairs)
                        statement += """ AND EXISTS (SELECT 1 FROM unnest(?::text[]) AS t(term)
                            WHERE strpos(lower(COALESCE(payload::jsonb->>'text', '')), t.term)>0)"""
                        params.append(terms)
                    statement += ' ORDER BY id,version LIMIT ?'
                    params.append(_reference_limit)
                else:
                    statement += ' ORDER BY id,version'
                rows = self._db.execute(statement, tuple(params)).fetchall()
            stage['rows'] = len(rows)
            warn_scan('存储查询', len(rows))
            result = []
            for row in rows:
                record = self._record(row)
                start, end = record.get('valid_from'), record.get('valid_until')
                if not _reference_mode and valid_at is not None and ((not include_unknown and start is None) or (start is not None and start > valid_at) or (end is not None and end <= valid_at)):
                    continue
                if kinds is not None and record['kind'] not in kinds:
                    continue
                if matches_filter(record, filters):
                    result.append(record)
            stage['kept'] = len(result)
        return result

    def get_record(self, project_id, record_id, valid_at=None, known_at=None):
        from .scoped_reads import ScopedReads
        records = ScopedReads(self).by_ids(project_id, {
            'valid_at': valid_at, 'known_at': known_at, '_identity_read': True}, [record_id])
        if not records:
            raise KeyError(record_id)
        return records[0]

    @property
    def storage_namespace(self):
        with self._lock:
            return self._db.execute(
                'SELECT value FROM service_settings WHERE key=?', ('storage_namespace',)
            ).fetchone()[0]

    # ------------------------------------------------------------------ 断言（转发到 AssertionStore）
    def _create_assertion(self, project_id, item, *, recorded_at=None, initial_acceptance=None):
        # 供 FormalFactWriter 等内部调用方在已有事务内直接落库（跳过公开方法的独立事务）
        return self._assertions._create(project_id, item, recorded_at=recorded_at,
                                        initial_acceptance=initial_acceptance)

    def _transition_assertion(self, project_id, assertion_id, expected_version, status,
                              reason, actor, canonical_record_id=None, reprocess=False,
                              recorded_at=None):
        return self._assertions._transition(
            project_id, assertion_id, expected_version, status, reason, actor,
            canonical_record_id, reprocess, recorded_at=recorded_at)

    def create_assertion(self, project_id, item):
        return self._assertions.create(project_id, item)

    def get_assertion(self, project_id, assertion_id):
        return self._assertions.get(project_id, assertion_id)

    def get_assertions(self, project_id, assertion_ids):
        return self._assertions.get_many(project_id, assertion_ids)

    def list_assertions(self, project_id, status=None, canonical_record_id=None, document_id=None, assertion_ids=None):
        return self._assertions.list(project_id, status, canonical_record_id, document_id, assertion_ids)

    def transition_assertion(self, project_id, assertion_id, expected_version, status,
                             reason, actor, canonical_record_id=None):
        return self._assertions.transition(
            project_id, assertion_id, expected_version, status, reason, actor, canonical_record_id)

    def reprocess_assertion(self, project_id, assertion_id, expected_version, reason, actor):
        return self._assertions.reprocess(project_id, assertion_id, expected_version, reason, actor)

    def list_assertion_events(self, project_id, assertion_id=None):
        return self._assertions.list_events(project_id, assertion_id)

    # ------------------------------------------------------------------ 溯源账本（转发到 ProvenanceStore）
    def _insert_record_version_assertion(self, project_id, record_id, record_version_id,
                                         assertion_id, assertion_event_id, created_at=None):
        return self._provenance._insert_mapping(
            project_id, record_id, record_version_id, assertion_id,
            assertion_event_id, created_at)

    def add_record_version_assertion(self, project_id, record_id, record_version_id,
                                     assertion_id, assertion_event_id, created_at=None):
        return self._provenance.insert_mapping(
            project_id, record_id, record_version_id, assertion_id,
            assertion_event_id, created_at)

    def list_record_version_assertions(self, project_id, record_version_id=None,
                                       assertion_id=None):
        return self._provenance.list_mappings(
            project_id, record_version_id=record_version_id, assertion_id=assertion_id)

    def begin_provenance_activity(self, project_id, activity_id, kind, payload,
                                  started_at=None):
        return self._provenance.begin_activity(
            project_id, activity_id, kind, payload, started_at)

    def get_provenance_activity(self, project_id, activity_id):
        return self._provenance.get_activity(project_id, activity_id)

    def list_provenance_activities(self, project_id, kind=None, status=None):
        return self._provenance.list_activities(
            project_id, kind=kind, status=status)

    def complete_provenance_activity(self, project_id, activity_id, payload, edges=(),
                                     completed_at=None):
        return self._provenance.complete_activity(
            project_id, activity_id, payload, edges, completed_at)

    def fail_provenance_activity(self, project_id, activity_id, payload, edges=(),
                                 completed_at=None):
        return self._provenance.fail_activity(
            project_id, activity_id, payload, edges, completed_at)

    def cancel_provenance_activity(self, project_id, activity_id, payload, edges=(),
                                   completed_at=None):
        return self._provenance.cancel_activity(
            project_id, activity_id, payload, edges, completed_at)

    def list_provenance_edges(self, project_id, activity_id=None, source_ref=None,
                              target_ref=None):
        return self._provenance.list_edges(
            project_id, activity_id=activity_id, source_ref=source_ref,
            target_ref=target_ref)


    def complete_retrieval_and_begin_answer(
            self, project_id, *, retrieval_id, answer_id, retrieval_payload=None,
            answer_payload=None, edges=None, completed_at=None, answer_started_at=None,
            snapshot_factory=None):
        return self._provenance.complete_retrieval_and_begin_answer(
            project_id, retrieval_id=retrieval_id, answer_id=answer_id,
            retrieval_payload=retrieval_payload, answer_payload=answer_payload,
            edges=edges, completed_at=completed_at,
            answer_started_at=answer_started_at, snapshot_factory=snapshot_factory)

    # ------------------------------------------------------------------ 摄取运行（转发到 IngestRunStore）
    def create_ingest_run(self, project_id, document_id, document_version_id, retry_of=None):
        return self._ingest.create(project_id, document_id, document_version_id, retry_of)

    def get_ingest_run(self, project_id, run_id):
        return self._ingest.get(project_id, run_id)

    def list_ingest_runs(self, project_id, document_id=None):
        return self._ingest.list(project_id, document_id)

    def update_ingest_run(self, project_id, run_id, expected_version, *, status=None,
                          active_stage=None, readiness_patch=None, counts_patch=None,
                          failure=None):
        return self._ingest.update(
            project_id, run_id, expected_version, status=status, active_stage=active_stage,
            readiness_patch=readiness_patch, counts_patch=counts_patch, failure=failure)

    def store_ingest_stage_output(self, project_id, document_version_id, chunk_id,
                                  stage, input_hash, payload):
        return self._ingest.store_stage_output(
            project_id, document_version_id, chunk_id, stage, input_hash, payload)

    def get_ingest_stage_output(self, document_version_id, chunk_id, stage, input_hash):
        return self._ingest.get_stage_output(document_version_id, chunk_id, stage, input_hash)

    # ------------------------------------------------------------------ 消歧审核（转发到 ReviewStore）
    def _create_resolution_review(self, project_id, item):
        # 供 FormalFactWriter 等内部调用方在已有事务内直接落库
        return self._reviews._create(project_id, item)

    def _decide_resolution_review(self, project_id, review_id, expected_version, decision, reason, actor):
        return self._reviews._decide(
            project_id, review_id, expected_version, decision, reason, actor)

    def create_resolution_review(self, project_id, item):
        return self._reviews.create(project_id, item)

    def list_resolution_reviews(self, project_id, status=None):
        return self._reviews.list(project_id, status)

    def decide_resolution_review(self, project_id, review_id, expected_version, decision, reason, actor):
        return self._reviews.decide(
            project_id, review_id, expected_version, decision, reason, actor)

    def list_merge_operations(self, project_id):
        return self._reviews.list_merge_operations(project_id)

    def merge_operation_snapshots(self, project_id, operation_id):
        return self._reviews.merge_operation_snapshots(project_id, operation_id)

    # ------------------------------------------------------------------ 本体与制品（主存储内）
    @staticmethod
    def _publish_fingerprint(value):
        encoded = json.dumps(
            value, ensure_ascii=False, allow_nan=False, sort_keys=True,
            separators=(',', ':'))
        return hashlib.sha256(encoded.encode('utf-8')).hexdigest()

    @staticmethod
    def _parse_ontology_versions(rows):
        """按稳定发布顺序解析版本号，并逐行标记同号复用。"""
        items = []
        seen_versions = set()
        for index, row in enumerate(rows, start=1):
            try:
                metadata = json.loads(row['metadata'] or '{}')
            except (TypeError, json.JSONDecodeError):
                metadata = {}
            if not isinstance(metadata, dict):
                metadata = {}
            stored = metadata.get('version')
            version = stored if (
                isinstance(stored, int) and not isinstance(stored, bool) and stored > 0
            ) else index
            version_reused = version in seen_versions
            seen_versions.add(version)
            items.append({
                **dict(row),
                'summary': json.loads(row['summary']),
                'metadata': metadata,
                'version': version,
                'version_reused': version_reused,
            })
        return items

    def _ordered_ontology_versions(self, project_id):
        rows = self._db.execute(
            '''SELECT id,project_id,turtle,summary,created_at,metadata
               FROM ontologies WHERE project_id=? ORDER BY created_at,id''',
            (project_id,)).fetchall()
        return self._parse_ontology_versions(rows)

    @staticmethod
    def _parse_ontology_version_meta(rows):
        """按与列表相同的稳定发布顺序计算版本号，不读取 turtle/summary。"""
        items, seen_versions = [], set()
        for index, row in enumerate(rows, start=1):
            try:
                metadata = json.loads(row['metadata'] or '{}')
            except (TypeError, json.JSONDecodeError):
                metadata = {}
            if not isinstance(metadata, dict):
                metadata = {}
            stored = metadata.get('version')
            version = stored if (
                isinstance(stored, int) and not isinstance(stored, bool) and stored > 0
            ) else index
            items.append({'id': row['id'], 'created_at': row['created_at'], 'version': version,
                          'version_reused': version in seen_versions})
            seen_versions.add(version)
        return items

    def _ontology_version_meta(self, project_id):
        """版本号解析只依赖 id/metadata；历史 turtle 文本不参与计算。"""
        rows = self._db.execute(
            'SELECT id,created_at,metadata FROM ontologies WHERE project_id=? ORDER BY created_at,id',
            (project_id,)).fetchall()
        return self._parse_ontology_version_meta(rows)

    def ontology_version_signature(self, project_id):
        """稳定发布顺序的版本 ID 序列，供服务层缓存失效判断。

        同一项目每次读取/检索都要判断「本体是否换了」；此前用完整
        list_ontologies（含全部历史版本 Turtle）来取签名，等于为一次比对
        读回整段本体文本。签名只需要 ID 列表。
        """
        self.get_project(project_id)
        rows = self._db.execute(
            'SELECT id FROM ontologies WHERE project_id=? ORDER BY created_at,id',
            (project_id,)).fetchall()
        return tuple(row['id'] for row in rows)

    def current_ontology_id(self, project_id):
        self.get_project(project_id)
        return self._latest_ontology_id(project_id)

    def _latest_ontology_id(self, project_id):
        """按与历史列表相同的稳定发布顺序读取当前本体 ID。"""
        row = self._db.execute(
            '''SELECT id FROM ontologies WHERE project_id=?
               ORDER BY created_at DESC,id DESC LIMIT 1''',
            (project_id,)).fetchone()
        return row['id'] if row else None

    def _current_ontology_version(self, project_id) -> int:
        """项目当前的本体版本号，与历史列表共用同一解析规则。"""
        versions = self._ontology_version_meta(project_id)
        return versions[-1]['version'] if versions else 0

    def _insert_ontology_version(self, project_id, turtle, summary, metadata=None,
                                 *, ontology_id=None, created_at=None,
                                 reuse_version=False):
        metadata = {} if metadata is None else metadata
        if not isinstance(turtle, str) or not isinstance(summary, dict) or not isinstance(metadata, dict):
            raise ValueError('本体需要 Turtle 文本和摘要对象')
        # E1：版本号只跟**图结构**走。纯标注变更（reuse_version=True）复用当前版本号，
        # 但**照样插一行**——历史一行都不能少，留痕与双时态读取依赖这张表的完整性。
        current_version = self._current_ontology_version(project_id)
        if reuse_version and current_version > 0:
            version, version_reused = current_version, True
        else:
            version, version_reused = current_version + 1, False
        metadata = {**metadata, 'version': version, 'version_reused': version_reused}
        item = {
            'id': ontology_id or str(uuid4()), 'project_id': project_id,
            'turtle': turtle, 'summary': json.loads(_json(summary)),
            'created_at': created_at or utc_now(),
            'metadata': json.loads(_json(metadata)),
            'version': version,
        }
        self._db.execute(
            '''INSERT INTO ontologies
               (id,project_id,turtle,summary,created_at,metadata)
               VALUES (?,?,?,?,?,?)''',
            (item['id'], project_id, turtle, _json(item['summary']),
             item['created_at'], _json(item['metadata'])))
        return item

    def bootstrap_ontology(self, project_id, turtle, summary, metadata=None):
        """Explicit administrative/bootstrap insertion outside draft governance."""
        metadata = {**(metadata or {}), 'write_path': 'bootstrap'}
        with self._project_write_transaction(project_id):
            self.get_project(project_id)
            item = self._insert_ontology_version(
                project_id, turtle, summary, metadata)
            activity_id = f"ontology-publish:bootstrap:{item['id']}"
            payload = {
                'ontology_id': item['id'], 'source_kind': 'bootstrap',
                'actor': metadata.get('actor', 'system'),
            }
            self._provenance._begin_activity(
                project_id, activity_id, 'ontology_publish', payload,
                item['created_at'])
            self._provenance._transition_activity(
                project_id, activity_id, 'completed', payload, [{
                    'activity_id': activity_id,
                    'source_ref': f"ontology-version:{item['id']}",
                    'relation': 'proposed-by',
                    'target_ref': 'source-kind:bootstrap',
                    'ordinal': 0, 'payload': {},
                }], item['created_at'])
            return item



    @staticmethod
    def _ontology_source_references(context):
        if not isinstance(context, dict):
            return []
        references = context.get('documents')
        if isinstance(references, list):
            return [row for row in references if isinstance(row, dict)]
        return [context] if context.get('document_id') else []

    @staticmethod
    def _ontology_candidate(document, candidate_id):
        metadata = document.get('metadata') or {}
        candidates = [*(metadata.get('review_candidates') or []),
                      *(metadata.get('discovery_candidates') or [])]
        return next((row for row in candidates if row.get('id') == candidate_id), None)

    def _recheck_ontology_publish_source(self, project_id, draft, *, sources=None):
        context = draft.get('source_context') or {}
        direct_effect = context.get('publication_effects')
        if direct_effect and (not isinstance(direct_effect, dict)
                              or direct_effect.get('kind') not in {'candidate'}):
            raise OntologyPublicationConflict(
                'stale_source', 'obsolete source effects; select candidates through current intake')
        attached = context.get('intake_bindings') or []
        if draft['source_kind'] not in {'discovery', 'candidate'} and not attached:
            return []
        sources = {} if sources is None else sources
        runs, missing_run = [], None
        for binding in attached:
            try:
                runs.append(self.get_discovery_run(project_id, binding['discovery_run_id']))
            except KeyError as exc:
                # Preserve earlier run/document/assertion failures even though
                # the assertions are prefetched across all attached runs.
                missing_run = exc
                break
        snapshots = [run.get('assertion_snapshots') or [] for run in runs]
        batchable = all(isinstance(group, (list, tuple)) and all(
            isinstance(expected, dict) and isinstance(expected.get('id'), str)
            for expected in group) for group in snapshots)
        # Do not let malformed snapshot fields preempt the existing run and
        # document guards. Their exceptional path retains the original reads.
        assertions = None
        if batchable:
            assertion_ids = [expected['id'] for group in snapshots for expected in group]
            assertions = self.get_assertions(project_id, assertion_ids) if assertion_ids else {}
        for run in runs:
            if (not run.get('intake_request_hash') or run['status'] != 'draft_created'
                    or run.get('unified_draft_id') != draft['id']):
                raise OntologyPublicationConflict('stale_source', '关联候选运行已变化')
            references = run.get('source_documents')
            if not isinstance(references, list):
                raise OntologyPublicationConflict('stale_source', '关联候选缺少不可变来源快照')
            self._recheck_ontology_publish_source(project_id, {
                **draft, 'source_kind': 'discovery',
                'source_context': {'documents': references}}, sources=sources)
            for expected in run.get('assertion_snapshots') or []:
                try:
                    assertion = (self.get_assertion(project_id, expected['id'])
                                 if assertions is None else assertions[expected['id']])
                except KeyError as exc:
                    raise OntologyPublicationConflict('stale_source', '关联候选断言已撤回') from exc
                if self._publish_fingerprint(assertion) != expected['fingerprint']:
                    raise OntologyPublicationConflict('stale_source', '关联候选断言已变化')
        if missing_run is not None:
            raise missing_run
        for reference in self._ontology_source_references(
                draft.get('source_context') or {}):
            document_id = reference.get('document_id') or reference.get('id')
            try:
                if document_id not in sources:
                    sources[document_id] = (self.get_record(project_id, document_id), {}, {})
                document, candidates, digests = sources[document_id]
            except KeyError as exc:
                raise OntologyPublicationConflict(
                    'stale_source', 'ontology source document no longer exists',
                    details={'document_id': document_id}) from exc
            expected_version = reference.get(
                'expected_document_version', reference.get('version'))
            expected_version_id = reference.get(
                'expected_document_version_id', reference.get('version_id'))
            if (expected_version is not None
                    and document.get('version') != expected_version):
                raise OntologyPublicationConflict(
                    'stale_source', 'ontology source document revision changed',
                    details={'document_id': document_id})
            if (expected_version_id is not None
                    and document.get('version_id') != expected_version_id):
                raise OntologyPublicationConflict(
                    'stale_source', 'ontology source document version changed',
                    details={'document_id': document_id})
            candidate_ids = [*(reference.get('candidate_ids') or [])]
            if reference.get('candidate_id'):
                candidate_ids.append(reference['candidate_id'])
            statuses = reference.get('candidate_statuses') or {}
            fingerprints = reference.get('candidate_fingerprints') or {}
            if candidate_ids and not candidates:
                metadata = document.get('metadata') or {}
                for rows in (metadata.get('review_candidates'), metadata.get('discovery_candidates')):
                    for row in rows or ():
                        candidates.setdefault(row.get('id'), row)
            for candidate_id in dict.fromkeys(candidate_ids):
                candidate = candidates.get(candidate_id)
                if candidate is None:
                    raise OntologyPublicationConflict(
                        'stale_source', 'ontology source candidate no longer exists',
                        details={'candidate_id': candidate_id})
                if (candidate_id in statuses
                        and candidate.get('status') != statuses[candidate_id]):
                    raise OntologyPublicationConflict(
                        'stale_source', 'ontology source candidate status changed',
                        details={'candidate_id': candidate_id})
                if candidate_id in fingerprints:
                    if candidate_id not in digests:
                        digests[candidate_id] = self._publish_fingerprint(candidate)
                    if digests[candidate_id] != fingerprints[candidate_id]:
                        raise OntologyPublicationConflict(
                            'stale_source', 'ontology source candidate changed',
                            details={'candidate_id': candidate_id})
        return runs

    def _recheck_governed_publish(self, prepared):
        project_id, draft_id = prepared['project_id'], prepared['draft_id']
        draft = self._ontology_drafts.get(project_id, draft_id)
        if draft['revision'] != prepared['expected_revision']:
            raise OntologyPublicationConflict(
                'revision_conflict', 'ontology draft revision changed',
                details={'current_revision': draft['revision']})
        # A3：状态只有三种，「能发布」＝这份请求还在「待处理」（决定齐不齐由
        # publish_preflight 逐条校验，不靠状态记）。
        if draft['status'] != 'pending':
            raise OntologyPublicationConflict(
                'revision_conflict', 'ontology draft is no longer pending')
        latest_id = self._latest_ontology_id(project_id)
        # 「回到某一版」的基线故意不是最新版（source_kind='revert'，见迁移 0007 与
        # services/ontology_drafts.REVERT_SOURCE）。这里只校验"它回到的那一版确实还在
        # 这个项目里"，不要求等于 latest —— 否则回退会在最后一步（事务内复核）被拦下，
        # 出现"预检通过、发布失败"这种最难查的半通状态。
        if draft.get('source_kind') == 'revert':
            if draft['base_ontology_id'] not in self.ontology_version_signature(project_id):
                raise OntologyPublicationConflict(
                    'stale_base', 'revert base is not a version of this project',
                    details={'base_ontology_id': draft['base_ontology_id'],
                             'current_ontology_id': latest_id})
            if prepared['expected_ontology_id'] not in (latest_id,
                                                        draft['base_ontology_id']):
                raise OntologyPublicationConflict(
                    'stale_base', 'revert expected ontology is stale', details={
                        'expected_ontology_id': prepared['expected_ontology_id'],
                        'current_ontology_id': latest_id,
                        'revert_base_ontology_id': draft['base_ontology_id']})
        elif (draft['base_ontology_id'] != latest_id
                or prepared['expected_ontology_id'] != latest_id):
            raise OntologyPublicationConflict(
                'stale_base', 'ontology draft base is no longer current', details={
                    'base_ontology_id': draft['base_ontology_id'],
                    'current_ontology_id': latest_id})
        if (draft.get('validation_fingerprint')
                != prepared['validation_fingerprint']):
            raise OntologyPublicationConflict(
                'validation_changed', 'ontology validation fingerprint changed')
        if json.loads(_json(draft.get('validation_report'))) != json.loads(
                _json(prepared.get('validation_report'))):
            raise OntologyPublicationConflict(
                'validation_changed', 'ontology validation report changed')
        runs = self._recheck_ontology_publish_source(project_id, draft)

        approved = self._ontology_drafts.approved_operation_signatures(project_id, draft_id)
        expected = [(operation_id, fingerprint) for operation_id, fingerprint, _ in approved]
        supplied = [(row['id'], row['fingerprint'])
                    for row in prepared.get('operations') or []]
        if supplied != expected:
            raise OntologyPublicationConflict(
                'validation_changed', 'approved ontology operation set changed')
        supplied_decisions = [(row['id'], row['operation_id'])
                              for row in prepared.get('decisions') or []]
        expected_decisions = [(decision_id, operation_id)
                              for operation_id, _, decision_id in approved]
        if supplied_decisions != expected_decisions:
            raise OntologyPublicationConflict(
                'validation_changed', 'ontology review decision set changed')
        return draft, {run['id']: run for run in runs}

    @staticmethod
    def _provenance_edge(activity_id, source_ref, relation, target_ref, ordinal,
                         payload=None):
        return {
            'activity_id': activity_id, 'source_ref': source_ref,
            'relation': relation, 'target_ref': target_ref,
            'ordinal': ordinal, 'payload': payload or {},
        }

    def _record_ontology_publish_provenance(
            self, prepared, draft, ontology, request, completed_at):
        draft_ref = f"ontology-draft:{draft['id']}"
        version_ref = f"ontology-version:{ontology['id']}"
        draft_activity = draft_ref
        publish_activity = f"ontology-publish:{request['id']}"
        draft_payload = {
            'draft_id': draft['id'], 'source_kind': draft['source_kind'],
            'base_ontology_id': draft['base_ontology_id'],
            'validation_fingerprint': prepared['validation_fingerprint'],
            'actor': prepared['actor'], 'status': 'accepted',
        }
        publish_payload = {
            'draft_id': draft['id'], 'ontology_id': ontology['id'],
            'request_hash': prepared['request_hash'],
            'idempotency_key': prepared['idempotency_key'],
            'actor': prepared['actor'],
        }
        self._provenance._begin_activity(
            prepared['project_id'], draft_activity, 'ontology_draft', draft_payload,
            draft['created_at'])
        self._provenance._begin_activity(
            prepared['project_id'], publish_activity, 'ontology_publish',
            publish_payload, completed_at)
        draft_edges, publish_edges = [], []
        for ordinal, (operation, decision) in enumerate(zip(
                prepared['operations'], prepared['decisions'])):
            operation_ref = f"ontology-operation:{operation['id']}"
            decision_ref = f"ontology-decision:{decision['id']}"
            draft_edges.append(self._provenance_edge(
                draft_activity, draft_ref, 'contains-operation', operation_ref,
                ordinal, {'fingerprint': operation['fingerprint'],
                          'risk': operation['risk']}))
            draft_edges.append(self._provenance_edge(
                draft_activity, operation_ref, 'decided-by', decision_ref,
                ordinal, {'actor': decision['actor'], 'reason': decision['reason'],
                          'created_at': decision['created_at']}))
            draft_edges.append(self._provenance_edge(
                draft_activity, operation_ref, 'proposed-by',
                f"source-kind:{(operation.get('validation') or {}).get('source') or draft['source_kind']}", ordinal,
                {'reason': operation.get('reason'),
                 'created_at': operation['created_at']}))
            for evidence_ordinal, evidence in enumerate(operation.get('evidence') or []):
                draft_edges.append(self._provenance_edge(
                    draft_activity, operation_ref, 'supported-by', evidence,
                    evidence_ordinal, {
                        'operation_fingerprint': operation['fingerprint']}))
            publish_edges.append(self._provenance_edge(
                publish_activity, version_ref, 'contains-operation', operation_ref,
                ordinal, {'fingerprint': operation['fingerprint']}))
        if draft['base_ontology_id'] is not None:
            draft_edges.append(self._provenance_edge(
                draft_activity, draft_ref, 'based-on',
                f"ontology-version:{draft['base_ontology_id']}", 0))
            publish_edges.append(self._provenance_edge(
                publish_activity, version_ref, 'based-on',
                f"ontology-version:{draft['base_ontology_id']}", 0))
        publish_edges.append(self._provenance_edge(
            publish_activity, version_ref, 'published-from', draft_ref, 0))
        self._provenance._transition_activity(
            prepared['project_id'], draft_activity, 'completed', draft_payload,
            draft_edges, completed_at)
        self._provenance._transition_activity(
            prepared['project_id'], publish_activity, 'completed', publish_payload,
            publish_edges, completed_at)

    @staticmethod
    def _bind_published_ontology_id(value, ontology_id):
        """Return a detached plan value with the publication placeholder resolved."""
        if isinstance(value, dict):
            return {
                key: Repository._bind_published_ontology_id(item, ontology_id)
                for key, item in value.items()}
        if isinstance(value, list):
            return [
                Repository._bind_published_ontology_id(item, ontology_id)
                for item in value]
        return ontology_id if value == '__PUBLISHED_ONTOLOGY_ID__' else value


    def _apply_ontology_source_effects(self, prepared, draft, ontology, *,
                                       verified_records, source_runs):
        plan = prepared.get('source_effect_plan')
        context = draft.get('source_context') or {}
        direct_effect = context.get('publication_effects')
        if direct_effect and (not isinstance(direct_effect, dict)
                              or direct_effect.get('kind') not in {'candidate'}):
            raise OntologyPublicationConflict(
                'stale_source', 'obsolete source effects; select candidates through current intake')
        attached = context.get('intake_bindings') or []
        if attached:
            if not isinstance(plan, dict) or plan.get('kind') != 'composite':
                raise OntologyPublicationConflict('stale_source', '复合来源发布计划缺失')
            entries = plan.get('entries') or []
            expected_runs = [x['discovery_run_id'] for x in attached]
            actual_runs = [x['effects'].get('discovery_run_id') for x in entries
                           if x['effects'].get('discovery_run_id') in expected_runs]
            if actual_runs != expected_runs:
                raise OntologyPublicationConflict('stale_source', '复合来源绑定集合已变化')
            # The discovery plan fingerprints only materialized, non-deleted facts.
            current_versions = sorted(
                (row['id'], row['version_id']) for row in verified_records
                if row['kind'] in {'entity', 'relation', 'attribute'}
                and not row.get('metadata', {}).get('_deleted'))
            # Validate every dependency against the same pre-write snapshot.
            for entry in entries:
                child = entry['plan']
                if child.get('kind') == 'discovery' and child.get('mode') == 'run':
                    run = source_runs.get(child['run_id'])
                    if (run is None or not run.get('intake_request_hash')
                            or self._publish_fingerprint(run) != child['expected_run_fingerprint']
                            or current_versions != [tuple(x) for x in child['expected_record_versions']]):
                        raise OntologyPublicationConflict('stale_source', '复合来源依赖已变化')
            formal = plan['formal_write_plan']
            from .formal_write_executor import FormalWriteExecutor
            operation = self._reserve_record_operation(prepared['project_id'])
            written = FormalWriteExecutor(self).execute(
                formal, operation_context=operation, publication_id=ontology['id'])
            record_ids = [row['id'] for row in written['accepted_records']]
            for entry in entries:
                context = {**(draft.get('source_context') or {}),
                    'publication_effects': entry['effects'], 'intake_bindings': []}
                view = {**draft, 'source_kind': entry['source_kind'], 'source_context': context}
                record_ids.extend(self._apply_single_ontology_source_effects(
                    {**prepared, 'source_effect_plan': entry['plan']}, view, ontology,
                    verified_run=source_runs.get(entry['effects'].get('discovery_run_id'))))
            return list(dict.fromkeys(record_ids))
        return self._apply_single_ontology_source_effects(prepared, draft, ontology)

    def _apply_single_ontology_source_effects(self, prepared, draft, ontology,
                                             *, verified_run=None):
        """Apply a frozen service plan after transaction-local source rechecks."""
        effects = (draft.get('source_context') or {}).get('publication_effects')
        plan = prepared.get('source_effect_plan')
        if not effects:
            if plan is not None:
                raise OntologyPublicationConflict(
                    'stale_source', 'unexpected ontology publication effect plan')
            return []
        if not isinstance(plan, dict):
            raise OntologyPublicationConflict(
                'stale_source', 'ontology publication effect plan is missing')
        effect_kind = effects.get('kind')
        if effect_kind != draft['source_kind'] or plan.get('kind') != effect_kind:
            raise OntologyPublicationConflict(
                'stale_source', 'ontology publication effect plan is invalid')

        project_id = prepared['project_id']
        if effect_kind == 'discovery':
            if verified_run is None or plan.get('mode') != 'run':
                raise OntologyPublicationConflict('stale_source', 'current intake requires a verified composite plan')
            self._discovery_runs.transition(
                project_id, plan['run_id'], 'draft_created', 'published',
                candidate_outcomes=plan.get('candidate_outcomes') or [],
                verified_current=verified_run)
            return []

        if effect_kind == 'candidate':
            dependencies = plan.get('record_dependencies') or []
            dependency_ids = {item.get('id') for item in dependencies}
            current_dependencies = {
                item['id']: item for item in self.current_records(
                    project_id)
                if item['id'] in dependency_ids}
            for dependency in dependencies:
                current = current_dependencies.get(dependency.get('id'))
                version_id = current.get('version_id') if current else None
                fingerprint = (
                    self._publish_fingerprint(current) if current else None)
                if (version_id != dependency.get('version_id')
                        or fingerprint != dependency.get('fingerprint')):
                    raise OntologyPublicationConflict(
                        'stale_source',
                        'candidate revalidation input changed')
            document = self.get_record(project_id, plan.get('document_id'))
            if document['version'] != plan.get('expected_document_version'):
                raise OntologyPublicationConflict(
                    'stale_source', 'candidate source document changed')
            candidate = self._ontology_candidate(
                document, effects.get('candidate_id'))
            if (candidate is None
                    or self._publish_fingerprint(candidate)
                    != plan.get('expected_candidate_fingerprint')):
                raise OntologyPublicationConflict(
                    'stale_source', 'candidate source changed')
            proposal_row = self._db.execute(
                """SELECT payload FROM artifacts
                   WHERE id=? AND kind='ontology_change'""",
                (plan.get('proposal_id'),)).fetchone()
            if proposal_row is None:
                raise OntologyPublicationConflict(
                    'stale_source', 'candidate proposal no longer exists')
            proposal = json.loads(proposal_row['payload'])
            if self._publish_fingerprint(proposal) != plan.get(
                    'expected_proposal_fingerprint'):
                raise OntologyPublicationConflict(
                    'stale_source', 'candidate proposal changed')

            revised = self._bind_published_ontology_id(
                json.loads(_json(plan.get('document') or {})), ontology['id'])
            result = self._bind_published_ontology_id(
                json.loads(_json(plan.get('revalidation') or {})), ontology['id'])
            saved_document = self._put(
                project_id, revised, document['version'])
            published_proposal = self._bind_published_ontology_id(
                json.loads(_json(plan.get('proposal') or {})), ontology['id'])
            published_proposal.update({
                'status': 'published',
                'approved_ontology_id': ontology['id'],
                'revalidation': result,
            })
            self._db.execute(
                """UPDATE artifacts SET payload=?
                   WHERE id=? AND kind='ontology_change'""",
                (_json(published_proposal), plan['proposal_id']))
            return [saved_document['id']]

        raise OntologyPublicationConflict(
            'stale_source', 'unsupported ontology publication effect kind')

    def _create_ontology_sync_job(self, project_id, draft, ontology,
                                  completed_at, record_ids=None):
        job = {
            'id': f"ontology-sync:{ontology['id']}",
            'project_id': project_id, 'status': 'pending',
            'ontology_id': ontology['id'], 'draft_id': draft['id'],
            'fingerprint': self._publish_fingerprint({
                'ontology_id': ontology['id'],
                'source_context': draft.get('source_context') or {},
            }),
            'record_ids': list(record_ids or []),
            'created_at': completed_at, 'completed_at': None,
        }
        self._db.execute(
            '''INSERT INTO artifacts(id,kind,project_id,payload)
               VALUES (?,'ontology_sync_job',?,?)''',
            (job['id'], project_id, _json(job)))
        return job

    def replay_ontology_publish(self, project_id, draft_id, idempotency_key,
                                client_request_hash):
        request = self._ontology_drafts.get_publish_request(
            project_id, draft_id, idempotency_key)
        if request is None or request['result_ontology_id'] is None:
            raise OntologyPublicationConflict(
                'idempotency_conflict', 'ontology publish request does not exist')
        ontology = self.get_ontology(project_id, request['result_ontology_id'])
        publication = ontology.get('metadata', {}).get('publication', {})
        if publication.get('client_request_hash') != client_request_hash:
            raise OntologyPublicationConflict(
                'idempotency_conflict',
                'idempotency key was already used with a different request')
        return ontology

    def _publish_governed_ontology_draft(self, prepared):
        required = {
            'project_id', 'draft', 'draft_id', 'expected_revision',
            'expected_ontology_id', 'validation_fingerprint',
            'validation_report', 'operations', 'decisions', 'turtle', 'summary',
            'acknowledged_warning_codes', 'idempotency_key', 'actor',
            'request_hash', 'client_request_hash', 'note', 'source_effect_plan',
            'reuse_version',
        }
        if missing := required - set(prepared):
            raise ValueError(f'ontology publish request is missing {sorted(missing)}')
        calculated = self._publish_fingerprint({
            key: value for key, value in prepared.items()
            if key not in {'draft', 'validation_report', 'request_hash'}
        })
        if calculated != prepared['request_hash']:
            raise ValueError('ontology publish request hash is invalid')
        if type(prepared['reuse_version']) is not bool:
            raise ValueError('ontology publish reuse_version must be boolean')

        sync_job = None
        with self._publication_transaction(prepared['project_id']):
            self.get_project(prepared['project_id'])
            existing = self._ontology_drafts.get_publish_request(
                prepared['project_id'], prepared['draft_id'],
                prepared['idempotency_key'])
            if existing is not None:
                if existing['request_hash'] != prepared['request_hash']:
                    raise OntologyPublicationConflict(
                        'idempotency_conflict',
                        'idempotency key was already used with a different request')
                if existing['result_ontology_id'] is None:
                    raise OntologyPublicationConflict(
                        'idempotency_conflict',
                        'ontology publish request is incomplete; retry after recovery')
                return self.get_ontology(
                    prepared['project_id'], existing['result_ontology_id'])

            draft, source_runs = self._recheck_governed_publish(prepared)
            request = self._ontology_drafts._insert_publish_request(
                prepared['project_id'], prepared['draft_id'],
                prepared['idempotency_key'], prepared['request_hash'])
            completed_at = utc_now()
            metadata = {
                'write_path': 'governed_publish',
                'publication': {
                    'draft_id': draft['id'],
                    'base_ontology_id': draft['base_ontology_id'],
                    'validation_fingerprint': prepared['validation_fingerprint'],
                    'request_hash': prepared['request_hash'],
                    'client_request_hash': prepared['client_request_hash'],
                    'actor': prepared['actor'],
                    # 发布说明：版本管理页要回答"这一版为什么发"。
                    # 必填由发布门禁保证（services/ontology_drafts.publish_preflight）。
                    'note': prepared.get('note') or '',
                },
            }
            effect_plan = prepared.get('source_effect_plan') or {}
            verified_records = ()
            if (draft.get('source_context') or {}).get('intake_bindings'):
                formal = effect_plan.get('formal_write_plan')
                if (not isinstance(formal, dict) or formal.get('operation') != 'adopt_discovery'
                        or formal.get('project_id') != prepared['project_id']
                        or self._publish_fingerprint({k:v for k,v in formal.items() if k!='fingerprint'}) != formal.get('fingerprint')):
                    raise OntologyPublicationConflict('stale_source', 'canonical intake fact plan changed')
                snapshot = self._formal_write_snapshot_data(prepared['project_id'])
                if self._formal_write_dependencies(snapshot) != formal.get('dependencies'):
                    raise OntologyPublicationConflict('stale_source', 'canonical intake fact plan changed')
                verified_records = snapshot['records']
            ontology = self._insert_ontology_version(
                prepared['project_id'], prepared['turtle'], prepared['summary'],
                metadata, created_at=completed_at,
                reuse_version=prepared['reuse_version'])
            effect_record_ids = self._apply_ontology_source_effects(
                prepared, draft, ontology, verified_records=verified_records,
                source_runs=source_runs)
            self._record_ontology_publish_provenance(
                prepared, draft, ontology, request, completed_at)
            cursor = self._db.execute(
                '''UPDATE ontology_drafts
                   SET status='accepted',revision=revision+1,
                       published_ontology_id=?,updated_at=?
                   WHERE project_id=? AND id=? AND revision=?
                     AND status='pending' AND validation_fingerprint=?''',
                (ontology['id'], completed_at, prepared['project_id'],
                 prepared['draft_id'], prepared['expected_revision'],
                 prepared['validation_fingerprint']))
            if cursor.rowcount != 1:
                raise OntologyPublicationConflict(
                    'revision_conflict', 'ontology draft changed while publishing')
            self._ontology_drafts._complete_publish_request(
                request['id'], ontology['id'], completed_at)
            sync_job = self._create_ontology_sync_job(
                prepared['project_id'], draft, ontology, completed_at,
                effect_record_ids)
            effect_plan = prepared.get('source_effect_plan') or {}
            outcomes = effect_plan.get('candidate_outcomes') or []
            written_facts = sum(x.get('kind') in {'entity', 'relation', 'attribute'}
                                for x in effect_plan.get('records') or [])
            direct_batch = {'run_id': effect_plan.get('run_id'),
                'selected': len(outcomes) or written_facts, 'added': written_facts,
                'reused': max(0, len(effect_plan.get('accepted_records') or []) - written_facts),
                'skipped': sum(x.get('status') == 'skipped' for x in outcomes),
                'candidate_outcomes': outcomes}
            receipt = json.loads(_json(effect_plan.get('receipt') or {
                'facts': {**{key: direct_batch[key] for key in ('selected', 'added', 'reused', 'skipped')},
                          'per_batch': [direct_batch] if effect_plan else []}}))
            receipt.update({'ontology': {'id': ontology['id'], 'published': True},
                'index': {'task_id': sync_job['id'], 'status': sync_job['status']}})
            ontology['metadata']['publication']['receipt'] = receipt
            self._db.execute('UPDATE ontologies SET metadata=? WHERE project_id=? AND id=?',
                (_json(ontology['metadata']), prepared['project_id'], ontology['id']))
        return ontology

    def publish_ontology_draft(self, project_id, draft, **request):
        """Publish a complete, reviewed atomic publication request."""
        prepared = {'project_id': project_id, 'draft': draft, **request}
        return self._publish_governed_ontology_draft(prepared)


    def list_ontologies(self, project_id):
        self.get_project(project_id)
        with self._lock:
            return self._ordered_ontology_versions(project_id)

    def list_ontology_version_metadata(self, project_id):
        self.get_project(project_id)
        with self._lock:
            return self._ontology_version_meta(project_id)

    def ontology_relation_terms(self, project_id, *, ontology_ids=None, known_at=None):
        """Read the predicate vocabulary from the selected published versions."""
        statement = "SELECT (summary::jsonb->'relations')::text AS relations FROM ontologies WHERE project_id=?"
        params = [project_id]
        if ontology_ids is not None:
            statement += ' AND id=ANY(?::text[])'
            params.append(list(ontology_ids))
        if known_at is not None:
            statement += ' AND created_at<=?'
            params.append(normalize_time(known_at))
        with self._lock:
            rows = self._db.execute(statement, params).fetchall()
        return [term for row in rows for term in (json.loads(row['relations'] or 'null') or [])]

    def get_ontology(self, project_id, ontology_id=None):
        """读取单个本体版本：只取目标行，版本号仍按全项目发布顺序解析。

        旧实现为取一条本体而全量读取该项目**所有历史版本**的完整 Turtle
        文本，版本越多越慢；这里改为单行读取目标本体（最新或指定 ID），
        版本号与复用标记由轻量元数据序列计算，语义与列表完全一致。
        """
        self.get_project(project_id)
        with self._lock:
            if ontology_id is None:
                row = self._db.execute(
                    '''SELECT id,project_id,turtle,summary,created_at,metadata
                       FROM ontologies WHERE project_id=?
                       ORDER BY created_at DESC,id DESC LIMIT 1''',
                    (project_id,)).fetchone()
                if row is None:
                    raise OntologyNotPublished(project_id)
            else:
                row = self._db.execute(
                    '''SELECT id,project_id,turtle,summary,created_at,metadata
                       FROM ontologies WHERE project_id=? AND id=?''',
                    (project_id, ontology_id)).fetchone()
                if row is None:
                    raise KeyError(ontology_id)
            meta = self._ontology_version_meta(project_id)
        item = self._parse_ontology_versions([row])[0]
        entry = next((value for value in meta if value['id'] == row['id']), None)
        if entry is not None:
            item['version'] = entry['version']
            item['version_reused'] = entry['version_reused']
        return item

    def save_artifact(self, kind, item):
        if kind == 'ontology_discovery_run':
            raise ValueError(
                'ontology discovery runs must use create_discovery_run or '
                'transition_discovery_run')
        with self._transaction():
            existing = self._db.execute(
                'SELECT kind FROM artifacts WHERE id=?', (item['id'],)).fetchone()
            if existing is not None and existing['kind'] == 'ontology_discovery_run':
                raise ValueError(
                    'ontology discovery runs must use create_discovery_run or '
                    'transition_discovery_run')
            if item.get('project_id'): self.get_project(item['project_id'])
            self._db.execute('INSERT INTO artifacts(id,kind,project_id,payload) VALUES (?,?,?,?) '
                             'ON CONFLICT(id) DO UPDATE SET payload=excluded.payload',
                             (item['id'], kind, item.get('project_id'), _json(item)))
        return item

    # Discovery runs are immutable snapshots with a narrow lifecycle CAS.  Do
    # not route these methods through save_artifact, whose contract is upsert.
    def create_discovery_run(self, project_id_or_item, item=None):
        if item is None:
            item = project_id_or_item
            project_id = item.get('project_id') if isinstance(item, dict) else None
        else:
            project_id = project_id_or_item
        return self._discovery_runs.create(project_id, item)

    def get_discovery_run(self, project_id, run_id):
        return self._discovery_runs.get(project_id, run_id)

    def intake_source_snapshots(self, project_id, run_ids):
        return self._discovery_runs.source_snapshots(project_id, run_ids)

    def overlapping_intake_bindings(self, project_id, candidate_ids):
        return self._discovery_runs.overlapping_intake_bindings(project_id, candidate_ids)

    def list_discovery_runs(self, project_id):
        return self._discovery_runs.list(project_id)

    def list_intake_runs(self, project_id):
        return self._discovery_runs.list(project_id, intake_only=True)

    def latest_discovery_run(self, project_id, *, statuses=None):
        return self._discovery_runs.latest(project_id, statuses=statuses)

    def transition_discovery_run(self, project_id, run_id, expected_status,
                                 new_status, **changes):
        return self._discovery_runs.transition(
            project_id, run_id, expected_status, new_status, **changes)

    def get_artifact(self, kind, artifact_id):
        with self._lock:
            row = self._db.execute('SELECT payload FROM artifacts WHERE id=? AND kind=?', (artifact_id, kind)).fetchone()
        if not row: raise KeyError(artifact_id)
        return json.loads(row[0])

    def list_snapshot_summaries(self, project_id, *, limit=None, before=None):
        conditions = ["kind='snapshot'", 'project_id=?']
        params = [project_id]
        if before is not None:
            conditions.append('seq<?')
            params.append(before)
        page_limit = 'LIMIT ?' if limit is not None else ''
        if limit is not None:
            params.append(limit + 1)
        with self.independent_read_view() as reader:
            reader.get_project(project_id)
            # Older snapshots have no stored summary. Only project the rows
            # in the selected page, using the same field exclusion as before.
            rows = reader._db.execute(f'''SELECT page_key, COALESCE(snapshot_summary,
                    (payload::jsonb - ARRAY['records', 'ontologies'])::text) AS summary
                FROM (SELECT seq AS page_key, snapshot_summary, payload FROM artifacts
                    WHERE {' AND '.join(conditions)} ORDER BY seq DESC {page_limit}) page
                ORDER BY page_key DESC''', params).fetchall()
        result = {'snapshots': [json.loads(row['summary']) for row in rows[:limit]]}
        if limit is not None:
            result['next_cursor'] = rows[limit - 1]['page_key'] if len(rows) > limit else None
        return result

    def list_artifacts(self, kind, project_id=None):
        """列出某一类型的工件，可按项目收窄范围。

        PERF：项目过滤已下推到 SQL。过去它是在每个 payload 都完成 JSON 解码
        之后于 Python 侧执行的，而 ``ontology_discovery_draft`` 的 payload
        内嵌了完整的 ``candidate_snapshot``，因此查询单个项目会解码其他所有
        项目的草案再丢弃（实测：解码 5.78 MB 只保留 0.06 MB）。未带项目写入的
        工件列仍为 NULL，项目范围的调用照旧排除它们，行为与之前完全一致。
        """
        with timed('工件列表', kind=kind, scoped=project_id is not None) as record:
            with self._lock:
                if project_id is None:
                    rows = self._db.execute('SELECT payload FROM artifacts WHERE kind=? ORDER BY seq DESC', (kind,)).fetchall()
                else:
                    rows = self._db.execute('SELECT payload FROM artifacts WHERE kind=? AND project_id=? ORDER BY seq DESC', (kind, project_id)).fetchall()
            record['decoded'] = len(rows)
            kept = [json.loads(row[0]) for row in rows]
            record['kept'] = len(kept)
        return kept
