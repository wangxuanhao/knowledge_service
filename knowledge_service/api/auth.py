"""认证路由（/api/auth/*）：登录、当前登录用户、改自己口令。

权限边界（刻意收紧，与用户管理面分工）：
  * **不再提供自助注册**。账号创建统一收进「用户与权限」（``api/users.py``，仅管理员）。
    留着公开注册，等于任何能访问本服务的人都能给自己开一个"能读全部知识"的账号，
    而且要多维护一个开关；现在只有一个开号入口，口径不会打架。
  * 首个超级管理员由迁移后启动时的「种子」保证（空库播种；老库把种子账号提升），
    后续账号由管理员在「用户与权限」里创建。
  * 登录成功签发 JWT；前端把它放在 ``Authorization: Bearer ...`` 里
    （``web/auth.js`` 用补丁 fetch 统一注入），并在无令牌 / 令牌失效时跳独立登录页。
  * /me 只读返回当前身份，供前端决定显示哪些菜单；真正的写拦截在中间件，
    前端隐藏按钮只是体验，不是安全边界。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..core.security import (
    create_access_token,
    credential_fingerprint,
    hash_password,
    verify_password,
)

LOG = logging.getLogger('knowledge_service')


# 请求模型必须定义在模块顶层：本文件有 `from __future__ import annotations`，
# FastAPI 靠模块全局作用域解析注解类型，类定义在函数内部会导致 POST body 永远 missing。
class Credentials(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=6, max_length=128)


class PasswordChange(BaseModel):
    # 必须带当前口令：令牌泄漏时，光有令牌不能直接把口令改掉顶掉真主。
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=6, max_length=128)


def install(app, *, users, jwt_secret: str, ttl_seconds: int):
    """挂载认证路由。

    :param users: 用户仓储（与主 Repository 共享连接）
    :param jwt_secret: JWT 签名密钥
    :param ttl_seconds: 访问令牌有效期（秒）
    """

    router = APIRouter(prefix='/api/auth')

    # 登录页和工作台启动时先访问这个公开接口，确认本次服务是否启用了认证。
    # 认证开启时，客户端可以据此进入登录流程。关闭时可按无需登录的模式继续。
    # no-store 让客户端在服务重启或配置变动后重新取策略，避免沿用上次启动结果。
    @router.get('/policy')
    def policy(request: Request):
        """公开启动策略，只读取装配时已解析的鉴权配置。"""
        return JSONResponse(
            content={'auth_enabled': not getattr(request.app.state, 'auth_disabled', False)},
            headers={'Cache-Control': 'no-store'},
        )

    def token_for(row) -> dict:
        """根据用户行签发令牌并组装登录响应。"""
        # JWT 是服务端签名的访问令牌，sub 对应内部用户 ID，过期时间由启动配置决定。
        # 客户端在后续请求的 Authorization 头中携带它。响应只附带页面需要的用户资料。
        token = create_access_token(
            user_id=row['id'], username=row['username'], role=row['role'],
            secret=jwt_secret, ttl_seconds=ttl_seconds,
            # 令牌里带上口令哈希指纹：改口令后旧令牌立刻作废（见 core.security）。
            fingerprint=credential_fingerprint(row['password_hash']))
        return {
            'access_token': token,
            'token_type': 'bearer',
            'user': {
                'id': row['id'],
                'username': row['username'],
                'display_name': row['display_name'],
                'role': row['role'],
            },
        }

    # 登录页提交用户名和口令后，服务从独立读连接读取账号的已提交状态并校验口令哈希。
    # 仓储统一处理用户名的首尾空格和大小写，因此用户登录时与管理员建号时采用同一规则。
    # 校验成功才返回 Bearer 令牌和当前用户资料，后续保留角色决策给中间件。
    @router.post('/login')
    def login(body: Credentials):
        """校验口令并签发令牌。用户名或口令错误统一返回 401（不区分，防枚举）。"""
        row = users.get_for_login(body.username)
        # 用户不存在 / 被禁用 / 口令错，都回同一句，避免借此判断账号是否存在。
        if row is None or not row['is_active'] \
                or not verify_password(body.password, row['password_hash']):
            return JSONResponse(
                status_code=401,
                content={'detail': '用户名或口令不正确',
                         'code': 'invalid_credentials'})
        return token_for(row)

    # 页面刷新后读取认证中间件已核验的身份，依此恢复用户名、展示名和角色相关菜单。
    # 身份来自该请求对应的服务端状态，因此角色刚发生变动时可反映数据库里的当前值。
    # 如本次请求没有身份（例如以关闭认证的配置启动），返回 401，让调用方识别未登录状态。
    @router.get('/me')
    def me(request: Request):
        """返回当前登录用户。到达这里说明已通过认证中间件并注入了身份。"""
        user = getattr(request.state, 'user', None)
        if user is None:
            return JSONResponse(status_code=401, content={'detail': '未登录'})
        return {'user': user}

    # 已登录的三个角色都能修改自己的口令。目标账号取自认证后的用户 ID，请求体只接收当前和新口令。
    # 要求当前口令可阻止只持有被泄漏令牌的一方接管账号，账号停用或旧口令错误时提前终止。
    # 保存新哈希后，原令牌会在下次使用时因指纹变化被拒绝。客户端需要用新口令重新登录。
    @router.post('/password')
    def change_password(body: PasswordChange, request: Request):
        """改**自己**的口令（三种角色都可以改自己的）。别人的口令由管理员重置。

        三条口径：
          1. 必须带当前口令 —— 否则一枚泄漏的令牌就能改口令、把真主顶掉；
          2. 改完立即作废该用户的全部旧令牌（令牌带口令指纹，见 core.security），
             所以"改了口令，别处还登着"不会有残留；
          3. 不改任何别人的账号（那是 /api/users 的 PATCH，只有管理员能调）。
        """
        user = getattr(request.state, 'user', None)
        if user is None:
            return JSONResponse(status_code=401, content={'detail': '未登录'})
        row = users.get_by_id(user['id'])
        if row is None or not row['is_active']:
            return JSONResponse(status_code=401,
                                content={'detail': '账号不可用', 'code': 'account_disabled'})
        if not verify_password(body.current_password, row['password_hash']):
            return JSONResponse(
                status_code=400,
                content={'detail': '当前口令不正确', 'code': 'bad_current_password'})
        users.update(row['id'], password_hash=hash_password(body.new_password))
        LOG.info('用户 %s 修改了自己的口令', row['username'])
        return {'ok': True,
                'detail': '口令已更新：其他设备上的登录已失效，请用新口令重新登录。'}

    app.include_router(router)
