"""A new, traceable generation rebuilds one saved document from its fixed source."""
import hashlib

import pytest
from fastapi.testclient import TestClient

from knowledge_service.api import create_app
from knowledge_service.integrations.embeddings import HashingEncoder
from knowledge_service.models import IngestBatchSettings
from knowledge_service.services.document_ingest_runner import DocumentIngestRunner


@pytest.fixture
def env(tmp_path):
    app = create_app(tmp_path / 'reprocessing', encoder=HashingEncoder())
    # No lifespan: these tests drive the real fenced runner synchronously.
    return app, TestClient(app)


def saved_document(app, text='固定原文，保存与检索。', generation=0, *, project=None, chunk_size=100):
    service = app.state.service
    project = project or service.repository.create_project('reprocessing')['id']
    settings = IngestBatchSettings(extraction_mode='documents', chunk_size=chunk_size, chunk_overlap=0).model_dump()
    store = service.repository.ingest_batches
    batch = store.create_batch(project, settings)
    raw = text.encode()
    item = store.add_item(project, batch['id'], 'rule.md', raw, hashlib.sha256(raw).hexdigest(), 'original', 100, 100000)
    if generation:
        service.repository._db.execute('UPDATE ingest_batch_items SET document_generation=? WHERE id=?', (generation, item['id']))
    store.transition(project, batch['id'], 'start')
    leased = store.claim(batch['id'], 'test-worker', 120)
    result = run_item(app, leased, settings)
    assert store.finish(item['id'], 'test-worker', leased['lease_token'], 'succeeded', result=result)
    return project, result['document'], batch, item


def run_item(app, item, settings):
    service = app.state.service
    return DocumentIngestRunner(service, service.repository.ingest_batches,
        service.repository.ingest_checkpoints, app.state.source_documents).run(item, settings, 'test-worker')


def submit(client, project, document, mode='documents', key='rebuild-one'):
    return client.post(f'/api/projects/{project}/documents/{document}/reprocess',
        json={'extraction_mode': mode, 'idempotency_key': key})


def submit_bulk(client, project, document_ids, mode='discovery', key='rebuild-selection'):
    return client.post(f'/api/projects/{project}/documents/reprocess',
        json={'document_ids': document_ids, 'extraction_mode': mode, 'idempotency_key': key})


def test_bulk_reprocess_pins_explicit_attribute_setting_to_the_receipt(env):
    app, client = env
    project, document, _, _ = saved_document(app)
    path = f'/api/projects/{project}/documents/reprocess'
    body = {'document_ids': [document['id']], 'extraction_mode': 'discovery',
            'idempotency_key': 'with-attributes', 'extract_attributes': True, 'requested_concurrency': 2}
    response = client.post(path, json=body)
    assert response.status_code == 202, response.text
    operation = response.json()
    batch = operation['batch']
    assert batch['settings']['requested_concurrency'] == 2
    items = app.state.service.repository.ingest_batches.list_items(project, batch['id'])['items']
    assert items[0]['options']['extract_attributes'] is True
    assert client.post(path, json=body).json() == operation
    conflict = client.post(path, json={**body, 'extract_attributes': False})
    assert conflict.status_code == 409, conflict.text
    conflict = client.post(path, json={**body, 'requested_concurrency': 4})
    assert conflict.status_code == 409, conflict.text


def test_bulk_model_selection_is_pinned_without_leaking_into_document_options(env, monkeypatch):
    from knowledge_service.core.llm_config import current_llm
    from knowledge_service.integrations.semantica_adapter import SemanticaExtractor

    app, client = env
    project, document, _, _ = saved_document(app)
    service = app.state.service
    catalog = service.model_profiles
    default = catalog.create(kind='llm', name='Project default', model='dsv4',
                             base_url='https://default.example/v1', api_key='fixture')
    chosen = catalog.create(kind='llm', name='Batch model', model='deepseek-flash',
                            base_url='https://batch.example/v1', api_key='fixture', extraction_concurrency=16)
    catalog.bind(project, 'llm', default['id'])
    body = {'document_ids': [document['id']], 'extraction_mode': 'discovery',
            'idempotency_key': 'pinned-model', 'llm_profile_id': chosen['id']}
    response = client.post(f'/api/projects/{project}/documents/reprocess', json=body)
    assert response.status_code == 202, response.text
    batch = response.json()['batch']
    repo = service.repository
    item = repo.ingest_batches.claim(batch['id'], 'test-worker', 120)
    called = []

    def discover(self, text, **kwargs):
        called.append(current_llm().profile_id)
        return []

    monkeypatch.setattr(SemanticaExtractor, 'discover', discover)
    run_item(app, item, batch['settings'])
    assert called == [chosen['id']]
    assert service.llm_models.resolve(project).profile_id == default['id']


