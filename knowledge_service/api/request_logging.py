"""在 ASGI 层关联认证、路由、后台回调和流式响应。"""
import asyncio
import logging
from time import perf_counter
from uuid import uuid4

from starlette.datastructures import MutableHeaders

from ..core.logging import failure_location, log_context, log_id

LOG = logging.getLogger(__name__)
REQUEST_ID_HEADER = 'X-Request-ID'
# 只把这些业务路径参数加入日志上下文，并统一 job_id 与 task_id 的日志字段名称。
# 这样可以按项目或任务关联日志，同时控制允许进入日志的路径参数范围。
_PATH_IDS = {
    'project_id': 'project_id', 'batch_id': 'batch_id', 'item_id': 'item_id',
    'document_id': 'document_id', 'job_id': 'task_id', 'task_id': 'task_id',
    'source_version_id': 'source_version_id', 'draft_id': 'draft_id', 'asset_id': 'asset_id',
}


# 认证或授权失败可能在路由匹配前就返回。先从固定路径前缀提取项目 ID，仍可定位失败属于哪个项目。
def _project_id(path):
    prefix = '/api/projects/'
    if path.startswith(prefix):
        return log_id(path[len(prefix):].split('/', 1)[0])
    return None


# ASGI 是服务器和应用之间的消息接口，可观察请求断开、响应头与最后一段响应体。
# 在这一层记录耗时，可以覆盖普通 JSON、静态文件、流式问答以及提前结束的请求。
class RequestLoggingMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)

        # 每个 HTTP 请求都生成服务端请求 ID，写入状态并在响应开始时回传相同的 X-Request-ID。
        # 客户端报告问题时可凭响应头定位服务端日志。单调时钟用来计算相对耗时。
        started = perf_counter()
        request_id = uuid4().hex
        scope.setdefault('state', {})['request_id'] = request_id
        path = scope['path']
        method = scope['method']
        routine = path in ('/livez', '/readyz', '/api/health') or path.startswith(
            ('/assets/', '/vendor/'))
        received_disconnect = False
        status = None
        first_response_ms = None
        response_ms = None
        failure = None

        # 像平常一样把消息交给应用，同时保留客户端断开的信号，供最终日志判断流是否提前结束。
        async def receive_logged():
            nonlocal received_disconnect
            message = await receive()
            if message['type'] == 'http.disconnect':
                received_disconnect = True
            return message

        # 响应头到达时得到 HTTP 状态与首响时间。等最后一个 body 消息或文件发送消息交给服务器后，
        # 才记录完整响应耗时，因此流开始返回后即使中途断开，也能在日志中识别。
        async def send_logged(message):
            nonlocal status, first_response_ms, response_ms
            if message['type'] == 'http.response.start':
                status = message['status']
                first_response_ms = (perf_counter() - started) * 1000
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)
            if message['type'] == 'http.response.pathsend' or (
                    message['type'] == 'http.response.body' and not message.get('more_body')):
                response_ms = (perf_counter() - started) * 1000

        with log_context(request_id=request_id, project_id=_project_id(path)):
            LOG.debug('请求开始 · 方法=%s', method)
            try:
                await self.app(scope, receive_logged, send_logged)
            # 保留取消和异常的正常传播，记录取消信号或异常位置，收尾时统一生成请求日志。
            except asyncio.CancelledError:
                received_disconnect = True
                raise
            except Exception as exc:
                failure = failure_location(exc)
                raise
            finally:
                route = scope.get('route')
                endpoint = scope.get('endpoint')
                target = (f'{endpoint.__module__}.{endpoint.__name__}'
                          if hasattr(endpoint, '__name__') else '-')
                # 截取路由模板，避免把带口令、搜索词等信息的原始 URL 写入日志。
                template = getattr(route, 'path', '-') if route else '-'
                # 头部状态可能已经是 200，流仍可能断开或未发完，所以完成情况要看末尾消息。
                # 健康探针和静态资源通常很频繁，正常时使用 DEBUG，失败或发送异常时提高日志级别。
                incomplete = response_ms is None
                outcome = '请求失败' if failure or (status or 0) >= 400 else '请求完成'
                if received_disconnect and incomplete and not failure:
                    outcome = '客户端断开'
                elif incomplete and not failure and (status or 0) < 400:
                    outcome = '响应未完成'
                level = logging.DEBUG if routine else logging.INFO
                if failure or (status or 0) >= 500:
                    level = logging.ERROR
                elif incomplete or (status or 0) >= 400:
                    level = logging.WARNING
                parameters = scope.get('path_params', {})
                route_ids = {key: log_id(parameters.get(param)) for param, key in _PATH_IDS.items()
                             if param in parameters}
                with log_context(**route_ids):
                    LOG.log(level, '%s · 方法=%s 路由=%s 函数=%s 状态码=%s '
                            '响应开始=%s 响应发送完成=%s 耗时=%.1f ms%s',
                            outcome, method, template, target, status or (500 if failure else '-'),
                            f'{first_response_ms:.1f} ms' if first_response_ms is not None else '-',
                            f'{response_ms:.1f} ms' if response_ms is not None else '-',
                            (perf_counter() - started) * 1000,
                            f' · {failure}' if failure else '')
