"""Independent, bounded PG reads for current build receipts and validation.

Automatic authority repair was replaced by explicit generation builds. Their
captured inputs and confirmed receipts retain the same read-isolation contract.
"""
import threading
from dataclasses import replace
from time import sleep

import pytest

from knowledge_service.domain.search_filter_catalog import default_catalog
from knowledge_service.domain.search_projection import (
    ProjectionInput, build_projection, projection_fingerprint,
)
from knowledge_service.integrations.milvus_store import MilvusStore
from knowledge_service.repository.core import Repository
from knowledge_service.repository.pg_engine import SqliteishConnection
from knowledge_service.repository.projection_inputs import ProjectionInputs
from knowledge_service.repository.projection_receipts import ReceiptManifest
from knowledge_service.repository.projection_snapshot import CapturedProjectionInputs
from knowledge_service.repository.projection_store import ProjectionGap
from knowledge_service.services.projection_runtime import MilvusProjectionAdapter
from knowledge_service.services.projection_sync import ProjectionSync
from knowledge_service.services.retrieval import PROJECTION_SCHEMA_VERSIONS


MILVUS_SCHEMA_VERSION = PROJECTION_SCHEMA_VERSIONS['milvus']


def projection_row(index, *, project='project', index_version=2):
    return build_projection(ProjectionInput({
        'project_id': project, 'id': f'r{index}', 'version_id': f'captured-v{index}',
        'kind': 'entity', 'text': f'captured {index}',
    }), default_catalog(), index_version=index_version)


def capture_build(repo, project):
    sync = ProjectionSync(repo.projections, {}, schema_version=MILVUS_SCHEMA_VERSION)
    return repo.projections.begin_rebuild(
        project, 'milvus', MILVUS_SCHEMA_VERSION, 'explicit-build', lease_guard=sync._rebuild_lease_guard,
        embedding_model='test', dim=1)


def test_capture_read_view_survives_writer_delay_without_changing_normal_timeout(tmp_path, monkeypatch):
    repo = Repository(tmp_path / 'capture-delay')
    try:
        project = repo.create_project('capture delay')['id']
        repo.put_record(project, {'id': 'chunk', 'kind': 'chunk', 'text': 'captured'})
        configure = repo._db._configure_read_connection

        def short_timeout(connection):
            configure(connection)
            connection.execute('SET idle_in_transaction_session_timeout = 200')

        monkeypatch.setattr(repo._db, '_configure_read_connection', short_timeout)
        persist = repo.projections._persist_rebuild_snapshot

        def wait_for_writer(*args):
            sleep(.4)
            return persist(*args)

        monkeypatch.setattr(repo.projections, '_persist_rebuild_snapshot', wait_for_writer)
        build = capture_build(repo, project)
        assert [row.record['id'] for row in build['records']] == ['chunk']
        with repo.independent_read_view() as reader:
            assert reader._db.execute('SHOW idle_in_transaction_session_timeout').fetchone()[0] == '200ms'
    finally:
        repo.close()


def test_receipt_scan_uses_a_private_connection_and_does_not_block_business_reads_or_writes(tmp_path, monkeypatch):
    repo = Repository(tmp_path / 'audit-reader')
    project = repo.create_project('audit reader')['id']
    repo.put_record(project, {'id': 'a', 'kind': 'entity', 'text': 'a'})
    with repo._transaction():
        repo._db.execute('INSERT INTO milvus_projection_receipts '
            '(project_id,index_version,record_id,version_id,fingerprint) VALUES (?,?,?,?,?)',
            (project, 2, 'a', 'captured-a', 'a' * 64))
    entered, resume, read_done = threading.Event(), threading.Event(), threading.Event()
    failures, connections, pages = [], [], []
    original = SqliteishConnection.execute

    def gated(connection, statement, params=()):
        if (threading.current_thread() is audit_thread
                and 'FROM milvus_projection_receipts' in statement and not entered.is_set()):
            assert connection is not repo._db
            assert original(connection, 'SHOW transaction_read_only').fetchone()[0] == 'on'
            connections.append(connection)
            entered.set()
            assert resume.wait(5)
        return original(connection, statement, params)

    monkeypatch.setattr(SqliteishConnection, 'execute', gated)

    def audit():
        try:
            pages.extend(repo.projections.receipts.pages(project, 2, batch_size=1))
        except BaseException as exc:
            failures.append(exc)

    def business_read_and_write():
        try:
            assert repo.get_project(project)['id'] == project
            repo.put_record(project, {'id': 'b', 'kind': 'entity', 'text': 'concurrent business write'})
            read_done.set()
        except BaseException as exc:
            failures.append(exc)

    audit_thread = threading.Thread(target=audit)
    reader = threading.Thread(target=business_read_and_write)
    audit_thread.start()
    try:
        assert entered.wait(5), 'validation did not enter the receipt scan'
        reader.start()
        assert read_done.wait(1), 'background receipt scan blocks the primary Repository reader/writer'
    finally:
        resume.set()
        audit_thread.join(5)
        if reader.ident:
            reader.join(5)
    assert not audit_thread.is_alive() and not reader.is_alive()
    assert not failures
    assert len(connections) == 1
    assert pages == [{'a': {'version_id': 'captured-a', 'fingerprint': 'a' * 64}}]
    assert repo.get_record(project, 'b')['text'] == 'concurrent business write'