def test_single_reprocess_exposes_window_defaults_and_pins_selected_settings(env):
    app, client = env
    project, document, _, _ = saved_document(app)
    capabilities = client.get('/api/ingest/capabilities').json()['discovery_context']
    assert capabilities == {'default_window_tokens': 18000, 'min_window_tokens': 1024, 'max_window_tokens': 262144}
    path = f'/api/projects/{project}/documents/{document["id"]}/reprocess'
    body = {'extraction_mode': 'discovery', 'idempotency_key': 'adaptive-single',
            'extraction_context': 'adaptive', 'extraction_window_tokens': 24000}
    result = client.post(path, json=body)
    assert result.status_code == 202, result.text
    assert result.json()['batch']['settings']['extraction_window_tokens'] == 24000
    assert client.post(path, json=body).json() == result.json()
    assert client.post(path, json={**body, 'extraction_window_tokens': 32000}).status_code == 409
    repo = app.state.service.repository
    repo.ingest_batches.transition(project, result.json()['batch']['id'], 'cancel')
    body.pop('extraction_window_tokens')
    body['idempotency_key'] = 'adaptive-default'
    result = client.post(path, json=body)
    assert result.status_code == 202, result.text
    assert result.json()['batch']['settings']['extraction_window_tokens'] is None


def test_adaptive_discovery_reuses_evidence_chunks_and_groups_platform_mentions(env, monkeypatch):
    from knowledge_service.integrations.semantica_adapter import SemanticaExtractor
    from knowledge_service.services.ontology_discovery import _materialize_candidates

    app, client = env
    text = '快手发布此规则。' + '甲' * 110 + '\n快手提供会员服务。' + '乙' * 100
    project, doc, _, _ = saved_document(app, text=text)
    path = f'/api/projects/{project}/documents/reprocess'
    body = {'document_ids': [doc['id']], 'extraction_mode': 'discovery', 'extract_attributes': True,
            'idempotency_key': 'adaptive', 'extraction_context': 'adaptive'}
    response = client.post(path, json=body)
    assert response.status_code == 202, response.text
    assert client.post(path, json={**body, 'extraction_context': 'chunks'}).status_code == 409
    batch = response.json()['batch']
    repo = app.state.service.repository
    calls = []

    def discover(self, source, **options):
        calls.append(source)
        return [{'id': 'platform', 'kind': 'entity', 'text': '快手', 'proposed_type': '平台',
                 'evidence': '快手', 'evidence_status': 'exact'},
                {'id': 'limit', 'kind': 'attribute', 'entity_id': 'platform', 'subject': '快手',
                 'proposed_type': '会员说明', 'value': '会员服务', 'evidence': '快手提供会员服务。'}]

    monkeypatch.setattr(SemanticaExtractor, 'discover', discover)

    def forbid_project_snapshot(*args, **kwargs):
        pytest.fail('Open discovery should write back with a document-scoped snapshot')

    monkeypatch.setattr(repo, '_formal_write_snapshot_data', forbid_project_snapshot)
    item = repo.ingest_batches.claim(batch['id'], 'test-worker', 120)
    run_item(app, item, batch['settings'])
    assert len(calls) == 1
    current = repo.get_record(project, doc['id'])
    candidates = current['metadata']['discovery_candidates']
    platforms = [item for item in candidates if item['kind'] == 'entity']
    assert len(platforms) == 2
    assert len({item['chunk_id'] for item in platforms}) == 2
    for item in platforms:
        assert current['text'][item['start_char']:item['end_char']] == '快手'
        evidence = client.get(f'/api/projects/{project}/assertions/{item["id"]}/evidence')
        assert evidence.status_code == 200, evidence.text
        assert evidence.json()['location']['reason'] == 'stored_quote_verified'
    assert [item for item in candidates if item['kind'] == 'attribute'][0]['chunk_id'] == platforms[1]['chunk_id']
    rows, _ = _materialize_candidates(project, {'candidate_snapshot': candidates, 'mappings': {
        'entity_types': {'平台': 'urn:test:platform'}, 'attributes': {'会员说明': 'urn:test:membership'}}}, 'onto')
    entity, = [item for item in rows if item['kind'] == 'entity']
    assert set(entity['metadata']['discovery_candidate_ids']) == {item['id'] for item in platforms}


