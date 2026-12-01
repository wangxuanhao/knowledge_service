import asyncio
import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest
from starlette.responses import StreamingResponse


def test_http_logs_correlate_project_and_stream_completion(caplog, monkeypatch):
    from knowledge_service.api.request_logging import RequestLoggingMiddleware
    from knowledge_service.core.logging import LogFormatter

    app = FastAPI()
    app.add_middleware(RequestLoggingMiddleware)
    log = logging.getLogger('knowledge_service.test.endpoint')

    @app.get('/api/projects/{project_id}/stream')
    async def stream(project_id):
        async def generate():
            await asyncio.sleep(0)
            log.debug('生成数据片段')
            yield '数据'

        return StreamingResponse(generate())

    caplog.set_level(logging.DEBUG, logger='knowledge_service')
    monkeypatch.setattr(logging.getLogger('knowledge_service'), 'propagate', True)
    monkeypatch.setattr(caplog.handler, 'formatter', LogFormatter())
    with TestClient(app) as client:
        first = client.get('/api/projects/project-a/stream?token=private-query')
        second = client.get('/api/projects/project-b/stream')
    first_id = first.headers['X-Request-ID']
    second_id = second.headers['X-Request-ID']
    assert first_id != second_id
    lines = caplog.text.splitlines()
    related = [line for line in lines if first_id in line]
    assert any(' DEBUG ' in line and '生成数据片段' in line for line in related)
    assert '请求完成' in related[-1] and '耗时=' in related[-1]
    assert all('项目ID=project-a' in line for line in related)
    assert all('private-query' not in line for line in lines)


def test_task_context_is_scoped_and_failure_has_safe_location(caplog, monkeypatch):
    from knowledge_service.core.logging import LogFormatter, log_context, log_operation

    log = logging.getLogger('knowledge_service.test.tasks')
    caplog.set_level(logging.DEBUG, logger='knowledge_service')
    monkeypatch.setattr(logging.getLogger('knowledge_service'), 'propagate', True)
    monkeypatch.setattr(caplog.handler, 'formatter', LogFormatter())
    with log_context(request_id='request-a', project_id='project-a'):
        with log_context(task_id='task-b'):
            try:
                with log_operation(log, '执行任务'):
                    raise RuntimeError('private exception body')
            except RuntimeError:
                pass
        log.info('已返回请求')
    log.info('已释放上下文')
    lines = caplog.text.splitlines()
    failure = next(line for line in lines if '执行任务失败' in line)
    assert ' WARNING ' in failure
    assert '任务ID=task-b' in failure and '请求ID=request-a' in failure
    assert 'RuntimeError' in failure and 'test_logging_trace.py' in failure
    assert 'private exception body' not in failure
    assert 'task-b' not in lines[-2] and 'request-a' not in lines[-1]


def test_concurrent_sync_and_async_calls_keep_request_context(caplog, monkeypatch):
    from knowledge_service.api.request_logging import RequestLoggingMiddleware
    from knowledge_service.core.logging import LogFormatter

    app = FastAPI()
    app.add_middleware(RequestLoggingMiddleware)
    log = logging.getLogger('knowledge_service.test.concurrent')
    caplog.set_level(logging.DEBUG, logger='knowledge_service')
    monkeypatch.setattr(logging.getLogger('knowledge_service'), 'propagate', True)
    monkeypatch.setattr(caplog.handler, 'formatter', LogFormatter())

    @app.get('/api/projects/{project_id}/sync')
    def sync_route(project_id: str):
        log.debug('同步接口执行')

    @app.get('/api/projects/{project_id}/async')
    async def async_route(project_id: str):
        await asyncio.sleep(0)
        log.debug('异步接口执行')

    async def call_routes():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url='http://testserver') as client:
            return await asyncio.gather(client.get('/api/projects/a/sync'),
                                        client.get('/api/projects/b/async'))

    first, second = asyncio.run(call_routes())
    for response, project, message in ((first, 'a', '同步接口执行'), (second, 'b', '异步接口执行')):
        request_id = response.headers['X-Request-ID']
        line = next(line for line in caplog.text.splitlines() if message in line)
        assert f'请求ID={request_id} 项目ID={project}' in line


def test_external_http_logs_status_without_url_parameters(caplog, monkeypatch):
    from knowledge_service.core.logging import LogFormatter, log_context
    from knowledge_service.core.net import external_client

    caplog.set_level(logging.DEBUG, logger='knowledge_service')
    monkeypatch.setattr(logging.getLogger('knowledge_service'), 'propagate', True)
    monkeypatch.setattr(caplog.handler, 'formatter', LogFormatter())
    transport = httpx.MockTransport(lambda request: httpx.Response(429, text='hidden response'))
    with log_context(project_id='project-a'), external_client(timeout=1, transport=transport) as client:
        client.get('https://example.com/private-path?token=hidden-token')
    def timeout(request):
        raise httpx.ConnectTimeout('hidden timeout details', request=request)

    with external_client(timeout=1, transport=httpx.MockTransport(timeout)) as client:
        with pytest.raises(httpx.ConnectTimeout):
            client.get('https://example.com/private-path')
    assert '项目ID=project-a' in caplog.text
    assert '状态码=429' in caplog.text and '耗时=' in caplog.text
    assert '外部 HTTP 调用失败' in caplog.text and '异常类型=ConnectTimeout' in caplog.text
    assert 'private-path' not in caplog.text
    assert 'hidden-token' not in caplog.text
    assert 'hidden response' not in caplog.text
    assert 'hidden timeout details' not in caplog.text


def test_dsn_password_is_redacted():
    from knowledge_service.utils.diagnostics import redact

    assert 'p%40ss' not in redact('postgresql://app:p%40ss@db/knowledge')
    assert 'a b' not in redact("host=db password='a b'")


def test_app_project_and_sql_logs_can_be_traced_by_response_id(tmp_path, caplog, monkeypatch):
    from knowledge_service.api import create_app
    from knowledge_service.core.logging import LogFormatter

    app = create_app(tmp_path / 'logging-test')
    monkeypatch.setenv('KG_LOG_SQL', '1')
    caplog.set_level(logging.DEBUG, logger='knowledge_service')
    monkeypatch.setattr(logging.getLogger('knowledge_service'), 'propagate', True)
    monkeypatch.setattr(caplog.handler, 'formatter', LogFormatter())

    @app.get('/api/projects/{project_id}/test-failure')
    def fail_request(project_id):
        raise TypeError('sensitive failure message')

    client = TestClient(app, raise_server_exceptions=False)
    created = client.post('/api/projects', json={'name': 'private project name',
                                                'ontology_mode': 'documents'})
    assert created.status_code == 201
    project_id = created.json()['id']
    fetched = client.get(f'/api/projects/{project_id}')
    assert fetched.status_code == 200
    failed = client.get(f'/api/projects/{project_id}/test-failure')
    assert failed.status_code == 500
    lines = caplog.text.splitlines()
    created_lines = [line for line in lines if created.headers['X-Request-ID'] in line]
    fetched_lines = [line for line in lines if fetched.headers['X-Request-ID'] in line]
    failed_lines = [line for line in lines if failed.headers['X-Request-ID'] in line]
    assert any(f'项目ID={project_id}' in line and '已创建项目' in line for line in created_lines)
    assert any('PostgreSQL 语句完成' in line and '类型=SELECT' in line
               and f'项目ID={project_id}' in line for line in fetched_lines)
    assert any('请求失败' in line and '异常类型=TypeError' in line for line in failed_lines)
    assert 'private project name' not in caplog.text
    assert 'sensitive failure message' not in caplog.text
