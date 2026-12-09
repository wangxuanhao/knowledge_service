"""Durable, owner-bound complete graph manifests over authoritative scoped reads."""
from __future__ import annotations

import base64
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import secrets
from functools import wraps
from uuid import uuid4

from ..core.time import utc_now
from ..repository.scoped_reads import ScopedReads, uses_fact_scope


def _independent_read(operation):
    @wraps(operation)
    def read(self, *args, **kwargs):
        factory = getattr(self.repo, 'independent_read_view', None)
        with factory() if factory is not None else nullcontext(self.repo) as repository:
            sessions = self if repository is self.repo else GraphSessions(repository)
            return operation(sessions, *args, **kwargs)
    return read


class GraphSessionChanged(ValueError):
    """The project's committed knowledge differs from the session snapshot."""


class GraphSessions:
    """A manifest fixes scope and data; every page rechecks current eligibility.

    No database transaction is kept open across HTTP requests. A project change
    invalidates the manifest, so a withdrawal cannot leak through an old cursor.
    """
    def __init__(self, repository):
        self.repo = repository
        self.reads = ScopedReads(repository)

    def _read_snapshot(self, scope):
        return self.repo.read_snapshot(disable_jit=uses_fact_scope(scope))

    def create(self, project, scope, *, actor_id=None, ttl_seconds=3600, include_total=True,
               first_page_limit=None):
        if first_page_limit is not None and (type(first_page_limit) is not int or not 1 <= first_page_limit <= 500):
            raise ValueError('图谱首批上限必须在 1 到 500 之间')
        scope = json.loads(json.dumps(scope, ensure_ascii=False, allow_nan=False))
        # 会话覆盖实体和关系两种分页，创建时按两类分别统计。记录种类交给每一页的 kind 决定，其他筛选仍固定在这次会话内。
        scope.pop('kinds', None)
        session = {
            'id': str(uuid4()), 'project_id': project, 'scope': scope,
            'entity_count': None, 'relation_count': None, 'layout_version': 'stable-id-v1',
            'owner_id': actor_id, 'cursor_secret': secrets.token_hex(32),
        }
        first_page = self._prepare(session, include_total=include_total, first_page_limit=first_page_limit)
        session['created_at'] = utc_now()
        session['expires_at'] = (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).isoformat()
        self.repo.save_artifact('graph-session', session)
        result = self._public(session)
        if first_page is not None:
            result['first_page'] = first_page
        return result

    @_independent_read
    def _prepare(self, session, *, include_total, first_page_limit):
        project, scope = session['project_id'], session['scope']
        # Read the first batch before releasing the manifest snapshot so an
        # ingestion commit cannot invalidate a separate first-page request.
        with self._read_snapshot(scope):
            self.repo.get_project(project)
            session['watermark'] = self.repo.projections.project_watermark(project)
            if include_total:
                session['entity_count'] = self.reads.count(project, scope, kinds=['entity'])
                session['relation_count'] = self.reads.count(project, scope, kinds=['relation'])
            if first_page_limit is not None:
                kind = 'entities' if session['relation_count'] == 0 else 'connected'
                page = self._read_page(session, kind, after=None, limit=first_page_limit)
                if kind == 'connected' and not page['records']:
                    # An isolated-node graph should also get a useful first batch
                    # before any subsequent ingest transaction can invalidate it.
                    return self._read_page(session, 'entities', after=None, limit=first_page_limit)
                return page

    @staticmethod
    def _public(session):
        return {key: value for key, value in session.items() if key not in {'owner_id', 'cursor_secret'}}

    @staticmethod
    def _cursor(session, kind, value):
        # 游标中写入会话 ID、页类型和上次结束位置，再用会话密钥签名。这样翻页位置不能跨会话或在实体页、关系页之间混用。
        body = json.dumps([session['id'], kind, value], separators=(',', ':')).encode()
        signature = hmac.new(session['cursor_secret'].encode(), body, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(signature + body).decode()

    @staticmethod
    def _decode(session, kind, cursor):
        if cursor is None:
            return None
        try:
            if not isinstance(cursor, str) or len(cursor) > 10000:
                raise ValueError()
            encoded = base64.urlsafe_b64decode(cursor)
            signature, body = encoded[:32], encoded[32:]
            expected = hmac.new(session['cursor_secret'].encode(), body, hashlib.sha256).digest()
            values = json.loads(body)
            if not hmac.compare_digest(signature, expected) or values[:2] != [session['id'], kind]:
                raise ValueError()
            return values[2]
        except (ValueError, TypeError, UnicodeError, IndexError) as exc:
            raise ValueError('无效、被修改或不属于本会话的图谱游标') from exc

    @staticmethod
    def _compact(record):
        item = {key: record.get(key) for key in ('id', 'version', 'version_id', 'kind', 'type', 'subject_id', 'object_id')}
        item['text'] = str(record.get('text') or '')[:160]
        return item

    # 翻页沿用创建会话时固定的项目、身份和范围，使客户端可以分批拼出一致的图。
    @_independent_read
    def page(self, project, session_id, kind, *, cursor=None, actor_id=None, limit=400):
        if kind not in {'entities', 'relations', 'connected'}:
            raise ValueError('图谱分页类型必须为 entities、relations 或 connected')
        maximum = 500 if kind == 'connected' else 10000
        if type(limit) is not int or not 1 <= limit <= maximum:
            raise ValueError(f'图谱分页上限必须在 1 到 {maximum} 之间')
        session = self.repo.get_artifact('graph-session', session_id)
        # 项目和账号都要匹配。只有会话编号不足以证明可读，登录切换后也需要使用新账号的会话。
        if session['project_id'] != project or session.get('owner_id') != actor_id:
            raise PermissionError('不能读取其他账号或项目的图谱会话')
        if datetime.fromisoformat(session['expires_at'].replace('Z', '+00:00')) <= datetime.now(timezone.utc):
            raise ValueError('全量图会话已过期，请重新加载')
        after = self._decode(session, kind, cursor)
        with self._read_snapshot(session['scope']):
            self.repo.get_project(project)
            # 项目发生写入或来源撤回后，要求重新建立清单。旧水位的关系和新水位的实体混在一起会导致缺端点，也可能继续展示已撤回知识。
            if self.repo.projections.project_watermark(project) != session['watermark']:
                raise GraphSessionChanged('项目知识或来源已发生变化，请重新加载全量图以重新核对资格')
            return self._read_page(session, kind, after=after, limit=limit)

    def _read_page(self, session, kind, *, after, limit):
        project, scope = session['project_id'], session['scope']
        result = self.reads.page(project, scope, kinds=['entity' if kind == 'entities' else 'relation'],
                                 after=after, limit=limit, include_total=False, compact_graph=True)
        records = [self._compact(record) for record in result['records']]
        next_cursor = self._cursor(session, kind, result['next_cursor']) if result['next_cursor'] else None
        page = {'session_id': session['id'], 'kind': kind, 'records': records,
                'next_cursor': next_cursor, 'complete': next_cursor is None,
                'total': session['entity_count' if kind == 'entities' else 'relation_count'],
                'watermark': session['watermark'], 'layout_version': session['layout_version']}
        if kind == 'connected':
            # Both endpoints must pass the same scope in the same snapshot.
            endpoint_ids = {record[key] for record in records for key in ('subject_id', 'object_id')}
            if None in endpoint_ids or '' in endpoint_ids:
                raise ValueError('关系端点资格与图谱清单不一致，请重新开始加载')
            entities = self.reads.by_ids(project, scope, sorted(endpoint_ids), kinds=['entity'],
                                        compact_graph=True)
            if {record['id'] for record in entities} != endpoint_ids:
                raise ValueError('关系端点资格与图谱清单不一致，请重新开始加载')
            page['entities'] = [self._compact(record) for record in entities]
        return page
