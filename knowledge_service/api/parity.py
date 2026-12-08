"""探索、迁移、治理与持久化任务的 HTTP 契约。"""
from typing import Annotated, Literal

from anyio import CapacityLimiter, to_thread
from pydantic import Field, field_validator
from fastapi import APIRouter, File, Form, Header, Query, UploadFile, Request as HttpRequest
from .audit_identity import audit_actor, audit_identity
from fastapi.responses import StreamingResponse, FileResponse
from ..domain.entity_identity import DuplicateReviewRequired
from ..models import Request, Scope, Ingest, Question, RetrievalOptions
from ..services.explorer import Explorer
from ..services.governance import Governance
from ..services.jobs import Jobs
from ..services.job_handlers import job_handlers
from ..services.reclassify import Reclassify
from ..services.answers import stream_events



# 资料库的渐进检索保存一串已应用的搜索条件。每一步有自己的关键词、检索模式和相关性设置。
# 搜索词先去除首尾空白，空白输入会被拒绝，避免产生没有实际条件的历史步骤。
class SourceSearchStep(RetrievalOptions):
    query: str = Field(min_length=1,max_length=2000)
    retrieval_mode: Literal['keyword','semantic','hybrid']

    @field_validator('query')
    @classmethod
    def nonempty_query(cls,value):
        if not value.strip():
            raise ValueError('搜索词不能为空')
        return value.strip()


# Scope 表示项目内的时间与业务筛选，相关性设置用于排序。这里额外限制条件链长度，以控制一次重放的查询开销。
class SourcesScope(Scope, RetrievalOptions):
    search_steps: list[SourceSearchStep] = Field(default_factory=list,max_length=7)


# 局部图从某个实体向外沿关系走若干次，每经过一条边计一跳。0 跳可查看根实体。属性可省略、显示摘要或展开。
class Subgraph(Scope):
    node_id:str|None=None
    hops:int=Field(default=1,ge=0,le=5)
    attribute_mode:Literal['none','summary','expanded']='summary'
    entity_type:str|None=None
    predicate:str|None=None

# 脑图必须指定一条根实体记录。深度限制树中根到叶的距离，防止关系密集时单次请求生成过多分支。
class Mindmap(Scope):
    root_id:str
    depth:int=Field(default=3,ge=0,le=5)

class Resolve(Scope):
    text:str=Field(min_length=1,max_length=500)
    threshold:float=Field(default=.7,ge=0,le=1)

class Alias(Request):
    entity_id:str
    alias:str
    expected_version:int=Field(ge=1)

# keep_id 是保留的实体，drop_id 是融入其中的实体。expected_versions 描述审核时看到的修订。
# 融合预览指纹还可以绑定关系、属性等依赖，确认动作据此判断预览是否已经过期。
class Merge(Request):
    keep_id:str
    drop_id:str
    expected_versions:dict[str,int]
    attribute_winners:list[str]=[]
    preview_fingerprint:str|None=Field(default=None,min_length=64,max_length=64)
    confirmed_identity:bool=False

# 重复组可以在整个项目中查看，也可以限定某份资料和可选的固定版本。
# 在资料范围内复核时，within 看资料内的成员，related 可把与该资料有关的跨来源成员带入同一组。
class DuplicateScope(Request):
    document_id: str | None = Field(default=None, min_length=1, max_length=200)
    document_version_id: str | None = Field(default=None, min_length=1, max_length=200)
    document_mode: Literal['within', 'related'] | None = None

class DuplicateScan(DuplicateScope):
    limit:int=Field(default=20,ge=1,le=50)
    cursor:str|None=Field(default=None,max_length=10000)

class DuplicateGroup(Request):
    key:str=Field(min_length=1,max_length=10000)

class DuplicateDeferral(DuplicateGroup):
    membership: str = Field(pattern='^[a-f0-9]{64}$')

class DuplicateRestore(DuplicateScope):
    id: str = Field(pattern='^duplicate-deferred:[a-f0-9]{64}:[a-f0-9]{64}$')

class DuplicatePreviewBatch(Request):
    keys: list[Annotated[str, Field(min_length=1, max_length=10000)]] = Field(min_length=1, max_length=20)

class DuplicateConfirmGroup(DuplicateGroup):
    preview_fingerprint:str=Field(pattern='^[a-f0-9]{64}$')

class DuplicateConfirm(Request):
    groups:list[DuplicateConfirmGroup]=Field(min_length=1,max_length=20)

PartitionEntityId = Annotated[str, Field(min_length=1, max_length=200)]


# assignments 为每个组员指定所在子组的保留实体。审核人可以保留多个独立实体，只合并确实属于同一对象的成员。
# 提交预览时同时提供每个涉及实体的修订号，服务据此核对分组针对的是当前记录。
class DuplicatePartition(DuplicateGroup):
    assignments: dict[PartitionEntityId, PartitionEntityId] = Field(min_length=2, max_length=20)
    expected_versions: dict[PartitionEntityId, Annotated[int, Field(strict=True, ge=1)]] = Field(min_length=2, max_length=20)


class DuplicatePartitionConfirm(DuplicatePartition):
    preview_fingerprint: str = Field(pattern='^[a-f0-9]{64}$')

