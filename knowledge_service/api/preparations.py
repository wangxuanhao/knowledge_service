"""HTTP transport for owned file preparations; expensive work runs in workers."""
# 上传、配置、开始解析和确认提交分属不同请求，解析任务由后台执行。
import json
from typing import Literal
from urllib.parse import quote
import zipfile

from fastapi import APIRouter,File,Form,Header,HTTPException,Query,Request as HttpRequest,UploadFile
from fastapi.responses import Response
from pydantic import Field,model_validator
from ..models import Request
from ..services.preparations import Preparations,PreparationConflict
from ..services.preparation_runner import PreparationRunner
from ..bootstrap import render_pdf_page
from .audit_identity import audit_identity

# 准备会话相当于私人的待入库清单。defaults 为随后上传的文件提供初始选项，可按文件覆盖。
class CreatePreparation(Request):
    defaults:dict=Field(default_factory=dict)

# 入库设置有独立的版本号。修改时回传页面读取到的版本，服务端据此识别其他窗口期间的保存。
class PreparationSettings(Request):
    settings:dict
    expected_version:int=Field(ge=0)

# 文件选项独立于会话设置，例如标题、资料时间、解析配置或切片配置。每个文件都有自己的元数据版本。
class PatchPreparationItem(Request):
    options:dict
    expected_version:int=Field(ge=1)

# 批量动作最多选择 1000 个不同文件，用显式的文件 ID 保证服务器只处理本次勾选范围。
class PreparationSelection(Request):
    item_ids:list[str]=Field(min_length=1,max_length=1000)
    @model_validator(mode='after')
    def unique(self):
        if len(self.item_ids)!=len(set(self.item_ids)):raise ValueError('文件选择不得重复')
        return self

# 每个被选文件要带当前配置版本。幂等键标识一次操作，重发时用相同键和内容可以取回原来登记的结果。
class ParsePreparation(PreparationSelection):
    versions:dict[str,int]
    idempotency_key:str=Field(min_length=1,max_length=200)

# 覆盖模式可以更新有值的字段，补齐模式适合只给空字段赋值。批量修改前核对所有文件的版本。
class BulkPreparation(PreparationSelection):
    fields:dict
    versions:dict[str,int]
    mode:Literal['overwrite','fill_missing']='overwrite'

# 提交时同时指定文件配置版本、切片结果版本和会话入库设置版本，把入库内容绑定到用户核对过的快照。
# independent_item_ids 是用户允许单独入库的文件子集。遇到内容重复时，用这项选择区分独立资料与误操作。
class PublishPreparation(ParsePreparation):
    result_versions:dict[str,str]
    settings:dict=Field(default_factory=dict)
    settings_version:int|None=Field(default=None,ge=0)
    independent_item_ids:list[str]=Field(default_factory=list,max_length=1000)
    @model_validator(mode='after')
    def independent_selection(self):
        if len(set(self.independent_item_ids))!=len(self.independent_item_ids) or set(self.independent_item_ids)-set(self.item_ids):
            raise ValueError('independent_item_ids 必须是所选文件的不重复子集')
        return self


