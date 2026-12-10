"""Write-authorized document processing operations; execution uses the batch runner."""
# 重处理请求先校验写权限，再交给批次执行器复用已经固定的资料版本。
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field, field_validator

from .audit_identity import audit_actor
from ..models import IngestConcurrency, Request as RequestModel
from ..services.document_reprocessing import DocumentReprocessing, DocumentReprocessingError
from ..services.ingest_batches import public_batch, public_item


# 三种处理方式分别对应仅处理资料、发现候选、按已发布本体抽取。
# 幂等键用于识别一次操作，校验器排除纯空白键，便于安全重发网络失败的请求。
class ReprocessDocument(RequestModel):
    extraction_mode: Literal['documents', 'discovery', 'ontology']
    idempotency_key: str = Field(min_length=1, max_length=200)
    extraction_context: Literal['chunks', 'adaptive'] | None = None
    extraction_window_tokens: int | None = Field(default=None, strict=True, ge=1024, le=262144)

    @field_validator('idempotency_key')
    @classmethod
    def nonempty_key(cls, value):
        if not value.strip():
            raise ValueError('处理请求编号不能为空')
        return value


class ReprocessDocuments(ReprocessDocument):
    document_ids: list[Annotated[str, Field(min_length=1, max_length=300)]] = Field(min_length=1, max_length=1000)
    extract_attributes: bool | None = None
    requested_concurrency: IngestConcurrency | None = None
    llm_profile_id: str | None = Field(default=None, min_length=1, max_length=128)


def install(app, service):
    operations = DocumentReprocessing(service, app.state.ingest_batches, app.state.source_documents)
    app.state.document_reprocessing = operations
    router = APIRouter(prefix='/api/projects/{project_id}/documents')

    @router.post('/reprocess', status_code=202)
    def reprocess_documents(project_id: str, body: ReprocessDocuments, request: Request):
        try:
            result = operations.create_bulk(project_id, body.document_ids, body.extraction_mode,
                body.idempotency_key, audit_actor(request), extract_attributes=body.extract_attributes,
                extraction_context=body.extraction_context, extraction_window_tokens=body.extraction_window_tokens,
                requested_concurrency=body.requested_concurrency, llm_profile_id=body.llm_profile_id)
        except DocumentReprocessingError as exc:
            raise HTTPException(status_code=exc.status_code, detail={
                'code': exc.code, 'message': str(exc), **exc.details}) from exc
        return {**result, 'batch': public_batch(result['batch']) if result['batch'] else None}

    # 用户在资料详情中选择另一种处理方式，或希望按当前本体重新抽取时，使用已有的固定原件建立新的处理批次。
    # 服务层保留资料所属项目、适用范围和业务有效时间。按本体处理时同时固定本次所用的已发布本体版本。
    # 同资料存在活跃任务时返回 409 和可定位的任务编号。同键同处理方式复用原请求，旧资料缺少固定原件时提示重新上传。
    @router.post('/{document_id}/reprocess', status_code=202)
    def reprocess(project_id: str, document_id: str, body: ReprocessDocument, request: Request):
        try:
            result = operations.create(project_id, document_id, body.extraction_mode,
                body.idempotency_key, audit_actor(request), extraction_context=body.extraction_context,
                extraction_window_tokens=body.extraction_window_tokens)
        except DocumentReprocessingError as exc:
            raise HTTPException(status_code=exc.status_code, detail={
                'code': exc.code, 'message': str(exc), **exc.details}) from exc
        # 202 表示后台批次已启动。响应仅返回可公开的批次和文件信息，客户端沿用入库批次界面跟踪状态。
        return {'batch': public_batch(result['batch']), 'item': public_item(result['item'])}

    app.include_router(router)