@pytest.mark.parametrize('unexpected_row', [False, True])
def test_validation_reads_only_scanned_receipts_in_bounded_project_generation_batches(unexpected_row):
    rows = [projection_row(index) for index in range(600)]
    expected = {row['vector_id']: {'version_id': row['version_id'],
                                  'fingerprint': projection_fingerprint(row)} for row in rows}
    fetched = []

    class Receipts:
        def count(self, project, generation):
            assert (project, generation) == ('project', 2)
            return len(expected)

        def for_vector_ids(self, project, generation, vector_ids):
            assert (project, generation) == ('project', 2)
            assert len(vector_ids) <= 512
            fetched.append(list(vector_ids))
            return {vector_id: expected[vector_id] for vector_id in vector_ids if vector_id in expected}

        def for_record_ids(self, *args):
            raise AssertionError('native validation must compare exact context/window vector receipts')

        def pages(self, *args):
            raise AssertionError('validation must not materialize the entire receipt manifest')

    if unexpected_row:
        rows.append(projection_row('unexpected-ghost'))
    store = MilvusStore(dim=1, encoder_identity='test')
    store._load_if_needed = lambda **kwargs: None

    def scan(expression, params, fields):
        assert expression == 'project_id == {project} and index_version == {index}'
        assert params == {'project': 'project', 'index': 2}
        assert 'embedding' not in fields and 'sparse' not in fields
        yield from rows

    store._query_pages = scan
    result = MilvusProjectionAdapter(store).validate('project', {'index_version': 2},
        default_catalog(), expected=ReceiptManifest(Receipts(), 'project', 2))
    assert result == {'ok': not unexpected_row, 'count': len(rows), 'expected_count': 600}
    assert [len(page) for page in fetched] == [512, 89 if unexpected_row else 88]
    assert [vector_id for page in fetched for vector_id in page] == [row['vector_id'] for row in rows]


def test_compact_manifest_preserves_deleted_falsies_and_audit_records(tmp_path):
    repo = Repository(tmp_path / 'audit-falsies')
    project = repo.create_project('audit falsies')['id']
    other = repo.create_project('other')['id']
    expected = {}
    for index, deleted in enumerate([None, False, 0, '', [], {}, True, 1, 'false', [1], {'x': 1}]):
        row = repo.put_record(project, {'id': f'e{index}', 'kind': 'entity', 'text': 'a',
            'metadata': {'_deleted': deleted, '_audit': index == 1}})
        if not deleted:
            expected[row['id']] = row['version_id']
    repo.put_record(project, {'id': 'document', 'kind': 'document', 'text': 'not indexed'})
    repo.put_record(other, {'id': 'foreign', 'kind': 'entity', 'text': 'foreign'})
    sequence, manifest = repo.projection_authority_manifest(project, {'entity', 'relation', 'chunk'})
    assert sequence == repo.projections.project_watermark(project)
    assert manifest == expected


def test_independent_snapshot_is_read_only_and_payload_fetch_uses_current_versions(tmp_path):
    repo = Repository(tmp_path / 'audit-versions')
    project = repo.create_project('audit versions')['id']
    old = repo.put_record(project, {'id': 'a', 'kind': 'entity', 'text': 'old'})
    current = repo.put_record(project, {'id': 'a', 'kind': 'entity', 'text': 'current'})
    with repo._db.independent_read_snapshot() as snapshot:
        assert snapshot.execute('SHOW transaction_read_only').fetchone()[0] == 'on'
    from psycopg.errors import ReadOnlySqlTransaction
    with pytest.raises(ReadOnlySqlTransaction):
        with repo._db.independent_read_snapshot() as snapshot:
            snapshot.execute('UPDATE projects SET name=name WHERE id=?', (project,))
    assert repo.projection_authority_records(project, [old['version_id']]) == []
    assert [r['version_id'] for r in repo.projection_authority_records(project, [current['version_id']])] == [current['version_id']]
    with pytest.raises(ValueError, match='256'):
        repo.projection_authority_records(project, ['v'] * 257)