def test_adaptive_discovery_resume_skips_the_split_decision_and_successful_child(env, monkeypatch):
    from knowledge_service.core.llm_config import ExtractionContextLimit
    from knowledge_service.integrations.semantica_adapter import SemanticaExtractor

    app, client = env
    text = '甲' * 210 + '\n' + '乙' * 210
    project, doc, _, _ = saved_document(app, text=text)
    response = client.post(f'/api/projects/{project}/documents/reprocess', json={
        'document_ids': [doc['id']], 'extraction_mode': 'discovery', 'idempotency_key': 'split-resume',
        'extraction_context': 'adaptive'})
    assert response.status_code == 202, response.text
    batch = response.json()['batch']
    repo = app.state.service.repository
    calls = []

    def discover(self, source, **options):
        calls.append((len(source.encode()), 'whole' if len(source) >= 400 else 'left' if '甲' in source else 'right'))
        if calls[-1][1] == 'whole':
            raise ExtractionContextLimit('context_length_exceeded')
        if calls[-1][1] == 'right' and sum(kind == 'right' for _, kind in calls) == 1:
            raise TimeoutError('provider offline')
        return []

    monkeypatch.setattr(SemanticaExtractor, 'discover', discover)
    item = repo.ingest_batches.claim(batch['id'], 'test-worker', 120)
    with pytest.raises(RuntimeError, match='摄取失败'):
        run_item(app, item, batch['settings'])
    assert run_item(app, item, batch['settings'])['status'] == 'completed'
    assert [kind for _, kind in calls] == ['whole', 'left', 'right', 'right']
    assert calls[1][0] <= calls[0][0] * 4 // 5
    assert calls[1][0] + calls[2][0] == calls[0][0]


def test_dsv4_token_boundaries_are_reused_when_resuming_an_extraction(env, monkeypatch):
    from knowledge_service.integrations.semantica_adapter import SemanticaExtractor
    from knowledge_service.services import discovery_context

    app, client = env
    text = '平台规则' * 190
    project, doc, _, _ = saved_document(app, text=text)
    service = app.state.service
    profile = service.model_profiles.create(kind='llm', name='Token test', model='dsv4',
        base_url='https://token-test.example/v1', api_key='fixture', context_window=16000)
    service.model_profiles.bind(project, 'llm', profile['id'])
    response = client.post(f'/api/projects/{project}/documents/reprocess', json={
        'document_ids': [doc['id']], 'extraction_mode': 'discovery', 'idempotency_key': 'token-resume',
        'extraction_context': 'adaptive', 'extraction_window_tokens': 1024})
    assert response.status_code == 202, response.text
    batch = response.json()['batch']
    counts, inputs = [], []

    def count_tokens(config, source):
        counts.append(source)
        return len(source)

    def discover(self, source, **options):
        inputs.append(source)
        if len(inputs) == 1:
            raise TimeoutError('provider offline')
        return []

    monkeypatch.setattr(discovery_context, 'vllm_token_count', count_tokens)
    monkeypatch.setattr(SemanticaExtractor, 'discover', discover)
    item = service.repository.ingest_batches.claim(batch['id'], 'test-worker', 120)
    with pytest.raises(RuntimeError, match='摄取失败'):
        run_item(app, item, batch['settings'])
    assert run_item(app, item, batch['settings'])['status'] == 'completed'
    assert counts == [text]
    assert inputs == [text, text]