class DuplicateMembers(DuplicateGroup):
    limit:int=Field(default=10,ge=1,le=20)
    after_id:str|None=Field(default=None,min_length=1,max_length=200)

class DuplicateSources(DuplicateGroup):
    preview_fingerprint:str|None=Field(default=None,pattern='^[a-f0-9]{64}$')
    entity_id:str=Field(min_length=1,max_length=200)
    expected_version_id:str=Field(min_length=1,max_length=200)
    limit:int=Field(default=10,ge=1,le=20)
    cursor:str|None=Field(default=None,max_length=5000)

class ConflictMemberRead(Scope):
    expected_version_id:str|None=Field(default=None,max_length=200)
    limit:int=Field(default=10,ge=1,le=50)
    cursor:str|None=Field(default=None,max_length=5000)

class ConflictPage(Scope):
    limit:int=Field(default=20,ge=1,le=50)
    cursor:str|None=Field(default=None,max_length=200)
    entity_id:str|None=Field(default=None,min_length=1,max_length=200)

# 属性冲突是同一实体的单值属性出现了多个候选值。审核时逐个值选择接受或拒绝，并可明确修订业务生效时间。
class ConflictDecision(Request):
    attribute_id:str=Field(min_length=1,max_length=200)
    decision:Literal['accept','reject']
    valid_from:str|None=None
    valid_until:str|None=None

# 冲突集合自身和成员分别有版本。提交时带上看到的全体成员与各自决定，服务可发现遗漏、并发修改和来源支持变化。
class ConflictResolve(Request):
    expected_version:int=Field(ge=1)
    expected_members:list[dict]=Field(min_length=2,max_length=100)
    decisions:list[ConflictDecision]=Field(min_length=2,max_length=100)
    reason:str=Field(min_length=1,max_length=2000)

class Delete(Request):
    record_id:str
    expected_version:int=Field(ge=1)

class Restore(Delete):
    version:int=Field(ge=1)

class Snapshot(Request):
    name:str=Field(default='手动快照',min_length=1,max_length=200)

class Evaluate(Scope):
    entities:list[str]=Field(default_factory=list,max_length=10000)
    relations:list[tuple[str,str,str]]=Field(default_factory=list,max_length=10000)

class ReclassifyGroups(Request):
    """C2 受控重分类：要迁哪几组（分组 key 由面板给出）。**没有默认值** —— 默认不跑。"""
    groups:list[str]=Field(default_factory=list,max_length=500)

class ReclassifyApply(ReclassifyGroups):
    pass