def test_captured_build_reads_exact_versions_and_aborts_if_a_captured_body_disappears(tmp_path, monkeypatch):
    repo = Repository(tmp_path / 'captured-audit-versions')
    project = repo.create_project('captured audit versions')['id']
    captured = repo.put_record(project, {'id': 'a', 'kind': 'entity', 'text': 'captured'})
    rebuild = capture_build(repo, project)
    current = repo.put_record(project, {'id': 'a', 'kind': 'entity', 'text': 'new current'})
    values = list(CapturedProjectionInputs(repo, rebuild['claim'], batch_size=1))
    assert [value.record['version_id'] for value in values] == [captured['version_id']]
    assert values[0].record['text'] == 'captured'

    requests = []

    def missing_body(inputs, selected_project, versions):
        assert selected_project == project
        assert versions == [captured['version_id']]
        requests.append(list(versions))
        return ()

    monkeypatch.setattr(ProjectionInputs, 'snapshot_versions', missing_body)
    # New captures freeze the entire input, including owner/property labels and
    # support decisions. They must not hydrate a later authority body.
    assert list(CapturedProjectionInputs(repo, rebuild['claim'], batch_size=1)) == values
    assert requests == []
    # Legacy captures have only a version receipt and must fail closed when
    # that exact immutable body can no longer be read.
    with repo._transaction():
        repo._db.execute('UPDATE projection_rebuild_snapshots SET projection_input=NULL '
            'WHERE project_id=? AND target=? AND build_id=? AND version_id=?',
            (project, 'milvus', rebuild['claim'].build_id, captured['version_id']))
    with pytest.raises(RuntimeError, match='captured projection version disappeared'):
        list(CapturedProjectionInputs(repo, rebuild['claim'], batch_size=1))
    assert requests == [[captured['version_id']]]
    assert repo.get_record(project, 'a')['version_id'] == current['version_id']
    assert repo.projections.receipts.count(project, rebuild['state']['index_version']) == 0
    assert repo.projections.cursor(project, 'milvus')['active_destination'] is None


def test_batched_snapshot_versions_keep_each_revision_source_contexts(tmp_path, monkeypatch):
    from knowledge_service.repository import projection_inputs

    repo = Repository(tmp_path / 'version-contexts')
    try:
        project = repo.create_project('version contexts')['id']
        old = repo.put_record(project, {'id': 'a', 'kind': 'chunk', 'text': 'old'})
        current = repo.put_record(project, {'id': 'a', 'kind': 'chunk', 'text': 'current'})
        original_input = projection_inputs._input

        def input_with_context(row):
            value = original_input(row)
            return replace(value, source_contexts=({'id': value.record['version_id']},))

        monkeypatch.setattr(projection_inputs, '_input', input_with_context)
        ids = [old['version_id'], current['version_id']]
        values = ProjectionInputs(repo).snapshot_versions(project, ids)
        assert {value.record['version_id']: value.source_contexts[0]['id'] for value in values} == {
            version_id: version_id for version_id in ids}
    finally:
        repo.close()


