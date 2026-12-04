import pytest

from knowledge_service.core.llm_config import environment_llm
from knowledge_service.repository.core import Repository
from knowledge_service.services.llm_models import LLMModels
from knowledge_service.services.model_profiles import ModelProfiles


TARGET = '平台规则与监管依据（2026-12-01）'
EXTERNAL_EMBEDDING_IDENTITY = 'openai:https://vectors.example/v1:remote-vectors'


def existing_project(repo, name):
    project_id = repo.create_project(name)['id']
    with repo._transaction():
        repo._db.execute('''UPDATE projects SET created_at=(
            SELECT applied_at - interval '1 second' FROM schema_migrations WHERE version=53)
            WHERE id=?''', (project_id,))
    return project_id


def project_index(repo, project_id, identity, dimension=1024):
    import json
    with repo._transaction():
        repo._db.execute('''INSERT INTO projection_cursors(project_id,target,schema_version,
            status,rebuild_state) VALUES (?,'milvus',1,'ready',?::jsonb)''',
            (project_id, json.dumps({'index_version': 'published-generation',
                                     'embedding_model': identity, 'dim': dimension})))


def external_configuration(monkeypatch, *, active=False):
    configs = {
        'KG_IMAGE_OCR_BACKEND': 'remote' if active else 'rapidocr',
        'KG_IMAGE_OCR_URL': 'https://ocr.example/recognize',
        'KG_IMAGE_OCR_PROTOCOL': 'deepseek-chat',
        'KG_IMAGE_OCR_MODEL': 'mock-ocr',
        'KG_IMAGE_OCR_API_KEY': 'example-secret-ocr',
        'KG_EMBEDDING_BACKEND': 'openai' if active else 'local',
        'KG_EMBEDDING_BASE_URL': 'https://vectors.example/v1/',
        'KG_EMBEDDING_MODEL': 'remote-vectors',
        'KG_EMBEDDING_DIMENSION': '1024',
        'KG_EMBEDDING_API_KEY': 'example-secret-vector',
        'KG_MILVUS_DIM': '1024',
    }
    for key, value in configs.items():
        monkeypatch.setenv(key, value)


def llm_environment(monkeypatch, *, prefix='KG_LLM'):
    monkeypatch.setenv(prefix+'_BASE_URL', 'https://llm.example/v1')
    monkeypatch.setenv(prefix+'_MODEL', 'environment-llm')
    monkeypatch.setenv(prefix+'_API_KEY', 'example-secret-environment')


def test_import_prefers_saved_llm_and_targets_dormant_external_providers(tmp_path, monkeypatch):
    from knowledge_service.services.import_model_profiles import import_model_profiles

    repo = Repository(tmp_path / 'legacy')
    target = existing_project(repo, TARGET)
    previous = existing_project(repo, '存量项目')
    fresh = repo.create_project('迁移后新建')['id']
    project_index(repo, target, 'local-bge')
    external_configuration(monkeypatch)
    llm_environment(monkeypatch)
    old = LLMModels(repo)
    saved = old.create(name='既有 GPT', base_url='https://chat.example/v1',
                       model='saved-chat', api_key='example-secret-chat')
    spare = old.create(name='备用 GPT', base_url='https://other.example/v1',
                       model='spare-chat', api_key='example-secret-spare')
    ciphertext = old.store.get(saved['id'])['api_key_encrypted']
    old.pin('prior-environment-snapshot')
    old.activate(saved['id'])

    receipt = import_model_profiles(repo, TARGET)

    assert receipt['imported'] is True
    assert receipt['project_id'] == target
    assert receipt['embedding_pending'] is True
    catalog = ModelProfiles(repo)
    assert catalog.selected_id(target, 'llm') == saved['id']
    assert catalog.selected_id(previous, 'llm') == saved['id']
    assert catalog.selected_id(fresh, 'llm') is None
    assert catalog.store.row(saved['id'])['api_key_encrypted'] == ciphertext
    assert catalog.resolve_id(spare['id']).api_key == 'example-secret-spare'
    assert catalog.resolve_id('environment').api_key == environment_llm().api_key
    assert old.unseal(old.store.snapshot('prior-environment-snapshot')).profile_id == 'environment'
    assert old.store.active() is None
    assert old.store.list() == []
    ocr = catalog.resolve(target, 'ocr')
    assert ocr.backend == 'api'
    assert ocr.api_key == 'example-secret-ocr'
    assert catalog.resolve(previous, 'ocr').backend == 'local'
    assert catalog.resolve(target, 'asr').backend == 'local'
    assert catalog.selected_id(target, 'embedding') == 'local-embedding'
    assert catalog.resolve(target, 'embedding', pending=True).settings['legacy_identity'] == EXTERNAL_EMBEDDING_IDENTITY
    assert catalog.selected_id(previous, 'embedding', pending=True) == 'local-embedding'
    assert catalog.resolve(fresh, 'ocr').backend == 'local'


