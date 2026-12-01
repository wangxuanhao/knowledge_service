"""Superadministrator-only platform model management endpoints."""
# 这里挂载平台级模型管理端点，配置的持久化、默认模型切换和连接探测都经服务层执行。
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field

from ..services.llm_models import LLMKeyError


# 模型配置是一套可供平台统一使用的连接信息，名称用于界面展示，model 是提供方识别的模型标识。
# 创建需要提交 API key。repr=False 与定制校验响应一起降低常见诊断输出带出密钥的风险。
class CreateModel(BaseModel):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
    name: str = Field(max_length=128)
    base_url: str = Field(max_length=2048)
    model: str = Field(max_length=256)
    api_key: str = Field(max_length=8192, repr=False)


# 编辑表单可只提交变化字段。界面拿不到现有密钥，因此留空可以保留已保存的凭据。
class UpdateModel(BaseModel):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
    name: str | None = Field(default=None, max_length=128)
    base_url: str | None = Field(default=None, max_length=2048)
    model: str | None = Field(default=None, max_length=256)
    api_key: str | None = Field(default=None, max_length=8192, repr=False)


# 这个路由类同时用于文档模型配置接口。请求校验失败时返回统一的 422 文案，
# 避免框架默认错误体包含被拒绝的原始值，例如误粘贴到 URL 或其他字段里的凭据。
class _PrivateValidationRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handle(request):
            try:
                return await original(request)
            except RequestValidationError:
                # FastAPI's default errors include the raw rejected value,
                # including API keys and credential-bearing invalid URLs.
                return JSONResponse(status_code=422, content={
                    'detail': '模型配置参数无效，请检查名称、地址、模型名和密钥长度'})
        return handle


# 模型配置会影响整套平台，认证开启时所有模型管理接口均要求当前角色为超级管理员。
# 统一放在路由依赖上，列表等 GET 请求也会执行检查。运行实例显式关闭认证时跳过该依赖。
def _superadmin(request: Request):
    if getattr(request.app.state, 'auth_disabled', False):
        return
    actor = getattr(request.state, 'user', None) or {}
    if actor.get('role') != 'superadmin':
        raise HTTPException(403, '只有超级管理员可以管理平台模型')


# 把服务层的已知失败转换为客户端可操作的状态：404 表示配置 ID 已失效，
# 400 表示参数需要修正。503 表示管理操作因加密密钥不可用而暂时无法继续。
def _run(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except KeyError:
        raise HTTPException(404, '模型配置不存在') from None
    except LLMKeyError as exc:
        raise HTTPException(503, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


def register(app, models):
    router = APIRouter(prefix='/api/llm-models', dependencies=[Depends(_superadmin)],
                       route_class=_PrivateValidationRoute)

    # 用于模型管理页读取已保存的聊天模型配置和全局当前项。
    # 平台未选定数据库配置时，可将环境变量配置标成当前项，兼容已通过环境变量部署的实例。
    # 每项只展示 API key 是否存在，连同地址、模型名和启用状态一起供界面渲染。
    @router.get('')
    def list_models():
        return _run(models.list)

    # 保存一份可供切换的聊天模型配置，调用方提交名称、服务地址、模型标识和 API key。
    # 校验有效后密钥加密入库，返回配置 ID 和公开字段。配置可在启用前先执行连接测试。
    @router.post('', status_code=201)
    def create_model(body: CreateModel):
        return _run(models.create, **body.model_dump())

    # 修改指定配置，可只改显示名称、服务地址、模型标识或更新 API key。
    # 路由略过未填写的字段。服务也保留空白 API key 所对应的旧密钥，并先验证原有加密凭据仍可管理。
    # 返回更新后的公开配置，前端可刷新列表并继续使用原配置 ID。
    @router.patch('/{profile_id}')
    def update_model(profile_id: str, body: UpdateModel):
        return _run(models.update, profile_id, **body.model_dump(exclude_none=True))

    # 把指定配置设为平台默认聊天模型。一份全局选择记录保证同一时间只选定一个配置。
    # 事务内先确认目标存在且密钥可解密，再切换默认指针，校验失败时保留原默认项。
    # 后续主动解析平台模型的调用读取新默认值，已经保存模型快照的任务继续使用原快照。
    @router.post('/{profile_id}/activate')
    def activate_model(profile_id: str):
        return _run(models.activate, profile_id)

    # 用已存的服务地址、模型标识和密钥发送一条短聊天请求，供管理员确认提供方可实际返回内容。
    # 测试可以用于任意已保存配置，且调用后选中的默认项保持原值。
    # 远端响应错误或网络失败通过 ok=false 的探测结果告知页面。配置缺失和解密失败仍按 404/503 映射。
    @router.post('/{profile_id}/test')
    def test_model(profile_id: str):
        return _run(models.test_connection, profile_id)

    app.include_router(router)
