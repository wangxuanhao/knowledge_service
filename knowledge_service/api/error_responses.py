# 把数据库暂时不可用统一映射为 HTTP 响应，客户端可以据此区分服务故障与普通资源错误。
from fastapi.responses import JSONResponse


# 认证回查或业务路由访问数据库时，连接故障统一返回 503 和稳定的 database_unavailable 错误码。
# 客户端可以提示当前服务暂不可用，并在合适时重试。响应只给用户可执行的提示，省去底层连接细节。
def database_unavailable_response():
    return JSONResponse(status_code=503, content={
        'code': 'database_unavailable',
        'detail': '数据库连接暂时不可用，请稍后重试。',
    })
