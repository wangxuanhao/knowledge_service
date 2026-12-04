"""知识操作路由（/api/projects/{p}/records|documents|search|qa|graph|ontology|sparql）。

负责知识 CRUD、摄取、检索、问答、图谱、本体查询与 SPARQL。
业务逻辑全部委托 services/repository，本文件只做请求解析与响应包装。
"""
from fastapi import APIRouter, Depends, File, Form, UploadFile, Request, Query
from pydantic import BaseModel, ConfigDict, Field
from typing import Annotated
from .audit_identity import audit_actor

from ..models import (
    Ingest, Question, RecordBatch, ResolutionReviewDecision,
    Revision, Scope, Search, Sparql,
)
from ..services.ontology import Ontology, editable_attribute_version
from ..services.service import public
from ..services.version_context import OntologyVersionContext
from ..services import structure_pending
from ..core.time import utc_now


# 记录与来源断言是一对多关系。页面一次提交当前批次的记录 ID，便可分组查询它们各自有哪些断言。
# 约束 ID 数量和长度，并拒绝未知字段，避免列表页翻页时传入整批记录内容。
class AssertionBatchRead(BaseModel):
    model_config = ConfigDict(extra='forbid')
    record_ids: list[Annotated[str, Field(min_length=1,max_length=1000)]] = Field(min_length=1,max_length=100)


