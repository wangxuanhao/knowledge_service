"""HTTP endpoints for matching and reviewing regulatory evidence."""
# 监管对照的匹配和人工裁决分开提交，待审核结果可以在项目内复核。
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import Field, StrictBool, StringConstraints, model_validator

from .audit_identity import audit_actor
from ..models import Request as Model
from ..services.regulatory_comparison import ComparisonConflict, RegulatoryComparison
from ..services.regulatory_sync import RegulatorySync


# 对照从一条已切片的法规要求开始。可直接搜索该切片原文，或填写范围更明确的要求及适用平台。
class MatchScope(Model):
    chunk_version_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    platform: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ''
    requirement: Annotated[str, StringConstraints(strip_whitespace=True, max_length=800)] = ''


class Match(MatchScope):
    side: Literal['regulation', 'rule'] = 'regulation'


# 人工确认某平台缺少证据时要带匹配编号、明确勾选 attested 并填写原因。匹配编号绑定本次查询条件。
class NotFound(MatchScope):
    platform: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    match_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    attested: Literal[True]
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class SyncOptions(Model):
    llm_review: StrictBool = False


# 确认候选直接记录裁决，拒绝候选时保留拒绝理由。
class Decision(Model):
    status: Literal['confirmed', 'rejected']
    reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] = ''

    @model_validator(mode='after')
    def require_rejection_reason(self):
        if self.status == 'rejected' and not self.reason:
            raise ValueError('请填写拒绝理由。')
        return self


class ConfirmSelected(Model):
    ids: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]] = Field(
        min_length=1, max_length=50)


class ManualLink(Model):
    regulation_chunk_version: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    rule_chunk_version: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    platform: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ''
    reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] = ''


class ScopeReview(Model):
    expected_document_version_id: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class Revocation(Model):
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


def install(app, service):
    comparisons = RegulatoryComparison(service)
    sync = RegulatorySync(service)
    router = APIRouter(prefix='/api/projects/{p}/regulatory-comparison')

    # 统一把资料或切片不存在转换为 404，把状态或版本冲突转换为 409，方便页面引导刷新原文或待审清单。
    def invoke(operation, *args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except KeyError as exc:
            raise HTTPException(404, detail='找不到指定的法规资料或切片。') from exc
        except ComparisonConflict as exc:
            raise HTTPException(409, detail=str(exc)) from exc

    @router.get('/sync')
    def sync_status(p: str):
        return invoke(sync.status, p)

    @router.post('/sync', status_code=202)
    def start_sync(p: str, body: SyncOptions | None = None):
        job = invoke(lambda: sync.schedule(p, manual=True, llm_review=bool(body and body.llm_review)))
        if job is not None:
            app.state.jobs.start()
        return invoke(sync.status, p)

    # 读取已经入库的法规资料，按原文顺序返回当前切片、条号、内容和效力时间。
    # 界面从这些切片选定要对照的条款，使用精确的 chunk_version_id 发起匹配，保证全文更新时可以发现过期选择。
    @router.get('/articles/{document_id}')
    def articles(p: str, document_id: str):
        return {'items': invoke(comparisons.articles, p, document_id)}

    @router.get('/rule-chunks/{document_id}')
    def rule_chunks(p: str, document_id: str):
        return {'items': invoke(comparisons.chunks, p, document_id, 'rule')}

    # 用所选法规切片原文或用户填写的要求，在同项目的平台规则中做混合检索。提供平台时应用平台范围，法规自身会被排除。
    # 返回匹配编号、候选条数和检索完整性。候选关联所用的原文版本，后续人工审核可以复查当时的证据。
    @router.post('/match')
    def match(p: str, body: Match):
        return invoke(comparisons.match, p, body.chunk_version_id, body.platform, body.requirement, body.side)

    @router.post('/manual')
    def manual_link(p: str, body: ManualLink, request: Request):
        return invoke(comparisons.link, p, body.regulation_chunk_version, body.rule_chunk_version,
                      body.platform, body.reason, audit_actor(request))

    # 用户核查指定平台后，可就同一法规版本、要求和匹配编号登记“未找到”，并保存原因和操作人。
    # 必须完成匹配并处理待审候选。检索不完整或已有确认、未找到记录时会拒绝提交，避免把暂未命中当作最终结论。
    @router.post('/not-found')
    def not_found(p: str, body: NotFound, request: Request):
        return invoke(comparisons.mark_not_found, p, body.chunk_version_id, body.platform,
                      body.requirement, body.match_id, body.reason, audit_actor(request))

    # 从法规或平台规则的资料详情分页查询关联的对照记录，可用 source_version 限定到正在阅读的来源版本。
    # 每页最多 50 条，通过 next_offset 加载下一页。证据按记录保存的切片版本取回，保留当时审核所依据的正文。
    @router.get('/documents/{document_id}')
    def details(p: str, document_id: str, offset: int = Query(default=0, ge=0),
                source_version: str | None = Query(default=None, max_length=200)):
        return invoke(comparisons.listing, p, document=document_id, source_version=source_version, offset=offset)

    # 在项目工作台按待审、已确认、已驳回、未找到四种状态看对照记录，可按法规文档或匹配条件过滤。
    # 默认显示待审候选，通过 next_offset 分页。这条审核视图保留审核人员信息。
    @router.get('/reviews')
    def listing(p: str, status: Literal['pending', 'confirmed', 'rejected', 'not_found'] = 'pending',
                offset: int = Query(default=0, ge=0), document_id: str | None = Query(default=None, max_length=200),
                regulation_chunk_version: str | None = Query(default=None, min_length=1, max_length=200),
                rule_chunk_version: str | None = Query(default=None, min_length=1, max_length=200),
                platform: str | None = Query(default=None, max_length=200),
                requirement: str | None = Query(default=None, max_length=800)):
        return invoke(comparisons.listing, p, document=document_id, status=status, offset=offset,
                      regulation_chunk_version=regulation_chunk_version, rule_chunk_version=rule_chunk_version,
                      platform=platform, requirement=requirement)

    @router.post('/reviews/confirm-selected')
    def confirm_selected(p: str, body: ConfirmSelected, request: Request):
        return invoke(comparisons.confirm_selected, p, body.ids, audit_actor(request))

    # 对检索产生的待审证据作出确认或驳回，记录当前请求的操作者及提供的理由。
    # 若记录已经处理或任一原文版本已更新，返回 409，要求基于当前证据重新核对，防止重复裁决或确认过期证据。
    @router.post('/reviews/{identifier}')
    def decide(p: str, identifier: str, body: Decision, request: Request):
        return invoke(comparisons.decide, p, identifier, body.status, body.reason, audit_actor(request))

    @router.post('/reviews/{identifier}/revoke')
    def revoke(p: str, identifier: str, body: Revocation, request: Request):
        return invoke(comparisons.revoke, p, identifier, body.reason, audit_actor(request))

    @router.post('/reviews/{identifier}/replace')
    def replace(p: str, identifier: str, body: ManualLink, request: Request):
        return invoke(comparisons.replace, p, identifier, body.regulation_chunk_version,
                      body.rule_chunk_version, body.platform, body.reason, audit_actor(request))

    @router.post('/reviews/{identifier}/scope-review')
    def finish_scope_review(p: str, identifier: str, body: ScopeReview, request: Request):
        return invoke(comparisons.finish_scope_review, p, identifier, body.expected_document_version_id,
                      body.reason, audit_actor(request))

    app.include_router(router)
