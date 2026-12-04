from contextlib import nullcontext
from types import SimpleNamespace

from knowledge_service.services import projection_audit
from knowledge_service.services.api_workflows import ApplicationData
from knowledge_service.domain.search_filter_catalog import default_catalog
from knowledge_service.repository import Repository
from knowledge_service.services.projection_runtime import MilvusProjectionAdapter
from knowledge_service.services.projection_sync import ProjectionSync
from test_projection_sync import Encoder, MemoryMilvus


def test_index_diff_distinguishes_missing_extra_and_changed_versions():
    def row(record_id, version):
        return {'record_id': record_id, 'version_id': version, 'fingerprint': version}

    expected = {'a': row('missing', 'v1'), 'b': row('changed', 'v2')}
    receipts = dict(expected, c=row('extra', 'v1'))
    actual = {'b': row('changed', 'v1'), 'c': row('extra', 'v1')}

    differences = projection_audit.milvus_record_differences(expected, receipts, actual)

    assert differences == [
        {'record_id': 'missing', 'version_id': 'v1', 'missing': 1, 'extra': 0, 'different': 0},
        {'record_id': 'changed', 'version_id': 'v2', 'missing': 0, 'extra': 0, 'different': 1},
        {'record_id': 'extra', 'version_id': 'v1', 'missing': 0, 'extra': 1, 'different': 0},
    ]


def test_manual_repair_reconciles_missing_native_record_through_the_outbox(tmp_path):
    repo = Repository(tmp_path / 'reconciliation')
    project = repo.create_project('audit')['id']
    repo.put_record(project, {'id': 'chunk-a', 'kind': 'chunk', 'text': 'authoritative'})
    store = MemoryMilvus()
    adapter = MilvusProjectionAdapter(store, encoder=Encoder())
    sync = ProjectionSync(repo.projections, {'milvus': adapter}, schema_version=3)
    generation = sync.rebuild(project, 'milvus')['index_version']
    store.delete_records(['chunk-a'], project_id=project, index_version=generation, catalog=default_catalog())
    progress = lambda *_: None

    report = projection_audit.reconcile_milvus_index(repo, sync, project, {'scope': 'recent'}, progress)
    assert report['difference_count'] == 1
    assert report['differences'][0]['record_id'] == 'chunk-a'
    assert (project, generation, 'chunk-a') not in store.rows

    repaired = projection_audit.reconcile_milvus_index(
        repo, sync, project, {'scope': 'recent', 'record_ids': ['chunk-a'], 'repair': True},
        progress, nudge=lambda project_id: sync.drain_once(project_id, 'milvus'))
    assert repaired['difference_count'] == 0 and repaired['repair_pending'] is False
    assert store.rows[project, generation, 'chunk-a']['version_id'] == repo.get_record(project, 'chunk-a')['version_id']


def test_index_status_uses_the_selected_project_embedding_model():
    cursor = {'status': 'ready', 'schema_version': 5, 'applied_seq': 20,
              'active_destination': 'knowledge_vectors',
              'rebuild_state': {'phase': 'ready', 'index_version': 14, 'embedding_model': 'project-model'}}
    reader = SimpleNamespace(get_project=lambda _: None, projections=SimpleNamespace(
        cursor=lambda *_: cursor, project_watermark=lambda _: 20, index_job=lambda _: None,
        encoding_failures=SimpleNamespace(summary=lambda *_: (0, []))))
    data = ApplicationData(SimpleNamespace(independent_read_view=lambda: nullcontext(reader)))
    models = SimpleNamespace(encoder=lambda _: SimpleNamespace(identity='project-model'))
    sync = SimpleNamespace(schema_version=5, embedding_models=models,
                           adapters={'milvus': SimpleNamespace(_encoder=SimpleNamespace(identity='default-model'))})

    assert data.projection_status('project', sync, include_counts=False)['state'] == 'ready'
    models.encoder = lambda _: SimpleNamespace(identity='new-project-model')
    assert data.projection_status('project', sync, include_counts=False)['state'] == 'requires_rebuild'
