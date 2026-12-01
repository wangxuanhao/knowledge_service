"""Durable storage for governed ontology drafts and their immutable audit history."""
# 草案当前修订和不可变审计历史分别保存，写入时用预期修订号检测并发更新。
import json
from uuid import uuid4

from ..core.time import utc_now


# 「revert」= 版本管理里的「回到某一版」：基线故意是历史版本（见 services/ontology_drafts
# 的 REVERT_SOURCE）。它与其它来源的区别不在数据形状，而在"允许基线不是最新版"，
# 所以必须在这里登记，否则创建草案会被当成不支持。
SOURCE_KINDS = {'manual', 'turtle', 'import', 'ai', 'discovery', 'candidate', 'revert'}
# A3（迁移 0005）：请求只有三种状态 —— 待处理 / 已收下 / 已驳回。
# 「需重新基线」不在状态里：它是推导出来的事实（services/ontology_drafts.needs_rebase）。
DRAFT_STATUSES = {'pending', 'accepted', 'rejected'}
DECISION_ACTIONS = {'approve', 'reject', 'request_changes'}

_EFFECTIVE_OPERATION = '''NOT EXISTS (
    SELECT 1 FROM ontology_operations AS replacement
    WHERE replacement.project_id=operation.project_id
      AND replacement.draft_id=operation.draft_id
      AND replacement.supersedes_operation_id=operation.id)'''
_EFFECTIVE_DECISION = '''NOT EXISTS (
    SELECT 1 FROM ontology_review_decisions AS replacement
    WHERE replacement.project_id=decision.project_id
      AND replacement.draft_id=decision.draft_id
      AND replacement.supersedes_decision_id=decision.id)'''


class OntologyDraftConflict(ValueError):
    """A draft changed after the caller read its revision."""

    def __init__(self, draft_id, expected_revision):
        self.draft_id = draft_id
        self.expected_revision = expected_revision
        super().__init__(
            f'版本冲突：ontology draft {draft_id} is no longer at revision '
            f'{expected_revision}')


def _canonical_json(value):
    try:
        return json.dumps(
            value, ensure_ascii=False, allow_nan=False, sort_keys=True,
            separators=(',', ':'))
    except (TypeError, ValueError) as exc:
        raise ValueError('本体草案载荷必须只含有限 JSON 值') from exc


def _required_text(item, key):
    value = item.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f'本体草案记录缺少 {key}')
    return value


def _dependency_order(items, dependency_key, kind):
    """Topologically order a single-parent audit chain in O(V + E)."""
    by_id = {}
    for item in items:
        identifier = item['id']
        if identifier in by_id:
            raise ValueError(f'{kind} 恢复顺序无效：重复 ID {identifier}')
        by_id[identifier] = item
    missing = sorted({
        item.get(dependency_key) for item in items
        if item.get(dependency_key) is not None
        and item.get(dependency_key) not in by_id
    })
    if missing:
        raise ValueError(f'{kind} 恢复顺序无效：缺少引用 {missing}')

    indegree = {identifier: 0 for identifier in by_id}
    children = {identifier: [] for identifier in by_id}
    for item in items:
        dependency = item.get(dependency_key)
        if dependency is not None:
            indegree[item['id']] = 1
            children[dependency].append(item['id'])
    ready = [item['id'] for item in items if indegree[item['id']] == 0]
    ordered = []
    cursor = 0
    while cursor < len(ready):
        identifier = ready[cursor]
        cursor += 1
        ordered.append(by_id[identifier])
        for child in children[identifier]:
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
    if len(ordered) != len(items):
        raise ValueError(f'{kind} 恢复顺序无效：存在循环引用')
    return ordered


