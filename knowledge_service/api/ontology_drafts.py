"""HTTP boundary for the governed ontology workbench.

The handlers intentionally contain no lifecycle decisions.  They validate the
wire contract and delegate to :class:`OntologyDrafts`, which remains the single
owner of draft state transitions and DAG projections.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .audit_identity import audit_actor, audit_identity

from ..domain.ontology_publication import OntologyPublicationConflict
from ..services.ontology_drafts import OntologyDrafts
from ..services.ontology_drafts_core import OntologyDraftError


DraftResponseView = Literal['full', 'review']
LOG = logging.getLogger(__name__)


class _Request(BaseModel):
    model_config = ConfigDict(extra='forbid')

class DraftCreate(_Request):
    base_ontology_id: str | None = None
    source_kind: str = 'manual'
    title: str
    source_context: dict[str, Any] = Field(default_factory=dict)
    summary: str = ''
    initial_command: dict[str, Any] | None = None


class RevisionRequest(_Request):
    expected_revision: int = Field(ge=1)


class CommandRequest(RevisionRequest):
    command: dict[str, Any]


class TypeMergePreviewRequest(RevisionRequest):
    source_iri: str = Field(min_length=1)
    target_iri: str = Field(min_length=1)


class DecisionsRequest(RevisionRequest):
    expected_ontology_id: str | None
    validation_fingerprint: str
    acknowledged_warning_codes: list[str] = Field(default_factory=list)
    decisions: list[dict[str, Any]]


class RebaseRequest(RevisionRequest):
    expected_ontology_id: str | None


class BatchApproveRequest(RevisionRequest):
    """一键审核：只提交意图与乐观锁，集合由服务端取值。"""

    expected_ontology_id: str | None
    validation_fingerprint: str
    acknowledged_warning_codes: list[str] = Field(default_factory=list)


class DefinitionDecisionRequest(BatchApproveRequest):
    target_iri: str = Field(min_length=1)
    # request_changes = 退回继续编辑：作废本轮校验与提交，草案回到可编辑状态。
    action: Literal['approve', 'reject', 'request_changes']
    reason: str | None = None


class CloseRequest(RevisionRequest):
    reason: str


class PublishRequest(RevisionRequest):
    expected_ontology_id: str | None
    validation_fingerprint: str
    acknowledged_warning_codes: list[str] = Field(default_factory=list)
    idempotency_key: str
    # 发布说明：必填（min_length=1）。版本记录要能回答"这一版为什么发、谁发的"，
    # 空白说明等于让版本列表变成一串没人看得懂的编号。服务端强制，不靠界面自觉。
    note: str = Field(min_length=1, max_length=500)


def install(app, service):
    drafts = service.ontology_drafts(publish=True)
    app.state.ontology_drafts = drafts

    router = APIRouter(prefix='/api/projects/{p}/ontology-drafts')

    @router.post('', status_code=201)
    def create(p: str, request: DraftCreate, http_request: Request,
               view: DraftResponseView = Query('full')):
        args = (p, request.base_ontology_id, request.source_kind,
                request.title, audit_actor(http_request))
        options = {
            'source_context': {**request.source_context,
                               'audit_identity': audit_identity(http_request)},
            'summary': request.summary,
        }
        if request.initial_command is None:
            result = drafts.create(*args, **options)
        else:
            result = drafts.create_with_command(*args, **options, command=request.initial_command)
        return drafts.project_response(result, view=view)

    @router.get('')
    def listing(p: str, status: str | None = None):
        with drafts.read_view() as reader:
            items = reader.list(p, status=status)
        return {'items': items, 'total': len(items)}

    @app.get('/api/projects/{p}/ontology-index')
    def index_state(p: str):
        return app.state.ontology_sync.reconcile(p)

    @app.post('/api/projects/{p}/ontology-index/repair', status_code=202)
    def repair_index(p: str):
        return app.state.ontology_sync.repair(p)

    @app.post('/api/projects/{p}/ontology-index/tasks/{task_id}/retry', status_code=202)
    def retry_index(p: str, task_id: str):
        task = service.data.get_artifact('ontology_sync_job', task_id)
        if task.get('project_id') != p:
            raise KeyError(task_id)
        return service.data.control_task('ontology_sync_job', task_id, 'retry')

    # 阶段门禁（只读）。必须声明在 '/{draft_id}' 之前，否则会先被那条路由吃掉。
    # 前端只渲染这里的结果：能不能进、为什么、下一步点哪里，不再自己推。
    @router.get('/stage-availability')
    def stage_availability(p: str, draft_id: str | None = None):
        with drafts.read_view() as reader:
            return reader.stage_state(p, draft_id)

    @router.get('/{draft_id}')
    def get(p: str, draft_id: str,
            view: Literal['full', 'canvas', 'review'] = Query('full')):
        with drafts.read_view() as reader:
            draft = reader.get(p, draft_id, canvas=view == 'canvas')
        return drafts.project_response(draft, view=view)

    @router.post('/{draft_id}/commands')
    def command(p: str, draft_id: str, request: CommandRequest,
                view: DraftResponseView = Query('full')):
        result = drafts.command(
            p, draft_id, request.expected_revision, request.command)
        return drafts.project_response(result, view=view)

    @router.post('/{draft_id}/type-merge-preview')
    def type_merge_preview(p: str, draft_id: str, request: TypeMergePreviewRequest):
        return drafts.type_merge_preview(
            p, draft_id, request.expected_revision, request.source_iri, request.target_iri)

    @router.post('/{draft_id}/discover-parents')
    def discover_parents(p: str, draft_id: str, request: RevisionRequest,
                         view: DraftResponseView = Query('full')):
        from fastapi import HTTPException
        from ..services.hierarchy_suggestion import HierarchySuggestionsUnavailable
        try:
            result = drafts.discover_parents(p, draft_id, request.expected_revision)
            return drafts.project_response(result, view=view, envelope=True)
        except HierarchySuggestionsUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @router.post('/{draft_id}/validate')
    def validate(p: str, draft_id: str, request: RevisionRequest,
                 view: DraftResponseView = Query('full')):
        result = drafts.validate(p, draft_id, request.expected_revision)
        return drafts.project_response(result, view=view)

    @router.post('/{draft_id}/submit')
    def submit(p: str, draft_id: str, request: RevisionRequest,
               view: DraftResponseView = Query('full')):
        result = drafts.submit(p, draft_id, request.expected_revision)
        return drafts.project_response(result, view=view)

    @router.post('/{draft_id}/decisions')
    def decisions(p: str, draft_id: str, request: DecisionsRequest, http_request: Request,
                  view: DraftResponseView = Query('full')):
        result = drafts.decide(
            p, draft_id, request.expected_revision,
            request.expected_ontology_id, request.validation_fingerprint,
            request.decisions, request.acknowledged_warning_codes,
            audit_actor(http_request))
        return drafts.project_response(result, view=view)

    @router.post('/{draft_id}/decisions/by-definition')
    def definition_decision(
            p: str, draft_id: str, request: DefinitionDecisionRequest,
            http_request: Request, view: DraftResponseView = Query('full')):
        result = drafts.decide_by_definition(
            p, draft_id, request.expected_revision,
            request.expected_ontology_id, request.validation_fingerprint,
            request.target_iri, request.action, request.reason,
            request.acknowledged_warning_codes, audit_actor(http_request))
        return drafts.project_response(result, view=view, envelope=True)

    @router.post('/{draft_id}/rebase')
    def rebase(p: str, draft_id: str, request: RebaseRequest,
               view: DraftResponseView = Query('full')):
        result = drafts.rebase(
            p, draft_id, request.expected_revision,
            request.expected_ontology_id)
        return drafts.project_response(result, view=view)

    @router.post('/{draft_id}/close')
    def close(p: str, draft_id: str, request: CloseRequest, http_request: Request,
              view: DraftResponseView = Query('full')):
        result = drafts.close(
            p, draft_id, request.expected_revision,
            audit_actor(http_request), request.reason)
        return drafts.project_response(result, view=view)

    @router.get('/{draft_id}/review-plan')
    def review_plan(p: str, draft_id: str):
        """服务端唯一裁决 safe/manual/blocked；前端只渲染，不复刻风险规则。"""
        with drafts.read_view() as reader:
            return reader.review_plan(p, draft_id)

    @router.get('/{draft_id}/publish-readiness')
    def publish_readiness(
            p: str, draft_id: str, view: str = Query('full', pattern='^(full|editing)$')):
        """只读发布清单：逐条返回未满足条件、严重级别与修复建议。"""
        with drafts.read_view() as reader:
            return reader.publish_readiness(p, draft_id, editing=view == 'editing')

    @router.get('/{draft_id}/evidence')
    def evidence(p: str, draft_id: str):
        """只读证据投影：把操作上的机器引用还原成可读的来源条目。"""
        return drafts.evidence_index(p, draft_id)

    @router.post('/{draft_id}/decisions/batch-approve')
    def batch_approve(p: str, draft_id: str, request: BatchApproveRequest, http_request: Request,
                      view: Literal['full', 'review', 'receipt'] = Query('full')):
        """一键审核：服务端挑出「可批准且无需理由」的变更并整批批准。

        集合由服务端 review_plan 决定；阻断项、高风险项、需要写理由的变更
        永远不在其中，前端只表达意图、不参与挑选。
        """
        options = {'receipt': True} if view == 'receipt' else {}
        result = drafts.batch_approve(
            p, draft_id, request.expected_revision,
            request.expected_ontology_id, request.validation_fingerprint,
            request.acknowledged_warning_codes, audit_actor(http_request), **options)
        if view == 'receipt':
            return result
        return drafts.project_response(result, view=view, envelope=True)

    @router.get('/{draft_id}/publish-requests/{idempotency_key:path}')
    def publication_result(p: str, draft_id: str, idempotency_key: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return drafts.publication_result(p, draft_id, idempotency_key)

    @router.post('/{draft_id}/publish')
    def publish(p: str, draft_id: str, request: PublishRequest, http_request: Request):
        actor = audit_actor(http_request)
        actor_id = audit_identity(http_request)['id']
        try:
            return drafts.publish(
                p, draft_id, request.expected_revision,
                request.expected_ontology_id, request.validation_fingerprint,
                request.acknowledged_warning_codes, request.idempotency_key,
                actor, request.note)
        except (OntologyDraftError, OntologyPublicationConflict) as exc:
            LOG.warning('ontology publication rejected project=%r draft=%r revision=%d actor=%r code=%s',
                        p, draft_id, request.expected_revision, actor_id, exc.code)
            raise
        except (KeyError, ValueError) as exc:
            code = 'not_found' if isinstance(exc, KeyError) else 'invalid_request'
            LOG.warning('ontology publication rejected project=%r draft=%r revision=%d actor=%r code=%s',
                        p, draft_id, request.expected_revision, actor_id, code)
            raise
        except Exception as exc:
            LOG.error('ontology publication outcome unconfirmed project=%r draft=%r revision=%d actor=%r error_type=%s',
                      p, draft_id, request.expected_revision, actor_id, type(exc).__name__)
            raise

    app.include_router(router)

    hierarchy = APIRouter(prefix='/api/projects/{p}/ontology-hierarchy')

    @hierarchy.get('/roots')
    def roots(p: str, ontology_id: str | None = None,
              draft_id: str | None = None, cursor: str | None = None,
              limit: int = Query(50, ge=1, le=200)):
        return drafts.roots(
            p, ontology_id=ontology_id, draft_id=draft_id,
            cursor=cursor, limit=limit)

    @hierarchy.get('/search')
    def search(p: str, q: str, ontology_id: str | None = None,
               draft_id: str | None = None, cursor: str | None = None,
               limit: int = Query(50, ge=1, le=200)):
        return drafts.search(
            p, q, ontology_id=ontology_id, draft_id=draft_id,
            cursor=cursor, limit=limit)

    @hierarchy.get('/children')
    def children(p: str, iri: str, ontology_id: str | None = None,
                 draft_id: str | None = None, cursor: str | None = None,
                 limit: int = Query(50, ge=1, le=200)):
        return drafts.children(
            p, iri, ontology_id=ontology_id, draft_id=draft_id,
            cursor=cursor, limit=limit)

    @hierarchy.get('/neighborhood')
    def neighborhood(p: str, iri: str, ontology_id: str | None = None,
                     draft_id: str | None = None, cursor: str | None = None,
                     limit: int = Query(50, ge=1, le=200)):
        return drafts.neighborhood(
            p, iri, ontology_id=ontology_id, draft_id=draft_id,
            cursor=cursor, limit=limit)

    app.include_router(hierarchy)

    matrix = APIRouter(prefix='/api/projects/{p}')

    @matrix.get('/ontology-matrix')
    def ontology_matrix(p: str, ontology_id: str | None = None,
                        draft_id: str | None = None,
                        cursor: str | None = None,
                        limit: int = Query(50, ge=1, le=200)):
        return drafts.matrix(
            p, ontology_id=ontology_id, draft_id=draft_id,
            cursor=cursor, limit=limit)

    app.include_router(matrix)


__all__ = ['install']