def test_import_retains_external_encoder_for_matching_index_and_legacy_projects(tmp_path, monkeypatch):
    from knowledge_service.services.import_model_profiles import import_model_profiles

    repo = Repository(tmp_path / 'legacy')
    target = existing_project(repo, TARGET)
    previous = existing_project(repo, '存量项目')
    project_index(repo, target, EXTERNAL_EMBEDDING_IDENTITY)
    external_configuration(monkeypatch, active=True)
    llm_environment(monkeypatch)

    result = import_model_profiles(repo, TARGET)

    assert result['embedding_pending'] is False
    catalog = ModelProfiles(repo)
    assert catalog.selected_id(target, 'llm') == 'environment'
    assert catalog.resolve(target, 'embedding').settings['legacy_identity'] == EXTERNAL_EMBEDDING_IDENTITY
    assert catalog.resolve(previous, 'embedding').backend == 'api'
    assert catalog.resolve(previous, 'ocr').backend == 'api'


def test_import_remains_completed_after_profile_is_physically_deleted(tmp_path, monkeypatch):
    from knowledge_service.services.import_model_profiles import import_model_profiles

    repo = Repository(tmp_path / 'legacy')
    target = existing_project(repo, TARGET)
    llm_environment(monkeypatch)

    assert import_model_profiles(repo, TARGET)['imported']
    catalog = ModelProfiles(repo)
    catalog.bind(target, 'llm', None)
    catalog.delete('environment')

    assert import_model_profiles(repo, TARGET)['imported'] is False
    with pytest.raises(KeyError):
        catalog.resolve_id('environment')
    assert catalog.resolve(target, 'llm') is None


@pytest.mark.parametrize('duplicate', [False, True])
def test_import_with_missing_or_ambiguous_project_leaves_legacy_data(tmp_path, duplicate):
    from knowledge_service.services.import_model_profiles import LegacyImportError, import_model_profiles

    repo = Repository(tmp_path / 'legacy')
    if duplicate:
        existing_project(repo, TARGET)
        existing_project(repo, TARGET)
    else:
        existing_project(repo, TARGET + ' 备份')
    old = LLMModels(repo)
    saved = old.create(name='旧模型', base_url='https://chat.example/v1',
                       model='old-chat', api_key='old-secret')
    old.activate(saved['id'])

    with pytest.raises(LegacyImportError, match='项目'):
        import_model_profiles(repo, TARGET)

    assert old.store.active()['id'] == saved['id']
    with pytest.raises(KeyError):
        ModelProfiles(repo).resolve_id(saved['id'])
    assert repo._db.execute('SELECT count(*) FROM model_profile_imports').fetchone()[0] == 0


