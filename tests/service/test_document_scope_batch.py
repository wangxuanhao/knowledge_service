"""PostgreSQL regressions for atomic, bounded applicability backfill."""
from contextlib import closing
import json

import pytest
from psycopg.errors import LockNotAvailable

from knowledge_service.domain.search_projection import PROJECTION_SCHEMA_VERSIONS
from knowledge_service.repository import Repository
from knowledge_service.repository.projection_inputs import ProjectionInputs
from knowledge_service.services.document_scope_correction import DocumentScopeCorrection, ScopeCorrectionError
from knowledge_service.services.projection_runtime import MilvusProjectionAdapter
from knowledge_service.services.projection_sync import ProjectionSync
from test_projection_sync import Encoder, MemoryMilvus


def documents(repo, project, count=3):
    for index in range(count):
        doc_id = f'doc-{index}'
        doc, chunk = repo.put_batch(project, [
            {'id': doc_id, 'kind': 'document', 'text': '原文', 'metadata': {'title': doc_id}},
            {'id': f'chunk-{index}', 'kind': 'chunk', 'text': '规则正文', 'source_id': doc_id},
        ])
        yield doc, chunk


def requests(correction, project, records):
    changes = {'applicability': {
        'businesses': {'mode': 'specific', 'values': ['零售']},
        'audiences': {'mode': 'specific', 'values': ['商家']},
    }}
    return [dict(document_id=doc['id'], expected_version=doc['version'], changes=changes,
                 fingerprint=correction.preview(project, doc['id'], doc['version'], changes)['preview_fingerprint'],
                 reason='已核对原文') for doc, _ in records]


def test_scope_batch_groups_versions_and_outbox_without_losing_history(tmp_path, monkeypatch):
    with closing(Repository(tmp_path / 'scope-batch')) as repo:
        project = repo.create_project('批量适用范围')['id']
        records = list(documents(repo, project))
        schema = PROJECTION_SCHEMA_VERSIONS['milvus']
        adapter = MilvusProjectionAdapter(MemoryMilvus(), encoder=Encoder())
        sync = ProjectionSync(repo.projections, {'milvus': adapter}, schema_version=schema)
        generation = sync.rebuild(project, 'milvus')['index_version']
        before = repo.projections.project_watermark(project)
        correction = DocumentScopeCorrection(repo)
        proposals = requests(correction, project, records)
        counts = {'versions': [], 'projection': [], 'outbox': []}

        def wrap(owner, name, counter, get_size):
            original = getattr(owner, name)

            def track(*args, **kwargs):
                counts[counter].append(get_size(args, kwargs))
                return original(*args, **kwargs)

            monkeypatch.setattr(owner, name, track)

        wrap(repo, '_insert_record_version_rows', 'versions', lambda args, kw: len(args[0]))
        wrap(ProjectionInputs, 'collect', 'projection', lambda args, kw: len(kw['version_ids']))
        wrap(repo.projections, '_enqueue_batch', 'outbox', lambda args, kw: len(args[1]))

        result = correction.apply_batch(project, proposals, actor='scope-backfill')

        assert counts == {'versions': [6], 'projection': [3], 'outbox': [12]}
        assert [receipt['document']['id'] for receipt in result] == [doc['id'] for doc, _ in records]
        rows = repo._db.execute('''SELECT seq AS event_seq,operation,version_id,payload FROM projection_outbox
                                    WHERE project_id=? AND seq>? ORDER BY seq''', (project, before)).fetchall()
        assert [row['event_seq'] for row in rows] == list(range(before + 1, before + 13))
        assert [row['operation'] for row in rows] == ['tombstone', 'upsert'] * 6
        for (doc, chunk), receipt in zip(records, result):
            current = receipt['document']
            revised, = repo.document_chunks(project, doc['id'])
            assert revised['version'] == chunk['version'] + 1
            assert revised['recorded_at'] == current['recorded_at']
            assert revised['metadata']['source_version_id'] == current['version_id']
            assert revised['metadata']['applicability']['audiences']['values'] == ['商家']
            assert repo.get_record_version(project, chunk['version_id'])['text'] == revised['text']
            audit = repo.get_artifact('document_scope_correction', current['metadata']['scope_correction']['id'])
            assert audit['previous_version_id'] == doc['version_id']
            event = next(row for row in rows if row['version_id'] == revised['version_id'])
            envelope = json.loads(event['payload'])['_milvus_projection']
            assert envelope['index_version'] == generation
            assert envelope['row']['version_id'] == revised['version_id']


