"""Application data operations preserve the HTTP payloads they support."""
from contextlib import nullcontext
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from knowledge_service.api.search_indexes import install
from knowledge_service.repository import Repository
from knowledge_service.services.api_workflows import ApplicationData


def active_cursor(**changes):
    return {'status': 'ready', 'schema_version': 3, 'applied_seq': 5,
            'active_destination': 'generation-1', 'last_error': None,
            'rebuild_state': {'index_version': 1, 'phase': 'ready'}, **changes}


def index_app(cursor, watermark=5, *, published=None,
              projection_sync=SimpleNamespace(schema_version=3, adapters={})):
    calls = []

    def get_project(project):
        calls.append(('get_project', project))
        if project != 'selected':
            raise KeyError(project)
        return {'id': project}

    def read_cursor(project, target):
        calls.append(('cursor', project, target))
        return cursor

    def read_watermark(project):
        calls.append(('watermark', project))
        return watermark

    def read_summary(project, index_version):
        calls.append(('index_summary', project, index_version))
        return {'record_counts': {}, 'indexed_record_counts': {}, 'job': None}

    def read_published(project, schema_version):
        calls.append(('published_index', project, schema_version))
        return published

    def read_reconciliation(project):
        calls.append(('reconciliation_job', project))
        return None

    def read_failures(project, index_version):
        calls.append(('encoding_failures', project, index_version))
        return 0, []

    def read_job(project):
        calls.append(('index_job', project))
        return None

    def has_indexable_records(project):
        calls.append(('has_indexable_records', project))
        return False

    def enqueue_index(project):
        calls.append(('enqueue_index', project))
        return {'id': 'queued-job', 'project_id': project, 'kind': 'semantic_index'}

    repository = SimpleNamespace(get_project=get_project, projections=SimpleNamespace(
        cursor=read_cursor, project_watermark=read_watermark, index_summary=read_summary,
        index_job=read_job, has_indexable_records=has_indexable_records,
        published_search_index=read_published, reconciliation_job=read_reconciliation,
        encoding_failures=SimpleNamespace(summary=read_failures)))
    repository.independent_read_view = lambda: nullcontext(repository)
    service = SimpleNamespace(data=ApplicationData(repository), projection_sync=projection_sync)
    app = FastAPI()
    app.state.jobs = SimpleNamespace(enqueue_index=enqueue_index)
    install(app, service)
    return app, calls


@pytest.mark.parametrize(('cursor', 'state', 'last_error', 'collection'), [
    (None, 'not_built', '', None),
    (active_cursor(), 'ready', '', 'generation-1'),
    (active_cursor(status='pending'), 'building', '', 'generation-1'),
    (active_cursor(applied_seq=4), 'building', '', 'generation-1'),
    (active_cursor(claim_token='live', claim_until='2999-01-01T00:00:00Z'),
     'building', '', 'generation-1'),
    (active_cursor(applied_seq=4, claim_token='live', claim_until='2999-01-01T00:00:00Z'),
     'building', '', 'generation-1'),
    (active_cursor(status='failed', last_error='delivery failed'),
     'requires_rebuild', 'delivery failed', 'generation-1'),
    (active_cursor(schema_version=2), 'requires_rebuild', '', 'generation-1'),
])
def test_index_status_preserves_delivery_payload(cursor, state, last_error, collection):
    app, calls = index_app(cursor)
    with TestClient(app) as client:
        response = client.get('/api/projects/selected/indexes/status')
    assert response.status_code == 200, response.text
    index_version = (cursor or {}).get('rebuild_state', {}).get('index_version')
    assert response.json() == {'project_id': 'selected', 'state': state,
                               'last_error': last_error, 'collection': collection,
                               'automatic': False, 'watermark': 5,
                               'applied_seq': (cursor or {}).get('applied_seq', 0),
                               'index_version': index_version, 'embedding_model': None,
                               'record_counts': {}, 'indexed_record_counts': {}, 'job': None,
                               'searchable': False, 'search_applied_seq': None, 'verified_seq': None,
                               'reconciliation': None,
                               **({'encoding_failure_count': 0, 'encoding_failures': []}
                                  if index_version else {})}
    expected = [('get_project', 'selected'), ('cursor', 'selected', 'milvus'),
                ('watermark', 'selected'), ('index_summary', 'selected', index_version),
                ('reconciliation_job', 'selected')]
    if index_version:
        expected.append(('encoding_failures', 'selected', index_version))
    assert calls == expected


