"""Manage the authenticated account's private QA display snapshots."""
# 会话接口按当前账号和项目访问问答展示快照，写入版本由服务层校验。
from typing import Any

from fastapi import Query, Request, Response
from pydantic import BaseModel, Field, StrictInt, StrictStr

from .audit_identity import audit_identity
from ..services.qa_conversations import QaConversations


# 创建时可指定标题。省略时先显示「新会话」，服务保存首条用户问题后可用它自动生成标题。
class ConversationCreate(BaseModel):
    title: StrictStr | None = Field(default=None, max_length=80)


# expected_version 必须是客户端上次读取的整数版本。messages 是整个页面展示快照，服务还会按字段和字节数校验。
class ConversationSave(BaseModel):
    expected_version: StrictInt = Field(ge=1)
    messages: list[dict[str, Any]] = Field(max_length=1000)


# 重命名只接受标题和预期版本，允许界面更新标题时省去整个消息列表。
class ConversationRename(BaseModel):
    expected_version: StrictInt = Field(ge=1)
    title: StrictStr = Field(min_length=1, max_length=80)


def install(app, service):
    conversations = QaConversations(service.data)
    base = '/api/projects/{p}/qa/conversations'

    # 加载当前账号在当前项目里的会话列表。q 对标题做大小写无关的包含搜索，结果按最近更新顺序分页。
    # 返回标题、消息数、版本和分页状态，列表页无需传输正文。独立读视图可把列表和总数放在同一次一致性读取中。
    @app.get(base)
    def list_qa_conversations(p: str, request: Request,
            limit: int = Query(default=50, ge=1, le=100), offset: int = Query(default=0, ge=0),
            q: str = Query(default='', max_length=500)):
        with service.data.independent_read_view() as reader:
            return QaConversations(reader).list(audit_identity(request)['id'], p, limit=limit, offset=offset, q=q)

    # 用户点击新建后，创建属于当前账号和项目的空会话，并返回 201、会话 ID 和初始版本号 1。
    # 标题可由用户填写，也可以等保存首条问题后自动填充。从认证请求取账号，保证会话按发起人归属。
    @app.post(base, status_code=201)
    def create_qa_conversation(p: str, request: Request, body: ConversationCreate):
        return {'conversation': conversations.create(audit_identity(request)['id'], p, title=body.title)}

    # 打开历史问答时，读取完整消息快照、标题和版本，供前端恢复原来的展示和后续保存基线。
    # 查找同时使用认证账号、项目和会话 ID。超出本人项目范围的 ID 与不存在的 ID 都按找不到处理。
    @app.get(base + '/{conversation_id}')
    def get_qa_conversation(p: str, conversation_id: str, request: Request):
        return {'conversation': conversations.get(audit_identity(request)['id'], p, conversation_id)}

    # 用新的消息快照整体替换当前快照。服务核对消息角色、项目范围和允许保存的证据摘要，控制快照体积。
    # 保存将版本加一。expected_version 过旧时提示重新加载，避免晚到请求把另一个窗口的消息整批覆盖。
    # 自动标题可从首条用户消息更新，用户已明确设置的标题会继续保留。
    @app.put(base + '/{conversation_id}')
    def save_qa_conversation(p: str, conversation_id: str, request: Request, body: ConversationSave):
        return {'conversation': conversations.save(audit_identity(request)['id'], p, conversation_id,
            expected_version=body.expected_version, messages=body.messages)}

    # 修改当前账号会话的显示标题。成功后更新版本并关闭自动标题，让新保存的消息沿用手动命名。
    # 和普通保存使用同一版本检查，避免重命名覆盖其他窗口刚提交的会话状态。
    @app.patch(base + '/{conversation_id}')
    def rename_qa_conversation(p: str, conversation_id: str, request: Request, body: ConversationRename):
        return {'conversation': conversations.rename(audit_identity(request)['id'], p, conversation_id,
            expected_version=body.expected_version, title=body.title)}

    # 删除当前账号在该项目内的会话展示快照。删除前检查 expected_version，以防其他窗口已更新会话。
    # 成功返回 204 空响应。证据问答产生的检索运行和引用保存在独立账本中，可用于追溯。
    @app.delete(base + '/{conversation_id}', status_code=204)
    def delete_qa_conversation(p: str, conversation_id: str, request: Request,
                               expected_version: int = Query(ge=1)):
        conversations.delete(audit_identity(request)['id'], p, conversation_id,
                              expected_version=expected_version)
        return Response(status_code=204)
