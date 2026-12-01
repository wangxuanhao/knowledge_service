"""Server-owned audit identity at the HTTP boundary."""
# 审计身份从服务端认证上下文提取，审计记录与请求正文中带来的显示名分开处理。
from fastapi import HTTPException, Request


# 草案、证据处置等需要记录“谁做的”，私有问答和实验还用用户 ID 判断记录归属。
# 统一从认证中间件写入的状态里取 ID、用户名和展示名，保持审计与访问控制使用同一身份来源。
def audit_identity(request: Request):
    user = getattr(request.state, 'user', None)
    if user:
        return {key: str(user.get(key) or '')
                for key in ('id', 'username', 'display_name')}
    # 只在明确关闭认证的实例上提供固定身份，使流程仍能写入可识别的审计记录。
    # 启用认证时缺少身份返回 401，防止带审计要求的操作落在匿名或由请求正文指定的身份上。
    if getattr(request.app.state, 'auth_disabled', False):
        return {'id': 'system:auth-disabled', 'username': 'auth-disabled',
                'display_name': '未启用认证'}
    raise HTTPException(status_code=401, detail='缺少已验证的审计身份')


# 旧的审计字段接收可读文本，展示名便于操作人员识别，括号中的用户名和内部 ID 供追溯。
# 展示名缺失时用用户名补位。需要判断资源归属的调用应直接取 audit_identity 返回的 ID。
def audit_actor(request: Request):
    identity = audit_identity(request)
    return (f"{identity['display_name'] or identity['username']} "
            f"({identity['username']}; user:{identity['id']})")
