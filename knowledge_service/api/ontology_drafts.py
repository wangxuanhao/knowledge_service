"""HTTP boundary for the governed ontology workbench.

The handlers intentionally contain no lifecycle decisions.  They validate the
wire contract and delegate to :class:`OntologyDrafts`, which remains the single
owner of draft state transitions and DAG projections.
"""

# 草案修改请求带上预期修订号，由服务层判断基线或并发修改是否要求重新确认。
from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .audit_identity import audit_actor, audit_identity

from ..domain.ontology_publication import OntologyPublicationConflict
from ..services.ontology_drafts import OntologyDrafts
from ..services.ontology_drafts_core import OntologyDraftError


# 多个写接口返回操作后的草案，调用方可以请求完整内容，或使用审核视图折叠重复证据。
DraftResponseView = Literal['full', 'review']
LOG = logging.getLogger(__name__)


# 严格检查请求字段。拼错版本号、指纹或审核输入时立即提示，避免字段被忽略后用错误的默认条件处理草案。
class _Request(BaseModel):
    model_config = ConfigDict(extra='forbid')

# 本体定义项目中的类别、关系和属性。草案以已发布的本体版本为起点，保存变更和证据，供后续校验以及审核。
class DraftCreate(_Request):
    base_ontology_id: str | None = None
    source_kind: str = 'manual'
    title: str
    source_context: dict[str, Any] = Field(default_factory=dict)
    summary: str = ''
    initial_command: dict[str, Any] | None = None


# 草案的修订号随修改递增。写入时回传页面读取到的修订号，借此防止多个窗口或操作者覆盖对方的变更。
class RevisionRequest(_Request):
    expected_revision: int = Field(ge=1)


# command 表达用户要执行的动作。服务端编译操作记录和受影响内容，后续可逐项校验和审核。
class CommandRequest(RevisionRequest):
    command: dict[str, Any]


# IRI 是本体术语的稳定标识。预览指定要合并的类别和保留的目标类别，服务端按当前草案计算影响。
class TypeMergePreviewRequest(RevisionRequest):
    source_iri: str = Field(min_length=1)
    target_iri: str = Field(min_length=1)


# 审核依据是当前草案、正式本体和校验指纹共同标识的快照。逐项决定还会携带各自的操作指纹。
# 警告须按代码确认，使服务端能检查审核人是否已经看到并确认了本轮风险。
class DecisionsRequest(RevisionRequest):
    expected_ontology_id: str | None
    validation_fingerprint: str
    acknowledged_warning_codes: list[str] = Field(default_factory=list)
    decisions: list[dict[str, Any]]


# 重新基线就是将草案变化重新应用到当前已发布本体，必要时也刷新候选依据的来源快照。
class RebaseRequest(RevisionRequest):
    expected_ontology_id: str | None


class BatchApproveRequest(RevisionRequest):
    """一键审核：只提交意图与乐观锁，集合由服务端取值。"""

    expected_ontology_id: str | None
    validation_fingerprint: str
    acknowledged_warning_codes: list[str] = Field(default_factory=list)


# 按定义审核时用术语 IRI 定位当前生效的变更，具体的操作清单由服务端在事务内确定。
class DefinitionDecisionRequest(BatchApproveRequest):
    target_iri: str = Field(min_length=1)
    # request_changes = 退回继续编辑：作废本轮校验与提交，草案回到可编辑状态。
    action: Literal['approve', 'reject', 'request_changes']
    reason: str | None = None


# 关闭理由与操作者一并保留在草案历史中，方便之后理解整份提案被驳回的原因。
class CloseRequest(RevisionRequest):
    reason: str