def test_scope_batch_stale_input_leaves_other_documents_and_watermark_intact(tmp_path):
    with closing(Repository(tmp_path / 'scope-stale')) as repo:
        project = repo.create_project('冲突回滚')['id']
        records = list(documents(repo, project))
        correction = DocumentScopeCorrection(repo)
        proposals = requests(correction, project, records)
        repo.put_record(project, {'id': 'doc-1', 'kind': 'document', 'text': '已被修订'}, expected_version=1)
        before = repo.projections.project_watermark(project)
        with pytest.raises(ScopeCorrectionError):
            correction.apply_batch(project, proposals, actor='scope-backfill')
        assert repo.projections.project_watermark(project) == before
        assert repo.get_record(project, 'doc-0')['version'] == 1
        assert repo.get_record(project, 'doc-2')['version'] == 1


@pytest.mark.parametrize('lock_target', ['project', 'document', 'sequence'])
def test_scope_batch_busy_writer_can_retry_without_partial_commits(tmp_path, lock_target):
    db = tmp_path / 'scope-busy'
    with closing(Repository(db)) as repo, closing(Repository(db)) as holder:
        project = repo.create_project('写锁冲突')['id']
        records = list(documents(repo, project, count=2))
        correction = DocumentScopeCorrection(repo)
        proposals = requests(correction, project, records)
        before = repo.projections.project_watermark(project)
        with holder._transaction():
            if lock_target == 'sequence':
                holder._db.execute('SELECT projection_seq FROM project_projection_sequences WHERE project_id=? FOR UPDATE',
                                   (project,))
            else:
                key = project if lock_target == 'project' else 'document-reprocess:' + project + ':doc-1'
                holder._lock_project_write(key)
            with pytest.raises(LockNotAvailable):
                correction.apply_batch(project, proposals, actor='scope-backfill')
            assert repo.projections.project_watermark(project) == before
            assert all(repo.get_record(project, doc['id'])['version'] == 1 for doc, _ in records)
            for proposal in proposals:
                with pytest.raises(KeyError):
                    repo.get_artifact('document_scope_correction',
                                      'document-scope-correction:' + proposal['fingerprint'])
        assert len(correction.apply_batch(project, proposals, actor='scope-backfill')) == 2
        assert repo.projections.project_watermark(project) == before + 8



def test_scope_batch_retains_locator_for_original_and_revised_chunks(tmp_path):
    from knowledge_service.api import create_app
    from knowledge_service.integrations.embeddings import HashingEncoder
    from knowledge_service.repository.source_store import SourceStore
    from test_document_reprocessing import saved_document

    app = create_app(tmp_path / 'scope-batch-spans', encoder=HashingEncoder())
    repo = app.state.service.repository
    with closing(repo):
        project, first, _, _ = saved_document(app)
        _, second, _, _ = saved_document(app, '另一份原文', project=project)
        records = [(doc, repo.document_chunks(project, doc['id'])[0]) for doc in (first, second)]
        repo_source = SourceStore(repo)
        original = [repo_source.locate(project, doc['metadata']['source_document_version_id'],
                                      chunk_version_id=chunk['version_id']) for doc, chunk in records]
        correction = DocumentScopeCorrection(repo)
        correction.apply_batch(project, requests(correction, project, records), actor='scope-backfill')
        for (doc, chunk), locator in zip(records, original):
            assert locator['spans']
            revised, = repo.document_chunks(project, doc['id'])
            source = doc['metadata']['source_document_version_id']
            assert revised['metadata']['source_document_version_id'] == source
            assert repo_source.locate(project, source, chunk_version_id=chunk['version_id']) == locator
            new_locator = repo_source.locate(project, source, chunk_version_id=revised['version_id'])
            assert len(new_locator['spans']) == len(locator['spans'])
