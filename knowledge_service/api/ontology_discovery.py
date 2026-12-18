"""HTTP adapter for the governed ontology discovery workflow."""
# 将发现结果的选择、预览和确认请求交给受治理的本体发现流程。
from typing import Literal

from fastapi import APIRouter, Query, Request as HttpRequest
from fastapi.responses import JSONResponse
from pydantic import Field

from .audit_identity import audit_actor, audit_identity
from ..models import Request
from ..services.ontology_discovery_workflow import (
    OntologyDiscoveryWorkflow,
)
from ..services.discovery_vocabulary import (
    GeneratedVocabularyConflict, InvalidBaselineVocabulary,
)
from ..services.ontology_intake import DiscoveryRunConflict, OntologyIntake, intake_receipt_response


# 一轮选择由候选 ID、当前正式本体、目标草案版本和人工术语映射组成。
# 涉及调整结构时可选现有草案或要求新建。服务端用这些条件计算一份和当前结构对应的计划。
class SelectionRequest(Request):
    candidate_ids: list[str] = Field(min_length=1, max_length=10000)
    expected_ontology_id: str | None
    target_draft_id: str | None = None
    expected_revision: int | None = Field(default=None, ge=1)
    create_new_draft: bool = False
    name: str = Field(default='本轮结构补充', min_length=1, max_length=200)
    confirmed_mappings: dict[str, str] = Field(default_factory=dict)
    infer_hierarchy: bool = False


# separate_type_keys 可标出用户希望保持区分的类型，预演会从模型给出的近义归并建议中排除它们。
class PreviewSelectionRequest(SelectionRequest):
    separate_type_keys: list[str] = Field(default_factory=list, max_length=10000)


# 确认时携带来源指纹与预演指纹，用来识别原文、草案或结构建议是否在预览之后变化。
# 可按建议指纹明确选择结构动作，幂等键用于在超时后重发这一轮确认。
class ConfirmSelectionRequest(SelectionRequest):
    preview_fingerprint: str = Field(min_length=1)
    source_fingerprint: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1, max_length=200)
    selected_suggestion_fingerprints: list[str] | None = None