class OntologyDraftStore:
    """Repository-composed store sharing its connection, lock and transactions."""

    _DRAFT_JSON = {'source_context', 'validation_report'}
    _OPERATION_JSON = {'before', 'after', 'evidence', 'impact', 'validation'}

    def __init__(self, repo):
        self.repo = repo
        self._db = repo._db
        self._lock = repo._lock

    def _validate_ontology_reference(self, project_id, ontology_id, field):
        if ontology_id is None:
            return
        if not isinstance(ontology_id, str) or not ontology_id:
            raise ValueError(f'{field} 必须是本体 ID 或 null')
        row = self._db.execute(
            'SELECT 1 FROM ontologies WHERE project_id=? AND id=?',
            (project_id, ontology_id)).fetchone()
        if row is None:
            raise ValueError(f'{field} 不属于此项目')

    @staticmethod
    def _draft(row):
        item = dict(row)
        item['source_context'] = json.loads(item['source_context'])
        item['validation_report'] = (
            json.loads(item['validation_report'])
            if item['validation_report'] is not None else None)
        return item

    @staticmethod
    def _operation(row, with_evidence=True):
        item = dict(row)
        item['before'] = json.loads(item.pop('before_json'))
        item['after'] = json.loads(item.pop('after_json'))
        if 'evidence_json' in item:
            item['evidence'] = json.loads(item.pop('evidence_json'))
        else:
            # Light reads omit the evidence column. Only display paths that
            # skip fingerprint re-verification may use them.
            item['evidence'] = []
        item['impact'] = json.loads(item.pop('impact_json'))
        item['validation'] = json.loads(item.pop('validation_json'))
        return item

    @staticmethod
    def _decision(row):
        return dict(row)

    @staticmethod
    def _publish_request(row):
        return dict(row)

    def get_publish_request(self, project_id, draft_id, idempotency_key):
        self.get(project_id, draft_id)
        with self._lock:
            row = self._db.execute(
                '''SELECT * FROM ontology_publish_requests
                   WHERE project_id=? AND draft_id=? AND idempotency_key=?''',
                (project_id, draft_id, idempotency_key)).fetchone()
        return self._publish_request(row) if row is not None else None

    def _insert_publish_request(self, project_id, draft_id, idempotency_key,
                                request_hash, *, request_id=None, created_at=None):
        request_id = request_id or str(uuid4())
        created_at = created_at or utc_now()
        self._db.execute(
            '''INSERT INTO ontology_publish_requests
               (id,project_id,draft_id,idempotency_key,request_hash,
                result_ontology_id,created_at,completed_at)
               VALUES (?,?,?,?,?,NULL,?,NULL)''',
            (request_id, project_id, draft_id, idempotency_key, request_hash,
             created_at))
        return self._publish_request(self._db.execute(
            'SELECT * FROM ontology_publish_requests WHERE id=?',
            (request_id,)).fetchone())

    def _complete_publish_request(self, request_id, ontology_id, completed_at=None):
        completed_at = completed_at or utc_now()
        cursor = self._db.execute(
            '''UPDATE ontology_publish_requests
               SET result_ontology_id=?,completed_at=?
               WHERE id=? AND result_ontology_id IS NULL''',
            (ontology_id, completed_at, request_id))
        if cursor.rowcount != 1:
            raise ValueError('ontology publish request is already completed')
        return self._publish_request(self._db.execute(
            'SELECT * FROM ontology_publish_requests WHERE id=?',
            (request_id,)).fetchone())

    def create(self, project_id, item):
        if not isinstance(item, dict):
            raise ValueError('本体草案必须是对象')
        if item.get('project_id', project_id) != project_id:
            raise ValueError('本体草案不属于此项目')
        source_kind = item.get('source_kind')
        status = item.get('status', 'pending')
        revision = item.get('revision', 1)
        if source_kind not in SOURCE_KINDS:
            raise ValueError('不支持的本体草案来源')
        if status not in DRAFT_STATUSES:
            raise ValueError('不支持的本体草案状态')
        if type(revision) is not int or revision < 1:
            raise ValueError('本体草案 revision 必须为正整数')
        title = _required_text(item, 'title')
        summary = item.get('summary')
        if not isinstance(summary, str):
            raise ValueError('本体草案摘要必须是字符串')
        source_context = item.get('source_context', {})
        if not isinstance(source_context, dict):
            raise ValueError('本体草案来源上下文必须是对象')
        validation_report = item.get('validation_report')
        now = utc_now()
        draft = {
            'id': item.get('id') or str(uuid4()),
            'project_id': project_id,
            'base_ontology_id': item.get('base_ontology_id'),
            'source_kind': source_kind,
            'status': status,
            'revision': revision,
            'title': title,
            'summary': summary,
            'source_context': source_context,
            'validation_report': validation_report,
            'validation_fingerprint': item.get('validation_fingerprint'),
            'validated_at': item.get('validated_at'),
            # 「已经提交」也是**事实**而不是状态（A3 把 submitted 那一档状态删了）：
            # 提交时刻留档，之后任何一次改动都会把它清空 —— 见 services/ontology_drafts.pending_phase()。
            'submitted_at': item.get('submitted_at'),
            'published_ontology_id': item.get('published_ontology_id'),
            'created_at': item.get('created_at') or now,
            'updated_at': item.get('updated_at') or now,
        }
        _required_text(draft, 'id')
        with self.repo._transaction():
            self.repo.get_project(project_id)
            self._validate_ontology_reference(
                project_id, draft['base_ontology_id'], 'base_ontology_id')
            self._validate_ontology_reference(
                project_id, draft['published_ontology_id'], 'published_ontology_id')
            self._db.execute(
                '''INSERT INTO ontology_drafts
                   (id,project_id,base_ontology_id,source_kind,status,revision,title,
                    summary,source_context,validation_report,validation_fingerprint,
                    validated_at,submitted_at,published_ontology_id,
                    created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (draft['id'], project_id, draft['base_ontology_id'], source_kind,
                 status, revision, title, summary, _canonical_json(source_context),
                 (_canonical_json(validation_report)
                  if validation_report is not None else None),
                 draft['validation_fingerprint'], draft['validated_at'],
                 draft['submitted_at'],
                 draft['published_ontology_id'],
                 draft['created_at'], draft['updated_at']))
        return self.get(project_id, draft['id'])

    def get(self, project_id, draft_id):
        self.repo.get_project(project_id)
        with self._lock:
            row = self._db.execute(
                'SELECT * FROM ontology_drafts WHERE project_id=? AND id=?',
                (project_id, draft_id)).fetchone()
        if row is None:
            raise KeyError(draft_id)
        return self._draft(row)

    def list(self, project_id, status=None):
        self.repo.get_project(project_id)
        if status is not None and status not in DRAFT_STATUSES:
            raise ValueError('不支持的本体草案状态')
        sql = 'SELECT * FROM ontology_drafts WHERE project_id=?'
        values = [project_id]
        if status is not None:
            sql += ' AND status=?'
            values.append(status)
        sql += ' ORDER BY created_at,id'
        with self._lock:
            return [self._draft(row) for row in self._db.execute(sql, values).fetchall()]

    def stage_inputs(self, project_id, draft_id):
        """Count draft states and read only the selected draft's gate inputs."""
        self.repo.get_project(project_id)
        with self._lock:
            row = dict(self._db.execute(
                '''SELECT counts.*, selected.id, selected.status, selected.revision,
                          selected.submitted_at, selected.base_ontology_id,
                          selected.source_kind, selected.source_context
                   FROM (
                       SELECT count(*) AS draft_count,
                              count(*) FILTER (WHERE status='pending') AS open_draft_count
                       FROM ontology_drafts WHERE project_id=?
                   ) AS counts
                   LEFT JOIN ontology_drafts AS selected
                       ON selected.project_id=? AND selected.id=?''',
                (project_id, project_id, draft_id)).fetchone())
        draft_count = row.pop('draft_count')
        open_draft_count = row.pop('open_draft_count')
        selected = None
        if row['id'] is not None:
            row['source_context'] = json.loads(row['source_context'])
            selected = row
        return draft_count, open_draft_count, selected

    def append_operations(self, project_id, draft_id, operations, *, summary=False):
        """Persist complete operations, with an optional return value for intake receipts."""
        if not isinstance(operations, (list, tuple)):
            raise ValueError('本体操作必须是列表')
        returning = 'id,target_iri,action' if summary else '*'
        decode = dict if summary else self._operation
        saved = []
        with self.repo._transaction():
            self.get(project_id, draft_id)
            prepared = []
            for proposed in operations:
                if not isinstance(proposed, dict):
                    raise ValueError('本体操作必须是对象')
                operation_id = proposed.get('id') or str(uuid4())
                supersedes = proposed.get('supersedes_operation_id')
                _required_text({'id': operation_id}, 'id')
                if supersedes == operation_id:
                    raise ValueError('本体操作不能替代自身')
                prepared.append((
                    operation_id, project_id, draft_id,
                    _required_text(proposed, 'action'), _required_text(proposed, 'target_iri'),
                    _canonical_json(proposed.get('before')), _canonical_json(proposed.get('after')),
                    _canonical_json(proposed.get('evidence', proposed.get('evidence_refs', []))),
                    _canonical_json(proposed.get('impact', {})),
                    _canonical_json(proposed.get('validation', {})),
                    _required_text(proposed, 'risk'), _required_text(proposed, 'fingerprint'),
                    proposed.get('reason'), supersedes, proposed.get('created_at') or utc_now(),
                ))
            batch_size = 500
            for offset in range(0, len(prepared), batch_size):
                batch = prepared[offset:offset + batch_size]
                placeholders = ','.join('(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)' for _ in batch)
                rows = self._db.execute(
                    f'''INSERT INTO ontology_operations
                       (id,project_id,draft_id,action,target_iri,before_json,after_json,
                        evidence_json,impact_json,validation_json,risk,fingerprint,reason,
                        supersedes_operation_id,created_at)
                       VALUES {placeholders} RETURNING {returning}''',
                    [value for operation in batch for value in operation]).fetchall()
                by_id = {row['id']: decode(row) for row in rows}
                saved.extend(by_id[operation_id] for operation_id, *_ in batch)
        return saved

    def compare_and_set(self, project_id, draft_id, expected_revision, changes):
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError('expected_revision 必须为正整数')
        if not isinstance(changes, dict):
            raise ValueError('本体草案更新必须是对象')
        allowed = {
            'base_ontology_id', 'source_kind', 'status', 'title', 'summary',
            'source_context', 'validation_report', 'validation_fingerprint',
            'published_ontology_id', 'validated_at',
            'submitted_at',
        }
        unknown = set(changes) - allowed
        if unknown:
            raise ValueError(f'不支持的本体草案更新字段：{sorted(unknown)}')
        if 'source_kind' in changes and changes['source_kind'] not in SOURCE_KINDS:
            raise ValueError('不支持的本体草案来源')
        if 'status' in changes and changes['status'] not in DRAFT_STATUSES:
            raise ValueError('不支持的本体草案状态')
        if 'title' in changes:
            _required_text(changes, 'title')
        if 'summary' in changes and not isinstance(changes['summary'], str):
            raise ValueError('本体草案摘要必须是字符串')
        if ('source_context' in changes
                and not isinstance(changes['source_context'], dict)):
            raise ValueError('本体草案来源上下文必须是对象')
        encoded = dict(changes)
        for key in self._DRAFT_JSON & set(encoded):
            value = encoded[key]
            encoded[key] = _canonical_json(value) if value is not None else None
        assignments = [f'{key}=?' for key in encoded]
        assignments.extend(('revision=revision+1', 'updated_at=?'))
        values = [*encoded.values(), utc_now(), project_id, draft_id, expected_revision]
        with self.repo._transaction():
            for field in ('base_ontology_id', 'published_ontology_id'):
                if field in changes:
                    self._validate_ontology_reference(
                        project_id, changes[field], field)
            cursor = self._db.execute(
                f'''UPDATE ontology_drafts SET {','.join(assignments)}
                    WHERE project_id=? AND id=? AND revision=?''', values)
            if cursor.rowcount != 1:
                exists = self._db.execute(
                    'SELECT 1 FROM ontology_drafts WHERE project_id=? AND id=?',
                    (project_id, draft_id)).fetchone()
                if exists is None:
                    raise KeyError(draft_id)
                raise OntologyDraftConflict(draft_id, expected_revision)
            row = self._db.execute(
                'SELECT * FROM ontology_drafts WHERE project_id=? AND id=?',
                (project_id, draft_id)).fetchone()
        return self._draft(row)

    def append_decisions(self, project_id, draft_id, decisions):
        """Append one review request in order, retaining each immutable decision."""
        if not isinstance(decisions, (list, tuple)):
            raise ValueError('本体审核决定必须是列表')
        with self.repo._transaction():
            self.get(project_id, draft_id)
            batch_time = utc_now()
            prepared = []
            for proposed in decisions:
                if not isinstance(proposed, dict):
                    raise ValueError('本体审核决定必须是对象')
                action = proposed.get('action')
                if action not in DECISION_ACTIONS:
                    raise ValueError('不支持的本体审核决定')
                decision = {
                    'id': proposed.get('id') or str(uuid4()),
                    'operation_id': _required_text(proposed, 'operation_id'),
                    'operation_fingerprint': _required_text(
                        proposed, 'operation_fingerprint'),
                    'action': action,
                    'reason': proposed.get('reason'),
                    'actor': _required_text(proposed, 'actor'),
                    'supersedes_decision_id': proposed.get('supersedes_decision_id'),
                    'created_at': str(proposed.get('created_at') or batch_time),
                }
                _required_text(decision, 'id')
                if decision['supersedes_decision_id'] == decision['id']:
                    raise ValueError('本体审核决定不能替代自身')
                prepared.append(decision)
            if not prepared:
                return []
            rows = self._db.execute(
                '''INSERT INTO ontology_review_decisions
                   (id,project_id,draft_id,operation_id,operation_fingerprint,
                    action,reason,actor,supersedes_decision_id,created_at)
                   SELECT item->>'id', ?, ?, item->>'operation_id', item->>'operation_fingerprint',
                          item->>'action', item->>'reason', item->>'actor',
                          item->>'supersedes_decision_id', (item->>'created_at')::timestamptz
                   FROM jsonb_array_elements(?::jsonb) WITH ORDINALITY AS batch(item, ordinal)
                   ORDER BY batch.ordinal
                   RETURNING *''',
                (project_id, draft_id, _canonical_json(prepared))).fetchall()
        saved = {row['id']: self._decision(row) for row in rows}
        return [saved[decision['id']] for decision in prepared]

    def effective_operations(self, project_id, draft_id, *, with_evidence=True):
        """当前有效操作；校验/指纹类消费方可关闭 evidence 大列读取。"""
        self.get(project_id, draft_id)
        columns = 'operation.*'
        if not with_evidence:
            # 发布复核与绑定校验只用 id/action/fingerprint/target_iri 等字段。
            # evidence_json 往往内嵌数十条证据，是草案里最大的列；为校验读回
            # 整个 evidence 纯属浪费。
            columns = ('operation.id,operation.project_id,operation.draft_id,'
                       'operation.action,operation.target_iri,'
                       'operation.before_json,operation.after_json,'
                       'operation.impact_json,operation.validation_json,'
                       'operation.risk,operation.fingerprint,operation.reason,'
                       'operation.supersedes_operation_id,operation.created_at,'
                       'operation.seq')
        with self._lock:
            rows = self._db.execute(
                f'''SELECT {columns} FROM ontology_operations AS operation
                   WHERE operation.project_id=? AND operation.draft_id=?
                     AND {_EFFECTIVE_OPERATION}
                   ORDER BY operation.created_at,operation.seq''',
                (project_id, draft_id)).fetchall()
        return [self._operation(row, with_evidence=with_evidence) for row in rows]

    def effective_decisions(self, project_id, draft_id):
        self.get(project_id, draft_id)
        with self._lock:
            rows = self._db.execute(
                f'''SELECT decision.* FROM ontology_review_decisions AS decision
                   WHERE decision.project_id=? AND decision.draft_id=?
                     AND {_EFFECTIVE_DECISION}
                   ORDER BY decision.created_at,decision.seq''',
                (project_id, draft_id)).fetchall()
        return [self._decision(row) for row in rows]

    def approved_operation_signatures(self, project_id, draft_id):
        """Project approved operation and decision identities for an already loaded draft."""
        with self._lock:
            rows = self._db.execute(
                f'''WITH current_decisions AS (
                       SELECT DISTINCT ON (decision.operation_id)
                              decision.operation_id,decision.id,decision.action,
                              decision.operation_fingerprint
                       FROM ontology_review_decisions AS decision
                       WHERE decision.project_id=? AND decision.draft_id=?
                         AND {_EFFECTIVE_DECISION}
                       ORDER BY decision.operation_id,decision.created_at DESC,decision.seq DESC
                   )
                   SELECT operation.id,operation.fingerprint,operation.validation_json,
                          decision.id AS decision_id
                   FROM ontology_operations AS operation
                   LEFT JOIN current_decisions AS decision
                     ON decision.operation_id=operation.id AND decision.action='approve'
                    AND decision.operation_fingerprint=operation.fingerprint
                   WHERE operation.project_id=? AND operation.draft_id=?
                     AND operation.action<>'withdraw_operation'
                     AND {_EFFECTIVE_OPERATION}
                   ORDER BY operation.created_at,operation.seq''',
                (project_id, draft_id, project_id, draft_id)).fetchall()
        return [(row['id'], row['fingerprint'], row['decision_id']) for row in rows
                if not (json.loads(row['validation_json']) or {}).get('withdrawn')
                and row['decision_id'] is not None]

    def history(self, project_id, draft_id, *, with_evidence=True):
        """Read one draft's full audit chains in their original append order.

        Superseded operations and decisions remain necessary for logical ordering
        and current-decision projection; do not replace these with effective rows.

        ``with_evidence=False`` omits the evidence column. A large intake draft
        can carry tens of MB of per-operation evidence; only a display path that
        also skips fingerprint verification may request this light form.
        """
        self.repo.get_project(project_id)
        columns = ('*' if with_evidence else
                   'id, project_id, draft_id, action, target_iri, '
                   'before_json, after_json, impact_json, validation_json, '
                   'risk, fingerprint, reason, supersedes_operation_id, '
                   'created_at, seq')
        with self._lock:
            exists = self._db.execute(
                'SELECT 1 FROM ontology_drafts WHERE project_id=? AND id=?',
                (project_id, draft_id)).fetchone()
            if exists is None:
                raise KeyError(draft_id)
            operations = self._db.execute(
                f'''SELECT {columns} FROM ontology_operations
                    WHERE project_id=? AND draft_id=? ORDER BY seq''',
                (project_id, draft_id)).fetchall()
            decisions = self._db.execute(
                '''SELECT * FROM ontology_review_decisions
                   WHERE project_id=? AND draft_id=? ORDER BY seq''',
                (project_id, draft_id)).fetchall()
        return ([self._operation(row, with_evidence) for row in operations],
                [self._decision(row) for row in decisions])

    def operation_evidence(self, project_id, draft_id, operation_ids):
        """Load evidence for selected operations in an already-read draft."""
        with self._lock:
            rows = self._db.execute(
                '''SELECT id, evidence_json FROM ontology_operations
                   WHERE project_id=? AND draft_id=? AND id=ANY(?::text[])''',
                (project_id, draft_id, list(operation_ids))).fetchall()
        return {row['id']: json.loads(row['evidence_json']) for row in rows}

    def export(self, project_id):
        self.repo.get_project(project_id)
        with self._lock:
            drafts = [self._draft(row) for row in self._db.execute(
                '''SELECT * FROM ontology_drafts
                   WHERE project_id=? ORDER BY seq''',
                (project_id,)).fetchall()]
            operations = [self._operation(row) for row in self._db.execute(
                '''SELECT * FROM ontology_operations
                   WHERE project_id=? ORDER BY seq''',
                (project_id,)).fetchall()]
            decisions = [self._decision(row) for row in self._db.execute(
                '''SELECT * FROM ontology_review_decisions
                   WHERE project_id=? ORDER BY seq''',
                (project_id,)).fetchall()]
            requests = [self._publish_request(row) for row in self._db.execute(
                '''SELECT * FROM ontology_publish_requests
                   WHERE project_id=? ORDER BY created_at,id''',
                (project_id,)).fetchall()]
        return {'drafts': drafts, 'operations': operations, 'decisions': decisions,
                'publish_requests': requests}

    def _restore(self, project_id, history):
        for draft in history['drafts']:
            self.create(project_id, draft)
        for operation in _dependency_order(
                history['operations'], 'supersedes_operation_id', '本体操作'):
            self.append_operations(project_id, operation['draft_id'], [operation])
        for decision in _dependency_order(
                history['decisions'], 'supersedes_decision_id', '本体审核决定'):
            self.append_decisions(project_id, decision['draft_id'], [decision])
        for request in history['publish_requests']:
            self._db.execute(
                '''INSERT INTO ontology_publish_requests
                   (id,project_id,draft_id,idempotency_key,request_hash,
                    result_ontology_id,created_at,completed_at)
                   VALUES (?,?,?,?,?,?,?,?)''',
                (request['id'], project_id, request['draft_id'],
                 request['idempotency_key'], request['request_hash'],
                 request.get('result_ontology_id'), request['created_at'],
                 request.get('completed_at')))

    def delete_counts(self, project_id):
        with self.repo._transaction():
            with self.repo._allow_ontology_history_delete():
                counts = {}
                for table in (
                        'ontology_publish_requests', 'ontology_review_decisions',
                        'ontology_operations', 'ontology_drafts'):
                    counts[table] = self._db.execute(
                        f'DELETE FROM {table} WHERE project_id=?',
                        (project_id,)).rowcount
                return counts