def install(app,service):
    operations=Preparations(service,app.state.document_uploads,app.state.source_documents,app.state.ingest_batches)
    app.state.preparations=operations
    # 解析在后台执行，准备任务和入库任务共用 OCR 并发限制，避免两条流程同时超过服务端允许的识别容量。
    app.state.preparation_runner=PreparationRunner(operations,
        limit=min(2,app.state.ingest_batches.limits.server_concurrency_limit),
        ocr_semaphore=app.state.ingest_batch_runner.ocr_semaphore)
    router=APIRouter(prefix='/api/projects/{p}/preparations')

    # 所有入口都从当前请求的审计身份获取会话所有者，项目 ID 和会话 ID 还会在服务端一起校验。
    def owner(http):return audit_identity(http)['id']
    # 统一转换准备流程的错误。409 提示刷新冲突项，404 覆盖不可访问或已过期的条目。
    # 解析、解包等错误可能包含内部路径等内容，返回客户端前先清理诊断信息。
    def invoke(fn,*args,**kwargs):
        try:return fn(*args,**kwargs)
        except PreparationConflict as exc:raise HTTPException(409,detail={'code':'preparation_conflict','message':str(exc),'items':getattr(exc,'items',[])}) from exc
        except KeyError as exc:raise HTTPException(404,detail='文件准备会话或文件不存在，或已过期') from exc
        except (ValueError,zipfile.BadZipFile,RuntimeError) as exc:
            from ..utils.diagnostics import redact
            raise HTTPException(getattr(exc,'status_code',422),detail={'code':getattr(exc,'code','invalid_preparation_request'),'message':redact(str(exc))}) from exc

    # 新建空的准备会话并记录上传默认选项。返回的会话 ID 用于随后分次上传、设置和解析，适合在提交前反复调整。
    @router.post('',status_code=201)
    def create(p:str,body:CreatePreparation,http:HttpRequest):
        return invoke(operations.create,p,owner(http),body.defaults)

    # 打开准备工作台时列出当前用户在当前项目中的会话及文件状态，便于恢复之前的操作。
    # 状态可能包含后台任务进度、可复用的解析结果以及已存在的同内容资料，供界面决定可用操作。
    @router.get('')
    def listing(p:str,http:HttpRequest):return invoke(operations.list,p,owner(http))

    # 读取单个会话的当前设置、文件版本和解析状态。提交后台任务后可轮询此接口刷新状态。
    # 当解析器或模型已更新时，服务端会重新判断旧结果是否有效，界面可据此提示重新解析。
    @router.get('/{identifier}')
    def get(p:str,identifier:str,http:HttpRequest):return invoke(operations.get,p,identifier,owner(http))

    # 保存整个会话的入库设置，如切片方案和抽取方式。并发修改会返回 409，客户端需刷新设置版本。
    # 这些设置会在后续解析或入库时使用，拆成单独的动作便于反复调整后统一确认。
    @router.patch('/{identifier}/settings')
    def settings(p:str,identifier:str,body:PreparationSettings,http:HttpRequest):
        return invoke(operations.settings,p,identifier,owner(http),body.settings,body.expected_version)

    # 上传文件到准备会话，使用 multipart 同时提交原始字节与 JSON 格式的文件选项。
    # 服务端校验格式、单文件大小、会话容量和 ZIP 内容，合并默认配置后登记为待解析条目。
    # 可用 Idempotency-Key 处理网络中断后的重传，同一个键只能对应同一份文件与配置。
    @router.post('/{identifier}/files',status_code=201)
    def upload(p:str,identifier:str,http:HttpRequest,file:UploadFile=File(...),options:str=Form('{}'),
               key:str|None=Header(None,alias='Idempotency-Key')):
        # 在读取文件业务前检查表单里的 options 和幂等键，给上传界面返回明确的 422 格式提示。
        try:raw=json.loads(options)
        except ValueError as exc:raise HTTPException(422,detail='options 必须为 JSON 对象') from exc
        if not isinstance(raw,dict):raise HTTPException(422,detail='options 必须为 JSON 对象')
        if key is not None and (not key or len(key)>200):raise HTTPException(422,detail='幂等键长度必须为 1–200')
        return invoke(operations.upload,p,identifier,owner(http),file,raw,key)

    # 按版本保存单个文件的选项。解析配置变化时，旧解析结果会标为过期并解除文件与旧任务的关联。
    # 标题、切片等参数各有生效阶段，除元数据版本外还会更新切片版本，入库时用它核对用户看到的结果。
    @router.patch('/{identifier}/items/{item_id}')
    def patch(p:str,identifier:str,item_id:str,body:PatchPreparationItem,http:HttpRequest):
        return invoke(operations.patch,p,identifier,owner(http),item_id,body.options,body.expected_version)

    # 把相同配置应用到一组文件，可选覆盖已有值或只补齐空值。服务端先校验整组选中文件的版本。
    # 任一版本冲突都会返回冲突文件与当前版本，避免前端误以为所有文件都已保存。
    @router.post('/{identifier}/bulk')
    def bulk(p:str,identifier:str,body:BulkPreparation,http:HttpRequest):
        return invoke(operations.bulk,p,identifier,owner(http),body.item_ids,body.fields,body.versions,body.mode)

    # 将选中的文件交给后台解析。服务端固定切片和解析配置，并尝试复用同项目内匹配文件及配置的任务。
    # 202 表示任务已登记或已复用，后续通过会话详情查看进度，再用结果接口核对文本和切片。
    @router.post('/{identifier}/parse',status_code=202)
    def parse(p:str,identifier:str,body:ParsePreparation,http:HttpRequest):
        return invoke(operations.parse,p,identifier,owner(http),body.item_ids,body.versions,body.idempotency_key)

    # 对失败、已取消或结果过期的文件重新登记解析，仍需提交各文件当前配置版本。
    # 与首次解析使用独立的幂等动作。服务端按当前解析配置重新判断可复用结果，避免重复跑健康任务。
    @router.post('/{identifier}/retry',status_code=202)
    def retry(p:str,identifier:str,body:ParsePreparation,http:HttpRequest):
        return invoke(operations.parse,p,identifier,owner(http),body.item_ids,body.versions,body.idempotency_key,True)

    # 取消选中的文件解析，保留会话中的文件条目，方便用户调整配置后重试。
    # 同一解析任务可能服务多个条目。解除当前条目的任务关联后，存储层会按剩余引用决定是否取消后台任务。
    @router.post('/{identifier}/cancel')
    def cancel(p:str,identifier:str,body:PreparationSelection,http:HttpRequest):
        return invoke(operations.cancel,p,identifier,owner(http),body.item_ids)

    # 从准备会话的清单中移除单个文件，同时解除它和解析任务的关联。
    # 后台共享任务可能仍需要原始数据，临时字节按过期清理流程回收。
    @router.delete('/{identifier}/items/{item_id}')
    def remove(p:str,identifier:str,item_id:str,http:HttpRequest):
        return invoke(operations.cancel,p,identifier,owner(http),[item_id],True)

    # 读取已经完成且与当前配置匹配的解析结果，包括正文、切片和资料时间预览。
    # 切片配置变化时可根据已保存的来源重新切片。返回的 chunk_version 是确认入库时要提交的结果版本。
    # 任务未完成、识别未完成或解析器已经更新时返回 409，提示重新检查文件状态。
    @router.get('/{identifier}/items/{item_id}/result')
    def result(p:str,identifier:str,item_id:str,http:HttpRequest):
        return invoke(operations.result,p,identifier,owner(http),item_id,include_document_details=True)

    # 读取准备会话里原样保存的上传文件，供用户在解析前后核对原件。
    # 返回实际格式和正确编码的下载名。私有且禁止缓存，浏览器按受限沙箱和明确的媒体类型处理响应。
    @router.get('/{identifier}/items/{item_id}/original')
    def original(p:str,identifier:str,item_id:str,http:HttpRequest):
        value=invoke(operations.original,p,identifier,owner(http),item_id)
        return Response(content=value['data'],media_type=value['mime_type'],headers={
            'Content-Disposition':"inline; filename*=UTF-8''"+quote(value['original_name'],safe=''),
            'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff',
            'Content-Security-Policy':"sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'"})

    # 生成供人工检查版式的轻量预览。支持 Word、Markdown、文本、HTML 以及 ZIP 主文档。
    # 预览读取暂存原件，只展示允许的资源并附上缺失或超限警告。需要解析正文和切片时调用解析接口。
    @router.get('/{identifier}/items/{item_id}/preview')
    def preview(p:str,identifier:str,item_id:str,http:HttpRequest):
        return invoke(operations.preview,p,identifier,owner(http),item_id)

    # 下载 ZIP 主文档中引用的单个 PDF，编号来自预览提供的附件列表，由服务端解析为包内的成员。
    # 附件沿用准备会话权限，通过下载响应交付，避免在共享缓存里留下临时上传资料。
    @router.get('/{identifier}/items/{item_id}/attachments/{attachment_id}')
    def attachment(p: str, identifier: str, item_id: str, attachment_id: int, http: HttpRequest):
        pdf = invoke(operations.pdf_attachment, p, identifier, owner(http), item_id, attachment_id)
        return Response(pdf['data'], media_type='application/pdf', headers={
            'Content-Disposition': "attachment; filename*=UTF-8''" + quote(pdf['name'], safe=''),
            'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'})

    # 在准备阶段逐页查看同一 ZIP 附件。页号从 1 开始，接口限制请求范围，渲染器再核对实际总页数。
    # 复用附件下载的读取逻辑来检查归属和包内引用，浏览器核对一页时只接收当页的预览。
    @router.get('/{identifier}/items/{item_id}/attachments/{attachment_id}/pdf-preview')
    def attachment_page(p: str, identifier: str, item_id: str, attachment_id: int,
                        http: HttpRequest, page: int = Query(default=1, ge=1, le=10_000)):
        pdf = invoke(operations.pdf_attachment, p, identifier, owner(http), item_id, attachment_id)
        return invoke(render_pdf_page, pdf['data'], page)

    # 把已经检查的原件、解析结果和入库选项交给后台入库批次。校验文件配置、切片、会话设置及来源版本，锁定用户确认的版本。
    # 发现同内容资料时，调用方须明确哪些文件要作为独立资料。相同幂等键和请求可取回原批次，避免因重发重复入库。
    # 返回会话、文件和批次 ID，供界面接续展示正式入库进度。202 表示批次已接收。
    @router.post('/{identifier}/publish',status_code=202)
    def publish(p:str,identifier:str,body:PublishPreparation,http:HttpRequest):
        return invoke(operations.publish,p,identifier,owner(http),body.item_ids,body.versions,body.result_versions,body.settings,body.idempotency_key,body.settings_version,body.independent_item_ids)

    app.include_router(router)
