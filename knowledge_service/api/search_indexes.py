"""Automatic project search indexes with a shared manual recovery endpoint."""

from typing import Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field


class IndexCheck(BaseModel):
    scope: Literal['recent', 'document', 'batch', 'full'] = 'recent'
    identifier: str | None = Field(default=None, min_length=1, max_length=256)


def _require_admin(request):
    if getattr(request.app.state, 'auth_disabled', False):
        return
    user = getattr(request.state, 'user', None) or {}
    if user.get('role') not in {'admin', 'superadmin'}:
        raise HTTPException(403, '只有管理员可以校验和补齐检索索引')


# 自动维护与手动恢复共用项目索引状态，页面可以用同一套状态展示进度。
def install(app, service):
    # 用于显示项目检索索引是否可用、是否在构建，以及索引处理到哪个项目变更。
    # 状态结合项目和 Milvus 的进度、后台任务、模型标识等判断。轮询可传 include_counts=false，避免每次重算索引明细。
    @app.get('/api/projects/{p}/indexes/status')
    def status(p: str, include_counts: bool = True):
        return service.data.projection_status(p, service.projection_sync, include_counts=include_counts)

    # 当索引需要人工恢复或重建时提交后台任务。返回 202 和任务信息，界面再用状态接口查看构建结果。
    # 同一项目已有排队、运行或等待重试的任务时复用现有任务，避免人工触发与自动维护并行重建索引。
    @app.post('/api/projects/{p}/indexes/rebuild', status_code=202)
    def rebuild(p: str):
        service.data.get_project(p)
        return app.state.jobs.enqueue_index(p)

    @app.post('/api/projects/{p}/indexes/check', status_code=202)
    def check(p: str, body: IndexCheck, request: Request):
        _require_admin(request)
        if body.scope in {'document', 'batch'} and not (body.identifier or '').strip():
            raise HTTPException(422, '请选择要校验的文档或上传批次')
        return app.state.jobs.enqueue_index_reconciliation(p, {
            'scope': body.scope, 'identifier': (body.identifier or '').strip()})

    @app.post('/api/projects/{p}/indexes/check/{job_id}/repair', status_code=202)
    def repair(p: str, job_id: str, request: Request):
        _require_admin(request)
        job = service.data.get_artifact('job', job_id)
        if job.get('project_id') != p or job.get('kind') != 'index_reconciliation':
            raise HTTPException(404, '未找到该项目的索引校验任务')
        result = job.get('result') or {}
        differences = result.get('differences') or []
        if job.get('status') != 'completed' or result.get('repair_pending') or not differences:
            raise HTTPException(409, '请先完成差异校验，再补齐差异')
        return app.state.jobs.enqueue_index_reconciliation(p, {
            'scope': result['scope'], 'record_ids': [diff['record_id'] for diff in differences],
            'repair': True})
