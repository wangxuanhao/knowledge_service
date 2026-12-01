"""知识审核的路由层（/api/projects/{p}/reviews）。

业务逻辑与请求模型在 services.reviews；本文件只负责挂载审核列表与决策端点。
"""
from fastapi import APIRouter, Request
from .audit_identity import audit_actor

from ..services.reviews import Decision, decide, list_reviews


def install(app, service):
    router = APIRouter(prefix='/api/projects/{p}')

    # 汇总当前项目资料中的知识候选。清单附带来源文档版本、原文证据、实体依赖和属性冲突，供人工核对后决定。
    # 例如，关系两端的实体尚未批准时会显示阻塞，原文变更时会标记证据需要重新核对。
    @router.get('/reviews')
    def listing(p: str):
        return list_reviews(service, p)

    # 审核文档提取出的实体、关系、属性或校验问题。支持批准、驳回，以及对已经登记的单值属性冲突接受新值。
    # 请求携带文档版本、审核理由以及操作需要的本体或实体与属性版本，避免基于已更改的定义和事实写入。
    # 批准时，审核记录与可写入的正式事实、断言决策在同一事务提交。属性冲突可以先返回冲突详情供人工确认。
    @router.post('/reviews/{doc_id}/{candidate_id}')
    def decision(p: str, doc_id: str, candidate_id: str, request: Decision,
                 http_request: Request):
        # 服务端从当前请求提取操作者，审核理由和操作人会随决策保存，便于追查事实的形成过程。
        return decide(service, p, doc_id, candidate_id, request,
                      actor=audit_actor(http_request))

    app.include_router(router)
