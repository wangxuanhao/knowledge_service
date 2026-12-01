"""探索、迁移、治理与持久化任务的 HTTP 契约。"""
from typing import Annotated, Literal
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



class SourceSearchStep(RetrievalOptions):
    query: str = Field(min_length=1,max_length=2000)
    retrieval_mode: Literal['keyword','semantic','hybrid']

    @field_validator('query')
    @classmethod
    def nonempty_query(cls,value):
        if not value.strip():
            raise ValueError('搜索词不能为空')
        return value.strip()


class SourcesScope(Scope, RetrievalOptions):
    search_steps: list[SourceSearchStep] = Field(default_factory=list,max_length=7)


class Subgraph(Scope):
    node_id:str|None=None
    hops:int=Field(default=1,ge=0,le=5)
    attribute_mode:Literal['none','summary','expanded']='summary'
    entity_type:str|None=None
    predicate:str|None=None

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

class Merge(Request):
    keep_id:str
    drop_id:str
    expected_versions:dict[str,int]
    attribute_winners:list[str]=[]
    preview_fingerprint:str|None=Field(default=None,min_length=64,max_length=64)
    confirmed_identity:bool=False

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

class ConflictDecision(Request):
    attribute_id:str=Field(min_length=1,max_length=200)
    decision:Literal['accept','reject']
    valid_from:str|None=None
    valid_until:str|None=None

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
    explorer=Explorer(service);governance=Governance(service)
    jobs=Jobs(service.data, handlers=job_handlers(service, app.state.document_uploads),
              llm_models=service.llm_models)
    reclassify=Reclassify(service)
    app.state.jobs=jobs
    from ..models import IngestBatchCreate, IngestItemRetry, UploadOptions
    from ..services.ingest_batches import IngestBatches, capabilities, public_batch, public_item
    from ..services.ingest_batch_runner import IngestBatchRunner
    limits=capabilities()
    batches=IngestBatches(service,service.data.ingest_batches,limits,app.state.source_documents)
    app.state.ingest_batches=batches
    app.state.ingest_batch_runner=IngestBatchRunner(service,service.data.ingest_batches,
        service.data.ingest_checkpoints,app.state.source_documents,
        document_limit=limits.server_concurrency_limit,llm_limit=limits.llm_concurrency_limit,
        ocr_limit=limits.ocr_concurrency_limit,file_limit=limits.max_file_bytes)

    @router.get('/ingest/capabilities')
    def ingest_capabilities():
        result=limits.model_dump()
        result['ocr_available']=app.state.source_documents.image_ocr.adapter.available()
        result['asr_available']=app.state.source_documents.video_asr.adapter.available()
        result['ocr_max_pixels']=getattr(app.state.source_documents.image_ocr.adapter,'max_pixels',limits.ocr_max_pixels)
        return result

    @router.post('/projects/{p}/ingest-batches',status_code=201)
    def create_ingest_batch(p:str,request:IngestBatchCreate,http:HttpRequest):
        return public_batch(batches.create(p,request.settings,audit_actor(http)))

    @router.get('/projects/{p}/ingest-batches')
    def list_ingest_batches(p:str,limit:int=Query(50,ge=1,le=1000),cursor:int=Query(0,ge=0)):
        with service.independent_read_view() as reader:
            reader.data.get_project(p)
            result=reader.data.ingest_batches.list_batches(p,limit,cursor)
        result['items']=[public_batch(row) for row in result['items']]
        result['next_cursor']=str(cursor+len(result['items'])) if cursor+len(result['items'])<result['total'] else None
        return result

    @router.get('/projects/{p}/ingest-batches/{batch_id}')
    def get_ingest_batch(p:str,batch_id:str):
        with service.independent_read_view() as reader:
            result=batches.get(p,batch_id,data=reader.data)
        return public_batch(result)

    @router.post('/projects/{p}/ingest-batches/{batch_id}/files',status_code=201)
    @router.post('/projects/{p}/ingest-batches/{batch_id}/items',status_code=201)
    def upload_ingest_file(p:str,batch_id:str,file:UploadFile=File(...),options:str=Form('{}'),
                           idempotency_key:str|None=Header(None,alias='Idempotency-Key')):
        import json
        raw=json.loads(options)
        # Per-file overrides reuse the legacy upload validation and forbid transport/private keys.
        UploadOptions.model_validate(raw)
        return batches.upload(p,batch_id,file,idempotency_key,raw)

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

    @router.post('/projects/{p}/ingest-batches/{batch_id}/items/{item_id}/retry',status_code=202)
    def retry_ingest_item(p:str,batch_id:str,item_id:str,request:IngestItemRetry):
        return public_batch(batches.retry(p,batch_id,item_id,request.mode))

    @router.post('/projects/{p}/ingest-batches/{batch_id}/{action}',status_code=202)
    def control_ingest_batch(p:str,batch_id:str,action:Literal['start','pause','resume','cancel','retry-failed']):
        return public_batch(batches.control(p,batch_id,action))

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



    @router.get('/jobs/{job_id}')
    def job(job_id:str):return service.data.get_artifact('job',job_id)

    @router.post('/jobs/{job_id}/{action}', status_code=202)
    def control_job(job_id: str, action: Literal['retry','cancel','resume']):
        return jobs.control(job_id, action)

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
                jobs.unsubscribe(job_id,q)

        return StreamingResponse(
            generate(),media_type='text/event-stream',
            headers={'Cache-Control':'no-cache','X-Accel-Buffering':'no','Connection':'keep-alive'})

    @router.get('/jobs')
    def all_jobs():
        return {'jobs': jobs.recent(limit=100)}

    @router.get('/projects/{p}/jobs')
    def project_jobs(p:str):
        service.data.get_project(p)
        return {'jobs':service.data.list_artifacts('job',p)}

    @router.post('/projects/{p}/documents/preview')
    def preview_document(p:str,request:Ingest):
        service.data.get_project(p)
        from ..services.chunking import split_document
        from ..services.document_temporal import document_time_preview
        chunks=split_document(request.text, request.model_dump())
        return {'total':len(chunks),'chunks':chunks[:20],'preview_limit':20,
                'document_time':document_time_preview(request.text, request.model_dump()),
                'strategy':request.chunk_strategy,'chunk_size':request.chunk_size,'chunk_overlap':request.chunk_overlap}

    @router.post('/projects/{p}/documents/upload/preview')
    def preview_upload(p: str, file: UploadFile = File(...), options: str = Form('{}'),
                       package_path: str | None = Form(None),
                       preview_view: Literal['source', 'chunks', 'combined'] = Form('combined')):
        service.data.get_project(p)
        uploads = app.state.document_uploads
        parsed_options = uploads.parse_options(options)
        from ..services.document_preview import preview_upload as build_upload_preview
        return build_upload_preview(uploads, file, parsed_options, limits, package_path, preview_view)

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

    @router.post('/projects/{p}/documents/jobs',status_code=202)
    def document_job(p:str,request:Ingest):
        service.data.get_project(p)
        return jobs.enqueue('ingest',request.model_dump(),p)

    @router.post('/projects/{p}/dashboard')
    def dashboard(p:str,request:Scope):return explorer.dashboard(p,request.model_dump())

    @router.post('/projects/{p}/sources')
    def sources(p:str,request:SourcesScope,limit:int=50,cursor:str|None=None,
                summary_only:bool=False,state:str='all',document_id:str|None=None,
                query:str=Query(default='',max_length=2000),
                retrieval_mode:Literal['keyword','semantic','hybrid']='keyword'):
        return explorer.sources(p,request.model_dump(exclude={'search_steps'}),limit=limit,cursor=cursor,
            summary_only=summary_only,state=state,document_id=document_id,query=query,
            retrieval_mode=retrieval_mode,search_steps=[step.model_dump() for step in request.search_steps])

    @router.post('/projects/{p}/subgraph')
    def subgraph(p:str,request:Subgraph):return explorer.graph(
        p,request.model_dump(exclude={'node_id','hops','attribute_mode'}),
        request.node_id,request.hops,request.attribute_mode)

    @router.post('/projects/{p}/mindmap')
    def mindmap(p:str,request:Mindmap):return explorer.mindmap(p,request.model_dump(),request.root_id,request.depth)

    @router.post('/projects/{p}/resolve')
    def resolve(p:str,request:Resolve):return governance.resolve(p,request.text,request.model_dump(),request.threshold)

    @router.post('/projects/{p}/aliases')
    def alias(p:str,request:Alias):return governance.alias(p,request.entity_id,request.alias,request.expected_version)

    @router.post('/projects/{p}/merge')
    def merge(p:str,request:Merge,http_request:HttpRequest):return governance.merge(
        p,request.keep_id,request.drop_id,request.expected_versions,
        attribute_winners=request.attribute_winners, preview_fingerprint=request.preview_fingerprint,
        confirmed_identity=request.confirmed_identity,
        actor=audit_actor(http_request))

    @router.post('/projects/{p}/merge/preview')
    def merge_preview(p:str,request:Merge):return governance.merge_preview(
        p,request.keep_id,request.drop_id,request.expected_versions)

    @router.post('/projects/{p}/duplicates/scan')
    def duplicate_scan(p: str, request: DuplicateScan, http_request: HttpRequest):
        return governance.scan_duplicates(p, reviewer=audit_identity(http_request)['id'], **request.model_dump())

    @router.get('/projects/{p}/duplicates/deferred')
    def duplicate_deferred(p: str, http_request: HttpRequest,
                           limit: int = Query(20, ge=1, le=50),
                           before: int | None = Query(None, ge=1, le=2**63 - 1)):
        return governance.deferred_duplicate_groups(p, reviewer=audit_identity(http_request)['id'],
                                                    limit=limit, before=before)

    @router.post('/projects/{p}/duplicates/deferred/defer')
    def duplicate_defer(p: str, request: DuplicateDeferral, http_request: HttpRequest):
        return governance.defer_duplicate_group(p, request.key, request.membership,
                                               reviewer=audit_identity(http_request)['id'])

    @router.post('/projects/{p}/duplicates/deferred/restore')
    def duplicate_restore(p: str, request: DuplicateRestore, http_request: HttpRequest):
        return governance.restore_duplicate_group(p, request.id, reviewer=audit_identity(http_request)['id'],
                                                  **request.model_dump(exclude={'id'}))

    @router.post('/projects/{p}/duplicates/preview')
    def duplicate_preview(p:str,request:DuplicateGroup):
        try:
            return governance.preview_duplicate_group(p,request.key)
        except DuplicateReviewRequired as exc:
            return exc.result(request.key)

    @router.post('/projects/{p}/duplicates/preview-batch')
    def duplicate_preview_batch(p: str, request: DuplicatePreviewBatch):
        return governance.preview_duplicate_groups(p, request.keys)

    @router.post('/projects/{p}/duplicates/confirm')
    def duplicate_confirm(p:str,request:DuplicateConfirm,http_request:HttpRequest):
        return governance.confirm_duplicate_groups(p,[g.model_dump() for g in request.groups],actor=audit_actor(http_request))

    @router.post('/projects/{p}/duplicates/partition/preview')
    def duplicate_partition_preview(p: str, request: DuplicatePartition):
        return governance.preview_duplicate_partition(p, **request.model_dump())

    @router.post('/projects/{p}/duplicates/partition/confirm')
    def duplicate_partition_confirm(p: str, request: DuplicatePartitionConfirm, http_request: HttpRequest):
        return governance.confirm_duplicate_partition(p, **request.model_dump(), actor=audit_actor(http_request))

    @router.post('/projects/{p}/duplicates/sources')
    def duplicate_sources(p:str,request:DuplicateSources):return governance.duplicate_sources(p,**request.model_dump())

    @router.post('/projects/{p}/duplicates/members')
    def duplicate_members(p:str,request:DuplicateMembers):return governance.duplicate_members(p,**request.model_dump())

    @router.post('/projects/{p}/attribute-conflicts')
    def conflict_page(p:str,request:ConflictPage):
        scope = request.model_dump(exclude={'limit', 'cursor', 'entity_id'})
        return governance.conflict_page(p, scope, limit=request.limit, cursor=request.cursor,
                                        entity_id=request.entity_id)

    @router.post('/projects/{p}/attribute-conflicts/{set_id}/read')
    def conflict_read(p:str,set_id:str,request:Scope):
        return governance.conflict_read(p, set_id, request.model_dump())

    @router.post('/projects/{p}/attribute-conflicts/{set_id}/members/{record_id}/read')
    def conflict_member(p:str,set_id:str,record_id:str,request:ConflictMemberRead):
        scope = request.model_dump(exclude={'expected_version_id', 'limit', 'cursor'})
        return governance.conflict_member(p, set_id, record_id, scope,
                                          expected_version_id=request.expected_version_id)

    @router.post('/projects/{p}/attribute-conflicts/{set_id}/members/{record_id}/sources')
    def conflict_sources(p:str,set_id:str,record_id:str,request:ConflictMemberRead):
        scope = request.model_dump(exclude={'expected_version_id', 'limit', 'cursor'})
        return governance.conflict_sources(p, set_id, record_id, scope, expected_version_id=request.expected_version_id,
                                           limit=request.limit, cursor=request.cursor)

    @router.post('/projects/{p}/attribute-conflicts/{set_id}/resolve')
    def conflict_resolve(p:str,set_id:str,request:ConflictResolve,http_request:HttpRequest):
        from ..services.attribute_conflicts import AttributeConflicts
        return AttributeConflicts(service).resolve(p,set_id,request.model_dump(exclude_unset=True),actor=audit_actor(http_request))

    @router.post('/projects/{p}/delete')
    def delete(p:str,request:Delete):return governance.delete(p,request.record_id,request.expected_version)

    @router.post('/projects/{p}/restore')
    def restore(p:str,request:Restore):return governance.restore(p,request.record_id,request.version,request.expected_version)

    @router.get('/projects/{p}/operations')
    def operations(p:str):return {'operations':governance.operations(p)}

    @router.get('/projects/{p}/operations/{operation_id}')
    def operation_detail(p:str,operation_id:str):return governance.operation_detail(p,operation_id)

    @router.get('/projects/{p}/duplicate-groups')
    def duplicate_groups(p:str):return {'groups':governance.duplicate_groups(p)}

    @router.get('/projects/{p}/structure-pending')
    def structure_pending(p:str):
        """C1 待建模收件箱：抽出来但本体里还没有的概念，各被哪些知识用到。

        只读：这里**不提供**"手动清除"接口 —— 概念进了本体（发布新版本）以后状态自动变
        「已解除」，两个清除入口必然打架。
        """
        return service.structure_pending_report(p)

    @router.get('/projects/{p}/reclassify')
    def reclassify_plan(p:str):
        """C2 受控重分类 · 面板：还挂在旧版本体上的知识，按旧类型分组，逐组给处置。

        只读。三档处置见 services/reclassify.py：原样搬到新版本 / 按替代映射改类型 /
        没有去处（没有去处的**不会**被迁移，页面会如实说"先去本体建模层建概念"）。
        这里是"默认不跑"里的"看"：不点下面的确认就什么都不会发生。
        """
        service.data.get_project(p)
        return reclassify.plan(p)

    @router.post('/projects/{p}/reclassify/preview')
    def reclassify_preview(p:str,request:ReclassifyGroups):
        """C2 预演（干跑）：这几组迁过去会不会被本体校验拦下。**不写任何东西**。

        用的是与真正写入同一个校验函数，所以"预演通过 → 写入不会被拦"是硬承诺。
        """
        service.data.get_project(p)
        return reclassify.preview(p,request.groups)

    @router.post('/projects/{p}/reclassify')
    def reclassify_apply(p:str,request:ReclassifyApply,http_request:HttpRequest):
        """C2 迁移：把选中的组迁到当前本体。

        每条记录**产生新版本**（不原地改），整批写成**一条**操作 —— 撤销走
        ``POST /operations/{operation_id}/undo``（与合并/删除同一套回滚通道）。
        """
        service.data.get_project(p)
        return reclassify.apply(p,request.groups,audit_actor(http_request))

    @router.post('/projects/{p}/operations/{operation_id}/undo')
    def undo(p:str,operation_id:str):return governance.undo_merge(p,operation_id)

    @router.post('/projects/{p}/snapshots')
    def snapshot(p:str,request:Snapshot):return explorer.snapshot(p,request.name)

    @router.get('/projects/{p}/snapshots')
    def snapshots(p: str, limit: int | None = Query(None, ge=1, le=100),
                  before: int | None = Query(None, ge=1)):
        if before is not None and limit is None:
            limit = 32
        return service.data.list_snapshot_summaries(p, limit=limit, before=before)

    @router.post('/projects/{p}/snapshots/{snapshot_id}/restore')
    def restore_snapshot(p:str,snapshot_id:str):return explorer.restore_snapshot(p,snapshot_id)

    @router.post('/projects/{p}/evaluate')
    def evaluate(p:str,request:Evaluate):return explorer.evaluate(p,request.model_dump(),request.entities,request.relations)

    @router.get('/projects/{p}/export')
    def export(p:str):
        return service.data.export_projection(p)

    @router.post('/projects/{p}/qa/stream')
    def qa_stream(p:str,request:Question):
        service.data.get_project(p)
        return StreamingResponse(stream_events(service,p,request.model_dump()),media_type='text/event-stream',headers={'Cache-Control':'no-cache','X-Accel-Buffering':'no'})

    app.include_router(router)