# 发布复核审核时的所有版本与警告，幂等键用于判断重发是否对应同一次发布。
# 发布说明供版本管理和审计使用，记录接受这批结构变更的业务背景。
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

    # 创建一份可编辑的本体草案。普通新建需要使用当前本体作为基线，显式回退可以指定属于本项目的历史版本。
    # 返回草案 ID 和修订号，供后续编辑使用。可以同步提交第一条命令，适合需要保存首个修改的建模入口。
    @router.post('', status_code=201)
    def create(p: str, request: DraftCreate, http_request: Request,
               view: DraftResponseView = Query('full')):
        # 发起人和来源中的审计身份由当前 HTTP 请求提供，保留真实操作上下文。
        args = (p, request.base_ontology_id, request.source_kind,
                request.title, audit_actor(http_request))
        options = {
            'source_context': {**request.source_context,
                               'audit_identity': audit_identity(http_request)},
            'summary': request.summary,
        }
        # 携带首条命令时由服务层把新建和编译首批操作放在同一写入单元，命令失败时避免留下半成品。
        if request.initial_command is None:
            result = drafts.create(*args, **options)
        else:
            result = drafts.create_with_command(*args, **options, command=request.initial_command)
        return drafts.project_response(result, view=view)

    # 列出本项目草案的轻量记录，可按状态筛选。通常用于选择待处理草案或回看已结束的草案。
    # 草案列表无需重建每份草案叠加后的本体结构。需要查看操作、证据和校验时再读取具体草案。
    @router.get('')
    def listing(p: str, status: str | None = None):
        with drafts.read_view() as reader:
            items = reader.list(p, status=status)
        return {'items': items, 'total': len(items)}

    # 检查检索侧的本体索引是否跟上当前正式本体及事实版本，同时返回后台同步任务。
    # 服务层还核对向量服务和嵌入模型。界面可以据此解释结构已发布但索引仍在重建的状态。
    @app.get('/api/projects/{p}/ontology-index')
    def index_state(p: str):
        return app.state.ontology_sync.reconcile(p)

    # 为当前正式本体登记一次索引修复，适合处理投影落后等情况。响应返回等待后台执行的修复任务。
    # 修复集中在派生索引，工作台可以继续读取正式本体，并通过索引状态查询跟踪修复。
    @app.post('/api/projects/{p}/ontology-index/repair', status_code=202)
    def repair_index(p: str):
        return app.state.ontology_sync.repair(p)

    # 将当前项目中已失败、中断、取消或停用的同步任务重新排队。任务 ID 需先验证属于当前项目。
    # 复用原任务保留排查线索，通用任务状态规则负责阻止正在运行或已完成的任务进入重试队列。
    @app.post('/api/projects/{p}/ontology-index/tasks/{task_id}/retry', status_code=202)
    def retry_index(p: str, task_id: str):
        task = service.data.get_artifact('ontology_sync_job', task_id)
        if task.get('project_id') != p:
            raise KeyError(task_id)
        return service.data.control_task('ontology_sync_job', task_id, 'retry')

    # 阶段门禁（只读）。必须声明在 '/{draft_id}' 之前，否则会先被那条路由吃掉。
    # 前端只渲染这里的结果：能不能进、为什么、下一步点哪里，不再自己推。
    # 为发现、设计、收件箱三个工作区计算可进入状态、原因和下一步。可按选定草案检查，也可只看整个项目。
    # 基线更新、来源变化和草案是否已结束都会影响可用动作。统一由服务端判断，刷新页面后仍能得到正确的入口与提示。
    @router.get('/stage-availability')
    def stage_availability(p: str, draft_id: str | None = None):
        with drafts.read_view() as reader:
            return reader.stage_state(p, draft_id)

    # 读取草案的最新修订、操作、决定和预览。full 是完整响应，canvas 侧重绘图所需结构并省去证据负载。
    # review 将多条操作共享的证据列表合并为有编号的引用，审核界面仍可查看完整证据。
    @router.get('/{draft_id}')
    def get(p: str, draft_id: str,
            view: Literal['full', 'canvas', 'review'] = Query('full')):
        with drafts.read_view() as reader:
            draft = reader.get(p, draft_id, canvas=view == 'canvas')
        return drafts.project_response(draft, view=view)

    # 提交设计阶段的一次草案编辑，例如新增术语、修改约束或导入文本差异。服务端记录可回溯的逐项操作。
    # 提交预期修订号可避免把命令写入后来被修改的草案。命令生效后，涉及旧结构的校验与提交需要重新确认。
    @router.post('/{draft_id}/commands')
    def command(p: str, draft_id: str, request: CommandRequest,
                view: DraftResponseView = Query('full')):
        result = drafts.command(
            p, draft_id, request.expected_revision, request.command)
        return drafts.project_response(result, view=view)

    # 真正合并前，查看一个类别归入目标类别会影响哪些定义、约束和已有知识。source_iri 是被归并类别。
    # 返回合并计划、预演指纹和受影响记录，供用户核对后提交命令。旧知识迁移须在结构发布后另行处理。
    @router.post('/{draft_id}/type-merge-preview')
    def type_merge_preview(p: str, draft_id: str, request: TypeMergePreviewRequest):
        return drafts.type_merge_preview(
            p, draft_id, request.expected_revision, request.source_iri, request.target_iri)

    # 基于草案中仍在使用的类别，请模型建议上下位关系。服务端排除重复关系和会形成循环的关系。
    # 合格建议会加入草案作为待审核的操作，响应展示新增和跳过数量。模型调用结束后写入前还会重查修订号。
    # 模型不可用时返回 503，界面可以提示稍后重试。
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

    # 重新计算草案当前操作的校验报告，展示错误、警告和对应的校验指纹。通过时记录本轮校验时间。
    # 校验单独暴露，便于编辑后或审核前重新计算。审核人和发布人提交指纹时，服务端可以识别后来发生的变化。
    @router.post('/{draft_id}/validate')
    def validate(p: str, draft_id: str, request: RevisionRequest,
                 view: DraftResponseView = Query('full')):
        result = drafts.validate(p, draft_id, request.expected_revision)
        return drafts.project_response(result, view=view)

    # 完成设计后提交当前这轮变更，保存提交时间、报告与指纹，形成后续审核依据。空草案通常不能提交，显式回退可以零变更。
    # 提交会清空此前的通过校验时间，提醒审核在冻结后的这一轮重新请求校验。
    @router.post('/{draft_id}/submit')
    def submit(p: str, draft_id: str, request: RevisionRequest,
               view: DraftResponseView = Query('full')):
        result = drafts.submit(p, draft_id, request.expected_revision)
        return drafts.project_response(result, view=view)

    # 对明确指定的草案操作逐项批准、驳回或退回编辑。请求包含操作指纹及同一轮草案、基线、校验快照信息。
    # 多项提交只允许符合服务端风险规则的批准。高风险批准、驳回和退回等需要保留理由，便于复查决定。
    @router.post('/{draft_id}/decisions')
    def decisions(p: str, draft_id: str, request: DecisionsRequest, http_request: Request,
                  view: DraftResponseView = Query('full')):
        result = drafts.decide(
            p, draft_id, request.expected_revision,
            request.expected_ontology_id, request.validation_fingerprint,
            request.decisions, request.acknowledged_warning_codes,
            audit_actor(http_request))
        return drafts.project_response(result, view=view)

    # 以某个术语定义为单位审阅变更。服务端选出该 IRI 当前的操作，批准或驳回时跳过已经有有效决定的项。
    # 退回编辑会作废本轮提交及校验。回执列出本次处理的操作和数量，可直接更新界面。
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

    # 正式本体或来源快照变化后，把草案操作重新应用到项目当前基线，必要时刷新来源引用。
    # 回执标出可应用、已在基线上存在或冲突的操作。语义完全相同的操作可保留原决定，更新后的草案需要重新提交和校验。
    @router.post('/{draft_id}/rebase')
    def rebase(p: str, draft_id: str, request: RebaseRequest,
               view: DraftResponseView = Query('full')):
        result = drafts.rebase(
            p, draft_id, request.expected_revision,
            request.expected_ontology_id)
        return drafts.project_response(result, view=view)

    # 结束仍可处理的草案，记录为已驳回，并保存关闭人和理由。与草案绑定的发现批次会交给服务层同步关闭。
    # 历史草案可回查。后续新的结构调整通过另一份草案处理。
    @router.post('/{draft_id}/close')
    def close(p: str, draft_id: str, request: CloseRequest, http_request: Request,
              view: DraftResponseView = Query('full')):
        result = drafts.close(
            p, draft_id, request.expected_revision,
            audit_actor(http_request), request.reason)
        return drafts.project_response(result, view=view)

    # 读取服务端为当前变更生成的审核计划，包括风险分组、阻断原因以及能否一键批准。
    # 审核页面与批量动作共用同一规则来源，避免界面标成可批量处理、服务端却因风险或警告拒绝。
    @router.get('/{draft_id}/review-plan')
    def review_plan(p: str, draft_id: str):
        """服务端唯一裁决 safe/manual/blocked；前端只渲染，不复刻风险规则。"""
        with drafts.read_view() as reader:
            return reader.review_plan(p, draft_id)

    # 返回发布条件、当前缺项及建议修复动作，例如待处理决定、过期基线和需要确认的警告。
    # editing 提供编辑阶段轻量检查。full 会检查完整校验和适用的来源快照。实际发布事务仍会复核前置条件。
    @router.get('/{draft_id}/publish-readiness')
    def publish_readiness(
            p: str, draft_id: str, view: str = Query('full', pattern='^(full|editing)$')):
        """只读发布清单：逐条返回未满足条件、严重级别与修复建议。"""
        with drafts.read_view() as reader:
            return reader.publish_readiness(p, draft_id, editing=view == 'editing')

    # 把草案操作上的文档版本或候选引用还原为可读证据，如文档标题、原文片段、位置和置信度。
    # 证据来自发现时保存的快照，便于回查当时的判断依据。无法解析的引用按原样显示并标记。
    @router.get('/{draft_id}/evidence')
    def evidence(p: str, draft_id: str):
        """只读证据投影：把操作上的机器引用还原成可读的来源条目。"""
        return drafts.evidence_index(p, draft_id)

    # 为审核人一次批准服务端当前认定可批量处理的所有未决操作。带警告、阻断或需人工理由的项目仍留待处理。
    # 合格的批准在同一事务保存。返回批准数、跳过数及原因，receipt 模式只提供轻量决定回执和统计，便于更新大草案。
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

    # 发布请求超时或响应丢失时，用原幂等键查询是否已完成提交。已提交时返回正式本体，否则返回未确认及当前草案修订。
    # 结果随事务完成而变化，禁用响应缓存，以便客户端读取最新状态后决定是否重试。
    @router.get('/{draft_id}/publish-requests/{idempotency_key:path}')
    def publication_result(p: str, draft_id: str, idempotency_key: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return drafts.publication_result(p, draft_id, idempotency_key)

    # 接受本轮已审核的本体变更，发布时校验草案修订、正式本体、校验快照、已确认警告及相关来源。
    # 发布说明与操作人进入版本记录，幂等键用于安全重发同一次发布。出现结果未知的异常时，可按原键查询最终回执。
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
        # 明确的业务拒绝按错误码记录，异常交给统一的 HTTP 错误处理，保留客户端能解释的冲突信息。
        except (OntologyDraftError, OntologyPublicationConflict) as exc:
            LOG.warning('ontology publication rejected project=%r draft=%r revision=%d actor=%r code=%s',
                        p, draft_id, request.expected_revision, actor_id, exc.code)
            raise
        except (KeyError, ValueError) as exc:
            code = 'not_found' if isinstance(exc, KeyError) else 'invalid_request'
            LOG.warning('ontology publication rejected project=%r draft=%r revision=%d actor=%r code=%s',
                        p, draft_id, request.expected_revision, actor_id, code)
            raise
        # 遇到未知异常时记录可调查的草案、操作者和异常类型，并标为结果待确认，便于按幂等键核实提交状态。
        except Exception as exc:
            LOG.error('ontology publication outcome unconfirmed project=%r draft=%r revision=%d actor=%r error_type=%s',
                      p, draft_id, request.expected_revision, actor_id, type(exc).__name__)
            raise

    app.include_router(router)

    # 下面的结构视图共享读取范围。传 draft_id 时按该草案自身的基线叠加变更，指定 ontology_id 时可以回看历史版本。
    # 两个参数都省略时读取项目当前正式本体。每页最多 200 条，有后续结果时用 next_cursor 继续读取。
    hierarchy = APIRouter(prefix='/api/projects/{p}/ontology-hierarchy')

    # 加载层级树顶层的活动类别，也就是没有活动父类的类别。显示子类数量，界面可以据此决定是否提供展开按钮。
    # 首屏分批返回根节点，子树用 children 请求按需展开。
    @hierarchy.get('/roots')
    def roots(p: str, ontology_id: str | None = None,
              draft_id: str | None = None, cursor: str | None = None,
              limit: int = Query(50, ge=1, le=200)):
        return drafts.roots(
            p, ontology_id=ontology_id, draft_id=draft_id,
            cursor=cursor, limit=limit)

    # 按关键词查询当前所选本体范围内的活动类、关系和属性，匹配术语标识、各语言标签与描述。
    # 返回分页命中。类的显示路径可在工作台用来定位到树中对应位置。
    @hierarchy.get('/search')
    def search(p: str, q: str, ontology_id: str | None = None,
               draft_id: str | None = None, cursor: str | None = None,
               limit: int = Query(50, ge=1, le=200)):
        return drafts.search(
            p, q, ontology_id=ontology_id, draft_id=draft_id,
            cursor=cursor, limit=limit)

    # 点开某个类时，按 IRI 分页读取它的直接子类。一个类可以有多个父类，结果携带统一的类标识和其他父类数量。
    # 界面可据此在不同分支引用同一类，避免把多父类关系误读成多个独立定义。
    @hierarchy.get('/children')
    def children(p: str, iri: str, ontology_id: str | None = None,
                 draft_id: str | None = None, cursor: str | None = None,
                 limit: int = Query(50, ge=1, le=200)):
        return drafts.children(
            p, iri, ontology_id=ontology_id, draft_id=draft_id,
            cursor=cursor, limit=limit)

    # 查看某个活动类的直接父类、子类以及引用该类的关系或属性约束。相邻节点分页，附带关系和属性总数及截断标记。
    # 用于在画布选中某个类时局部展开。已停用或当前版本找不到的术语返回可展示的说明。
    @hierarchy.get('/neighborhood')
    def neighborhood(p: str, iri: str, ontology_id: str | None = None,
                     draft_id: str | None = None, cursor: str | None = None,
                     limit: int = Query(50, ge=1, le=200)):
        return drafts.neighborhood(
            p, iri, ontology_id=ontology_id, draft_id=draft_id,
            cursor=cursor, limit=limit)

    app.include_router(hierarchy)

    matrix = APIRouter(prefix='/api/projects/{p}')

    # 分页列出活动关系和属性的定义，展示适用类型、关系目标类型或属性值类型等约束。
    # 工作台可按当前、历史或草案范围查看同一种表格，方便对照结构变更。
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
