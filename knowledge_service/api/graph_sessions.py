"""Complete graph sessions and explicitly budgeted local exploration."""
# 分页会话和邻域探索是两个读取入口。后者显式接受预算，调用方可据此判断是否需要继续探索。
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Header, Request as HttpRequest
from fastapi.responses import JSONResponse
from pydantic import Field, StringConstraints, model_validator

from ..models import Scope, Request
from ..services.graph_sessions import GraphSessionChanged
from ..services.graph_workspace import GraphWorkspace


# 全量图按节点、边或「边连同端点」三种方式翻页。每次提交服务发出的游标，服务用它定位上次读到的位置。
# 连同端点的模式让前端每批就能画线，一个关系可带出两个实体，因此限制在 500 条关系以控制响应规模。
class GraphPage(Request):
    kind: Literal['entities', 'relations', 'connected']
    cursor: str | None = Field(default=None, max_length=10000)
    limit: int = Field(default=400, ge=1, le=10000)

    @model_validator(mode='after')
    def bound_connected_page(self):
        if self.kind == 'connected' and self.limit > 500:
            raise ValueError('渐进图谱每批最多读取 500 条关系')
        return self


# 种子是探索的起点。hops 指沿关系走几步，0 只看起点。direction 约束沿关系走向。
# 每个请求都继承项目知识范围，同时分别限制展示的节点与边数量，避免高连接度节点把探索扩到整个项目。
class GraphNeighborhood(Scope):
    seeds: list[str] = Field(min_length=1, max_length=100)
    hops: int = Field(default=1, ge=0, le=20, strict=True)
    direction: Literal['forward', 'backward', 'both'] = 'both'
    max_nodes: int = Field(default=500, ge=1, le=10000)
    max_edges: int = Field(default=1000, ge=1, le=10000)


# 渐进检索接受固定的匹配维度，支持实体类型、名称、属性值，或来源资料的平台、日期和关键词。
# 日期必须按 YYYY-MM-DD 传给来源证据匹配层，并用真实日历校验，避免日期书写差异造成匹配偏差。
class GraphFilterStep(Request):
    field: Literal['entity_type', 'entity_name', 'attribute_value', 'source_platform',
                   'source_published_date', 'source_keyword']
    value: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]

    @model_validator(mode='after')
    def validate_publication_date(self):
        if self.field == 'source_published_date':
            try:
                if date.fromisoformat(self.value).isoformat() != self.value:
                    raise ValueError
            except ValueError as exc:
                raise ValueError('资料发布日期必须采用 YYYY-MM-DD 格式') from exc
        return self


# 在邻域约束上增加关系类型条件和逐步筛选条件。关系类型限定可走的边，筛选步骤用来给实体找命中依据。
class GraphProgressiveSearch(GraphNeighborhood):
    hops: int = Field(default=2, ge=0, le=20, strict=True)
    relationship_types: list[Annotated[str, StringConstraints(
        strip_whitespace=True, min_length=1, max_length=2000)]] = Field(default_factory=list, max_length=100)
    filter_steps: list[GraphFilterStep] = Field(default_factory=list, max_length=50)


# 记录清单与统计共享时间、适用范围、类别和查询词，用户切换标签页时能用同一口径解释条数。
class RecordCounts(Scope):
    query: str = Field(default='', max_length=2000)


# 清单按游标和 limit 加载，也可用 record_ids 直接定位一组已知记录。列表可关闭 include_total 来跳过总量计算。
class RecordsPage(RecordCounts):
    cursor: str | None = Field(default=None, max_length=10000)
    limit: int = Field(default=50, ge=1, le=1000)
    include_total: bool = True
    record_ids: list[str] | None = Field(default=None, min_length=1, max_length=100)


