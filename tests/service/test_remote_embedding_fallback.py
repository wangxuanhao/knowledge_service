"""Remote embedding failover keeps a whole batch within one vector space."""
import json

import httpx
import pytest

from knowledge_service.integrations import embeddings


@pytest.fixture
def encoder_setup(monkeypatch):
    monkeypatch.setenv('KG_EMBEDDING_BASE_URL', 'https://embedding.invalid/v1')
    monkeypatch.setenv('KG_EMBEDDING_MODEL', 'test-model')
    monkeypatch.setenv('KG_EMBEDDING_API_KEY', 'test-only-key')
    monkeypatch.setenv('KG_EMBEDDING_DIMENSION', '2')
    monkeypatch.setenv('KG_EMBEDDING_LOCAL_FALLBACK', 'true')
    state = {'remote': 503, 'remote_calls': [], 'local_calls': [],
             'local_vectors': [[0.0, 1.0], [1.0, 0.0]]}

    def request(http_request):
        state['remote_calls'].append(json.loads(http_request.content)['input'])
        response = state['remote']
        if response == 'timeout':
            raise httpx.ReadTimeout('provider timed out', request=http_request)
        if isinstance(response, int):
            return httpx.Response(response)
        return httpx.Response(200, json=response)

    class Local:
        dimension = 2

        def __init__(self, *args, **kwargs):
            pass

        def encode(self, texts):
            state['local_calls'].append(texts)
            return state['local_vectors']

    monkeypatch.setattr(embeddings, 'LocalEncoder', Local)
    monkeypatch.setattr(embeddings, 'external_client', lambda timeout:
                        httpx.Client(transport=httpx.MockTransport(request)))
    return Local, state


@pytest.mark.parametrize('failure', [
    pytest.param(401, id='unauthorized'),
    pytest.param(402, id='payment-required'),
    pytest.param(403, id='forbidden'),
    pytest.param(429, id='rate-limit'),
    pytest.param(503, id='server-error'),
    pytest.param('timeout', id='timeout'),
    pytest.param({'data': [{'index': 0, 'embedding': [1.0, 1.0]}]}, id='partial-batch'),
    pytest.param({'data': [{'index': 0, 'embedding': [1.0, 1.0]},
                           {'index': 0, 'embedding': [1.0, 1.0]}]}, id='duplicate-index'),
    pytest.param({'data': [{'index': 0, 'embedding': [1.0, 1.0]},
                           {'index': 1, 'embedding': [1.0]}]}, id='remote-dimension'),
])
def test_provider_failure_uses_local_for_entire_batch(encoder_setup, failure, caplog):
    _, state = encoder_setup
    state['remote'] = failure
    encoder = embeddings.RemoteEncoder()
    texts = ['first', 'second']

    assert encoder.encode(texts) == state['local_vectors']
    assert encoder.runtime_ready is True
    assert encoder.identity == 'openai:https://embedding.invalid/v1:test-model'
    assert state['remote_calls'] == [texts]
    assert state['local_calls'] == [texts]
    assert 'test-only-key' not in caplog.text
    assert 'embedding.invalid' not in caplog.text


def test_fallback_is_opt_in(encoder_setup, monkeypatch):
    _, state = encoder_setup
    monkeypatch.delenv('KG_EMBEDDING_LOCAL_FALLBACK')
    encoder = embeddings.RemoteEncoder()

    with pytest.raises(RuntimeError):
        encoder.encode(['first', 'second'])

    assert state['local_calls'] == []
    assert encoder.runtime_ready is False


def test_fallback_rejects_incompatible_declared_dimensions(encoder_setup):
    local, _ = encoder_setup
    local.dimension = 3
    with pytest.raises(embeddings.EmbeddingDimensionConfigurationError):
        embeddings.RemoteEncoder()


def test_fallback_rejects_invalid_local_vectors(encoder_setup):
    _, state = encoder_setup
    state['local_vectors'] = [[1.0], [1.0]]
    encoder = embeddings.RemoteEncoder()

    with pytest.raises(embeddings.EmbeddingDimensionMismatch):
        encoder.encode(['first', 'second'])

    assert encoder.runtime_ready is False


def test_invalid_request_error_is_visible(encoder_setup):
    _, state = encoder_setup
    state['remote'] = 400
    encoder = embeddings.RemoteEncoder()

    with pytest.raises(RuntimeError):
        encoder.encode(['first', 'second'])

    assert state['local_calls'] == []
    assert encoder.runtime_ready is False


def test_remote_is_retried_after_fallback_interval(encoder_setup, monkeypatch):
    _, state = encoder_setup
    clock = [100.0]
    monkeypatch.setattr(embeddings.time, 'monotonic', lambda: clock[0])
    encoder = embeddings.RemoteEncoder()
    texts = ['first', 'second']

    assert encoder.encode(texts) == state['local_vectors']
    remote_vectors = [[0.4, 0.6], [0.3, 0.7]]
    state['remote'] = {'data': [{'index': 1, 'embedding': remote_vectors[1]},
                               {'index': 0, 'embedding': remote_vectors[0]}]}
    assert encoder.encode(texts) == state['local_vectors']
    assert state['remote_calls'] == [texts]
    clock[0] += 60
    assert encoder.encode(texts) == remote_vectors
    assert state['remote_calls'] == [texts, texts]
    assert state['local_calls'] == [texts, texts]
