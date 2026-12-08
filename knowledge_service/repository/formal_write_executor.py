"""Mechanical executor for service-prepared formal-write action plans."""
# 服务层先决定要做哪些事实变更，这里在仓储事务中依计划执行写入和关联更新。
from __future__ import annotations

from itertools import groupby
import json
from uuid import uuid4

from ..core.time import utc_now
from ..domain.formal_facts import PUBLICATION_RELEASE
from ..domain.entity_identity import OperationContextStale


class FormalWriteExecutor:
    """Execute explicit actions without making domain-policy decisions."""

    def __init__(self, repository):
        self.repository = repository
        self.tokens = {}

    def _record_for_ref(self, project_id, ref):
        if set(ref) == {'token'}:
            try:
                return self.tokens[ref['token']]
            except KeyError as exc:
                raise ValueError('正式写入计划引用了未知记录令牌') from exc
        if set(ref) == {'version_id'}:
            row = self.repository._db.execute(
                '''SELECT * FROM record_versions
                   WHERE project_id=? AND version_id=?''',
                (project_id, ref['version_id'])).fetchone()
            if row is None:
                raise ValueError('正式写入计划引用的记录版本不存在')
            return self.repository._record(row)
        raise ValueError('正式写入计划记录引用无效')

    def _version_for_ref(self, project_id, ref):
        return self._record_for_ref(project_id, ref)['version_id']

    def _map_accepted_assertion(self, project_id, assertion, record_version_id,
                                *, replay=False):
        events = self.repository._db.execute(
            '''SELECT id,to_status,canonical_record_id FROM assertion_events
               WHERE project_id=? AND assertion_id=? AND decision_version=?''',
            (project_id, assertion['id'], assertion['decision_version'])).fetchall()
        if (len(events) != 1 or events[0]['to_status'] != 'accepted'
                or events[0]['canonical_record_id']
                != assertion['canonical_record_id']):
            raise ValueError('断言接受事件与规范决策冲突')
        event_id = events[0]['id']
        existing = self.repository._db.execute(
            '''SELECT record_id,record_version_id
               FROM record_version_assertions
               WHERE project_id=? AND assertion_id=? AND assertion_event_id=?''',
            (project_id, assertion['id'], event_id)).fetchall()
        if replay and not existing:
            raise ValueError('断言重放冲突：历史接受事件缺少精确版本支撑映射')
        if any(row['record_id'] != assertion['canonical_record_id']
               or row['record_version_id'] != record_version_id
               for row in existing):
            raise ValueError('断言重放与其版本支撑映射冲突')
        self.repository._insert_record_version_assertion(
            project_id, assertion['canonical_record_id'], record_version_id,
            assertion['id'], event_id, created_at=None if replay else self.operation_time)

    def _execute_assertion_accept(self, project_id, action):
        mode = action['mode']
        if mode not in {'create', 'pending', 'replay'}:
            raise ValueError('正式写入计划断言接受模式无效')
        if mode == 'create':
            created = self.repository._create_assertion(
                project_id, action['assertion'], recorded_at=self.operation_time,
                initial_acceptance=(action['canonical_record_id'], action['reason'], action['actor']))
        else:
            created = self.repository._create_assertion(
                project_id, action['assertion'], recorded_at=self.operation_time)
        if mode == 'pending':
            expected = action['resulting_version'] - 1
            if (created['status'] != 'pending'
                    or created['decision_version'] != expected):
                raise ValueError('版本冲突：断言已变更')
            created = self.repository._transition_assertion(
                project_id, created['id'], expected, 'accepted',
                action['reason'], action['actor'],
                action['canonical_record_id'], recorded_at=self.operation_time)
        if (created['status'] != 'accepted'
                or created['canonical_record_id'] != action['canonical_record_id']
                or created['decision_version'] != action['resulting_version']):
            raise ValueError('断言接受与其规范决策冲突')
        self._map_accepted_assertion(
            project_id, created,
            self._version_for_ref(project_id, action['record_ref']),
            replay=mode == 'replay')
        return created

    @staticmethod
    def _grouped_actions(plan):
        document_only = (plan.get('document_completion') and plan['actions']
                         and plan['actions'][0]['record'].get('metadata', {}).get('extraction_mode') == 'documents')
        if plan['operation'] != 'adopt_discovery' and not document_only:
            yield from ((None, action) for action in plan['actions'])
            return

        def group(action):
            new_record = (action.get('kind') == 'record_put' and type(action.get('expected_version')) is int
                          and action['expected_version'] == 0 and 'manual_actor' not in action)
            if document_only:
                if new_record and action['record']['kind'] == 'chunk':
                    return 'document_chunk_batch'
                return None
            if action.get('kind') == 'assertion_accept' and action.get('mode') == 'pending':
                return 'adopt_pending_batch'
            if action.get('kind') == 'fact_key_insert':
                return 'adopt_record_batch'
            if new_record and action['record'].get('kind') in {'entity', 'relation', 'attribute'}:
                return 'adopt_record_batch'
            return None

        for kind, actions in groupby(plan['actions'], group):
            if kind is None:
                yield from ((None, action) for action in actions)
                continue
            batch = list(actions)
            if len(batch) == 1:
                yield None, batch[0]
            else:
                yield kind, batch

    def _execute_new_adoption_records(self, project_id, actions, operation_context, publication_id):
        record_actions = [action for action in actions if action['kind'] == 'record_put']
        key_actions = [action for action in actions if action['kind'] == 'fact_key_insert']
        # New keys only reference the project at insertion time. No action in
        # this group reads a key or a record written by another action.
        for offset in range(0, len(key_actions), 500):
            batch = key_actions[offset:offset + 500]
            values = ','.join('(?,?,?,?,NULL)' for _ in batch)
            self.repository._db.execute(
                f'''INSERT INTO fact_keys
                    (project_id,fact_key,canonical_record_id,created_at,retired_at)
                    VALUES {values}''',
                [value for action in batch for value in
                 (project_id, action['fact_key'], action['record_id'], utc_now())])
        records = [self._bind_publication(action['record'], publication_id) for action in record_actions]
        saved = self.repository._put_new_formal_records(project_id, records, operation_context)
        for action, record in zip(record_actions, saved, strict=True):
            self.tokens[action['token']] = record
        return saved

    def _execute_new_document_chunks(self, project_id, actions, operation_context):
        # The document revision is already visible inside this transaction.
        # Preserve chunk order for the result refs and generation outbox.
        for offset in range(0, len(actions), 128):
            batch = actions[offset:offset + 128]
            saved = self.repository._put_new_formal_records(
                project_id, [action['record'] for action in batch], operation_context)
            events = []
            for action, record in zip(batch, saved, strict=True):
                self.tokens[action['token']] = record
                if not any(record['metadata'].get(key) for key in ('_deleted', '_audit')):
                    events.append(('upsert', record['version_id'], record))
            if events:
                self.repository.projections._enqueue_batch(project_id, events)
            yield from saved

    @staticmethod
    def _bind_publication(record, publication_id):
        if record.get('ontology_id') != PUBLICATION_RELEASE:
            return record
        if publication_id is None:
            raise ValueError('待发布本体只能在发布事务中绑定')
        return {**record, 'ontology_id': publication_id}

    def _execute_pending_adoptions(self, project_id, actions):
        """Accept existing assertions and append their exact provenance atomically."""
        assertion_store = self.repository._assertions
        proposed = [assertion_store._validate_assertion(action['assertion']) for action in actions]
        ids = [item['id'] for item in proposed]
        if len(ids) != len(set(ids)):
            raise ValueError('正式写入计划的断言必须唯一')
        current = assertion_store.get_many(project_id, ids)
        updates = []
        for item, action in zip(proposed, actions, strict=True):
            old = current.get(item['id'])
            expected = action['resulting_version'] - 1
            if (old is None or old['status'] != 'pending' or old['decision_version'] != expected):
                raise ValueError('版本冲突：断言已变更')
            if assertion_store._origin(old) != assertion_store._origin(item):
                raise ValueError('断言出现 ID 冲突')
            canonical, reason, actor = (action['canonical_record_id'], action['reason'], action['actor'])
            if not all(isinstance(value, str) and value.strip() for value in (canonical, reason, actor)):
                raise ValueError('断言接受需要规范记录、原因与操作者')
            record = self._record_for_ref(project_id, action['record_ref'])
            if record['id'] != canonical:
                raise ValueError('断言接受与其规范决策冲突')
            updates.append({'id': item['id'], 'expected': expected, 'record_id': canonical,
                            'version_id': record['version_id'], 'reason': reason.strip(),
                            'actor': actor.strip(), 'event_id': str(uuid4())})

        db = self.repository._db
        accepted = {}
        for offset in range(0, len(updates), 500):
            batch = updates[offset:offset + 500]
            encoded = json.dumps(batch, ensure_ascii=False)
            rows = db.execute(
                '''UPDATE assertions AS a
                   SET status='accepted',canonical_record_id=i.record_id,decision_reason=i.reason,
                       decision_version=i.expected+1,decided_at=?,actor=i.actor
                   FROM jsonb_to_recordset(?::jsonb) AS i(
                       id text, expected bigint, record_id text, reason text, actor text)
                   WHERE a.project_id=? AND a.id=i.id
                     AND a.status='pending' AND a.decision_version=i.expected
                   RETURNING a.*''', (self.operation_time, encoded, project_id)).fetchall()
            if len(rows) != len(batch):
                raise ValueError('版本冲突：断言已变更')
            accepted.update((row['id'], assertion_store._assertion(row)) for row in rows)
            db.execute(
                '''INSERT INTO assertion_events
                       (id,assertion_id,project_id,from_status,to_status,decision_version,
                        reason,actor,canonical_record_id,created_at)
                   SELECT event_id,id,?,'pending','accepted',expected+1,reason,actor,record_id,?
                   FROM jsonb_to_recordset(?::jsonb) AS i(
                       event_id text, id text, expected bigint, reason text, actor text, record_id text)
                ''', (project_id, self.operation_time, encoded))
            db.execute(
                '''INSERT INTO record_version_assertions
                       (project_id,record_id,record_version_id,assertion_id,assertion_event_id,created_at)
                   SELECT ?,record_id,version_id,id,event_id,?
                   FROM jsonb_to_recordset(?::jsonb) AS i(
                       record_id text, version_id text, id text, event_id text)
                ''', (project_id, self.operation_time, encoded))
        return [accepted[id] for id in ids]

    def _execute_assertion_transition(self, project_id, action):
        updated = self.repository._transition_assertion(
            project_id, action['id'], action['expected_version'],
            action['status'], action['reason'], action['actor'],
            action.get('canonical_record_id'), recorded_at=self.operation_time)
        if updated['status'] == 'accepted':
            self._map_accepted_assertion(
                project_id, updated,
                self._version_for_ref(project_id, action['record_ref']))
        return updated

    def _execute_assertion_move(self, project_id, action):
        row = self.repository._db.execute(
            'SELECT * FROM assertions WHERE project_id=? AND id=?',
            (project_id, action['id'])).fetchone()
        if (row is None
                or row['canonical_record_id'] != action['canonical_before']
                or row['status'] != action['status_before']
                or row['decision_version'] != action['expected_version']):
            raise ValueError('版本冲突：合并后断言已变更')
        new_version = action['expected_version'] + 1
        now = self.operation_time
        cursor = self.repository._db.execute(
            '''UPDATE assertions
               SET status=?,canonical_record_id=?,decision_version=?,
                   decision_reason=?,actor=?,decided_at=?
               WHERE project_id=? AND id=? AND decision_version=?''',
            (action['status_after'], action['canonical_after'], new_version,
             action['reason'], action['actor'],
             None if action['status_after'] == 'pending' else now,
             project_id, action['id'], action['expected_version']))
        if cursor.rowcount != 1:
            raise ValueError('版本冲突：合并后断言已变更')
        self.repository._db.execute(
            '''INSERT INTO assertion_events
               (id,assertion_id,project_id,from_status,to_status,decision_version,
                reason,actor,canonical_record_id,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)''',
            (str(uuid4()), action['id'], project_id, action['status_before'],
             action['status_after'], new_version, action['reason'],
             action['actor'], action['canonical_after'], now))
        if action['status_after'] == 'accepted':
            self._map_accepted_assertion(project_id, {
                'id': action['id'], 'decision_version': new_version,
                'canonical_record_id': action['canonical_after'],
            }, self._version_for_ref(project_id, action['record_ref']))

    def _execute_fact_key(self, project_id, action):
        kind = action['kind']
        if kind == 'fact_key_insert':
            self.repository._db.execute(
                '''INSERT INTO fact_keys
                   (project_id,fact_key,canonical_record_id,created_at,retired_at)
                   VALUES (?,?,?,?,NULL)''',
                (project_id, action['fact_key'], action['record_id'], utc_now()))
            return
        if kind == 'fact_key_retire':
            cursor = self.repository._db.execute(
                '''UPDATE fact_keys SET retired_at=?
                   WHERE project_id=? AND fact_key=? AND canonical_record_id=?
                     AND retired_at IS NULL''',
                (utc_now(), project_id, action['fact_key'], action['record_id']))
            if cursor.rowcount != 1:
                raise ValueError('版本冲突：事实键已变更')
            return
        cursor = self.repository._db.execute(
            '''UPDATE fact_keys SET canonical_record_id=?
               WHERE project_id=? AND fact_key=? AND canonical_record_id=?
                 AND retired_at IS NULL''',
            (action['to_record_id'], project_id, action['fact_key'],
             action['from_record_id']))
        if cursor.rowcount != 1:
            raise ValueError('版本冲突：事实键已变更')

    def _execute_merge_ledger(self, project_id, action):
        after_state = [
            {key: value for key, value in self._record_for_ref(project_id, ref).items()
             if key != 'embedding'}
            for ref in action['after_state_refs']]
        self.repository._db.execute(
            '''INSERT INTO merge_operations
               (id,project_id,operation,status,redirects,assertion_moves,
                before_state,after_state,expected_versions,reversal_of,created_at)
               VALUES (?,?,?,'applied',?,?,?,?,?,?,?)''',
            (action['id'], project_id, action['operation'],
             json.dumps(action['redirects'], ensure_ascii=False, sort_keys=True),
             json.dumps(action['assertion_moves'], ensure_ascii=False,
                        sort_keys=True),
             json.dumps(action['before_state'], ensure_ascii=False, sort_keys=True),
             json.dumps(after_state, ensure_ascii=False, sort_keys=True),
             json.dumps(action['expected_versions'], ensure_ascii=False,
                        sort_keys=True),
             action.get('reversal_of'), utc_now()))

    def execute(self, plan, operation_context, *, publication_id=None):
        project_id = plan['project_id']
        self.operation_time = operation_context.recorded_at
        decision_ids = sorted(set(plan.get('identity_support_assertion_ids',[])) | {
            (action['id'] if action['kind'] in {'assertion_move','assertion_transition'}
             else action['assertion']['id'])
            for action in plan['actions']
            if action['kind'] in {'assertion_move','assertion_transition'}
            or (action['kind']=='assertion_accept' and action['mode']!='replay')})
        # Runs after the repository dependency/table locks and before any action.
        # A long extraction may hold an older immutable operation context while
        # a reviewer makes a newer assertion-only decision on the same record.
        for offset in range(0,len(decision_ids),1000):
            latest = self.repository._db.execute('''SELECT max(created_at) FROM assertion_events
                WHERE project_id=? AND assertion_id=ANY(?::text[])''',
                (project_id,decision_ids[offset:offset+1000])).fetchone()[0]
            if latest is not None and latest>self.operation_time:
                raise OperationContextStale('操作时间已早于新的断言决定；请重新发起抽取/写入以取得新的操作上下文')
        assertion_results = []
        context_records = set()
        unprojected_versions = set()
        entity_writes={action['record']['id'] for action in plan['actions']
                       if action['kind']=='record_put' and action['record'].get('kind')=='entity'}
        for batch_kind, action in self._grouped_actions(plan):
            if batch_kind == 'document_chunk_batch':
                context_records.update(row['id'] for row in self._execute_new_document_chunks(
                    project_id, action, operation_context))
                continue
            if batch_kind == 'adopt_record_batch':
                stored = self._execute_new_adoption_records(
                    project_id, action, operation_context, publication_id)
                for saved in stored:
                    unprojected_versions.add(saved['version_id'])
                    context_records.add(saved['id'])
                continue
            if batch_kind == 'adopt_pending_batch':
                updates = self._execute_pending_adoptions(project_id, action)
                for decision, updated in zip(action, updates, strict=True):
                    context_records.add(updated['canonical_record_id'])
                    if decision['result']:
                        assertion_results.append(updated)
                continue
            kind = action.get('kind')
            if kind == 'source_identity_projection_gate':
                from ..domain.entity_identity import require_projection_ready
                require_projection_ready(self.repository, project_id)
            elif kind == 'identity_key_release':
                ids=action['record_ids']
                if not isinstance(ids,list) or set(ids)!=entity_writes:
                    raise ValueError('身份键释放只能覆盖本次事务正式重写的实体')
                for offset in range(0,len(ids),1000):
                    self.repository._db.execute('''DELETE FROM entity_identity_keys
                        WHERE project_id=? AND record_id=ANY(?::text[])''',
                        (project_id,ids[offset:offset+1000]))
            elif kind == 'record_put':
                record = self._bind_publication(action['record'], publication_id)
                defer_new_projection = record['kind'] in {'entity', 'relation', 'attribute'}
                saved = self.repository._put(
                    project_id, record, action['expected_version'],
                    operation=operation_context, defer_new_projection=defer_new_projection,
                    **({'manual_actor': action['manual_actor']}
                                                    if 'manual_actor' in action else {}))
                if defer_new_projection:
                    unprojected_versions.add(saved['version_id'])
                self.tokens[action['token']] = saved
                context_records.add(saved['id'])
            elif kind in {
                    'fact_key_insert', 'fact_key_retire', 'fact_key_retarget'}:
                self._execute_fact_key(project_id, action)
            elif kind == 'assertion_accept':
                updated = self._execute_assertion_accept(project_id, action)
                if action['mode'] != 'replay':
                    context_records.add(action['canonical_record_id'])
                if action['result']:
                    assertion_results.append(updated)
            elif kind == 'assertion_create':
                created = self.repository._create_assertion(
                    project_id, action['assertion'], recorded_at=self.operation_time)
                if action['result']:
                    assertion_results.append(created)
            elif kind == 'assertion_transition':
                updated = self._execute_assertion_transition(project_id, action)
                if updated.get('canonical_record_id'):
                    context_records.add(updated['canonical_record_id'])
                if action.get('canonical_record_id'):
                    context_records.add(action['canonical_record_id'])
                if action['result']:
                    assertion_results.append(updated)
            elif kind == 'assertion_move':
                self._execute_assertion_move(project_id, action)
                context_records.update(value for value in (
                    action['canonical_before'], action['canonical_after']) if value)
            elif kind == 'resolution_review_create':
                self.repository._create_resolution_review(
                    project_id, action['review'])
            elif kind == 'resolution_review_decide':
                self.repository._decide_resolution_review(
                    project_id, action['id'], action['expected_version'],
                    action['decision'], action['reason'], action['actor'])
            elif kind == 'merge_ledger':
                self._execute_merge_ledger(project_id, action)
            elif kind in {'conflict_set_create','conflict_set_resolve','conflict_sets_reverse'}:
                from .attribute_conflicts import execute_conflict_action
                execute_conflict_action(self,project_id,action)
            else:
                raise ValueError(f'正式写入计划包含未知动作：{kind!r}')
        if context_records:
            self.repository.projections.enqueue_source_context_changes(
                project_id, sorted(context_records), unprojected_versions=unprojected_versions)
        records = [
            self._record_for_ref(project_id, ref) for ref in plan['result_refs']]
        if ([row['id'] for row in assertion_results]
                != plan['assertion_result_ids']):
            raise ValueError('正式写入计划断言结果清单无效')
        return {
            'accepted_records': records,
            'assertion_updates': assertion_results,
            'review_items': plan['review_items'],
            'ontology_proposals': [],
            'diagnostics': {
                'operation': plan['operation'], 'record_count': len(records),
                'assertion_count': len(assertion_results),
            },
        }
