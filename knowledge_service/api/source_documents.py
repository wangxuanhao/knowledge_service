"""Authorized fixed-version source reads and audited OCR decisions."""
# 资料读取先绑定项目与固定版本，图片 OCR 的忽略和重试通过单独的审计入口执行。
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field

from .audit_identity import audit_actor
from ..services.source_documents import SourceDocumentService, SourceDocumentUnavailable, SourceOCRError
from ..services.source_pdf_preview import PDFPreviewError, SourcePDFPreviewService
from ..bootstrap import render_pdf_page
from ..services.video_asr import ASRError


# 忽略 OCR 属于人工决定，必须带原因。服务层还会拒绝只包含空白的原因，并保存操作人和时间。
class IgnoreImage(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)


def install(app, service):
    sources = getattr(app.state, 'source_documents', None)
    if sources is None:
        sources = SourceDocumentService.for_service(service)
        app.state.source_documents = sources
    router = APIRouter(prefix='/api/projects/{project_id}/source-documents')
    pdf_previews = SourcePDFPreviewService(sources)

    # 集中处理原件对象无法读取的情况，以 503 提示检查来源存储。错误码供下载和预览界面使用。
    def read_source(project_id: str, version_id: str):
        try:
            return sources.source(project_id, version_id)
        except SourceDocumentUnavailable as exc:
            raise HTTPException(status_code=503, detail={
                'code': 'source_object_unavailable', 'message': str(exc)}) from exc

    # 读取某个固定来源版本的元数据、解析块、附件及切片上下文。传 chunk_version_id 可将切片上下文限定到引用的版本。
    # 项目与版本一起查询，便于复查旧证据。响应去掉对象存储键，界面用来源接口读取原件或资源。
    @router.get('/{version_id}')
    def metadata(project_id: str, version_id: str, chunk_version_id: str | None = None):
        result = sources.get(project_id, version_id, chunk_version_id=chunk_version_id)
        return {key: value for key, value in result.items() if key != 'storage_key'}

    # 在浏览器内阅读固定版本的 HTML。服务层将能读取的图片或视频链接替换为同项目同版本的资源地址。
    # HTML 来自上传资料，禁止脚本等主动内容并限制资源来源，支持预览同时约束页面能加载的内容。
    @router.get('/{version_id}/rendered', response_class=HTMLResponse)
    def rendered(project_id: str, version_id: str):
        result = sources.rendered(project_id, version_id)
        return HTMLResponse(result['html'], headers={
            'Content-Security-Policy': "default-src 'none'; img-src 'self'; media-src 'self' blob:; style-src 'none'",
            'X-Content-Type-Options': 'nosniff'})

    # 下载固定版本的原件。对于带主文档的 ZIP，返回所选主文档。整个包另有下载入口。
    # 对象读取失败时，只有能够通过原文件摘要校验的固定 Markdown 文本可作为原件回退，确保下载可用于证据复核。
    @router.get('/{version_id}/source')
    def source(project_id: str, version_id: str):
        result = read_source(project_id, version_id)
        return Response(result['data'], media_type=result['mime_type'], headers={
            'Content-Disposition': "attachment; filename*=UTF-8''" + quote(result['original_name'], safe=''),
            'X-Content-Type-Options': 'nosniff'})

    # 逐页预览原 PDF，ZIP 主文档是 PDF 时也使用同一个入口。页号从 1 开始，由渲染器再核对实际页数。
    # 页面加载一页即可。来源存储不可用与格式不支持、页号无效等错误分别返回，界面可给出不同提示。
    @router.get('/{version_id}/pdf-preview')
    def pdf_preview(project_id: str, version_id: str, page: int = Query(default=1, ge=1, le=10_000)):
        try:
            return pdf_previews.page(project_id, version_id, page)
        except SourceDocumentUnavailable as exc:
            raise HTTPException(status_code=503, detail={
                'code': 'source_object_unavailable', 'message': str(exc)}) from exc
        except PDFPreviewError as exc:
            raise HTTPException(status_code=exc.status_code, detail={
                'code': exc.code, 'message': str(exc)}) from exc

    # 下载来源版本所保留的完整 ZIP 知识包，适合一起核对主文档和附件。
    # 普通文件没有 ZIP 包时返回 404，和包对象缺失返回的 503 区分开。
    @router.get('/{version_id}/package')
    def package(project_id: str, version_id: str):
        result = read_source(project_id, version_id)
        if not result.get('package_data'):
            raise HTTPException(status_code=404, detail='该来源没有 ZIP 知识包')
        return Response(result['package_data'], media_type='application/zip', headers={
            'Content-Disposition': "attachment; filename*=UTF-8''" + quote('knowledge-package.zip', safe=''),
            'X-Content-Type-Options': 'nosniff'})

    # 读取固定来源版本中已经固化到本地对象存储的附件，例如图片和视频。编号只能在所属项目和版本中解析。
    # 客户端按响应标明的类型渲染。资源可在用户自己的缓存中短期复用，适合反复翻阅同一版本。
    @router.get('/{version_id}/assets/{asset_id}')
    def asset(project_id: str, version_id: str, asset_id: str):
        result = sources.asset(project_id, version_id, asset_id)
        return Response(result['data'], media_type=result['mime_type'], headers={
            'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'private, max-age=86400'})

    # 目录、下载、分页预览共用同一套来源版本和包内附件校验。缺少原始包时，实际读取会返回 503。
    def read_attachments(project_id, version_id, attachment_id=None):
        try:
            return sources.pdf_attachments(project_id, version_id, attachment_id)
        except SourceDocumentUnavailable as exc:
            raise HTTPException(503, detail={'code': 'source_object_unavailable', 'message': str(exc)}) from exc

    # 列出原文中引用的 PDF，返回可用于下载或预览的编号和可用状态。
    # 目录可以在原始 ZIP 暂不可读时标记附件不可用，阅读界面仍能展示原文中的附件线索。
    @router.get('/{version_id}/attachments')
    def attachments(project_id: str, version_id: str):
        return read_attachments(project_id, version_id)

    # 下载当前来源版本中指定的包内 PDF。服务端按原文中的附件编号定位文件并检查其可用性。
    # 附件通过下载响应交付，且禁止缓存。文件名按 UTF-8 编码，便于识别中文附件。
    @router.get('/{version_id}/attachments/{attachment_id}')
    def attachment(project_id: str, version_id: str, attachment_id: int):
        pdf = read_attachments(project_id, version_id, attachment_id)
        return Response(pdf['data'], media_type='application/pdf', headers={
            'Content-Disposition': "attachment; filename*=UTF-8''" + quote(pdf['name'], safe=''),
            'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'})

    # 只渲染某个包内 PDF 的指定一页，方便浏览器逐页浏览。页号从 1 开始，渲染器检查文件可读性和实际页数。
    # 读取阶段校验项目、来源版本和附件编号，再把渲染失败转换为对应的预览错误码。
    @router.get('/{version_id}/attachments/{attachment_id}/pdf-preview')
    def attachment_page(project_id: str, version_id: str, attachment_id: int,
                        page: int = Query(default=1, ge=1, le=10_000)):
        pdf = read_attachments(project_id, version_id, attachment_id)
        try:
            return render_pdf_page(pdf['data'], page)
        except PDFPreviewError as exc:
            raise HTTPException(exc.status_code, detail={'code': exc.code, 'message': str(exc)}) from exc

    # 查询图片的 OCR（光学字符识别）状态和文字块，同时提供历次运行以便查看失败、重试和部分完成的记录。
    # 没有运行记录时以 pending 和空文字块表示未开始，使界面可以沿用相同的渲染结构。
    @router.get('/{version_id}/assets/{asset_id}/ocr')
    def ocr(project_id: str, version_id: str, asset_id: str):
        result = sources.ocr(project_id, version_id, asset_id)
        # 从按时间排序的历史中取最新一轮给默认视图，同时保留全量历史供排查。
        if 'runs' in result:
            runs = result['runs']
            return {'run': runs[-1] if runs else {'status': 'pending'},
                    'blocks': runs[-1].get('blocks', []) if runs else [], 'runs': runs}
        return result

    # 读取同一版本视频附件的 ASR（自动语音识别）转写。分段包含播放时间范围，界面可从文字定位到对应片段。
    # 响应同时给出当前状态和运行历史。首次还未运行时返回 pending 与空分段。
    @router.get('/{version_id}/assets/{asset_id}/asr')
    def asr(project_id: str, version_id: str, asset_id: str):
        return sources.asr(project_id,version_id,asset_id)

    # 对已固化的视频重新转写。retry=True 会跳过可复用的成功结果，创建新的一次识别记录。
    # 处理失败时返回 422 和业务错误码，客户端仍可通过 ASR 查询查看保存的失败回执。
    @router.post('/{version_id}/assets/{asset_id}/asr/retry')
    def retry_asr(project_id: str, version_id: str, asset_id: str):
        try:
            return sources.video_asr.process_asset(project_id,version_id,asset_id,retry=True)
        except ASRError as exc:
            raise HTTPException(status_code=422,detail={'code':exc.code,'message':str(exc)}) from exc

    # 用当前 OCR 配置重新处理同一版本的图片，保存新一轮结果与质量信息。部分完成且配置一致时，适配器可接续已处理区域。
    # 缺少本地图片或识别校验失败会返回 422。已忽略或不可处理的外部附件由服务层保留相应状态。
    @router.post('/{version_id}/assets/{asset_id}/ocr/retry')
    def retry_ocr(project_id: str, version_id: str, asset_id: str):
        try:
            return sources.image_ocr.process_asset(project_id, version_id, asset_id, retry=True)
        except SourceOCRError as exc:
            raise HTTPException(status_code=422, detail={'code': exc.code, 'message': str(exc)}) from exc

    # 人工确认某张图片可以跳过 OCR 时，记录忽略状态、原因、操作者和时间，供后续核查。
    # 审计身份来自当前请求。相同决定可重复确认，有不同人员或理由的请求会被拒绝，保留原始记录。
    @router.post('/{version_id}/assets/{asset_id}/ocr/ignore')
    def ignore_ocr(project_id: str, version_id: str, asset_id: str, body: IgnoreImage, request: Request):
        return sources.image_ocr.ignore(project_id, version_id, asset_id, audit_actor(request), body.reason)

    # 从检索结果里的切片版本或知识断言返回原文定位。例如正文段落、OCR 图片区域或 ASR 视频时间。
    # 服务端只在指定来源版本内寻找映射。只传断言时须能唯一确定切片，无法定位则返回 mapping_unavailable 供界面提示。
    @router.get('/{version_id}/locate')
    def locate(project_id: str, version_id: str, chunk_version_id: str | None = None,
               assertion_id: str | None = None):
        return sources.locate(project_id, version_id, chunk_version_id, assertion_id)

    app.include_router(router)
