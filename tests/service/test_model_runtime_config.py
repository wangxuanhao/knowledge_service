from dotenv import dotenv_values
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
import pytest

from knowledge_service.api.model_runtime import register


@pytest.fixture
def postgres_backend():
    """The configuration routes only use the isolated test file."""


def runtime_client(path):
    app = FastAPI()

    @app.middleware('http')
    async def identity(request: Request, call_next):
        request.state.user = {'role': request.headers.get('test-role')}
        return await call_next(request)

    register(app, path)
    return TestClient(app)


SUPERADMIN = {'test-role': 'superadmin'}


def test_runtime_configuration_preserves_other_settings_and_masks_credentials(tmp_path):
    path = tmp_path / '.env'
    path.write_text('# local config\nKG_EMBEDDING_BACKEND=local\nKG_IMAGE_OCR_BACKEND=rapidocr\n'
                    'KG_MILVUS_DIM=1024\nKG_LLM_API_KEY=unrelated-key\n', encoding='utf-8')
    with runtime_client(path) as client:
        root = '/api/model-runtime'
        assert client.get(root + '/embedding').status_code == 403
        assert client.get(root + '/embedding', headers=SUPERADMIN).json()['backend'] == 'local'
        response = client.patch(root + '/embedding', headers=SUPERADMIN, json={
            'backend': 'external', 'url': 'https://embeddings.example/v1', 'model': 'sample',
            'dimension': 1024, 'api_key': 'embedding-private-key',
        })
        assert response.status_code == 200
        assert response.json()['has_api_key'] is True
        assert 'embedding-private-key' not in response.text
        response = client.patch(root + '/image-ocr', headers=SUPERADMIN, json={
            'backend': 'external', 'url': 'https://ocr.example/recognize', 'api_key': 'ocr-private-key',
        })
        assert response.status_code == 200
        assert 'ocr-private-key' not in response.text
        assert client.get(root + '/image-ocr', headers=SUPERADMIN).json()['url'] == 'https://ocr.example/recognize'
        response = client.patch(root + '/image-ocr', headers=SUPERADMIN, json={
            'backend': 'external', 'url': 'https://ocr.example/v2', 'api_key': '',
        })
        assert response.status_code == 200

    values = dotenv_values(path, interpolate=False)
    assert values['KG_IMAGE_OCR_BACKEND'] == 'remote'
    assert values['KG_IMAGE_OCR_API_KEY'] == 'ocr-private-key'
    assert values['KG_EMBEDDING_BACKEND'] == 'openai'
    assert values['KG_EMBEDDING_DIMENSION'] == '1024'
    assert values['KG_LLM_API_KEY'] == 'unrelated-key'
    assert path.read_text(encoding='utf-8').startswith('# local config\n')


def test_invalid_or_unauthorized_configuration_does_not_modify_env(tmp_path):
    path = tmp_path / '.env'
    original = 'KG_MILVUS_DIM=1024\nKG_EMBEDDING_BACKEND=local\n'
    path.write_text(original, encoding='utf-8')
    url = '/api/model-runtime/embedding'
    pending = dict(backend='external', url='https://example.org/v1', model='test',
                   dimension=384, api_key='test-key')
    with runtime_client(path) as client:
        assert client.patch(url, headers={'test-role': 'admin'}, json=pending).status_code == 403
        assert client.patch(url, headers=SUPERADMIN, json=pending).status_code == 400
        pending.update(url='https://secret-user:secret-password@example.org/v1', dimension=1024)
        response = client.patch(url, headers=SUPERADMIN, json=pending)
        assert response.status_code == 400
        assert 'secret-password' not in response.text
        assert 'test-key' not in response.text
    assert path.read_text(encoding='utf-8') == original


def test_switching_embedding_provider_disarms_previously_verified_fallback(tmp_path):
    path = tmp_path / '.env'
    path.write_text('KG_MILVUS_DIM=1024\nKG_EMBEDDING_BACKEND=openai\n'
                    'KG_EMBEDDING_LOCAL_FALLBACK=1\nKG_EMBEDDING_DIMENSION=1024\n'
                    'KG_EMBEDDING_BASE_URL=https://old.example/v1\nKG_EMBEDDING_MODEL=existing\n'
                    'KG_EMBEDDING_API_KEY=existing-private-key\n', encoding='utf-8')
    with runtime_client(path) as client:
        response = client.patch('/api/model-runtime/embedding', headers=SUPERADMIN, json={
            'backend': 'external', 'url': 'https://new.example/v1', 'model': 'new', 'dimension': 1024,
        })
    assert response.status_code == 200
    assert dotenv_values(path, interpolate=False)['KG_EMBEDDING_LOCAL_FALLBACK'] == '0'


def test_configures_deepseek_ocr_protocol_and_keeps_existing_scored_default(tmp_path):
    path = tmp_path / '.env'
    path.write_text('KG_IMAGE_OCR_BACKEND=rapidocr\n', encoding='utf-8')
    endpoint = '/api/model-runtime/image-ocr'
    with runtime_client(path) as client:
        result = client.get(endpoint, headers=SUPERADMIN).json()
        assert result['protocol'] == 'blocks'
        result = client.patch(endpoint, headers=SUPERADMIN, json={
            'backend': 'external', 'protocol': 'deepseek-chat',
            'url': 'https://model.example/v1/chat/completions', 'model': 'deepseek-ai/DeepSeek-OCR',
            'api_key': 'private-ocr-key',
        })
        assert result.status_code == 200
        assert result.json()['protocol'] == 'deepseek-chat'
        assert 'private-ocr-key' not in result.text

    assert dotenv_values(path, interpolate=False)['KG_IMAGE_OCR_PROTOCOL'] == 'deepseek-chat'