def test_catchup_bulk_prepares_versions_and_keeps_receipt_order(tmp_path, monkeypatch):
    from test_projection_sync import Encoder, MemoryMilvus

    repo = Repository(tmp_path / 'catchup-batch')
    try:
        project = repo.create_project('catchup batch')['id']
        store = repo.projections
        rebuild = capture_build(repo, project)
        records = {
            rid: repo.put_record(project, {'id': rid, 'kind': 'chunk', 'text': f'original {rid}'})
            for rid in 'abcdef'}
        records['a'] = repo.put_record(project, {'id': 'a', 'kind': 'chunk', 'text': 'revised a'})
        state = dict(rebuild['state'], catalog=default_catalog().to_dict(), phase='catchup')
        store.record_rebuild_progress(rebuild['claim'], MILVUS_SCHEMA_VERSION, state)
        claim = store.claim_contiguous_batch(project, 'milvus', MILVUS_SCHEMA_VERSION,
                                             build=rebuild['claim'])
        version_reads, outbox_writes, receipt_inserts = [], [], []
        interrupt_receipts = False
        read_versions = ProjectionInputs.snapshot_versions
        execute, executemany = repo._db.execute, repo._db.executemany

        def track_versions(inputs, project_id, ids):
            version_reads.append(tuple(ids))
            return read_versions(inputs, project_id, ids)

        def track_execute(sql, params=()):
            if sql.lstrip().startswith('UPDATE projection_outbox'):
                outbox_writes.append(1)
            return execute(sql, params)

        def track_executemany(sql, params):
            if 'INSERT INTO milvus_vector_receipts' in sql:
                receipt_inserts.append(1)
                if interrupt_receipts and len(receipt_inserts) == 2:
                    raise RuntimeError('interrupted receipt write')
            return executemany(sql, params)

        monkeypatch.setattr(ProjectionInputs, 'snapshot_versions', track_versions)
        monkeypatch.setattr(repo._db, 'execute', track_execute)
        monkeypatch.setattr(repo._db, 'executemany', track_executemany)
        ids = tuple(dict.fromkeys(event['version_id'] for event in claim.events
                                  if event['operation'] != 'tombstone'))
        milvus = MemoryMilvus()
        adapter = MilvusProjectionAdapter(milvus, encoder=Encoder())
        sync = ProjectionSync(store, {'milvus': adapter}, schema_version=MILVUS_SCHEMA_VERSION)

        sync._apply_milvus_claimed(adapter, project, claim)

        assert version_reads == [ids]
        assert len(outbox_writes) == 1
        assert store.receipts.count(project, claim.index_version) == 0
        assert store.cursor(project, 'milvus')['applied_seq'] == rebuild['snapshot_seq']
        interrupt_receipts = True
        with pytest.raises(RuntimeError, match='interrupted receipt write'):
            store.ack_contiguous(claim, MILVUS_SCHEMA_VERSION)
        assert store.receipts.count(project, claim.index_version) == 0
        assert store.cursor(project, 'milvus')['applied_seq'] == rebuild['snapshot_seq']

        interrupt_receipts = False
        receipt_inserts.clear()
        assert store.ack_contiguous(claim, MILVUS_SCHEMA_VERSION) == store.project_watermark(project)
        assert len(receipt_inserts) == 2
        expected = {rid: row['version_id'] for rid, row in records.items()}
        assert {rid: row['version_id'] for (_, _, rid), row in milvus.rows.items()} == expected
        assert {rid: row['version_id'] for rid, row in store.receipts.for_record_ids(
            project, claim.index_version, list(records)).items()} == expected
        assert store.receipts.count(project, claim.index_version) == len(records)
    finally:
        repo.close()


@pytest.mark.parametrize('mismatch', ['version_id', 'fingerprint'])
def test_receipt_validation_rejects_a_different_version_or_body_with_the_same_record_id(mismatch):
    row = projection_row(1)
    expected = {'r1': {'version_id': row['version_id'], 'fingerprint': projection_fingerprint(row)}}
    if mismatch == 'version_id':
        row['version_id'] = 'new-current-version'
    else:
        row['text'] = 'changed body'
    store = MilvusStore(dim=1, encoder_identity='test')
    store._load_if_needed = lambda **kwargs: None
    store._query_pages = lambda *args: iter([row])
    result = MilvusProjectionAdapter(store).validate(
        'project', {'index_version': 2}, default_catalog(), expected=expected)
    assert result == {'ok': False, 'count': 1, 'expected_count': 1}


def test_build_activation_rechecks_project_watermark_before_publishing_the_generation(tmp_path):
    repo = Repository(tmp_path / 'audit-watermark')
    project = repo.create_project('audit watermark')['id']
    repo.put_record(project, {'id': 'a', 'kind': 'entity', 'text': 'captured'})
    rebuild = capture_build(repo, project)
    captured_sequence = rebuild['snapshot_seq']
    repo.put_record(project, {'id': 'a', 'kind': 'entity', 'text': 'concurrent change'})
    before = repo.projections.cursor(project, 'milvus')
    with pytest.raises(ProjectionGap, match='activation is stale'):
        with repo.projections.activation_guard(project, rebuild['claim'], MILVUS_SCHEMA_VERSION) as watermark:
            assert watermark > captured_sequence
            repo.projections.activate_index(rebuild['claim'], MILVUS_SCHEMA_VERSION, captured_sequence, rebuild['state'])
    assert repo.projections.cursor(project, 'milvus') == before
    assert before['active_destination'] is None
    assert repo.projections.receipts.count(project, rebuild['state']['index_version']) == 0
