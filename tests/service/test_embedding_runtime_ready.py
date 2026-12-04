"""Encoder readiness follows verified calls; health never loads model weights."""
from contextlib import contextmanager
import json
import sys
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
import threading

import httpx
import pytest

from knowledge_service.integrations import embeddings
from knowledge_service.services.runtime_capabilities import RuntimeCapabilities


class ReadyStore:
    available = True
    dim = 2
    collection_name = 'knowledge_vectors'

    def collection_dim(self):
        return self.dim


class Model:
    dimension = 2
    vectors = [[1.0, 0.0]]
    error = None

    def __init__(self):
        self.calls = 0

    def get_sentence_embedding_dimension(self):
        return self.dimension

    def encode(self, texts, **kwargs):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.vectors


def local_encoder(tmp_path, monkeypatch, model=None, *, initialization_error=None):
    (tmp_path / 'config.json').write_text(json.dumps({'hidden_size': 2}), encoding='utf-8')
    created = []
    model = model or Model()
    def create(path, **kwargs):
        created.append((path, kwargs))
        if initialization_error is not None:
            raise initialization_error
        return model
    monkeypatch.setitem(sys.modules, 'sentence_transformers', SimpleNamespace(SentenceTransformer=create))
    return embeddings.LocalEncoder(tmp_path), model, created


def capabilities(encoder):
    return RuntimeCapabilities(encoder=encoder, milvus_store=ReadyStore(), milvus_configured=True)


def test_local_success_updates_health_without_health_loading_or_encoding(tmp_path, monkeypatch):
    encoder, model, created = local_encoder(tmp_path, monkeypatch)
    runtime = capabilities(encoder)
    for _ in range(2):
        assert runtime.snapshot()['embedding']['ready'] is False
    assert created == [] and model.calls == 0
    assert encoder.encode(['query']) == [[1.0, 0.0]]
    report = runtime.snapshot()
    assert report['embedding']['ready'] is True
    assert report['capability_matrix']['semantic']['status'] == 'ready'
    assert report['status'] == 'ok'
    assert encoder.runtime_ready is True
    assert len(created) == 1 and model.calls == 1
    runtime.snapshot()
    assert len(created) == 1 and model.calls == 1


@pytest.mark.parametrize('failure', ['initialization', 'reported_dimension', 'vector_dimension'])
def test_failed_local_load_or_dimension_validation_never_marks_ready(tmp_path, monkeypatch, failure):
    model = Model()
    initialization_error = RuntimeError('cannot initialize') if failure == 'initialization' else None
    if failure == 'reported_dimension':
        model.dimension = 3
    if failure == 'vector_dimension':
        model.vectors = [[1.0, 0.0, 0.0]]
    encoder, _, _ = local_encoder(tmp_path, monkeypatch, model, initialization_error=initialization_error)
    with pytest.raises(RuntimeError):
        encoder.encode(['query'])
    assert encoder.runtime_ready is False
    assert capabilities(encoder).snapshot()['embedding']['ready'] is False
    if failure == 'reported_dimension':
        # A loaded object whose declared size failed validation is not ready
        # on a second call merely because initialization already ran.
        with pytest.raises(embeddings.EmbeddingDimensionMismatch):
            encoder.encode(['retry'])
        assert encoder.runtime_ready is False


def test_local_later_failure_clears_readiness_and_success_recovers(tmp_path, monkeypatch):
    encoder, model, _ = local_encoder(tmp_path, monkeypatch)
    encoder.encode(['first'])
    assert encoder.runtime_ready is True

    model.error = RuntimeError('encoding failed')
    with pytest.raises(RuntimeError, match='encoding failed'):
        encoder.encode(['second'])
    assert encoder.runtime_ready is False
    assert capabilities(encoder).snapshot()['status'] == 'degraded'
    model.error = None
    model.vectors = [[1.0, 0.0, 0.0]]
    with pytest.raises(embeddings.EmbeddingDimensionMismatch):
        encoder.encode(['wrong dimension'])
    assert encoder.runtime_ready is False
    model.vectors = [[1.0, 0.0]]
    encoder.encode(['repaired'])
    assert encoder.runtime_ready is True