def test_bulk_reprocess_queues_one_batch_with_each_documents_saved_options(env):
    app, client = env
    project, first, _, _ = saved_document(app, generation=4)
    _, second, _, _ = saved_document(app, '其他资料', project=project, chunk_size=300)
    _, active, _, _ = saved_document(app, '活跃资料', project=project)
    repo = app.state.service.repository
    legacy = repo.put_record(project, {'kind': 'document', 'text': '没有原件',
        'metadata': {'extraction_mode': 'discovery'}})
    assert submit(client, project, active['id']).status_code == 202
    catalog = client.post(f'/api/projects/{project}/sources?summary_only=true',
        json={'filters': {'field': 'metadata.extraction_mode', 'op': 'eq', 'value': 'documents'}})
    assert catalog.status_code == 200, catalog.text
    assert {document['id'] for document in catalog.json()['documents']} == {
        first['id'], second['id'], active['id'],
    }

    ids = [first['id'], legacy['id'], second['id'], active['id'], 'foreign-document']
    response = submit_bulk(client, project, ids)
    assert response.status_code == 202, response.text
    operation = response.json()
    assert operation['accepted_count'] == operation['batch']['total_items'] == 2
    assert operation['batch']['settings']['extraction_mode'] == 'discovery'
    assert operation['batch']['requested_concurrency'] == 'auto'
    assert {entry['document_id']: entry['code'] for entry in operation['skipped']} == {
        legacy['id']: 'reprocess_source_missing', active['id']: 'document_reprocessing_active',
        'foreign-document': 'reprocess_document_missing',
    }
    items = {item['document_id']: item for item in
             repo.ingest_batches.list_items(project, operation['batch']['id'])['items']}
    assert set(items) == {first['id'], second['id']}
    assert items[first['id']]['document_generation'] == 5
    for original, size in [(first, 100), (second, 300)]:
        item = items[original['id']]
        assert item['source_version_id'] == original['metadata']['source_document_version_id']
        assert item['options']['chunk_size'] == size
        assert item['options']['metadata']['reprocessing']['previous_document_version_id'] == original['version_id']
    assert submit_bulk(client, project, list(reversed(ids))).json() == operation
    conflict = submit_bulk(client, project, ids[:-1])
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()['detail']['code'] == 'reprocess_idempotency_conflict'
    conflict = submit_bulk(client, project, ids, mode='documents')
    assert conflict.status_code == 409, conflict.text

    store = repo.ingest_batches
    store.transition(project, operation['batch']['id'], 'cancel')
    repeat = submit_bulk(client, project, [first['id'], second['id']], mode='documents', key='switch-back')
    assert repeat.status_code == 202, repeat.text
    repeated_batch = repeat.json()['batch']
    assert repeated_batch['settings']['extraction_mode'] == 'documents'
    assert {item['document_id']: item['options']['chunk_size'] for item in
            store.list_items(project, repeated_batch['id'])['items']} == {first['id']: 100, second['id']: 300}
    store.transition(project, repeated_batch['id'], 'cancel')
    single = submit(client, project, second['id'], key='switch-back-alone')
    assert single.status_code == 202, single.text
    assert single.json()['batch']['settings']['chunk_size'] == 300


def test_failed_reprocessing_remains_visible_without_replacing_saved_document(env):
    app, client = env
    project, document, old_batch, _ = saved_document(app)
    repo = app.state.service.repository
    store = repo.ingest_batches
    operation = submit_bulk(client, project, [document['id']]).json()
    batch_id = operation['batch']['id']
    item = store.claim(batch_id, 'test-worker', 120)
    store.finish(item['id'], 'test-worker', item['lease_token'], 'failed', stage='extraction',
                 error_code='llm_not_configured', public_error='当前项目未配置语言模型')
    sources = f'/api/projects/{project}/sources?summary_only=true&document_id={document["id"]}'
    saved = client.post(sources, json={}).json()['documents'][0]
    assert saved['metadata']['batch_id'] == old_batch['id']
    assert saved['processing_task']['batch_id'] == batch_id
    assert saved['processing_task']['status'] == 'failed'
    assert saved['processing_task']['extraction_mode'] == 'discovery'
    historical = client.post(sources, json={'known_at': document['recorded_at']}).json()['documents'][0]
    assert 'processing_task' not in historical


def test_bulk_reprocess_remembers_all_skipped_without_creating_empty_batches(env):
    app, client = env
    project, document, _, _ = saved_document(app)
    assert submit(client, project, document['id']).status_code == 202
    store = app.state.service.repository.ingest_batches
    original_total = store.list_batches(project)['total']
    operation = submit_bulk(client, project, [document['id']]).json()
    assert operation['batch'] is None
    assert operation['accepted_count'] == 0
    assert operation['skipped'][0]['code'] == 'document_reprocessing_active'
    assert store.list_batches(project)['total'] == original_total
    assert submit_bulk(client, project, [document['id']]).json() == operation


