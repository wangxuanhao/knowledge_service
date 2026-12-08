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


def test_llm_capacity_is_versioned_and_pinned(tmp_path):
    from knowledge_service.api import create_app
    from knowledge_service.integrations.embeddings import HashingEncoder

    service = create_app(tmp_path / 'model-capacity', encoder=HashingEncoder()).state.service
    catalog = service.model_profiles
    project = service.repository.create_project('capacity')['id']
    created = catalog.create(kind='llm', name='LLM', base_url='https://example.test/v1',
                             model='mock', api_key='test', context_window=16000,
                             max_input_tokens=12000, max_output_tokens=2000)
    catalog.bind(project, 'llm', created['id'])
    pinned = service.llm_models.pin('document-capacity:1', project_id=project)
    assert pinned.input_budget == 12000 and pinned.max_tokens == 2000
    updated = catalog.update(created['id'], context_window=8000)
    assert updated['id'] != created['id']
    state = catalog.project(project)
    assert state['capabilities']['llm_capacity'] is True
    assert state['bindings']['llm']['context_window'] == 8000
    assert state['bindings']['llm']['revision'] == 2
    assert next(row for row in state['options']['llm'] if row['id'] == updated['id'])['revision'] == 2
    catalog.bind(project, 'llm', updated['id'])
    assert service.llm_models.resolve(project).input_budget == 6000
    assert service.llm_models.pin('document-capacity:1', project_id=project).input_budget == 12000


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


def test_model_extraction_concurrency_can_be_saved_pinned_and_cleared(tmp_path, monkeypatch):
    monkeypatch.setenv('KNOWLEDGE_LLM_CONCURRENCY', '2')
    client, service = setup_catalog(tmp_path)
    created = add_profile(client, extraction_concurrency=3)
    assert created['extraction_concurrency'] == 3
    catalog = client.get('/api/model-profiles').json()
    assert catalog['capabilities']['llm_extraction_concurrency'] is True
    assert catalog['capabilities']['llm_service_concurrency'] == 2
    project = service.data.create_project('extraction capacity')['id']
    binding = f'/api/projects/{project}/model-config'
    assert client.patch(binding, json={'kind': 'llm', 'model_id': created['id']}).status_code == 200
    assert client.get(binding).json()['bindings']['llm']['extraction_concurrency'] == 3
    assert service.llm_models.pin('capacity:document', project_id=project).extraction_concurrency == 3
    edit = '/api/model-profiles/' + created['id']
    assert client.patch(edit, json={'extraction_concurrency': 0}).status_code == 422
    cleared = client.patch(edit, json={'extraction_concurrency': None}).json()
    assert cleared['id'] != created['id'] and 'extraction_concurrency' not in cleared
    assert client.patch(binding, json={'kind': 'llm', 'model_id': cleared['id']}).status_code == 200
    assert service.llm_models.resolve(project).extraction_concurrency is None
    assert service.llm_models.pin('capacity:document', project_id=project).extraction_concurrency == 3


def test_started_batch_keeps_model_when_new_revision_is_applied_to_projects(tmp_path):
    client, service = setup_catalog(tmp_path)
    project = service.data.create_project('batch revisions')['id']
    profile = add_profile(client, context_window=16000)
    service.model_profiles.bind(project, 'llm', profile['id'])
    batches = client.app.state.ingest_batches
    first = batches.create(project, {'extraction_mode': 'discovery'})
    batches.control(project, first['id'], 'start')

    revised = client.patch('/api/model-profiles/' + profile['id'], json={
        'context_window': 128000,
    })
    assert revised.status_code == 200, revised.text
    assert revised.json()['applied_projects'] == 1
    second = batches.create(project, {'extraction_mode': 'discovery'})
    batches.control(project, second['id'], 'start')

    runner = client.app.state.ingest_batch_runner.document_runner
    for batch, expected in ((first, profile['id']), (second, revised.json()['id'])):
        key = runner._model_task_key({'id': 'new-item', 'batch_id': batch['id']})
        assert service.llm_models.pin(key, project_id=project).profile_id == expected


def test_profile_save_syncs_capacity_without_redirecting_projects_on_a_different_connection(tmp_path):
    client, service = setup_catalog(tmp_path)
    original = add_profile(client)
    first = service.data.create_project('Original connection')['id']
    second = service.data.create_project('Latest connection')['id']
    service.model_profiles.bind(first, 'llm', original['id'])
    moved = client.patch('/api/model-profiles/' + original['id'], json={
        'base_url': 'https://another.example/v1',
    }).json()
    service.model_profiles.bind(second, 'llm', moved['id'])
    revised = client.patch('/api/model-profiles/' + moved['id'], json={
        'extraction_concurrency': 10, 'apply_to_projects': False,
    }).json()
    assert service.llm_models.resolve(second).profile_id == moved['id']
    saved = client.patch('/api/model-profiles/' + revised['id'], json={
        'extraction_concurrency': 10,
    }).json()
    assert saved['id'] == revised['id'] and saved['applied_projects'] == 1
    assert service.llm_models.resolve(first).profile_id == original['id']
    assert service.llm_models.resolve(second).extraction_concurrency == 10


def test_system_controls_extraction_concurrency_and_overrides_the_legacy_environment(tmp_path, monkeypatch):
    monkeypatch.setenv('KNOWLEDGE_LLM_CONCURRENCY', '2')
    client, service = setup_catalog(tmp_path)
    catalog = '/api/model-profiles'
    path = catalog + '/extraction-concurrency'
    assert client.get(catalog).json()['capabilities']['llm_service_concurrency'] == 2
    assert client.patch(path, json={}).status_code == 422
    assert client.patch(path, json={'shared_limit': 0}).status_code == 422
    response = client.patch(path, json={'shared_limit': None})
    assert response.status_code == 200, response.text
    assert response.json() == {'shared_limit': None, 'unconfigured_model_limit': 2, 'source': 'system'}
    assert client.get(catalog).json()['capabilities']['llm_service_concurrency'] is None
    assert client.get('/api/ingest/capabilities').json()['llm_concurrency_limit'] is None
    reopened, _ = setup_catalog(tmp_path)
    assert reopened.get(path).json() == response.json()
    assert reopened.patch(path, json={'shared_limit': 4}).json()['shared_limit'] == 4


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