def install(app, service):
    router = APIRouter()
    repository = service.data

    # 先从请求原始 JSON 以十进制读取数字，再交给模型校验。金额等数值用于筛选时，
    # 若先被解析成二进制浮点数，精度损失可能让等值或边界比较命中错误的记录。
    async def exact_search(http_request: Request):
        from ..domain.search_filter_catalog import parse_filter_json
        return Search.model_validate(parse_filter_json(await http_request.body()))

    # 问答继承检索的筛选契约，因此也要在常规 JSON 解码前保留原始数字精度。
    # 这样同一条件在检索页和问答页不会因请求解析方式不同而选出不同证据。
    async def exact_question(http_request: Request):
        from ..domain.search_filter_catalog import parse_filter_json
        return Question.model_validate(parse_filter_json(await http_request.body()))

    # ------------------------------------------------------------------ 知识 CRUD
    # 工作台和 API 客户端用这个入口批量新增知识。服务统一校验本体约束、来源和关系端点，并记下认证身份用于审计。
    # 批内 ID 必须唯一，已有记录要提交带预期版本的修订，避免补录时覆盖现有知识。
    # 成功返回 201 和落库后的公开记录，由服务统一隐藏内部字段。
    @router.post('/api/projects/{project_id}/records', status_code=201)
    def write(project_id: str, request: RecordBatch, http_request: Request):
        rows = service.write(project_id, [r.model_dump(exclude_none=True) for r in request.records],
                             manual_actor=audit_actor(http_request))
        return {'records': [public(r) for r in rows]}

    # 按项目与记录 ID 查详情。valid_at 指定事实在业务上何时有效，known_at 指定系统要以何时已掌握的数据为准。
    # 可分别或同时指定这两个时间来核对历史状态，当前范围查不到该条记录时按资源不存在处理。
    # 实体详情补充该记录所用本体的父类和祖先信息，供界面把单条实例放回正确的类层级。
    @router.get('/api/projects/{project_id}/records/{record_id}')
    def read(project_id: str, record_id: str, valid_at: str | None = None,
             known_at: str | None = None):
        row = repository.get_record(
            project_id, record_id, valid_at=valid_at, known_at=known_at)
        detail = public(row)
        if detail.get('kind') == 'document' and known_at is None:
            detail['scope_correction_available'] = True
        # 实体详情要能看出"它属于哪个类、父类是谁"：层级在类之间，实体节点上没有，
        # 所以这里补上它类型的父类与祖先链（与 /subgraph 同一份数据：service.ontology_family）。
        if detail.get('kind') == 'entity':
            entry = service.record_family(project_id, row)
            detail['class_label'] = entry.get('label') or detail.get('type') or ''
            detail['class_parents'] = entry.get('parents') or []
            detail['class_ancestors'] = entry.get('ancestors') or []
            detail['class_ontology_id'] = entry.get('ontology_id')
        return detail

    # 为已有记录创建修订版。路径 ID 是目标记录，记录种类必须继承上一版，保持历史链含义一致。
    # 客户端提交刚读到的 expected_version。保存前核对它，防止两个窗口同时编辑时后提交的请求覆盖前一次修改。
    # 普通编辑继承已有本体归属。旧知识若缺少归属，调用方需明确指定本体或走受控迁移。
    @router.put('/api/projects/{project_id}/records/{record_id}')
    def revise(project_id: str, record_id: str, request: Revision, http_request: Request):
        row = request.record.model_dump(exclude_none=True)
        if row.get('id') and row['id'] != record_id:
            raise ValueError('路径与记录 ID 不一致')
        row['id'] = record_id
        with service.lock:
            latest = repository.latest_record_revision(project_id, record_id)
            if latest['kind'] != row['kind']:
                raise ValueError('修订期间记录类型不能改变')
            # 在同一写入锁内读取最新修订并完成写入，让默认沿用的本体版本与本次编辑使用的版本基线一致。
            # Omitting a binding in a plain edit must not silently migrate it.
            if row.get('ontology_id') is None:
                row['ontology_id'] = latest.get('ontology_id')
                if row['kind'] in ('entity', 'relation', 'attribute') and not row['ontology_id']:
                    raise ValueError('未知本体归属：请显式指定本体或使用受控迁移')
            return public(service.write(project_id, [row], request.expected_version, revision=True,
                                        manual_actor=audit_actor(http_request))[0])

    # 记录详情的历史页按 ID 返回所有修订。用户可比较文案、时间和来源在不同版本中的变化。
    # 手工修改的内部审计字段会映射成公开的 manual_change.actor，便于区分人工录入与自动处理。
    @router.get('/api/projects/{project_id}/records/{record_id}/history')
    def history(project_id: str, record_id: str):
        versions = repository.history(project_id, record_id)
        if not versions:
            raise KeyError(record_id)
        history = []
        for row in versions:
            item = public(row)
            if actor := row.get('metadata', {}).get('_manual_actor'):
                item['manual_change'] = {'actor': actor}
            history.append(item)
        return {'versions': history}

    # 来源角标一次查询最多 100 条记录。断言是资料中对知识的一次陈述，同一正式记录可由多个断言支持。
    # 按记录 ID 分组返回断言摘要，每条最多返回 200 个。总数与被截断的记录 ID 可提示用户打开详情继续核对。
    @router.post('/api/projects/{project_id}/assertions/batch')
    def assertion_batch(project_id: str, request: AssertionBatchRead):
        return service.data.assertions_batch(project_id,request.record_ids)

    # 用于核对资料抽出了什么、正式记录由哪些断言支持，以及哪些断言待审核或已拒绝。
    # 可以按状态、正式记录、文档或指定断言 ID 筛选。一份文档和正式记录通过断言关联，同一事实可由多份资料提及。
    # 响应的 total 是本次返回的条数，断言中的内容和审核状态可用于渲染不同阶段的详情。
    @router.get('/api/projects/{project_id}/assertions')
    def assertions(project_id: str, status: str | None = None,
                   canonical_record_id: str | None = None, document_id: str | None = None,
                   assertion_ids: list[str] | None = Query(default=None, max_length=100)):
        items = repository.list_assertions(project_id, status=status,
            canonical_record_id=canonical_record_id, document_id=document_id,
            assertion_ids=assertion_ids)
        return {'assertions': items, 'total': len(items)}

    # 读取项目或指定资料的摄取运行记录，方便排查抽取、校验或写入在哪次运行中失败。
    # 指定 document_id 时额外返回该资料最近的处理任务，界面可以同时展示历史抽取结果和本次处理进度。
    @router.get('/api/projects/{project_id}/ingest-runs')
    def ingest_runs(project_id: str, document_id: str | None = None):
        items = service.ingest_runs(project_id, document_id=document_id)
        result = {'runs': items, 'total': len(items)}
        if document_id is not None:
            result['processing_task'] = repository.latest_document_processing_status(project_id, document_id)
        return result

    # 列出实体消歧审核单。用于判断抽取出的候选实体和已收录实体是否指向同一个事物。
    # 可按审核状态筛选，供待处理队列和已决历史使用。两边实体 ID 供审核人核对并准备提交裁决。
    @router.get('/api/projects/{project_id}/resolution-reviews')
    def resolution_reviews(project_id: str, status: str | None = None):
        items = repository.list_resolution_reviews(project_id, status=status)
        return {'reviews': items, 'total': len(items)}

    # 提交实体消歧裁决，理由与认证身份一并记录。expected_version 用来发现审核页面是否已经过时。
    # 选择合并时走实体治理服务，同步核对实体版本、预览指纹与属性取舍，并在合并事务里提交审核结果。
    # 选择分别保留或拒绝时只提交审核决定。合并成功额外返回合并操作，便于工作台跳转审计明细。
    @router.post('/api/projects/{project_id}/resolution-reviews/{review_id}')
    def decide_resolution(project_id: str, review_id: str, request: ResolutionReviewDecision,
                          http_request: Request):
        review = next((item for item in repository.list_resolution_reviews(project_id)
                       if item['id'] == review_id), None)
        if review is None:
            raise KeyError(review_id)
        # 审核单中的候选实体作为保留方，source_entity_id 作为并入方。复用治理服务可统一检查待并关系、
        # 来源和属性冲突，使审核状态与实体合并结果同步提交。
        if request.decision == 'merged':
            from ..services.governance import Governance
            decision = {'id': review_id, 'expected_version': request.expected_version,
                'decision': 'merged', 'reason': request.reason, 'actor': audit_actor(http_request)}
            operation = Governance(service).merge(project_id, review['candidate_entity_id'],
                review['source_entity_id'], request.expected_entity_versions,
                resolution_decision=decision, attribute_winners=request.attribute_winners,
                preview_fingerprint=request.preview_fingerprint,
                actor=audit_actor(http_request))
            return {'review': next(item for item in repository.list_resolution_reviews(project_id, status='merged')
                                   if item['id'] == review_id),
                    'merge': operation}
        return {'review': repository.decide_resolution_review(project_id, review_id,
            request.expected_version, request.decision, request.reason, audit_actor(http_request))}

    # 查看项目已入账的实体合并操作及总数。审核人可据此沿着保留实体、并入实体和操作状态追查知识变化。
    # 合并操作关注正式知识变更，消歧审核单关注作出决定的过程，二者用不同列表服务各自的页面。
    @router.get('/api/projects/{project_id}/merge-operations')
    def merge_operations(project_id: str):
        items = repository.list_merge_operations(project_id)
        return {'operations': items, 'total': len(items)}

    # ------------------------------------------------------------------ 摄取
    # 已有纯文本时可直接提交标题、正文和摄取设置。extraction_mode 决定只入库资料，还是按本体等模式抽取知识。
    # 服务识别业务生效时间并检查区间，随后统一管理文档、切片和派生知识。抽取失败时保留文档收据供排查。
    @router.post('/api/projects/{project_id}/documents', status_code=201)
    def ingest(project_id: str, request: Ingest):
        return service.ingest(project_id, request.model_dump())

    # 浏览器上传单个原始文件时，使用 multipart 文件和 JSON 格式的 options 表单字段传入摄取设置。
    # 服务检查文件类型和大小、暂存后解析，再把原件、媒体及切片位置留档，便于后续从抽取结果定位原文。
    # 这个入口同步返回摄取结果。finally 回收临时文件。已持久化的原件与失败收据仍可用于定位处理问题。
    @router.post('/api/projects/{project_id}/documents/upload', status_code=201)
    def upload(project_id: str, file: UploadFile = File(...), options: str = Form('{}')):
        service.data.get_project(project_id)
        uploads = app.state.document_uploads
        parsed_options = uploads.parse_options(options)
        staged = uploads.stage(file)
        try:
            return uploads.ingest(service,project_id,staged,parsed_options,sources=app.state.source_documents)
        finally:
            uploads.discard(staged)

    # ------------------------------------------------------------------ 检索/问答/图谱
    # 按 query 查找相关正文片段、实体、关系和属性。请求可调整检索模式及各类命中的配额。
    # 适用平台、业务时间、系统知悉时间等由显式 Scope 条件决定。查询词决定相关性，本体扩展只补召回。
    # 服务返回命中及检索诊断，让页面可以呈现实际使用的检索能力与覆盖情况。
    @router.post('/api/projects/{project_id}/search')
    def search(project_id: str, request: Annotated[Search, Depends(exact_search)]):
        return service.search(project_id, request.model_dump())

    # 需要可追溯答案时用普通证据问答入口。可携带最多三轮追问上下文，服务先冻结查询范围，再匹配合格证据。
    # 默认返回带引用的证据摘录。generate 开启且有合格材料时才尝试调用模型综合回答。
    # 生成时固定检索运行和证据引用，之后查看答案可回到当时使用的材料。私人会话快照由独立接口保存。
    @router.post('/api/projects/{project_id}/qa')
    def answer(project_id: str, request: Annotated[Question, Depends(exact_question)]):
        return service.answer(project_id, request.model_dump())

    # 一次返回指定时间、适用范围和筛选条件下可展示的实体节点和关系边，适合直接消费完整响应的调用方。
    # 边的两端都必须出现在本次节点集合中，避免前端收到指向范围外或不可见实体的悬空关系。
    # 需要分批装载大型图谱时，图谱会话接口提供游标和项目变更校验。
    @router.post('/api/projects/{project_id}/graph')
    def graph(project_id: str, request: Scope):
        # 下面的投影只保留实体和关系，因此只读取这两类。
        rows = service.scoped(project_id, {**request.model_dump(), 'kinds': ['entity', 'relation']})
        nodes = [public(r) for r in rows if r['kind'] == 'entity']
        ids = {r['id'] for r in nodes}
        edges = [public(r) for r in rows if r['kind'] == 'relation' and r['subject_id'] in ids and r['object_id'] in ids]
        return {'nodes': nodes, 'edges': edges}

    # 为 Semantica 图格式调用方构建同一范围的快照。传入 kinds 时取图所支持的实体、关系与请求类别的交集。
    # 适配器以 valid_at 查询节点和关系的生效区间，省略时用当前时间。适配器排除恰好到期的记录与失去端点的边，保持服务的时间边界。
    @router.post('/api/projects/{project_id}/graph/semantica')
    def semantica_snapshot(project_id: str, request: Scope):
        kinds = [kind for kind in ('entity', 'relation')
                 if request.kinds is None or kind in request.kinds]
        rows = service.scoped(project_id, {**request.model_dump(), 'kinds': kinds})
        return service.semantica_snapshot(rows, request.valid_at or utc_now())

    # ------------------------------------------------------------------ 本体
    # 发布历史页用来比较项目历次正式本体的版本号、发布人、时间和原因。metadata_only 适用于版本选择器，
    # 仅加载元数据，避免为下拉列表每次传送 Turtle 格式的本体定义。完整列表也包含编辑界面需要的属性信息。
    @router.get('/api/projects/{project_id}/ontologies')
    def ontology_history(project_id: str, metadata_only: bool = False):
        if metadata_only:
            return {'versions': repository.list_ontology_version_metadata(project_id)}
        # 版本管理页要回答四件事：**第几版 / 什么时候发的 / 谁发的 / 为什么发**。
        # 版本号与同号复用标记由仓储按不可变发布记录统一解析；
        # 发布说明与发布人取自版本 metadata.publication（发布时必填，见 PublishRequest.note）。
        versions = repository.list_ontologies(project_id)
        history = []
        for stored in versions:
            item = editable_attribute_version(stored)
            publication = (item.get('metadata') or {}).get('publication') or {}
            history.append({
                **item,
                'summary': item['summary'],
                'version': item['version'],
                'version_reused': item['version_reused'],
                'note': publication.get('note') or '',
                'actor': publication.get('actor') or '',
                'draft_id': publication.get('draft_id') or '',
                'base_ontology_id': publication.get('base_ontology_id') or '',
            })
        return {'versions': history}

    # 返回指定已发布本体版本的定义与展示信息，省略 ontology_id 时读取当前版本。
    # 在独立读取视图中取得版本，再补工作台编辑器用的属性定义，使前端能够从同一响应渲染术语和属性。
    @router.get('/api/projects/{project_id}/ontology')
    def ontology(project_id: str, ontology_id: str | None = None):
        with repository.independent_read_view() as reader:
            item = reader.get_ontology(project_id, ontology_id)
        return editable_attribute_version(item)

    # 打开某个本体版本时查看当下仍归属该版的实体、关系和属性，以及记录过去的绑定轨迹。
    # 旧版额外计算可迁移和受阻数量，供用户评估切换新版本的工作量。计算结果用于预览，迁移由单独的入口提交。
    @router.get('/api/projects/{project_id}/ontologies/{ontology_id}/knowledge-context')
    def ontology_knowledge_context(project_id: str, ontology_id: str):
        return OntologyVersionContext(service).get(project_id, ontology_id)

    # 以指定或当前已发布本体中的约束检查所选知识范围，例如实例属性或关系端点是否符合规则。
    # 结果带参与校验的本体版本，以及跳过的结构待定记录。后者需要先补齐本体术语，避免未知术语淹没真实违规。
    @router.post('/api/projects/{project_id}/ontology/validate')
    def validate(project_id: str, request: Scope, ontology_id: str | None = None):
        version = repository.get_ontology(project_id, ontology_id)
        rows = service.scoped(project_id, request.model_dump())
        # C1「结构待定」的记录不作为约束校验的输入：它们的类型还没进本体，
        # 校验它们只会得到一堆"未知术语"，既不是用户的问题，也会把真违规淹掉。
        # 但也不能装作没看见 —— 单独列出来并说明为什么跳过。
        checkable = [row for row in rows if not structure_pending.is_pending(row)]
        skipped = [{'id': row['id'], 'kind': row.get('kind'),
                    'terms': (row.get('structure_pending') or {}).get('terms') or []}
                   for row in rows if structure_pending.is_pending(row)]
        return {**Ontology(version['turtle']).validate(checkable),
                'ontology_id': version['id'],
                'structure_pending_skipped': skipped,
                'structure_pending_note': (
                    '这些记录的类型不在本体里（结构待定），没有参与约束校验。'
                    '去「本体建模层」补齐概念并发布后，它们会自动重新纳入校验。')
                if skipped else ''}

    # 将选定本体和时间、过滤条件命中的知识组成本地 RDF 数据集，供熟悉 SPARQL 的用户查询。
    # 服务只支持本地 SELECT 和 ASK，并拦截远程数据集、联邦查询和更新语句，确保查询范围与工作台一致。
    # ASK 返回布尔值，SELECT 返回列名与最多 1000 行。限制结果规模，防止查询把整个图一次塞给客户端。
    @router.post('/api/projects/{project_id}/sparql')
    def sparql(project_id: str, request: Sparql):
        version = repository.get_ontology(project_id, request.ontology_id)
        return Ontology(version['turtle']).query(service.scoped(project_id, request.model_dump()), request.query)

    app.include_router(router)