def test_reprocess_creates_new_generation_for_same_document_and_preserves_history(env, monkeypatch):
    app, client = env
    project, document, old_batch, old_item = saved_document(app, generation=4)
    repo = app.state.service.repository
    repo.ingest_checkpoints.put(document['id'], 0, 'old-checkpoint', {'records': []}, document_generation=4)
    response = submit(client, project, document['id'])
    assert response.status_code == 202, response.text
    operation = response.json()
    assert operation['batch']['id'] != old_batch['id']
    assert operation['item']['id'] != old_item['id']
    assert operation['item']['document_id'] == document['id']
    assert operation['item']['document_generation'] == 5
    assert operation['item']['source_version_id'] == document['metadata']['source_document_version_id']
    assert operation['batch']['status'] == 'running'
    assert not {'content', 'upload_object_id', 'lease_token'} & operation['item'].keys()
    sources = f'/api/projects/{project}/sources?summary_only=true&document_id={document["id"]}'
    queued = client.post(sources, json={}).json()['documents'][0]
    assert queued['metadata']['batch_id'] == old_batch['id']
    assert queued['processing_task']['batch_id'] == operation['batch']['id']
    assert queued['processing_task']['batch_item_id'] == operation['item']['id']
    historical = client.post(sources, json={'known_at': document['recorded_at']}).json()['documents'][0]
    assert 'processing_task' not in historical
    items = f'/api/projects/{project}/ingest-batches/{operation["batch"]["id"]}/items?limit=1'
    assert client.get(f'{items}&item_id={old_item["id"]}').json()['total'] == 0
    exact = client.get(f'{items}&item_id={operation["item"]["id"]}').json()
    assert exact['total'] == 1 and exact['next_cursor'] is None
    assert exact['items'][0]['status'] == 'queued'
    old = repo.ingest_batches.list_items(project, old_batch['id'])['items'][0]
    assert old['status'] == 'succeeded' and old['document_generation'] == 4
    assert repo.ingest_checkpoints.get(document['id'], 0, 'old-checkpoint')
    item = repo.ingest_batches.claim(operation['batch']['id'], 'test-worker', 120)
    original_chunks = repo.document_chunks(project, document['id'])

    def reject_one_at_a_time(*_args):
        raise AssertionError('commit should read the chunk revision numbers together')

    monkeypatch.setattr(repo, 'latest_record_revision', reject_one_at_a_time)
    result = run_item(app, item, operation['batch']['settings'])
    assert result.get('replayed') is not True
    assert result['document']['id'] == document['id']
    assert result['document']['metadata']['document_generation'] == 5
    assert result['document']['version'] > document['version']
    assert len(repo.current_records(project, kinds=['document'])) == 1
    current_chunks = repo.document_chunks(project, document['id'])
    assert {chunk['id']: chunk['version'] for chunk in current_chunks} == {
        chunk['id']: chunk['version'] + 1 for chunk in original_chunks}


def test_reprocess_is_idempotent_and_rejects_conflicting_active_work(env):
    app, client = env
    project, document, _, _ = saved_document(app)
    first = submit(client, project, document['id'])
    assert first.status_code == 202, first.text
    replay = submit(client, project, document['id'])
    assert replay.status_code == 202
    assert replay.json()['item']['id'] == first.json()['item']['id']
    conflict = submit(client, project, document['id'], key='another-operation')
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()['detail']['code'] == 'document_reprocessing_active'
    reused = submit(client, project, document['id'], mode='discovery')
    assert reused.status_code == 409
    assert reused.json()['detail']['code'] == 'reprocess_idempotency_conflict'


def test_reprocess_checks_published_ontology_and_project_source_ownership(env):
    app, client = env
    project, document, _, _ = saved_document(app)
    missing = submit(client, project, document['id'], mode='ontology')
    assert missing.status_code == 404
    assert missing.json().get('code') == 'ontology_not_published'
    other = app.state.service.repository.create_project('other')['id']
    assert submit(client, other, document['id']).status_code == 404
    forged = app.state.service.repository.put_record(other, {'id': 'forged', 'kind': 'document', 'text': 'copy',
        'metadata': {'source_document_version_id': document['metadata']['source_document_version_id']}})
    assert submit(client, other, forged['id']).status_code == 404
    same_project = app.state.service.repository.put_record(project, {'id': 'wrong-document', 'kind': 'document', 'text': 'copy',
        'metadata': {'source_document_version_id': document['metadata']['source_document_version_id']}})
    assert submit(client, project, same_project['id']).status_code == 404