def test_index_status_poll_skips_record_and_receipt_counts():
    app, calls = index_app(active_cursor())
    with TestClient(app) as client:
        response = client.get('/api/projects/selected/indexes/status?include_counts=false')
    assert response.status_code == 200
    status = response.json()
    assert status['state'] == 'ready' and status['job'] is None
    assert 'record_counts' not in status and 'indexed_record_counts' not in status
    assert 'reconciliation' not in status and 'encoding_failures' not in status
    assert calls == [('get_project', 'selected'), ('cursor', 'selected', 'milvus'),
                     ('watermark', 'selected'), ('index_job', 'selected'),
                     ('encoding_failures', 'selected', 1)]


def test_index_status_separates_searchable_published_coverage_from_build_progress():
    sync = SimpleNamespace(schema_version=3, adapters={'milvus': object()})
    app, calls = index_app(active_cursor(applied_seq=47), watermark=55, projection_sync=sync,
                           published={'index_version': 1, 'embedding_model': 'test', 'applied_seq': 41})
    with TestClient(app) as client:
        response = client.get('/api/projects/selected/indexes/status?include_counts=false')
    assert response.status_code == 200, response.text
    status = response.json()
    assert status['state'] == 'building' and status['searchable'] is True
    assert (status['search_applied_seq'], status['applied_seq'], status['watermark']) == (41, 47, 55)
    assert ('published_index', 'selected', 3) in calls


def test_compact_status_reports_empty_unbuilt_projects_without_counting():
    sync = SimpleNamespace(schema_version=3, adapters={'milvus': object()})
    app, calls = index_app(None, projection_sync=sync)
    with TestClient(app) as client:
        response = client.get('/api/projects/selected/indexes/status?include_counts=false')
    assert response.status_code == 200
    assert response.json()['has_indexable_records'] is False
    assert calls[-2:] == [('index_job', 'selected'), ('has_indexable_records', 'selected')]


def test_index_rebuild_preserves_selected_project_job():
    app, calls = index_app(None)
    with TestClient(app) as client:
        response = client.post('/api/projects/selected/indexes/rebuild')
    assert response.status_code == 202, response.text
    assert response.json() == {'id': 'queued-job', 'project_id': 'selected',
                               'kind': 'semantic_index'}
    assert calls == [('get_project', 'selected'), ('enqueue_index', 'selected')]


@pytest.mark.parametrize(('method', 'endpoint'), [('get', 'status'), ('post', 'rebuild')])
def test_indexes_validate_project_before_reading_runtime_or_enqueuing(method, endpoint):
    app, calls = index_app(None, projection_sync=None)
    with TestClient(app) as client, pytest.raises(KeyError, match='missing'):
        getattr(client, method)(f'/api/projects/missing/indexes/{endpoint}')
    assert calls == [('get_project', 'missing')]


def test_metadata_groups_preserve_project_scope_and_group_weights(tmp_path):
    repo = Repository(tmp_path / 'facade-metadata')
    project = repo.create_project('selected')['id']
    other = repo.create_project('other')['id']
    for record_id, region in [('a', 'east'), ('b', 'east'), ('c', 'west')]:
        repo.put_record(project, {'id': record_id, 'kind': 'entity', 'text': record_id,
            'metadata': {'region': region}, 'valid_from': None, 'valid_until': None})
    repo.put_record(other, {'id': 'outside', 'kind': 'entity', 'text': 'outside',
        'metadata': {'region': 'other'}, 'valid_from': None, 'valid_until': None})
    groups = ApplicationData(repo).metadata_groups(project, {
        'filters': {'field': 'metadata.region', 'op': 'eq', 'value': 'absent'}})
    assert list(groups) == [({'region': 'east'}, 2), ({'region': 'west'}, 1)]
