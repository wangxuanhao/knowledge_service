"""Project and single-platform knowledge community routes."""
# HTTP 层校验项目和社区范围，社区快照的构建与读取交由业务服务完成。
import asyncio
import json
import logging
from threading import Event
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ..models import QuestionContextTurn
from ..services.communities import (
    JOB_KIND, Communities, CommunityRefresh, CommunitySnapshotStale, platform_name,
)


Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


# 社区是图上联系密集的一组实体及其关系。范围以整个项目或某一个来源平台为单位，单个平台还会规范化名称。
# 每个范围维护独立的社区快照、摘要报告和索引，因此项目范围和单平台范围用显式字段区分。
class CommunityScope(BaseModel):
    model_config = ConfigDict(extra='forbid')

    kind: Literal['project', 'platform'] = 'project'
    platform: str | None = Field(default=None, max_length=128)

    @model_validator(mode='after')
    def normalize(self):
        if self.kind == 'platform':
            if not self.platform or not self.platform.strip():
                raise ValueError('平台范围必须指定单个平台')
            self.platform = platform_name(self.platform)
        elif self.platform is not None:
            raise ValueError('项目范围不能附带平台')
        return self


# 社区读写统一携带 scope，默认操作整个项目。只展开有值的范围字段，便于服务按相同规则定位快照。
class CommunityRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    scope: CommunityScope = Field(default_factory=CommunityScope)

    def scope_data(self):
        return self.scope.model_dump(exclude_none=True)


# 关键词或语义查询用于匹配社区。anchor 代表某个实体 ID，可把列表收窄到包含该实体的社区。
class CommunityList(CommunityRequest):
    keyword: str = Field(default='', max_length=400)
    mode: Literal['keyword', 'semantic'] = 'keyword'
    anchor: str = Field(default='', max_length=200)
    limit: int = Field(default=30, ge=1, le=100)
    offset: int = Field(default=0, ge=0)


# retry_failed 用于补做失败的报告或重启失败任务。vectorize 请求为已经生成的报告建立语义查询索引。
class CommunityBuild(CommunityRequest):
    retry_failed: bool = False
    vectorize: bool = False


