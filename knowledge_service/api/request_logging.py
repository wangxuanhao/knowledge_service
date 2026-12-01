"""在 ASGI 层关联认证、路由、后台回调和流式响应。"""
import asyncio
import logging
from time import perf_counter
from uuid import uuid4

from starlette.datastructures import MutableHeaders

from ..core.logging import failure_location, log_context, log_id

LOG = logging.getLogger(__name__)
REQUEST_ID_HEADER = 'X-Request-ID'
_PATH_IDS = {
    'project_id': 'project_id', 'batch_id': 'batch_id', 'item_id': 'item_id',
    'document_id': 'document_id', 'job_id': 'task_id', 'task_id': 'task_id',
    'source_version_id': 'source_version_id', 'draft_id': 'draft_id', 'asset_id': 'asset_id',
}


def _project_id(path):
    prefix = '/api/projects/'
    if path.startswith(prefix):
        return log_id(path[len(prefix):].split('/', 1)[0])
    return None


class RequestLoggingMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)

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

        async def receive_logged():
            nonlocal received_disconnect
            message = await receive()
            if message['type'] == 'http.disconnect':
                received_disconnect = True
            return message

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