def test_legacy_record_without_frozen_source_explains_reupload(env):
    app, client = env
    repo = app.state.service.repository
    project = repo.create_project('legacy')['id']
    document = repo.put_record(project, {'kind': 'document', 'text': '旧正文'})
    response = submit(client, project, document['id'])
    assert response.status_code == 422, response.text
    assert response.json()['detail']['code'] == 'reprocess_source_missing'
    assert '重新上传' in response.json()['detail']['message']


def test_failed_prior_generation_cannot_be_retried_after_new_reprocess(env):
    app, client = env
    project, document, _, _ = saved_document(app)
    store = app.state.service.repository.ingest_batches
    first = submit(client, project, document['id'], key='first')
    assert first.status_code == 202, first.text
    operation = first.json()
    leased = store.claim(operation['batch']['id'], 'test-worker', 120)
    assert store.finish(leased['id'], 'test-worker', leased['lease_token'], 'failed')
    newer = submit(client, project, document['id'], key='newer')
    assert newer.status_code == 202, newer.text
    with pytest.raises(ValueError, match='更新|取代|superseded'):
        store.retry(project, operation['batch']['id'], leased['id'], 'restart_document')
    assert store.list_items(project, operation['batch']['id'])['items'][0]['status'] == 'failed'


@pytest.mark.parametrize('receipt_status,job_status', [('processing', None), ('ready', 'queued'), ('failed', 'running')])
def test_reprocess_refuses_legacy_processing_receipt_without_batch_item(env, receipt_status, job_status):
    app, client = env
    repo = app.state.service.repository
    project = repo.create_project('legacy active upload')['id']
    source = app.state.source_documents.persist(project, 'legacy-running', b'body', 'body.md')
    metadata = {'status': receipt_status, 'source_document_version_id': source['id']}
    if job_status:
        repo.save_artifact('job', {'id': 'legacy-active-job', 'kind': 'ingest_upload',
            'project_id': project, 'status': job_status})
        metadata['durable_task_id'] = 'legacy-active-job'
    doc = repo.put_record(project, {'id': 'legacy-running', 'kind': 'document', 'text': 'body', 'metadata': metadata})
    response = submit(client, project, doc['id'])
    assert response.status_code == 409, response.text
    assert response.json()['detail']['code'] == 'document_reprocessing_active'


def test_new_generation_does_not_inherit_previous_execution_candidates_or_durable_job(env):
    app, client = env
    project, document, _, _ = saved_document(app)
    repo = app.state.service.repository
    prior = {key: value for key, value in document.items() if key in ('id', 'kind', 'text', 'metadata', 'valid_from', 'valid_until')}
    prior['metadata'] = {**prior['metadata'], 'discovery_candidates': [{'old': 'candidate'}],
        'review_candidates': [{'old': 'review'}], 'durable_task_id': 'completed-legacy-job',
        'error_code': 'old-error', 'public_error': 'previous failure'}
    repo.put_record(project, prior, expected_version=document['version'])
    response = submit(client, project, document['id'])
    assert response.status_code == 202, response.text
    operation = response.json()
    leased = repo.ingest_batches.claim(operation['batch']['id'], 'test-worker', 120)
    rebuilt = run_item(app, leased, operation['batch']['settings'])['document']
    assert rebuilt['metadata'].get('review_candidates') == []
    assert not rebuilt['metadata'].get('discovery_candidates')
    for key in ('durable_task_id', 'error_code', 'public_error'):
        assert key not in rebuilt['metadata'], key


def test_reprocess_discovery_reexecutes_extraction_per_generation_without_publishing_graph(env, monkeypatch):
    from knowledge_service.integrations.semantica_adapter import SemanticaExtractor
    app, client = env
    project, document, _, _ = saved_document(app)
    repo = app.state.service.repository
    calls = []
    monkeypatch.setattr(SemanticaExtractor, 'discover', lambda self, text, **kwargs: calls.append(text) or [])
    for key in ('discovery-one', 'discovery-two'):
        response = submit(client, project, document['id'], mode='discovery', key=key)
        assert response.status_code == 202, response.text
        operation = response.json()
        item = repo.ingest_batches.claim(operation['batch']['id'], 'test-worker', 120)
        result = run_item(app, item, operation['batch']['settings'])
        assert result.get('replayed') is not True
        assert repo.ingest_batches.finish(item['id'], 'test-worker', item['lease_token'], 'succeeded', result=result)
        assert not repo.current_records(project, kinds=['entity', 'relation', 'attribute'])
    assert len(calls) == 2, 'old extraction checkpoints must not hide the new generation'
    assert repo.get_record(project, document['id'])['metadata']['document_generation'] == 2


