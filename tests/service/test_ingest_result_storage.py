import hashlib
import json

from knowledge_service.repository import Repository


def _finished_item(tmp_path, monkeypatch, *, setting=None):
    if setting is None:
        monkeypatch.delenv('KG_INGEST_RESULT_REFERENCES', raising=False)
    else:
        monkeypatch.setenv('KG_INGEST_RESULT_REFERENCES', setting)
    repo = Repository(tmp_path / 'ingest-results')
    project = repo.create_project('ingest result storage')['id']
    store = repo.ingest_batches
    batch = store.create_batch(project, {})
    content = b'original upload'
    upload_args = (project, batch['id'], 'rules.md', content,
                   hashlib.sha256(content).hexdigest(), 'rules-upload', 10, 1024)
    item = store.add_item(*upload_args)
    store.transition(project, batch['id'], 'start')
    claimed = store.claim(batch['id'], 'worker', 120)
    assert claimed['id'] == item['id']
    result = {
        'document': {'id': item['document_id'], 'version_id': 'document-v1',
                     'metadata': {'run_id': 'historical-run'}, 'text': 'published body'},
        'records': [{'version_id': 'chunk-v1', 'superseded_at': None}],
    }
    assert store.finish(item['id'], 'worker', claimed['lease_token'], 'succeeded', result=result)
    return repo, project, batch, item, upload_args, result


def test_success_result_has_one_copy_and_public_reads_keep_the_snapshot(tmp_path, monkeypatch):
    repo, project, batch, item, upload_args, result = _finished_item(tmp_path, monkeypatch)
    store = repo.ingest_batches
    with repo.read_snapshot():
        inline = repo._db.execute('SELECT result FROM ingest_batch_items WHERE id=?', (item['id'],)).fetchone()[0]
        attempt = repo._db.execute('SELECT result FROM ingest_item_attempts WHERE item_id=?', (item['id'],)).fetchone()[0]
    assert inline is None
    assert json.loads(attempt) == result
    assert store.list_items(project, batch['id'])['items'][0]['result'] == result
    summary = store.list_items(project, batch['id'], summary_only=True)['items'][0]
    assert summary['run_id'] == 'historical-run'
    assert 'result' not in summary
    assert store.document_item(project, item['document_id'], item['id'])['result'] == result
    assert store.add_item(*upload_args)['result'] == result


def test_explicitly_disabling_result_references_keeps_inline_writes(tmp_path, monkeypatch):
    repo, project, batch, item, _, result = _finished_item(tmp_path, monkeypatch, setting='0')
    with repo.read_snapshot():
        row = repo._db.execute('SELECT result,result_attempt FROM ingest_batch_items WHERE id=?',
                               (item['id'],)).fetchone()
    assert row['result_attempt'] is None
    assert json.loads(row['result']) == result
    assert repo.ingest_batches.list_items(project, batch['id'])['items'][0]['result'] == result


def test_historical_inline_result_is_read_alongside_referenced_results(tmp_path, monkeypatch):
    repo, project, batch, item, _, result = _finished_item(tmp_path, monkeypatch)
    store = repo.ingest_batches
    with repo.unit_of_work():
        repo._db.execute('''UPDATE ingest_batch_items
            SET result=?::jsonb, result_attempt=NULL, result_document_id=NULL, result_run_id=NULL, document_id=''
            WHERE id=?''', (json.dumps(result), item['id']))
    assert store.list_items(project, batch['id'])['items'][0]['result'] == result
    summary = store.list_items(project, batch['id'], summary_only=True)['items'][0]
    assert summary['document_id'] == item['document_id']
    assert summary['run_id'] == 'historical-run'


def test_history_conversion_is_exact_scoped_and_reversible(tmp_path, monkeypatch):
    from knowledge_service.repository.ingest_result_maintenance import history_page

    repo, project, batch, item, _, result = _finished_item(tmp_path, monkeypatch)
    other = repo.create_project('another project')['id']
    with repo.unit_of_work():
        repo._db.execute('''UPDATE ingest_batch_items
            SET result=?::jsonb, result_attempt=NULL, result_document_id=NULL, result_run_id=NULL
            WHERE id=?''', (json.dumps({**result, 'numeric': 1.0}), item['id']))
        repo._db.execute('UPDATE ingest_item_attempts SET result=?::jsonb WHERE item_id=?',
                         (json.dumps({**result, 'numeric': 1}), item['id']))
    assert history_page(repo, project, action='compact')['changed'] == 0

    exact = {**result, 'numeric': 1}
    with repo.unit_of_work():
        repo._db.execute('UPDATE ingest_batch_items SET result=?::jsonb WHERE id=?',
                         (json.dumps(exact), item['id']))
    assert history_page(repo, other, action='compact')['changed'] == 0
    assert history_page(repo, project)['eligible'] == 1
    assert history_page(repo, project, action='compact')['changed'] == 1
    assert history_page(repo, project, action='compact')['changed'] == 0
    assert repo.ingest_batches.list_items(project, batch['id'])['items'][0]['result'] == exact
    assert history_page(repo, project, action='restore')['changed'] == 1
    with repo.read_snapshot():
        raw = repo._db.execute('SELECT result,result_attempt FROM ingest_batch_items WHERE id=?',
                               (item['id'],)).fetchone()
    assert raw['result_attempt'] is None
    assert json.loads(raw['result']) == exact


def test_project_cascade_can_remove_items_with_result_references(tmp_path, monkeypatch):
    import psycopg
    import pytest

    repo, project, _, item, _, _ = _finished_item(tmp_path, monkeypatch)
    with pytest.raises(psycopg.errors.ForeignKeyViolation), repo.unit_of_work():
        repo._db.execute('DELETE FROM ingest_item_attempts WHERE item_id=?', (item['id'],))
    repo.delete_project(project)
    with repo.read_snapshot():
        assert repo._db.execute('SELECT count(*) FROM ingest_item_attempts WHERE item_id=?',
                                (item['id'],)).fetchone()[0] == 0