# expected_revision 是打开列表时看到的快照版本。成员、关系和证据表共用分页位移与上限。
class CommunityDetail(CommunityRequest):
    community_id: Identifier
    expected_revision: Identifier | None = None
    limit: int = Field(default=200, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


# 问答范围可由手工选择、关键词、语义、混合或全局层级确定。generate 控制是否请求模型生成，plan 可用于生成前拆分问题。
# 全局模式用 level 选择一个聚类层级。混合和语义模式自动召回社区。关键词模式还可用 match_only 禁止代表性结果兜底。
class CommunityAsk(CommunityRequest):
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    community_ids: list[Identifier] = Field(default_factory=list, max_length=32)
    expected_revision: Identifier | None = None
    generate: bool = False
    match_only: bool = False
    mode: Literal['keyword', 'semantic', 'hybrid', 'global'] = 'keyword'
    plan: bool = False
    level: int | None = Field(default=None, ge=0)
    conversation_context: list[QuestionContextTurn] = Field(default_factory=list, max_length=3)

    @model_validator(mode='after')
    # 每次问答只使用一种覆盖口径。模型校验在进入服务前阻止全局层级与手工选择并用，也阻止自动召回沿用已选社区。
    def select_coverage(self):
        if self.mode == 'global' and (self.level is None or self.community_ids):
            raise ValueError('全局综合必须选择一个社区层级')
        if self.mode != 'global' and self.level is not None:
            raise ValueError('社区层级用于全局综合')
        if self.mode in ('semantic', 'hybrid') and self.community_ids:
            raise ValueError('自动召回社区前请清空已选社区')
        return self


router = APIRouter(prefix='/api/projects/{project_id}/communities', tags=['communities'])


# 供社区工作台按项目或单个平台浏览快照，支持关键词、语义，以及按成员实体收窄，再按 limit 和 offset 翻页。
# 常规视图遇到未就绪快照时返回空列表和状态。非空语义查询需要当期报告向量，变更或未就绪时返回 409，提示刷新或构建索引。
@router.post('')
def list_communities(project_id: str, body: CommunityList, request: Request):
    try:
        return request.app.state.communities.list(project_id, body.scope_data(), keyword=body.keyword.strip(),
                                                  anchor=body.anchor.strip(), limit=body.limit, offset=body.offset,
                                                  mode=body.mode)
    except CommunitySnapshotStale as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


# 用于轮询某个范围的社区构建、报告和向量状态。可根据任务进度、当前快照版本和 browseable 决定页面下一步。
# 知识变更待核验或快照已过期时 browseable 为 false，界面可先提示核验进度，避免按旧快照发起查询。
@router.post('/status')
def community_status(project_id: str, body: CommunityRequest, request: Request):
    return request.app.state.communities.status(project_id, body.scope_data())


# 为所选范围启用社区功能，并按是否需要初建、更新、补报告或向量化来排后台任务。响应包含当前状态和任务信息。
# 同范围已有构建任务时一般复用已有任务。显式向量化需先配置语义模型和 Milvus，也要等待正在建的快照完成。
# 显式向量化遇到这些限制时返回 409，使界面能提示具体原因。
@router.post('/build')
def build_communities(project_id: str, body: CommunityBuild, request: Request):
    try:
        return request.app.state.communities.build(project_id, body.scope_data(), retry_failed=body.retry_failed,
                                                    vectorize=body.vectorize)
    except CommunitySnapshotStale as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


# 展开某个社区时，返回摘要报告、这一页的成员、关系和证据。报告引用的证据单独附带，翻页后引用仍能点开。
# 使用列表的 expected_revision 可固定详情读取口径。图谱正在核对，或已换到另一个快照版本时返回 409，请刷新列表。
@router.post('/detail')
def community_detail(project_id: str, body: CommunityDetail, request: Request):
    try:
        return request.app.state.communities.detail(project_id, body.scope_data(), body.community_id,
                                                     limit=body.limit, offset=body.offset,
                                                     expected_revision=body.expected_revision)
    except CommunitySnapshotStale as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


# 流式和普通请求共用一套社区问答参数。上下文只在请求提供时传给服务，供续问理解前文。
def _answer(communities, project_id, body, **kwargs):
    if body.conversation_context:
        kwargs['conversation_context'] = [item.model_dump() for item in body.conversation_context]
    if body.plan:
        kwargs['plan'] = True
    return communities.ask(project_id, body.scope_data(), body.community_ids, body.question,
        generate=body.generate, expected_revision=body.expected_revision, mode=body.mode, level=body.level,
        match_only=body.match_only, **kwargs)


# 社区检索和模型调用在工作线程中执行，通过线程安全队列把阶段进度、证据及最终结果交回 HTTP 流。
# 发送 progress 后，服务每等 15 秒没有事件便发送保活。收到 done 或 error 关闭流，断开时停止继续向客户端排事件。
async def _stream_answer(communities, project_id, body):
    loop = asyncio.get_running_loop()
    events = asyncio.Queue()
    closed = Event()

    def emit(name, data):
        if closed.is_set():
            raise asyncio.CancelledError
        loop.call_soon_threadsafe(events.put_nowait, (name, data))

    # HTTP 响应开始后不能再更改状态码。把快照冲突、查询资源不存在和内部失败写进 error 事件，
    # 供前端按事件中的 status 处理。异常细节留在服务端日志。
    def produce():
        try:
            emit('done', _answer(communities, project_id, body, emit=emit))
        except CommunitySnapshotStale as exc:
            emit('error', {'status': 409, 'detail': str(exc)})
        except KeyError:
            emit('error', {'status': 404, 'detail': '项目或社区资源不存在'})
        except Exception:
            logging.getLogger(__name__).exception('社区问答流失败')
            emit('error', {'status': 500, 'detail': '社区问答失败，请重试。'})

    worker = asyncio.create_task(asyncio.to_thread(produce))
    try:
        yield 'event: progress\ndata: {"stage":"retrieving"}\n\n'
        while True:
            try:
                name, data = await asyncio.wait_for(events.get(), timeout=15)
            except TimeoutError:
                yield ': keepalive\n\n'
                continue
            yield f'event: {name}\ndata: {json.dumps(data, ensure_ascii=True)}\n\n'
            if name in ('done', 'error'):
                return
    finally:
        closed.set()
        worker.cancel()


# 根据范围、问题和社区匹配方式检索报告与证据。调用方可用返回的 evidence 核对材料，也可开启 generate 请求综合回答。
# 可用 expected_revision 绑定当前社区快照。服务在问答完成时再检查范围，以免知识更新期间展示旧结果。
# 默认返回 JSON。Accept 含 text/event-stream 时返回 SSE，使页面能显示检索、证据与生成过程，代理缓冲也随响应关闭。
@router.post('/ask')
def ask_communities(project_id: str, body: CommunityAsk, request: Request):
    communities = request.app.state.communities
    if 'text/event-stream' in request.headers.get('accept', ''):
        return StreamingResponse(_stream_answer(communities, project_id, body), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})
    try:
        return _answer(communities, project_id, body)
    except CommunitySnapshotStale as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def install(app, service):
    communities = Communities.for_service(service, app.state.jobs)
    app.state.communities = communities
    app.state.community_refresh = CommunityRefresh(communities)
    # 把社区任务处理器挂到共用 Jobs，定时刷新和手动构建都由同一后台执行入口处理。
    app.state.jobs.handlers[JOB_KIND] = communities.run_job
    app.include_router(router)