def install(app, service):
    router = APIRouter(prefix='/api/projects/{p}/ontology-discovery')
    workflow = OntologyDiscoveryWorkflow(service)
    intake = OntologyIntake(service)

    # 读取可选择的实体、关系和属性候选，可按文档、入库批次或处理运行缩小范围，使用 offset 和 limit 分页。
    # 批次和运行筛选要求候选仍是当前结果且来源可核实。响应也提供正式术语映射建议、草案关联和依赖候选，帮助用户正确选择。
    @router.get('/candidates')
    def candidates(p: str, document_id: str | None = None,
                   batch_id: str | None = Query(None, min_length=1, max_length=1000),
                   run_id: str | None = Query(None, min_length=1, max_length=1000),
                   offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=1000)):
        return intake.inventory(p, document_id=document_id, batch_id=batch_id,
                                run_id=run_id, offset=offset, limit=limit)

    # 预演选择会复用哪些正式术语、需要补哪些结构、哪些候选缺依赖，并给出后续确认所需的两种指纹。
    # 服务端可暂存符合条件的计划供确认复用。提交时仍会检查所依赖内容是否一致，预览阶段可以反复调整选择。
    @router.post('/selection-preview')
    def selection_preview(p: str, request: PreviewSelectionRequest):
        return intake.preview(p, request.model_dump(), retain_plan=True)

    # 将已预演的选择加入新建或现有草案，检查来源、目标草案和建议指纹后保存本轮证据与结构操作。
    # 事实处于待发布状态，随草案审核后再处理。相同审计身份和请求可重复提交。receipt 模式只返回轻量回执。
    @router.post('/add-selection')
    def add_selection(p: str, request: ConfirmSelectionRequest, http_request: HttpRequest,
                      view: Literal['full', 'receipt'] = 'full'):
        receipt_only = view == 'receipt'
        result = intake.add(p, request.model_dump(), actor=audit_actor(http_request),
                            actor_identity=audit_identity(http_request)['id'],
                            compact_response=True, receipt_only=receipt_only)
        return intake_receipt_response(result) if receipt_only else result

    # 当所选候选都能映射到已发布术语时，复核预演快照并校验合并后的事实约束，通过后写入或复用正式事实。
    # 术语仍使用原正式本体版本。响应记录写入、复用、跳过数量和后台索引任务，适合无需调整结构的选择。
    @router.post('/confirm-reuse')
    def confirm_reuse(p: str, request: ConfirmSelectionRequest, http_request: HttpRequest):
        return intake.confirm_reuse(p, request.model_dump(), actor=audit_actor(http_request),
                                    actor_identity=audit_identity(http_request)['id'])

    # 候选生成的术语与受治理结构规则冲突时返回 422，携带可定位的问题原因供用户调整选择或映射。
    @app.exception_handler(GeneratedVocabularyConflict)
    async def generated_vocabulary_error(_request, exc):
        return JSONResponse(status_code=422,content={
            'detail':'Generated ontology vocabulary conflicts with governed RDF shape',
            'code':'generated_vocabulary_conflict',
            'details':{'reason':exc.reason,'detail':exc.detail}})

    # 如果正式版本用同一个 IRI 同时表示多个受治理的术语种类，先返回 422。明确的术语类别是候选映射的前提。
    @app.exception_handler(InvalidBaselineVocabulary)
    async def invalid_baseline_error(_request, exc):
        return JSONResponse(status_code=422,content={
            'detail':'Published baseline contains an IRI with multiple governed kinds',
            'code':'invalid_baseline_dual_kind','details':{}})

    # 确认请求用同一身份和幂等键表达不同操作意图时返回 409，便于客户端按当前选择重新预演。
    @app.exception_handler(DiscoveryRunConflict)
    async def discovery_run_error(_request, exc):
        return JSONResponse(status_code=409,content={
            'detail':str(exc),'code':'discovery_run_conflict',
            'details':exc.details})

    # 读取发现工作台的总览，包括候选状态数量、质量提示、当前正式本体以及最近一次接收结果。
    # 汇总来自一次独立读取，帮助用户判断当前是否有待核对的资料或已进入草案的候选。
    @router.get('')
    def overview(p:str, compact:bool=False):
        return workflow.overview(p, compact=compact)

    @router.get('/term-groups')
    def term_groups(p: str, state: Literal['published', 'review'] | None = None,
                    q: str = Query('', max_length=200),
                    group_id: str | None = Query(None, min_length=64, max_length=64),
                    offset: int = Query(0, ge=0), limit: int = Query(30, ge=1, le=100)):
        return workflow.term_groups(p, state=state, query=q, group_id=group_id, offset=offset, limit=limit)

    # 列出本项目的候选接收记录。每一轮记录对应用户确认加入草案或复用术语的业务动作，可用于追踪处理结果。
    @router.get('/runs')
    def list_runs(p: str):
        return workflow.list_runs(p)

    # 查看某轮候选接收的详细回执，包括被选候选、来源快照及结果。仅接受当前项目内有接收请求记录的运行 ID。
    @router.get('/runs/{run_id}')
    def get_run(p: str, run_id: str):
        return workflow.get_run(p, run_id)

    # 检查最新正式本体中的术语定义质量。界面可在映射和设计前用检查结果定位正式词汇里的问题。
    @router.get('/audit')
    def audit(p: str):
        return workflow.audit(p)

    # 为发现画布聚合当前候选。同类型同名称的实体可以显示为同一个节点，并附上关系、属性、状态和来源线索。
    # limit 约束展示的实体节点数量。无法确定关系端点、因节点限制而隐藏的关系及截断情况通过统计反馈给界面。
    @router.get('/candidate-mindmap')
    def candidate_mindmap(p:str,limit:int=Query(500, ge=1, le=2000)):
        return workflow.candidate_mindmap(p, limit)





    app.include_router(router)