def test_incompatible_vector_dimension_rolls_back_import(tmp_path, monkeypatch):
    from knowledge_service.services.import_model_profiles import LegacyImportError, import_model_profiles

    repo = Repository(tmp_path / 'legacy')
    target = existing_project(repo, TARGET)
    external_configuration(monkeypatch)
    project_index(repo, target, 'local-bge', dimension=768)
    old = LLMModels(repo)
    saved = old.create(name='旧模型', base_url='https://chat.example/v1',
                       model='old-chat', api_key='old-secret')
    old.activate(saved['id'])

    with pytest.raises(LegacyImportError, match='维度'):
        import_model_profiles(repo, TARGET)

    assert old.store.active()['id'] == saved['id']
    assert repo._db.execute('SELECT count(*) FROM model_profile_imports').fetchone()[0] == 0
    assert ModelProfiles(repo).selected_id(target, 'embedding') == 'local-embedding'


def test_import_cli_does_not_print_unexpected_connection_details(monkeypatch, capsys):
    from knowledge_service.services import import_model_profiles as importer

    monkeypatch.setattr(importer, 'load_environment', lambda: None)
    monkeypatch.setattr(importer, 'resolve_dsn', lambda: 'password=example-connection-secret')

    def fail(dsn):
        raise RuntimeError(dsn)

    monkeypatch.setattr(importer, 'Repository', fail)
    assert importer.main(['--project', TARGET]) == 1
    output = capsys.readouterr()
    assert '导入失败' in output.err
    assert 'example-connection-secret' not in output.err
    assert output.out == ''


def test_staged_import_keeps_legacy_service_credentials_until_finalize(tmp_path):
    from knowledge_service.services.import_model_profiles import import_model_profiles, finalize_legacy_profiles

    repo = Repository(tmp_path / 'legacy')
    target = existing_project(repo, TARGET)
    old = LLMModels(repo)
    saved = old.create(name='旧模型', base_url='https://chat.example/v1',
                       model='old-chat', api_key='old-secret')
    old.activate(saved['id'])

    assert import_model_profiles(repo, TARGET, keep_legacy=True)['imported']
    assert old.resolve().api_key == 'old-secret'
    assert ModelProfiles(repo).selected_id(target, 'llm') == saved['id']

    assert finalize_legacy_profiles(repo, TARGET)
    assert old.store.active() is None
    assert old.store.list() == []
    assert ModelProfiles(repo).resolve_id(saved['id']).api_key == 'old-secret'
    assert not finalize_legacy_profiles(repo, TARGET)


def test_finalize_rejects_unstaged_or_nonexistent_project(tmp_path):
    from knowledge_service.services.import_model_profiles import LegacyImportError, finalize_legacy_profiles

    repo = Repository(tmp_path / 'legacy')
    existing_project(repo, TARGET)
    old = LLMModels(repo)
    saved = old.create(name='旧模型', base_url='https://chat.example/v1',
                       model='old-chat', api_key='old-secret')

    with pytest.raises(LegacyImportError, match='项目'):
        finalize_legacy_profiles(repo, TARGET + ' 备份')
    with pytest.raises(LegacyImportError, match='导入'):
        finalize_legacy_profiles(repo, TARGET)
    assert old.store.get(saved['id'])


def test_changed_legacy_provider_is_not_silently_purged(tmp_path):
    from knowledge_service.services.import_model_profiles import (
        LegacyImportError, finalize_legacy_profiles, import_model_profiles,
    )

    repo = Repository(tmp_path / 'legacy')
    existing_project(repo, TARGET)
    old = LLMModels(repo)
    saved = old.create(name='旧模型', base_url='https://chat.example/v1',
                       model='old-chat', api_key='old-secret')
    import_model_profiles(repo, TARGET, keep_legacy=True)
    old.update(saved['id'], api_key='updated-old-secret')

    with pytest.raises(LegacyImportError, match='变更'):
        finalize_legacy_profiles(repo, TARGET)
    assert old._config(old.store.get(saved['id'])).api_key == 'updated-old-secret'