def install(app,service):
    router=APIRouter(prefix='/api')
    # Large overview reads can run for much longer than directory and scope reads.
    dashboard_budget = CapacityLimiter(1)
    explorer=Explorer(service);governance=Governance(service)
    jobs=Jobs(service.data, handlers=job_handlers(service, app.state.document_uploads),
              llm_models=service.llm_models)
    reclassify=Reclassify(service)
    app.state.jobs=jobs
    from ..models import IngestBatchConcurrency, IngestBatchCreate, IngestItemRetry, UploadOptions
    from ..services.ingest_batches import IngestBatches, capabilities, public_batch, public_item
    from ..services.ingest_batch_runner import IngestBatchRunner
    # 批次限制在装配时统一创建，上传接口使用它校验输入，执行器用同一组设置限制文档、语言模型和 OCR 的并发。
    limits=capabilities()
    batches=IngestBatches(service,service.data.ingest_batches,limits,app.state.source_documents)
    app.state.ingest_batches=batches
    app.state.ingest_batch_runner=IngestBatchRunner(service,service.data.ingest_batches,
        service.data.ingest_checkpoints,app.state.source_documents,
        document_limit=limits.server_concurrency_limit,llm_limit=limits.llm_concurrency_limit,
        ocr_limit=limits.ocr_concurrency_limit,file_limit=limits.max_file_bytes)

    # 上传页面据此显示本次部署支持的文件类型、大小和并发选项。
    # 图片文字识别 OCR 和视频语音识别 ASR 还取当前适配器的可用性，避免前端写死环境相关的能力。
    @router.get('/ingest/capabilities')
    def ingest_capabilities(project_id: str | None = None):
        from ..services.discovery_context import window_budget
        result=limits.model_dump()
        result['llm_concurrency_limit'] = app.state.ingest_batch_runner.llm_concurrency_settings()['shared_limit']
        result['discovery_context'] = {'default_window_tokens': window_budget(None),
                                       'min_window_tokens': 1024, 'max_window_tokens': 262144}
        result['discovery_token_counting'] = True
        result['bulk_reprocessing_concurrency'] = True
        if project_id is not None:
            service.data.get_project(project_id)
        sources = app.state.source_documents
        ocr = sources.image_ocr.adapter_for(project_id)
        asr = sources.video_asr.adapter_for(project_id)
        result['ocr_available']=ocr.available()
        result['asr_available']=asr.available()
        result['ocr_max_pixels']=getattr(ocr,'max_pixels',limits.ocr_max_pixels)
        return result

    # 先创建一批用同一组默认参数处理的资料，记录发起账号并返回批次。
    # 文件随后由上传接口登记，开始处理由 start 明确触发，调用方有机会先核对批次成员和参数。
    @router.post('/projects/{p}/ingest-batches',status_code=201)
    def create_ingest_batch(p:str,request:IngestBatchCreate,http:HttpRequest):
        return public_batch(batches.create(p,request.settings,audit_actor(http)))

    # 项目任务页按页读取处理批次。每项返回公开状态，next_cursor 指向下一页。为 null 时客户端可以结束分页。
    # 读取使用独立会话，进度轮询无需复用业务写入所用的会话。
    @router.get('/projects/{p}/ingest-batches')
    def list_ingest_batches(p:str,limit:int=Query(50,ge=1,le=1000),cursor:int=Query(0,ge=0)):
        with service.independent_read_view() as reader:
            reader.data.get_project(p)
            result=reader.data.ingest_batches.list_batches(p,limit,cursor)
        result['items']=[public_batch(row) for row in result['items']]
        result['next_cursor']=str(cursor+len(result['items'])) if cursor+len(result['items'])<result['total'] else None
        return result

    # 按项目和批次 ID 读取一批资料的当前状态、计数与实际并发。适合重载详情或核对批次动作是否已生效。
    @router.get('/projects/{p}/ingest-batches/{batch_id}')
    def get_ingest_batch(p:str,batch_id:str):
        with service.independent_read_view() as reader:
            result=batches.get(p,batch_id,data=reader.data)
        return public_batch(result)

    @router.patch('/projects/{p}/ingest-batches/{batch_id}/concurrency')
    def configure_ingest_batch_concurrency(p:str,batch_id:str,body:IngestBatchConcurrency):
        return public_batch(batches.configure_concurrency(p,batch_id,body.requested_concurrency))

    # 接收 multipart 文件及其 JSON 配置，先按上传模型校验覆盖参数，再登记原件供后续处理。
    # files 和 items 都指向同一个入口。Idempotency-Key 可让网络重发复用登记结果。未提供时服务使用内容摘要作为登记键。
    @router.post('/projects/{p}/ingest-batches/{batch_id}/files',status_code=201)
    @router.post('/projects/{p}/ingest-batches/{batch_id}/items',status_code=201)
    def upload_ingest_file(p:str,batch_id:str,file:UploadFile=File(...),options:str=Form('{}'),
                           idempotency_key:str|None=Header(None,alias='Idempotency-Key')):
        import json
        raw=json.loads(options)
        # Per-file overrides reuse the legacy upload validation and forbid transport/private keys.
        UploadOptions.model_validate(raw)
        return batches.upload(p,batch_id,file,idempotency_key,raw)

    # 按批次分页查看文件，可用状态或条目 ID 缩小读取范围。include_batch 可同时取得批次摘要，summary_only 用于只需轻量结果的列表。
    # 界面使用 queued、completed、needs_attention 等状态，读取时转成存储端口径，返回时再统一映射回公开表示。
    @router.get('/projects/{p}/ingest-batches/{batch_id}/items')
    def list_ingest_items(p:str,batch_id:str,limit:int=Query(50,ge=1,le=1000),
                          cursor:int=Query(0,ge=0),status:str|None=None,item_id:str|None=None,
                          include_batch:bool=False,summary_only:bool=False):
        internal={'queued':'pending','staged':'pending','completed':'succeeded','needs_attention':'failed'}.get(status,status)
        with service.independent_read_view() as reader:
            reader.data.get_project(p)
            result=reader.data.ingest_batches.list_items(p,batch_id,limit,cursor,internal,item_id=item_id,
                                                         include_batch=include_batch,summary_only=summary_only)
        if include_batch:
            result['batch']=public_batch(result['batch'])
        result['items']=[public_item(row) for row in result['items']]
        result['next_cursor']=str(cursor+len(result['items'])) if cursor+len(result['items'])<result['total'] else None
        return result

    # 只给指定文件安排重试。模式区分从检查点恢复、重跑失败切片与重新处理整份文件。
    # 202 表示重新入队，稍后通过批次或条目状态检查是否完成。
    @router.post('/projects/{p}/ingest-batches/{batch_id}/items/{item_id}/retry',status_code=202)
    def retry_ingest_item(p:str,batch_id:str,item_id:str,request:IngestItemRetry):
        return public_batch(batches.retry(p,batch_id,item_id,request.mode))

    # 批次级操作控制后续处理。开始和继续时按服务器上限确定实际并发，retry-failed 将失败条目重新排队。
    # 返回的是操作后的批次状态，单份资料最后的结果仍需通过条目接口读取。
    @router.post('/projects/{p}/ingest-batches/{batch_id}/{action}',status_code=202)
    def control_ingest_batch(p:str,batch_id:str,action:Literal['start','pause','resume','cancel','retry-failed']):
        return public_batch(batches.control(p,batch_id,action))

    # 为工作台的图表和图谱提供项目随包分发的 ECharts 脚本。使用固定本地路径，浏览器可以在同源下加载确定的版本。
    @app.get('/vendor/echarts.min.js')
    def echarts():
        from pathlib import Path
        return FileResponse(Path(__file__).resolve().parents[1]/'web/vendor/echarts.min.js',media_type='application/javascript')

    # P1（2026-10-04）：本体建模层单画布用 Cytoscape.js 做图编辑，vendor 是逐文件显式路由
    # （不是目录映射），所以新库要在这里补一条，否则 /vendor/cytoscape.min.js 会 404、画布渲染不出来。
    @app.get('/vendor/cytoscape.min.js')
    def cytoscape():
        from pathlib import Path
        return FileResponse(Path(__file__).resolve().parents[1]/'web/vendor/cytoscape.min.js',media_type='application/javascript')



    # 按任务 ID 读取持久化状态和结果。页面重载后仍可查到，适合恢复进度界面或读取已结束任务的结果。
    @router.get('/jobs/{job_id}')
    def job(job_id:str):return service.data.get_artifact('job',job_id)

    # 按任务类型和当前状态请求取消、重试或继续。202 表示控制请求已受理，客户端随后读取任务状态确认实际执行结果。
    @router.post('/jobs/{job_id}/{action}', status_code=202)
    def control_job(job_id: str, action: Literal['retry','cancel','resume']):
        return jobs.control(job_id, action)

    # 用 SSE 长连接向浏览器推送任务状态。第一次连接先交付持久化快照，客户端可以从任务中途接上。
    # 已结束时补发终态后关闭。执行在另一进程或本地队列暂无事件时，定期回读数据库补齐进度。
    @router.get('/jobs/{job_id}/stream')
    def job_stream(job_id:str):
        """SSE：实时推送某个后台任务的进度／完成／失败。

        替代前端每 2 秒轮询：任务跑多久就推多久，无超时窗口。
        连接建立时先回放任务当前快照（状态/进度/阶段），再实时推送。
        """
        import queue as queue_lib
        # 先确认任务存在（不存在会抛 KeyError → 404）
        snapshot=service.data.get_artifact('job',job_id)

        def sse(event_type,payload):
            import json as _json
            return ('event: '+event_type+'\ndata: '
                    +_json.dumps(payload,ensure_ascii=False)+'\n\n')

        def generate():
            q=jobs.subscribe(job_id)
            try:
                # ① 回放当前快照：客户端中途打开也能立刻看到已有进度
                yield sse('snapshot',{
                    'id':snapshot['id'],'kind':snapshot.get('kind'),
                    'status':snapshot['status'],'progress':snapshot.get('progress',0),
                    'stage':snapshot.get('stage',''),'error':snapshot.get('error'),
                })
                # 任务在连接前就已结束：补一个终态事件后收尾
                if snapshot['status'] in ('completed','failed','interrupted','cancelled'):
                    yield sse('completed' if snapshot['status']=='completed' else 'failed',{
                        'status':snapshot['status'],
                        'progress':100 if snapshot['status']=='completed' else snapshot.get('progress',0),
                        'error':snapshot.get('error')})
                    return
                # ② 实时消费订阅队列（阻塞读，靠心跳保活；客户端断开时 GeneratorExit）
                while True:
                    try:
                        message=q.get(timeout=1)
                    except queue_lib.Empty:
                        # Another instance may own this task. Persisted state
                        # also handles cancellation, which invalidates a lease
                        # without publishing on this process-local queue.
                        # 订阅队列只存在于当前进程。回读权威状态也能发现其他实例的进度和取消，空闲时仍发心跳维持响应。
                        fresh=service.data.get_artifact('job',job_id)
                        if fresh['status'] in ('completed','failed','interrupted','cancelled'):
                            yield sse('completed' if fresh['status']=='completed' else 'failed',{
                                'status':fresh['status'],'progress':fresh.get('progress',0),
                                'error':fresh.get('error')})
                            return
                        if fresh.get('updated_at')!=snapshot.get('updated_at'):
                            yield sse('progress',{
                                'status':fresh['status'],'progress':fresh.get('progress',0),
                                'stage':fresh.get('stage',''),'error':fresh.get('error')})
                            snapshot.update(fresh)
                        yield ': keep-alive\n\n'
                        continue
                    event_type=message['event']
                    yield sse(event_type,{key:value for key,value in message.items() if key!='event'})
                    if event_type in ('completed','failed'):
                        return
            except GeneratorExit:
                raise
            finally:
                # 浏览器断开或收到终态后都要释放本次订阅队列，避免后续进度持续堆积到无人消费的连接。
                jobs.unsubscribe(job_id,q)

        return StreamingResponse(
            generate(),media_type='text/event-stream',
            headers={'Cache-Control':'no-cache','X-Accel-Buffering':'no','Connection':'keep-alive'})

    # 运行页读取最近 100 条后台任务。限制数量用于首屏展示，已知任务 ID 的详情和持续进度由各自接口提供。
    @router.get('/jobs')
    def all_jobs():
        return {'jobs': jobs.recent(limit=100)}

    # 在项目内列出持久化后台任务，供项目详情或运维页查看摄取、索引等已登记的工作。先核对项目存在。
    @router.get('/projects/{p}/jobs')
    def project_jobs(p:str):
        service.data.get_project(p)
        return {'jobs':service.data.list_artifacts('job',p)}

    # 给已经有文字的调用方预演切片策略和文档时间识别。响应给出完整切片数、前 20 片以及所用大小和重叠参数。
    # 预览与正式摄取共用切片函数，录入前能看到相同策略下的实际分段效果。
    @router.post('/projects/{p}/documents/preview')
    def preview_document(p:str,request:Ingest):
        service.data.get_project(p)
        from ..services.chunking import split_document
        from ..services.document_temporal import document_time_preview
        chunks=split_document(request.text, request.model_dump())
        return {'total':len(chunks),'chunks':chunks[:20],'preview_limit':20,
                'document_time':document_time_preview(request.text, request.model_dump()),
                'strategy':request.chunk_strategy,'chunk_size':request.chunk_size,'chunk_overlap':request.chunk_overlap}

    # 上传文件后可以查看原文、切片或两者组合。对知识包可用 package_path 定位包内预览对象。
    # 路由复用上传选项校验与预览服务，使文件格式、解析选项及限制按同一口径处理。
    @router.post('/projects/{p}/documents/upload/preview')
    def preview_upload(p: str, file: UploadFile = File(...), options: str = Form('{}'),
                       package_path: str | None = Form(None),
                       preview_view: Literal['source', 'chunks', 'combined'] = Form('combined')):
        service.data.get_project(p)
        uploads = app.state.document_uploads
        parsed_options = uploads.parse_options(options)
        from ..services.document_preview import preview_upload as build_upload_preview
        return build_upload_preview(uploads, file, parsed_options, limits, package_path, preview_view)

    # 兼容单文件异步摄取入口。先暂存文件，队列保存路径、原文件名、大小与摘要，以便后台进程重新打开并校验输入。
    # 任务登记失败时立即清理这次暂存文件，避免产生没有任务引用的原件副本。
    @router.post('/projects/{p}/documents/upload/jobs', status_code=202)
    def document_upload_job(p: str, file: UploadFile = File(...), options: str = Form('{}')):
        service.data.get_project(p)
        uploads = app.state.document_uploads
        parsed_options = uploads.parse_options(options)
        staged = uploads.stage(file)


        try:
            return jobs.enqueue('ingest_upload', {
                'staged': {'path': str(staged.path), 'original_name': staged.original_name,
                           'size': staged.size, 'digest': staged.digest},
                'options': parsed_options.model_dump()}, p)
        except Exception:
            uploads.discard(staged)
            raise

    # 给已经提取好正文的客户端，直接把标题、正文和摄取设置持久化后排队。
    # 模型抽取、实体消歧与正式写入都在任务执行阶段完成，202 响应可用于后续查询进度。
    @router.post('/projects/{p}/documents/jobs',status_code=202)
    def document_job(p:str,request:Ingest):
        service.data.get_project(p)
        return jobs.enqueue('ingest',request.model_dump(),p)

    # 按当前项目和筛选范围汇总运行面板需要的数据。范围走统一的 Scope 校验，使面板统计可与相同条件下的记录和资料读取对照。
    @router.post('/projects/{p}/dashboard')
    async def dashboard(p: str, request: Scope):
        return await to_thread.run_sync(explorer.dashboard, p, request.model_dump(),
                                        limiter=dashboard_budget)

    # 资料库按筛选、状态和游标读取目录。指定 document_id 时按资料精确查找。有搜索词时可选择关键词、语义或混合检索。
    # 附带 search_steps 时，服务会先回放已应用的条件链。分页沿用同样的项目、范围和顺序，便于继续筛选或定位资料。
    @router.post('/projects/{p}/sources')
    def sources(p:str,request:SourcesScope,limit:int=50,cursor:str|None=None,
                summary_only:bool=False,state:str='all',document_id:str|None=None,
                query:str=Query(default='',max_length=2000),
                retrieval_mode:Literal['keyword','semantic','hybrid']='keyword',
                file_type:Literal['pdf','word','markdown','text','html','image','video','zip']|None=None):
        return explorer.sources(p,request.model_dump(exclude={'search_steps'}),limit=limit,cursor=cursor,
            summary_only=summary_only,state=state,document_id=document_id,query=query,file_type=file_type,
            retrieval_mode=retrieval_mode,search_steps=[step.model_dump() for step in request.search_steps])

    # 给图谱页面提供当前范围内的局部图，根实体、最大跳数和属性显示档位独立传入。
    # 跳数和属性展开方式改变返回内容的规模，时间与业务范围仍用于判断哪些正式记录可见。
    @router.post('/projects/{p}/subgraph')
    def subgraph(p:str,request:Subgraph):return explorer.graph(
        p,request.model_dump(exclude={'node_id','hops','attribute_mode'}),
        request.node_id,request.hops,request.attribute_mode)

    # 把根实体周围的关系转换为树，分支保留关系名及方向。
    # 同一实体可出现在不同分支。服务限制每枝和整棵树的节点数，用 truncated 提醒调用方结果是有界视图。
    @router.post('/projects/{p}/mindmap')
    def mindmap(p:str,request:Mindmap):return explorer.mindmap(p,request.model_dump(),request.root_id,request.depth)

    # 输入待查的名称、项目范围和语义相似度阈值，先检查同名与别名。没有精确匹配才走语义候选。
    # 结果区分唯一匹配、多条精确匹配及相似候选，方便人工判断是否复用已有实体。
    @router.post('/projects/{p}/resolve')
    def resolve(p:str,request:Resolve):return governance.resolve(p,request.text,request.model_dump(),request.threshold)

    # 将业务中使用的另一种叫法加入现有实体，并产生正式修订。
    # 服务用 expected_version 避免盖掉刚保存的别名，也会拦截与其他实体已有名称或别名相冲突的输入。
    @router.post('/projects/{p}/aliases')
    def alias(p:str,request:Alias):return governance.alias(p,request.entity_id,request.alias,request.expected_version)

    # 人工确认两个实体指向同一对象时，保留指定实体，并把被融合实体关联的知识及来源纳入同一操作。
    # 服务重查两者修订和预览依赖。可选择属性冲突中的胜出值，或用最新指纹只确认身份并留下属性冲突继续审核。
    @router.post('/projects/{p}/merge')
    def merge(p:str,request:Merge,http_request:HttpRequest):return governance.merge(
        p,request.keep_id,request.drop_id,request.expected_versions,
        attribute_winners=request.attribute_winners, preview_fingerprint=request.preview_fingerprint,
        confirmed_identity=request.confirmed_identity,
        actor=audit_actor(http_request))

    # 先检查两个实体能否融合，并返回受影响的关系与属性数量、属性冲突、预期版本和预览指纹。
    # 审核人可先判断影响，再提交确认。预览依赖的记录被修改时，确认流程会要求重新核对。
    @router.post('/projects/{p}/merge/preview')
    def merge_preview(p:str,request:Merge):return governance.merge_preview(
        p,request.keep_id,request.drop_id,request.expected_versions)

    # 按同一项目和可选资料范围分批寻找疑似重复实体，返回分组，作为人工审核的起点。
    # 请求绑定当前账号的暂缓记录，个人暂缓不影响其他审核人的队列。沿返回游标继续浏览。
    @router.post('/projects/{p}/duplicates/scan')
    def duplicate_scan(p: str, request: DuplicateScan, http_request: HttpRequest):
        return governance.scan_duplicates(p, reviewer=audit_identity(http_request)['id'], **request.model_dump())

    # 列出当前审核人暂缓处理的重复组。通过 limit 和 before 翻页，可以从历史暂缓记录恢复审核。
    @router.get('/projects/{p}/duplicates/deferred')
    def duplicate_deferred(p: str, http_request: HttpRequest,
                           limit: int = Query(20, ge=1, le=50),
                           before: int | None = Query(None, ge=1, le=2**63 - 1)):
        return governance.deferred_duplicate_groups(p, reviewer=audit_identity(http_request)['id'],
                                                    limit=limit, before=before)

    # 把某个待核对分组暂时移出当前审核人的处理列表。请求带分组键和成员摘要，暂缓记录因此能对应当时实际见到的成员。
    @router.post('/projects/{p}/duplicates/deferred/defer')
    def duplicate_defer(p: str, request: DuplicateDeferral, http_request: HttpRequest):
        return governance.defer_duplicate_group(p, request.key, request.membership,
                                               reviewer=audit_identity(http_request)['id'])

    # 撤销当前审核人的暂缓决定，将该组带回对应资料范围的审核流程。
    # 使用暂缓记录 ID 定位，不影响实体、关系或其他审核人的决定。
    @router.post('/projects/{p}/duplicates/deferred/restore')
    def duplicate_restore(p: str, request: DuplicateRestore, http_request: HttpRequest):
        return governance.restore_duplicate_group(p, request.id, reviewer=audit_identity(http_request)['id'],
                                                  **request.model_dump(exclude={'id'}))

    # 读取单组融合的候选保留实体、成员来源、影响记录、属性冲突及预览指纹。
    # 需要补充人工判断时，将原因作为该组的预览结果返回，界面可以在原分组中展示阻断信息。
    @router.post('/projects/{p}/duplicates/preview')
    def duplicate_preview(p:str,request:DuplicateGroup):
        try:
            return governance.preview_duplicate_group(p,request.key)
        except DuplicateReviewRequired as exc:
            return exc.result(request.key)

    # 为已选的多个重复组一次返回逐组预览，每组都有自己的结果与可提交的指纹。
    # 个别组缺失、冲突或已变化时，其他组仍可显示各自预览，用户能针对失败组继续复核。
    @router.post('/projects/{p}/duplicates/preview-batch')
    def duplicate_preview_batch(p: str, request: DuplicatePreviewBatch):
        return governance.preview_duplicate_groups(p, request.keys)

    # 根据每组的最新预览指纹执行融合。服务先检查选中组之间是否有重复成员，再逐组提交。
    # 结果可能同时包含成功和失败。调用方要逐组展示状态，提交状态未确认时先刷新再决定是否重试。
    @router.post('/projects/{p}/duplicates/confirm')
    def duplicate_confirm(p:str,request:DuplicateConfirm,http_request:HttpRequest):
        return governance.confirm_duplicate_groups(p,[g.model_dump() for g in request.groups],actor=audit_actor(http_request))

    # 当一组同名实体实际代表多个对象时，提交每位成员的目标实体和当前修订，预览拆组后各子组合并的影响。
    # 审核人可检查各子组的保留实体、受影响的关系与属性，再决定是否提交。
    @router.post('/projects/{p}/duplicates/partition/preview')
    def duplicate_partition_preview(p: str, request: DuplicatePartition):
        return governance.preview_duplicate_partition(p, **request.model_dump())

    # 提交已预览的成员划分与指纹，融合归到同一保留实体的成员。
    # 指纹和各成员修订保护审核人已经确认的分组内容，实体发生变化时需重新预览。
    @router.post('/projects/{p}/duplicates/partition/confirm')
    def duplicate_partition_confirm(p: str, request: DuplicatePartitionConfirm, http_request: HttpRequest):
        return governance.confirm_duplicate_partition(p, **request.model_dump(), actor=audit_actor(http_request))

    # 按分组及实体版本分页查看资料来源，方便从原文判断同名实体是否确实是同一个对象。
    # 可沿用融合预览的指纹，来源游标绑定该上下文，避免把新成员或另一版本的证据拼进当前结果。
    @router.post('/projects/{p}/duplicates/sources')
    def duplicate_sources(p:str,request:DuplicateSources):return governance.duplicate_sources(p,**request.model_dump())

    # 重复组成员较多时从 after_id 继续读取，每页附少量来源和关系上下文。
    # 成员列表与真正融合确认分开，让审核者逐步调查大型分组。
    @router.post('/projects/{p}/duplicates/members')
    def duplicate_members(p:str,request:DuplicateMembers):return governance.duplicate_members(p,**request.model_dump())

    # 按项目时间和业务范围读取属性冲突清单，可指定某个实体进一步缩小结果。
    # 页大小和游标只负责翻页，范围条件用来判定冲突是否属于当前查看窗口。
    @router.post('/projects/{p}/attribute-conflicts')
    def conflict_page(p:str,request:ConflictPage):
        scope = request.model_dump(exclude={'limit', 'cursor', 'entity_id'})
        return governance.conflict_page(p, scope, limit=request.limit, cursor=request.cursor,
                                        entity_id=request.entity_id)

    # 打开一个冲突集合，查看冻结的候选值、来源状态以及当前审查需要的版本信息。
    # 解决冲突前先读取详情，确认阶段会根据这些版本发现后续修改。
    @router.post('/projects/{p}/attribute-conflicts/{set_id}/read')
    def conflict_read(p:str,set_id:str,request:Scope):
        return governance.conflict_read(p, set_id, request.model_dump())

    # 查看指定冲突值的记录。expected_version_id 可固定审核人点开的版本，避免值刚被修改时面板展示另一条修订。
    @router.post('/projects/{p}/attribute-conflicts/{set_id}/members/{record_id}/read')
    def conflict_member(p:str,set_id:str,record_id:str,request:ConflictMemberRead):
        scope = request.model_dump(exclude={'expected_version_id', 'limit', 'cursor'})
        return governance.conflict_member(p, set_id, record_id, scope,
                                          expected_version_id=request.expected_version_id)

    # 按冲突集合、成员及固定版本分页取该值的来源支持。来源可能很多，打开单个值时才取证据，可降低初始冲突列表开销。
    @router.post('/projects/{p}/attribute-conflicts/{set_id}/members/{record_id}/sources')
    def conflict_sources(p:str,set_id:str,record_id:str,request:ConflictMemberRead):
        scope = request.model_dump(exclude={'expected_version_id', 'limit', 'cursor'})
        return governance.conflict_sources(p, set_id, record_id, scope, expected_version_id=request.expected_version_id,
                                           limit=request.limit, cursor=request.cursor)

    # 提交整个冲突集合的逐值接受或拒绝决定，以及审核理由。服务复核集合、成员和来源版本，然后一起保存事实修订与裁决。
    # 保留请求中未传字段与显式传 null 的区别，只有明确提交的新业务时间才覆盖原值。
    @router.post('/projects/{p}/attribute-conflicts/{set_id}/resolve')
    def conflict_resolve(p:str,set_id:str,request:ConflictResolve,http_request:HttpRequest):
        from ..services.attribute_conflicts import AttributeConflicts
        return AttributeConflicts(service).resolve(p,set_id,request.model_dump(exclude_unset=True),actor=audit_actor(http_request))

    # 从知识台账软删除一条版本化记录。服务核对预期修订并处理相关端点、属性或来源依赖，保留历史和操作回执便于追溯。
    @router.post('/projects/{p}/delete')
    def delete(p:str,request:Delete):return governance.delete(p,request.record_id,request.expected_version)

    # 把指定旧版本的内容恢复成新的当前修订。调用方还要提交当前预期版本，避免点恢复期间的编辑无声丢失。
    @router.post('/projects/{p}/restore')
    def restore(p:str,request:Restore):return governance.restore(p,request.record_id,request.version,request.expected_version)

    # 列出项目中的治理操作审计项，用来查找合并、删除或重分类的操作编号与执行记录。
    @router.get('/projects/{p}/operations')
    def operations(p:str):return {'operations':governance.operations(p)}

    # 打开一笔操作的前后快照及重定向信息，便于审核具体改了哪些事实和实体指向。读取历史记录时按项目限定操作 ID。
    @router.get('/projects/{p}/operations/{operation_id}')
    def operation_detail(p:str,operation_id:str):return governance.operation_detail(p,operation_id)

    # 台账的疑似重复入口按规范化名称和类型列出同名组。快速统计遵循固定的精确分组规则，复杂复核可以改用分页扫描和预览接口。
    @router.get('/projects/{p}/duplicate-groups')
    def duplicate_groups(p:str):return {'groups':governance.duplicate_groups(p)}

    # 列出哪些实体类型、关系或属性概念仍未能在已发布本体中解析，以及受影响的知识。
    # 这些状态随正式本体发布重新推导，页面可以从清单进入本体建模继续处理。
    @router.get('/projects/{p}/structure-pending')
    def structure_pending(p:str):
        """C1 待建模收件箱：抽出来但本体里还没有的概念，各被哪些知识用到。

        只读：这里**不提供**"手动清除"接口 —— 概念进了本体（发布新版本）以后状态自动变
        「已解除」，两个清除入口必然打架。
        """
        return service.structure_pending_report(p)

    # 新本体发布后，已有记录仍按原本体版本保存。迁移面板先按旧版本和类型列出可保留、可映射或暂不可迁的分组。
    # 读取计划不触发迁移，用户按实际需要挑选要调整的旧知识。
    @router.get('/projects/{p}/reclassify')
    def reclassify_plan(p:str):
        """C2 受控重分类 · 面板：还挂在旧版本体上的知识，按旧类型分组，逐组给处置。

        只读。三档处置见 services/reclassify.py：原样搬到新版本 / 按替代映射改类型 /
        没有去处（没有去处的**不会**被迁移，页面会如实说"先去本体建模层建概念"）。
        这里是"默认不跑"里的"看"：不点下面的确认就什么都不会发生。
        """
        service.data.get_project(p)
        return reclassify.plan(p)

    # 对选中分组在当前本体下模拟类型迁移，返回预计修改数量及校验结果。
    # 确认时仍需按当前状态复核，以处理预览之后发生的记录或本体变化。
    @router.post('/projects/{p}/reclassify/preview')
    def reclassify_preview(p:str,request:ReclassifyGroups):
        """C2 预演（干跑）：这几组迁过去会不会被本体校验拦下。**不写任何东西**。

        用的是与真正写入同一个校验函数，所以"预演通过 → 写入不会被拦"是硬承诺。
        """
        service.data.get_project(p)
        return reclassify.preview(p,request.groups)

    # 正式迁移只处理明确选中的分组。服务再次核对约束，为各条知识生成新修订，并返回本次操作和撤销入口所需的编号。
    @router.post('/projects/{p}/reclassify')
    def reclassify_apply(p:str,request:ReclassifyApply,http_request:HttpRequest):
        """C2 迁移：把选中的组迁到当前本体。

        每条记录**产生新版本**（不原地改），整批写成**一条**操作 —— 撤销走
        ``POST /operations/{operation_id}/undo``（与合并/删除同一套回滚通道）。
        """
        service.data.get_project(p)
        return reclassify.apply(p,request.groups,audit_actor(http_request))

    # 按项目操作编号撤销一笔可逆治理操作。服务利用当时的审计快照并核对现有记录，避免回滚已被后续操作改变的状态。
    @router.post('/projects/{p}/operations/{operation_id}/undo')
    def undo(p:str,operation_id:str):return governance.undo_merge(p,operation_id)

    # 手动创建具名的项目备份点，服务保留当前记录和本体清单。
    # 创建响应只返回摘要，界面可以直接展示备份时间、记录数和快照 ID。
    @router.post('/projects/{p}/snapshots')
    def snapshot(p:str,request:Snapshot):return explorer.snapshot(p,request.name)

    # 读取项目备份点摘要，可用 before 继续翻页。只给出翻页位置时采用默认页大小，避免翻页请求一次返回余下全部记录。
    @router.get('/projects/{p}/snapshots')
    def snapshots(p: str, limit: int | None = Query(None, ge=1, le=100),
                  before: int | None = Query(None, ge=1)):
        if before is not None and limit is None:
            limit = 32
        return service.data.list_snapshot_summaries(p, limit=limit, before=before)

    # 将项目记录恢复到指定快照的内容。恢复前自动再建一个备份点，写入时产生新修订，因此仍可追溯恢复前后的历史。
    @router.post('/projects/{p}/snapshots/{snapshot_id}/restore')
    def restore_snapshot(p:str,snapshot_id:str):return explorer.restore_snapshot(p,snapshot_id)

    # 把当前范围内的实体、关系与请求给出的人工标准答案对照，计算抽取评测指标。
    # 名称与关系类型统一在同一个读取快照内解释，可减少评测过程中其他人改动数据造成的口径跳变。
    @router.post('/projects/{p}/evaluate')
    def evaluate(p:str,request:Evaluate):return explorer.evaluate(p,request.model_dump(),request.entities,request.relations)

    # 导出项目级权威投影数据包，适合备份和外部校验。它使用项目 ID 定位导出范围，与分页浏览某种记录的用途不同。
    @router.get('/projects/{p}/export')
    def export(p:str):
        return service.data.export_projection(p)

    # 流式问答先按问题和筛选范围查找证据，把已固定的证据发给客户端。有合格材料且请求开启生成时，再推送模型生成过程。
    # SSE 允许证据先展示。禁止代理缓冲，避免中间层把逐步到达的事件集中到结束后才交付。
    @router.post('/projects/{p}/qa/stream')
    def qa_stream(p:str,request:Question):
        service.data.get_project(p)
        return StreamingResponse(stream_events(service,p,request.model_dump()),media_type='text/event-stream',headers={'Cache-Control':'no-cache','X-Accel-Buffering':'no'})

    app.include_router(router)