def install(app, service):
    router = APIRouter(prefix='/api/projects/{project}')
    workspace = GraphWorkspace(service)

    # 大型图谱先创建读取会话，再分批加载。会话固定项目、创建账号、筛选范围和标识当前知识状态的水位。
    # 渐进展示可跳过总数，直接读首批。会话独立保存，每一批读取单独查询。
    @router.post('/graph-sessions')
    def create(project: str, body: Scope, request: HttpRequest,
               graph_first_page_limit: Annotated[int | None, Header(ge=1, le=500)] = None):
        actor = getattr(request.state, 'user', None) or {}
        return JSONResponse(content=workspace.sessions.create(
            project, body.model_dump(), actor_id=actor.get('id'),
            include_total=graph_first_page_limit is None, first_page_limit=graph_first_page_limit))

    # 按指定页面类别读取紧凑图数据，响应的 next_cursor 用于继续翻页，complete 表示该类别已读完。
    # 服务每页核验账号、项目、有效期和项目水位。账号或项目不匹配返回 403，过期、游标不匹配或知识变动返回 409。
    # 重建会话可以重新核对来源资格，防止项目撤回知识后旧游标仍返回之前的内容。
    @router.post('/graph-sessions/{session_id}/page')
    def page(project: str, session_id: str, body: GraphPage, request: HttpRequest):
        actor = getattr(request.state, 'user', None) or {}
        try:
            # The service emits compact JSON primitives. Avoid walking every
            # field again in FastAPI's generic Python object encoder.
            return JSONResponse(content=workspace.sessions.page(
                project, session_id, body.kind, cursor=body.cursor,
                limit=body.limit, actor_id=actor.get('id')))
        except PermissionError as exc:
            return JSONResponse(status_code=403, content={'detail': str(exc)})
        except GraphSessionChanged as exc:
            return JSONResponse(status_code=409, content={
                'detail': str(exc), 'code': 'graph_session_invalid', 'reason': 'project_changed'})
        except ValueError as exc:
            return JSONResponse(status_code=409, content={'detail': str(exc), 'code': 'graph_session_invalid'})

    # 点开一个或多个实体查看附近的图。服务在 Scope 内按跳数、方向和预算扩展起点，返回选中的节点、边和连接路径。
    # 节点和边达到预算时返回截断提示，帮助调用方判断要不要扩大范围。实体属性由独立侧栏入口加载，布局预算只计算节点和边。
    @router.post('/graph-neighborhood')
    def neighborhood(project: str, body: GraphNeighborhood):
        return workspace.neighborhood(project, body.model_dump())

    # 用于在种子附近找满足多项条件的实体，同时返回实体到起点的路径和解释命中的依据。
    # 关系类型约束搜索可走的边。实体类型、属性与来源条件等用于收窄结果，按节点和边预算保留可展示的命中路径。
    # scan_truncated 表示服务扫描预算耗尽。partial 也可能来自页面展示预算，帮助用户理解当前覆盖程度。
    @router.post('/graph-neighborhood/search')
    def neighborhood_search(project: str, body: GraphProgressiveSearch):
        return workspace.neighborhood_search(project, body.model_dump())

    # 给记录工作台逐页加载简表，沿用业务时间、知悉时间、适用范围和记录类别。普通浏览传关键词及上一页的游标。
    # 从链接跳转时可传 record_ids 精确定位，不能同时提交游标或关键词。命中的 ID 仍需满足当前范围，方便界面解释定位结果。
    # include_total 可关闭总量统计，避免页内只需加载更多时重复查询。响应会补充结构待定提示。
    @router.post('/records/page')
    def records_page(project: str, body: RecordsPage):
        return workspace.records_page(project, body.model_dump())

    # 在与记录清单相同的筛选口径下，按记录类别返回分组数量，供工作台显示分类标签计数。
    # 单独加载统计可以先渲染列表页，并避免每次翻页重复统计整个匹配范围。
    @router.post('/records/counts')
    def record_counts(project: str, body: RecordCounts):
        return workspace.record_counts(project, body.model_dump())

    app.include_router(router)