def test_query_does_not_queue_behind_the_first_model_load(tmp_path, monkeypatch):
    from knowledge_service.services.retrieval import cached_query_vector

    encoder, model, _ = local_encoder(tmp_path, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    original = model.encode

    def loading(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return original(*args, **kwargs)

    monkeypatch.setattr(model, 'encode', loading)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(encoder.encode, ['first query'])
        assert entered.wait(1)
        second = pool.submit(cached_query_vector, encoder, '未成年')
        try:
            with pytest.raises(RuntimeError, match='初始化'):
                second.result(timeout=.2)
        finally:
            release.set()
        assert first.result(timeout=1) == [[1., 0.]]
    assert cached_query_vector(encoder, '未成年') == [1., 0.]


def test_startup_warmup_runs_once_without_blocking_or_readiness_probes_loading_models(tmp_path, monkeypatch):
    encoder, model, created = local_encoder(tmp_path, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    original = model.encode

    def loading(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return original(*args, **kwargs)

    monkeypatch.setattr(model, 'encode', loading)
    worker = None
    try:
        worker = encoder.start_warmup()
        assert entered.wait(1)
        assert encoder.start_warmup() is worker
        report = capabilities(encoder).snapshot()
        assert report['embedding']['ready'] is False
        assert report['embedding']['initialization_state'] == 'loading'
        with pytest.raises(RuntimeError, match='初始化'):
            encoder.prepare_query()
        assert len(created) == 1 and model.calls == 0
    finally:
        release.set()
        if worker is not None:
            worker.join(timeout=1)
    assert capabilities(encoder).snapshot()['embedding']['ready'] is True
    assert encoder.start_warmup() is worker
    assert len(created) == 1 and model.calls == 1


def test_failed_warmup_reports_the_error_without_repeating_heavy_load_on_each_query(tmp_path, monkeypatch):
    encoder, model, created = local_encoder(tmp_path, monkeypatch,
        initialization_error=RuntimeError('bad model api_key=private-value'))
    worker = encoder.start_warmup()
    worker.join(timeout=1)
    for _ in range(2):
        with pytest.raises(RuntimeError, match='初始化失败'):
            encoder.prepare_query()
    report = capabilities(encoder).snapshot()
    assert report['embedding']['ready'] is False
    assert report['embedding']['initialization_state'] == 'failed'
    assert 'private-value' not in str(report)
    assert len(created) == 1


def test_app_starts_preloading_before_accepting_interactive_requests(tmp_path):
    from fastapi.testclient import TestClient
    from knowledge_service.api import create_app

    encoder = embeddings.HashingEncoder()
    starts = []
    encoder.start_warmup = lambda: starts.append('started')
    app = create_app(tmp_path / 'warmup-app', encoder=encoder)
    assert starts == []
    with TestClient(app) as client:
        assert starts == ['started']
        assert client.get('/api/health').status_code == 200
        assert starts == ['started']


def test_warming_queries_fail_promptly_through_json_and_sse_while_keyword_stays_available(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from knowledge_service.api import create_app
    from keyword_index_fixture import install_keyword_store
    from test_retrieval import activate_index

    class WarmingEncoder(embeddings.HashingEncoder):
        semantic = True

        def prepare_query(self):
            raise RuntimeError('本地语义模型正在初始化，请稍后重试。')

        def encode(self, texts):
            raise AssertionError('interactive queries must not wait for model inference')

    encoder = WarmingEncoder()
    app = create_app(tmp_path / 'warming-requests', encoder=encoder)
    service = app.state.service
    install_keyword_store(service, monkeypatch)
    with TestClient(app) as client:
        project = client.post('/api/projects', json={'name': 'warming'}).json()['id']
        activate_index(service.repository, project, encoder)
        base = f'/api/projects/{project}'
        for mode in ['semantic', 'hybrid']:
            response = client.post(base + '/search', json={'query': '未成年', 'retrieval_mode': mode})
            assert response.status_code == 503
            assert '初始化' in response.json()['detail']
        response = client.post(base + '/qa/stream', json={'query': '未成年', 'retrieval_mode': 'hybrid'})
        assert response.status_code == 200
        assert 'event: error' in response.text and '初始化' in response.text
        assert client.post(base + '/search', json={'query': '未成年', 'retrieval_mode': 'keyword'}).status_code == 200


def remote_encoder(monkeypatch, model='test-model'):
    monkeypatch.setenv('KG_EMBEDDING_BASE_URL', 'https://embedding.invalid/v1')
    monkeypatch.setenv('KG_EMBEDDING_MODEL', model)
    monkeypatch.setenv('KG_EMBEDDING_API_KEY', 'test-only-key')
    monkeypatch.setenv('KG_EMBEDDING_DIMENSION', '2')
    response = {'data': [{'index': 0, 'embedding': [1.0, 0.0]}]}
    state = {'response': response, 'error': None, 'calls': 0, 'opened': 0, 'closed': 0}
    class Client:
        def post(self, *args, **kwargs):
            state['calls'] += 1
            if state['error'] is not None:
                raise state['error']
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: state['response'])
    @contextmanager
    def external_client(*args, **kwargs):
        state['opened'] += 1
        try:
            yield Client()
        finally:
            state['closed'] += 1
    monkeypatch.setattr(embeddings, 'external_client', external_client)
    return embeddings.RemoteEncoder(), state


def test_remote_success_and_failure_update_ready_without_health_requests(monkeypatch):
    encoder, state = remote_encoder(monkeypatch)
    runtime = capabilities(encoder)
    assert runtime.snapshot()['embedding']['ready'] is False
    assert state['calls'] == 0
    encoder.encode(['first'])
    assert encoder.runtime_ready is True
    assert runtime.snapshot()['status'] == 'ok'
    assert state['calls'] == 1
    state['error'] = httpx.ConnectError('unavailable')
    with pytest.raises(RuntimeError):
        encoder.encode(['second'])
    assert encoder.runtime_ready is False
    assert runtime.snapshot()['embedding']['ready'] is False
    assert state['calls'] == 2


def test_remote_wrong_dimension_cannot_leave_a_previous_success_ready(monkeypatch):
    encoder, state = remote_encoder(monkeypatch)
    encoder.encode(['first'])
    state['response'] = {'data': [{'index': 0, 'embedding': [1.0, 0.0, 0.0]}]}
    with pytest.raises(embeddings.EmbeddingDimensionMismatch):
        encoder.encode(['wrong dimension'])
    assert encoder.runtime_ready is False


def test_index_embedding_requests_reuse_and_close_the_scoped_client(monkeypatch):
    encoder, state = remote_encoder(monkeypatch)
    with pytest.raises(RuntimeError):
        with encoder.reuse_http_client():
            assert encoder.encode(['first']) == [[1.0, 0.0]]
            assert encoder.encode(['second']) == [[1.0, 0.0]]
            assert (state['calls'], state['opened'], state['closed']) == (2, 1, 0)
            state['error'] = httpx.ConnectError('unavailable')
            encoder.encode(['failed request'])
    assert (state['opened'], state['closed']) == (1, 1)
    state['error'] = None
    assert encoder.encode(['query outside index job']) == [[1.0, 0.0]]
    assert (state['opened'], state['closed']) == (2, 2)


def test_bge_m3_recovers_a_long_frozen_chunk_without_changing_result_order(monkeypatch):
    encoder, _ = remote_encoder(monkeypatch, model='BAAI/bge-m3')
    long_text = '条' * 10585 + '末尾'
    calls = []

    def respond(request):
        texts = json.loads(request.content)['input']
        calls.append(texts)
        if any(len(text.encode('utf-8')) > 8192 for text in texts):
            return httpx.Response(400, json={'message': 'The parameter is invalid.'})
        vectors = [[1.0, 0.0] if text == 'first' else [0.0, 1.0] for text in texts]
        return httpx.Response(200, json={'data': [
            {'index': index, 'embedding': vector} for index, vector in enumerate(vectors)
        ]})

    @contextmanager
    def external_client(*args, **kwargs):
        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            yield client

    monkeypatch.setattr(embeddings, 'external_client', external_client)
    assert encoder.encode(['first', long_text, 'last']) == [[1.0, 0.0], [0.0, 1.0], [0.0, 1.0]]
    assert encoder.runtime_ready
    assert calls[0] == ['first', long_text, 'last']
    sent = [text for batch in calls[1:] for text in batch]
    assert sent[0] == 'first' and sent[-1] == 'last'
    assert ''.join(sent[1:-1]) == long_text
    assert len(sent[1:-1]) > 1
    assert all(len(text.encode('utf-8')) <= 4096 for text in sent[1:-1])


def test_short_bge_m3_request_with_http_400_is_not_retried(monkeypatch):
    encoder, _ = remote_encoder(monkeypatch, model='BAAI/bge-m3')
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(400, json={'message': 'The parameter is invalid.'})

    @contextmanager
    def external_client(*args, **kwargs):
        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            yield client

    monkeypatch.setattr(embeddings, 'external_client', external_client)
    with pytest.raises(RuntimeError, match='400'):
        encoder.encode(['short'])
    assert len(calls) == 1


def test_http_400_uses_local_only_for_the_rejected_request(monkeypatch):
    encoder, _ = remote_encoder(monkeypatch, model='BAAI/bge-m3')
    local_calls, remote_calls = [], []

    def local_encode(texts):
        local_calls.append(texts)
        if texts == ['double failure']:
            raise RuntimeError('local encoding failed')
        return [[0.0, 1.0] for _ in texts]

    encoder._set_local_fallback(SimpleNamespace(dimension=2, encode=local_encode))

    def respond(request):
        texts = json.loads(request.content)['input']
        remote_calls.append(texts)
        if texts != ['healthy']:
            return httpx.Response(400)
        return httpx.Response(200, json={'data': [{'index': 0, 'embedding': [1.0, 0.0]}]})

    @contextmanager
    def external_client(*args, **kwargs):
        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            yield client

    monkeypatch.setattr(embeddings, 'external_client', external_client)
    assert encoder.encode(['rejected']) == [[0.0, 1.0]]
    with pytest.raises(RuntimeError, match='400.*local encoding failed'):
        encoder.encode(['double failure'])
    assert encoder.encode(['healthy']) == [[1.0, 0.0]]
    assert local_calls == [['rejected'], ['double failure']]
    assert remote_calls == [['rejected'], ['double failure'], ['healthy']]


def test_siliconflow_bge_m3_bounds_requests_before_the_first_post(monkeypatch):
    encoder, _ = remote_encoder(monkeypatch, model='BAAI/bge-m3')
    encoder.url = 'https://api.siliconflow.cn/v1'
    long_text = '中' * 8400
    requests = []

    class Tokenizer:
        def encode_batch(self, texts):
            return [SimpleNamespace(ids=range(len(text) + 2)) for text in texts]

    def respond(request):
        texts = json.loads(request.content)['input']
        requests.append(texts)
        assert len(texts) <= 32
        assert all(len(text) + 2 <= 8192 for text in texts)
        return httpx.Response(200, json={'data': [
            {'index': index, 'embedding': [0.0, 1.0] if text.startswith('中') else [1.0, 0.0]}
            for index, text in enumerate(texts)
        ]})

    @contextmanager
    def external_client(*args, **kwargs):
        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            yield client

    monkeypatch.setattr(embeddings, '_bge_m3_tokenizer', lambda: Tokenizer(), raising=False)
    monkeypatch.setattr(embeddings, 'external_client', external_client)

    ordinary = [str(index) for index in range(33)]
    assert encoder.encode(ordinary) == [[1.0, 0.0]] * 33
    assert list(map(len, requests)) == [32, 1]
    requests.clear()
    assert encoder.encode(['first', long_text, 'last']) == [[1.0, 0.0], [0.0, 1.0], [1.0, 0.0]]
    sent = [text for group in requests for text in group]
    assert sent[0] == 'first' and sent[-1] == 'last'
    assert len(sent) > 3 and ''.join(sent[1:-1]) == long_text


def test_bad_embedding_request_logs_identifiers_without_text(monkeypatch, caplog):
    encoder, _ = remote_encoder(monkeypatch)
    confidential = 'specific text submitted for embedding'

    @contextmanager
    def external_client(*args, **kwargs):
        def respond(_):
            return httpx.Response(400, json={'code': 20015, 'message': confidential},
                                  headers={'x-request-id': 'probe-400'})

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            yield client

    monkeypatch.setattr(embeddings, 'external_client', external_client)
    embeddings.LOG.addHandler(caplog.handler)
    try:
        with pytest.raises(RuntimeError, match='400'):
            encoder.encode([confidential])
    finally:
        embeddings.LOG.removeHandler(caplog.handler)
    assert '20015' in caplog.text and 'probe-400' in caplog.text
    assert confidential not in caplog.text


def test_embedding_cache_commits_successful_provider_groups(tmp_path):
    from knowledge_service.integrations.embedding_cache import CachedDocumentEncoder

    class Encoder:
        identity = 'provider-with-request-limit'
        dimension = 2
        request_item_limit = 32

        def __init__(self):
            self.submitted = []

        def encode(self, texts):
            self.submitted.append(list(texts))
            if len(self.submitted) == 2:
                raise RuntimeError('second request rejected')
            return [[1.0, 0.0] for _ in texts]

    encoder = Encoder()
    cached = CachedDocumentEncoder(encoder, tmp_path)
    texts = [f'item {i}' for i in range(33)]
    with pytest.raises(RuntimeError, match='second request rejected'):
        cached.encode(texts)
    assert cached.encode(texts) == [[1.0, 0.0]] * 33
    assert encoder.submitted == [texts[:32], texts[32:], texts[32:]]