def test_completed_partial_ocr_requires_explicit_reprocess_to_replace_searchable_chunks(env):
    from source_test_images import png
    from knowledge_service.integrations.image_ocr import OCRError
    class Adapter:
        engine = 'test'; languages = 'en'; configuration_fingerprint = 'stable-test'
        calls = 0
        def recognize(self, data):
            self.calls += 1
            text = '第一部分的文字' if self.calls == 1 else '第一部分的文字以及补全的新内容'
            output = dict(engine_version='test', preprocess_fingerprint='test', average_confidence=.99,
                width=16, height=16, blocks=[dict(text=text, normalized_text=text, confidence=.99,
                x=0, y=0, width=1, height=1)])
            if self.calls == 1:
                error = OCRError('ocr_timeout', 'second tile failed')
                error.partial_result = output
                raise error
            return output
    app, client = env
    sources = app.state.source_documents
    adapter = Adapter(); sources.image_ocr.adapter = adapter
    repo = app.state.service.repository
    project = repo.create_project('partial OCR rebuild')['id']
    settings = IngestBatchSettings(extraction_mode='documents', chunk_size=100, chunk_overlap=0).model_dump()
    batch = repo.ingest_batches.create_batch(project, settings)
    raw = b'![image](rule.png)'
    original = repo.ingest_batches.add_item(project, batch['id'], 'rule.md', raw,
        hashlib.sha256(raw).hexdigest(), 'original', 100, 10000)
    source = sources.persist(project, original['document_id'], raw, 'rule.md', assets=[dict(
        kind='local', status='available', original_path='rule.png', data=png())])
    repo.ingest_batches.set_source(project, batch['id'], original['id'], source['id'])
    repo.ingest_batches.transition(project, batch['id'], 'start')
    first = repo.ingest_batches.claim(batch['id'], 'test-worker', 120)
    result = run_item(app, first, settings)
    assert repo.ingest_batches.finish(first['id'], 'test-worker', first['lease_token'], 'succeeded', result=result)
    before = repo.get_record(project, original['document_id'])
    assert '补全的新内容' not in before['text']
    asset_id = source['assets'][0]['id']
    assert sources.image_ocr.process_asset(project, source['id'], asset_id, retry=True)['status'] == 'completed'
    assert repo.get_record(project, original['document_id'])['version'] == before['version']
    response = submit(client, project, original['document_id'])
    assert response.status_code == 202, response.text
    operation = response.json()
    item = repo.ingest_batches.claim(operation['batch']['id'], 'test-worker', 120)
    rebuilt = run_item(app, item, operation['batch']['settings'])
    assert '补全的新内容' in rebuilt['document']['text']
    assert any('补全的新内容' in row['text'] for row in repo.current_records(project, kinds=['chunk']))
    assert adapter.calls == 2, 'successful OCR must be reused without calling the engine again'
    assert len(sources.store.ocr_runs(project, source['id'], asset_id)) == 2


def test_reprocess_api_requires_write_permission(tmp_path):
    from knowledge_service.repository.users_store import UserStore
    from knowledge_service.core.security import hash_password
    app = create_app(tmp_path / 'reprocessing-auth', encoder=HashingEncoder(), auth_disabled=False)
    users = UserStore(app.state.service.repository)
    users.create('reprocessing-viewer', hash_password('viewer-password'), role='viewer')
    client = TestClient(app)
    token = client.post('/api/auth/login', json={'username': 'reprocessing-viewer', 'password': 'viewer-password'}).json()['access_token']
    response = client.post('/api/projects/missing/documents/missing/reprocess',
        json={'extraction_mode': 'documents', 'idempotency_key': 'key'}, headers={'Authorization': 'Bearer ' + token})
    assert response.status_code == 403
    response = client.post('/api/projects/missing/documents/reprocess',
        json={'document_ids': ['missing'], 'extraction_mode': 'documents', 'idempotency_key': 'key'},
        headers={'Authorization': 'Bearer ' + token})
    assert response.status_code == 403
