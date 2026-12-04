from fastapi.testclient import TestClient
import pytest

from knowledge_service.api import create_app
from knowledge_service.integrations.embeddings import HashingEncoder


def setup_catalog(tmp_path):
    app = create_app(tmp_path / 'profiles', encoder=HashingEncoder())
    return TestClient(app), app.state.service


def add_profile(client, **overrides):
    body = {
        'kind': 'llm', 'name': 'Example model', 'base_url': 'https://models.example/v1',
        'model': 'example', 'api_key': 'secret-never-returned',
    } | overrides
    response = client.post('/api/model-profiles', json=body)
    assert response.status_code == 201, response.text
    assert body['api_key'] not in response.text
    return response.json()


def test_project_defaults_and_explicit_independent_llm_selection(tmp_path):
    client, service = setup_catalog(tmp_path)
    profile = add_profile(client)
    first = service.data.create_project('First')['id']
    second = service.data.create_project('Second')['id']
    url = f'/api/projects/{first}/model-config'
    expected = {'llm': None, 'ocr': 'local-ocr', 'embedding': 'local-embedding', 'asr': 'local-asr'}

    bindings = client.get(url).json()['bindings']
    assert {key: row and row['id'] for key, row in bindings.items()} == expected
    assert client.patch(url, json={'kind': 'llm', 'model_id': profile['id']}).status_code == 200
    assert service.llm_models.resolve(first).model == 'example'
    assert not service.llm_models.resolve(second).configured


def test_key_ciphertext_and_physical_deletion_of_versions_and_snapshots(tmp_path):
    client, service = setup_catalog(tmp_path)
    profile = add_profile(client)
    project = service.data.create_project('Project')['id']
    project_url = f'/api/projects/{project}/model-config'
    client.patch(project_url, json={'kind': 'llm', 'model_id': profile['id']}).raise_for_status()
    service.llm_models.pin('test-task', project_id=project)

    original_url = '/api/model-profiles/' + profile['id']
    edited = client.patch(original_url, json={'model': 'new-version'}).json()
    assert edited['id'] != profile['id']
    assert service.llm_models.resolve(project).model == 'example'
    with service.repository._lock:
        row = service.repository._db.execute(
            'SELECT api_key_encrypted FROM model_profiles WHERE id=?', (profile['id'],)).fetchone()
    assert row['api_key_encrypted'] != 'secret-never-returned'
    assert service.model_profiles.resolve_id(profile['id']).api_key == 'secret-never-returned'

    url = '/api/model-profiles/' + edited['id']
    assert client.delete(url).status_code == 409
    client.patch(project_url, json={'kind': 'llm', 'model_id': None}).raise_for_status()
    assert client.delete(url).status_code == 204
    with pytest.raises(KeyError):
        service.model_profiles.resolve_id(profile['id'])
    with pytest.raises(KeyError):
        service.model_profiles.resolve_id(edited['id'])
    assert service.llm_models.store.snapshot('test-task') is None
    with pytest.raises(RuntimeError, match='模型配置已删除'):
        service.llm_models.pin('test-task', project_id=project)


def test_non_llm_project_binding_rejects_different_kind(tmp_path):
    client, service = setup_catalog(tmp_path)
    other = add_profile(client)
    project = service.data.create_project('Project')['id']
    response = client.patch(f'/api/projects/{project}/model-config',
                            json={'kind': 'ocr', 'model_id': other['id']})
    assert response.status_code == 400
