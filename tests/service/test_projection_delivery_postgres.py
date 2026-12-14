from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier

import pytest

from knowledge_service.repository import Repository
from knowledge_service.repository.projection_inputs import ProjectionInputs
from knowledge_service.services.projection_runtime import MilvusProjectionAdapter
from knowledge_service.services.projection_sync import ProjectionSync
from test_projection_sync import Encoder, MemoryMilvus


def test_project_sequence_is_gapless_across_rollback_and_competing_writers(tmp_path):
    left = Repository(tmp_path / 'sequence')
    right = Repository(tmp_path / 'sequence')
    project = left.create_project('competing writers')['id']

    def enqueue(repo, version):
        return repo.projections.enqueue(project, 'tombstone', version,
                                        {'record_id': 'r', 'version_id': version})

    with pytest.raises(RuntimeError, match='abort'):
        with left._transaction():
            assert enqueue(left, 'discard') == 1
            raise RuntimeError('abort')
    assert right.projections.project_watermark(project) == 0

    start = Barrier(2)

    def writer(repo, label):
        with repo._transaction():
            start.wait(timeout=10)
            return [(enqueue(repo, label + suffix), label + suffix) for suffix in ('1', '2')]

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(writer, left, 'a')
        second = pool.submit(writer, right, 'b')
        a, b = first.result(timeout=15), second.result(timeout=15)
    rows = left._db.execute('SELECT seq AS n,version_id FROM projection_outbox '
                            'WHERE project_id=? ORDER BY seq', (project,)).fetchall()
    assert [tuple(row) for row in rows] == sorted(a + b)
    assert sorted([[n for n, _ in a], [n for n, _ in b]]) == [[1, 2], [3, 4]]
    assert left.projections.project_watermark(project) == 4


def test_outbox_sequence_survives_public_row_filter_and_acknowledges_revisions(tmp_path):
    repo = Repository(tmp_path / 'delivery')
    project = repo.create_project('delivery')['id']
    # Incremental events belong to a genuinely activated empty generation.
    external = MemoryMilvus()
    sync = ProjectionSync(repo.projections, {'milvus': MilvusProjectionAdapter(
        external, encoder=Encoder())}, schema_version=3)
    built = sync.rebuild(project, 'milvus')
    assert built['indexed'] == built['applied_seq'] == 0
    assert repo.projection_ready(project, 'milvus', 3)
    repo.put_record(project, {'id': 'c', 'kind': 'chunk', 'text': 'first'})

    claim = repo.projections.claim_contiguous_batch(project, 'milvus', 3)
    assert claim is not None
    assert [event['seq'] for event in claim.events] == [1]
    assert claim.events[0]['payload']['_milvus_projection']['index_version'] == built['index_version']
    repo.projections.ack_contiguous(claim, 3)
    assert repo.projection_ready(project, 'milvus', 3)

    repo.put_record(project, {'id': 'c', 'kind': 'chunk', 'text': 'second'},
                    expected_version=1)
    assert not repo.projection_ready(project, 'milvus', 3)
    claim = repo.projections.claim_contiguous_batch(project, 'milvus', 3)
    assert claim is not None
    assert [event['seq'] for event in claim.events] == [2, 3]
    assert [event['operation'] for event in claim.events] == ['tombstone', 'upsert']
    repo.projections.ack_contiguous(claim, 3)
    assert repo.projections.cursor(project, 'milvus')['applied_seq'] == 3
    assert repo.projection_ready(project, 'milvus', 3)
    receipts = repo.projections.receipts.for_record_ids(project, built['index_version'], ['c'])
    assert receipts['c']['version_id'] == repo.get_record(project, 'c')['version_id']


def test_batch_outbox_reads_projection_inputs_together(tmp_path, monkeypatch):
    repo = Repository(tmp_path / 'batch-projection')
    project = repo.create_project('batch projection')['id']
    external = MemoryMilvus()
    sync = ProjectionSync(repo.projections, {'milvus': MilvusProjectionAdapter(
        external, encoder=Encoder())}, schema_version=3)
    sync.rebuild(project, 'milvus')
    rows = [repo.put_record(project, {'id': key, 'kind': 'chunk', 'text': key}) for key in ('first', 'second')]
    events = [('upsert', row['version_id'], row) for row in rows]
    reference = [repo.projections._milvus_envelope(project, *event) for event in events]
    calls = []
    collect = ProjectionInputs.collect

    def capture(self, project_id, *, version_ids):
        calls.append(tuple(version_ids))
        return collect(self, project_id, version_ids=version_ids)

    monkeypatch.setattr(ProjectionInputs, 'collect', capture)
    with repo.unit_of_work():
        seqs = repo.projections._enqueue_batch(project, events)
    assert calls == [tuple(row['version_id'] for row in rows)]
    stored = repo._db.execute('SELECT payload FROM projection_outbox WHERE project_id=? '
                              'AND seq BETWEEN ? AND ? ORDER BY seq', (project, *seqs)).fetchall()
    assert [json.loads(event['payload'])['_milvus_projection'] for event in stored] == reference


def test_published_milvus_batch_verifies_claim_without_renewing_each_check(tmp_path, monkeypatch):
    repo = Repository(tmp_path / 'delivery-lease')
    lease_repo = Repository(tmp_path / 'delivery-lease', bootstrap=False)
    project = repo.create_project('published delivery lease')['id']
    native = MemoryMilvus()
    adapter = MilvusProjectionAdapter(native, encoder=Encoder())
    sync = ProjectionSync(repo.projections, {'milvus': adapter}, schema_version=3,
                          milvus_lease_store=lease_repo.projections)
    sync.rebuild(project, 'milvus')
    for identity in ('first', 'second'):
        repo.put_record(project, {'id': identity, 'kind': 'chunk', 'text': identity})

    def unexpected_renewal(*args, **kwargs):
        pytest.fail('Published batches must not renew through the shared repository')

    monkeypatch.setattr(repo.projections, 'renew_claim', unexpected_renewal)
    assert int(sync.drain_once(project, 'milvus')) == 2
    assert repo.projection_ready(project, 'milvus', 3)
    assert {row['record_id'] for row in native.writes} == {'first', 'second'}

    claim = lease_repo.projections.milvus_delivery_claim
    checks = []

    def observed(claimed, *, renew=False):
        checks.append(renew)
        return claim(claimed, renew=renew)

    monkeypatch.setattr(lease_repo.projections, 'milvus_delivery_claim', observed)
    for identity in ('third', 'fourth'):
        repo.put_record(project, {'id': identity, 'kind': 'chunk', 'text': identity})
    assert int(sync.drain_once(project, 'milvus')) == 2
    assert checks.count(True) == 1
    assert checks.count(False) >= 2


def test_published_milvus_claim_loss_after_delete_prevents_next_write(tmp_path, monkeypatch):
    repo = Repository(tmp_path / 'delivery-lease-loss')
    lease_repo = Repository(tmp_path / 'delivery-lease-loss', bootstrap=False)
    project = repo.create_project('published delivery interrupted')['id']
    native = MemoryMilvus()
    adapter = MilvusProjectionAdapter(native, encoder=Encoder())
    sync = ProjectionSync(repo.projections, {'milvus': adapter}, schema_version=3,
                          milvus_lease_store=lease_repo.projections)
    old = repo.put_record(project, {'id': 'old', 'kind': 'chunk', 'text': 'original'})
    before = sync.rebuild(project, 'milvus')['applied_seq']
    with repo.unit_of_work():
        repo.projections.enqueue(project, 'tombstone', old['version_id'],
                                 {'record_id': 'old', 'version_id': old['version_id']})
    repo.put_record(project, {'id': 'new', 'kind': 'chunk', 'text': 'replacement'})

    delete = native.delete_records

    def expire_after_delete(record_ids, **scope):
        delete(record_ids, **scope)
        lease_repo._db.execute("UPDATE projection_cursors SET claim_until=clock_timestamp() "
                               "WHERE project_id=? AND target='milvus'", (project,))

    monkeypatch.setattr(native, 'delete_records', expire_after_delete)
    assert int(sync.drain_once(project, 'milvus')) == 0
    cursor = repo.projections.cursor(project, 'milvus')
    assert any('old' in (ids or ()) for ids, _, _ in native.deletes)
    assert cursor['applied_seq'] == before
    assert 'new' not in {row['record_id'] for row in native.writes}


def test_durable_validation_resumes_from_acknowledged_delta(tmp_path, monkeypatch):
    repo = Repository(tmp_path / 'validation')
    project = repo.create_project('validation')['id']
    native = MemoryMilvus()
    adapter = MilvusProjectionAdapter(native, encoder=Encoder())
    sync = ProjectionSync(repo.projections, {'milvus': adapter}, schema_version=3)
    baseline = adapter.validate
    calls = []

    def validate_with_concurrent_write(*args, **kwargs):
        calls.append('full')
        repo.put_record(project, {'id': 'arrived-during-audit', 'kind': 'chunk', 'text': 'new'})
        return baseline(*args, **kwargs)

    validate_records = adapter.validate_records

    def transient_read_failure(*args, **kwargs):
        raise OSError('temporary native read failure')

    monkeypatch.setattr(adapter, 'validate', validate_with_concurrent_write)
    monkeypatch.setattr(adapter, 'validate_records', transient_read_failure)
    with pytest.raises(OSError, match='temporary native read failure'):
        sync.rebuild(project, 'milvus')
    pending = repo.projections.cursor(project, 'milvus')['rebuild_state']
    assert pending['verified_seq'] == 0 and pending['applied_seq'] == 1
    assert pending['validation_records'] == ['arrived-during-audit']
    monkeypatch.setattr(adapter, 'validate_records', validate_records)

    final = sync.rebuild(project, 'milvus')
    assert final['index_version'] == pending['index_version']
    assert final['applied_seq'] == 1 and calls == ['full']
    assert repo.projections.cursor(project, 'milvus')['rebuild_state']['verified_seq'] == 1


def test_live_projection_batches_confirmed_rows_under_the_search_fence(tmp_path, monkeypatch):
    repo = Repository(tmp_path / 'live-batch')
    project = repo.create_project('live-batch')['id']
    native = MemoryMilvus()
    adapter = MilvusProjectionAdapter(native, encoder=Encoder())
    sync = ProjectionSync(repo.projections, {'milvus': adapter}, schema_version=3)
    generation = sync.rebuild(project, 'milvus')['index_version']
    for suffix in ('a', 'b', 'c'):
        repo.put_record(project, {'id': f'chunk-{suffix}', 'kind': 'chunk', 'text': suffix})
    native_upsert = native.upsert_rows
    writes = []

    def upsert_with_fence(rows, **kwargs):
        with pytest.raises(RuntimeError, match='不可用'):
            repo.projections.search_index(project, 3)
        writes.append(tuple(row['record_id'] for row in rows))
        return native_upsert(rows, **kwargs)

    monkeypatch.setattr(native, 'upsert_rows', upsert_with_fence)
    assert int(sync.drain_once(project, 'milvus')) == 3
    assert writes == [('chunk-a', 'chunk-b', 'chunk-c')]
    assert repo.projections.search_index(project, 3)['index_version'] == generation
    assert repo.projections.receipts.count(project, generation) == 3


def test_search_keeps_confirmed_history_during_an_unacknowledged_write(tmp_path):
    from knowledge_service.services.api_workflows import ApplicationData
    from knowledge_service.services.retrieval import RetrievalEngine

    class SearchableMilvus(MemoryMilvus):
        available = True

        def search(self, project, query, *, index_version, **options):
            return [{**row, 'score': 1.0} for (p, version, _), row in self.rows.items()
                    if p == project and version == index_version]

    repo = Repository(tmp_path / 'published-search')
    project = repo.create_project('published search')['id']
    for identity in ('stable', 'replaced', 'removed'):
        repo.put_record(project, {'id': identity, 'kind': 'chunk', 'text': identity})
    native = SearchableMilvus()
    adapter = MilvusProjectionAdapter(native, encoder=Encoder())
    sync = ProjectionSync(repo.projections, {'milvus': adapter}, schema_version=3)
    sync.rebuild(project, 'milvus')
    repo.put_record(project, {'id': 'new', 'kind': 'chunk', 'text': 'new'})
    repo.put_record(project, {'id': 'replaced', 'kind': 'chunk', 'text': 'revised'},
                    expected_version=1)
    with repo._transaction():
        repo.projections.enqueue(project, 'tombstone', repo.get_record(project, 'removed')['version_id'],
                                 {'record_id': 'removed'})
    claimed = repo.projections.claim_contiguous_batch(project, 'milvus', 3)

    def search():
        engine = RetrievalEngine(repo, Encoder(), native, projection_schema_versions={'milvus': 3})
        result = engine.search(project, 'material', retrieval_mode='keyword', content_channels=['chunk'])
        return {hit['id'] for hit in result['hits']}, result

    hits, result = search()
    assert hits == {'stable'}
    assert result['complete'] is False and result['incomplete_reason'] == 'index_catching_up'
    status = ApplicationData(repo).projection_status(project, sync, include_counts=False)
    assert status['state'] == 'building' and status['searchable'] is True
    index = repo.projections.published_search_index(project, 3)
    existing = next(row for row in native.rows.values() if row['record_id'] == 'stable')
    assert repo.projections.confirm_published_search_rows(project, 3, index,
        [existing, {**existing, 'vector_id': 'unconfirmed-window'}], require_vector=True) == [existing]
    sync._apply_milvus_claimed(adapter, project, claimed)
    assert search()[0] == {'stable'}
    repo.projections.ack_contiguous(claimed, 3)
    hits, result = search()
    assert hits == {'stable', 'replaced', 'new'}
    assert result['complete'] is True

    original_search = native.search

    def queue_change_during_search(*args, **kwargs):
        results = original_search(*args, **kwargs)
        with repo._transaction():
            repo.projections.enqueue(project, 'tombstone', repo.get_record(project, 'stable')['version_id'],
                                     {'record_id': 'stable'})
        return results

    native.search = queue_change_during_search
    hits, result = search()
    assert hits == {'replaced', 'new'}
    assert result['complete'] is False and result['incomplete_reason'] == 'index_catching_up'
    assert result['index_coverage'] == {'applied_seq': claimed.to_seq,
                                        'watermark': repo.projections.project_watermark(project)}

    visible_during_build = set()

    def switch_during_search(*args, **kwargs):
        results = original_search(*args, **kwargs)

        def observe_build(stage, _percent):
            if '编码与索引写入' in stage:
                visible_during_build.add(repo.projections.published_search_index(project, 3)['index_version'])

        sync.rebuild(project, 'milvus', progress=observe_build)
        return results

    native.search = switch_during_search
    with pytest.raises(RuntimeError, match='索引已变化'):
        search()
    assert visible_during_build == {index['index_version']}


def test_failed_encoding_retries_only_the_unconfirmed_group_in_the_same_generation(tmp_path):
    class FailingEncoder(Encoder):
        reject = True

        def encode(self, texts):
            if self.reject and any('rejected content' in text for text in texts):
                raise RuntimeError('embedding API HTTP 400')
            return super().encode(texts)

    repo = Repository(tmp_path / 'projection-encoding-retry')
    project = repo.create_project('projection encoding retry')['id']
    encoder, native = FailingEncoder(), MemoryMilvus()
    adapter = MilvusProjectionAdapter(native, encoder=encoder)
    adapter.BATCH_SIZE = 2
    sync = ProjectionSync(repo.projections, {'milvus': adapter}, schema_version=3)
    generation = sync.rebuild(project, 'milvus')['index_version']
    for identity, text in [('a', 'one'), ('b', 'two'), ('c', 'rejected content'), ('d', 'four')]:
        repo.put_record(project, {'id': identity, 'kind': 'chunk', 'text': text})

    result = sync.drain_once(project, 'milvus')
    cursor = repo.projections.cursor(project, 'milvus')
    assert result.status == 'retry_wait'
    assert cursor['status'] == 'pending' and cursor['applied_seq'] == 2
    assert cursor['rebuild_state']['index_version'] == generation
    assert repo.projections.receipts.count(project, generation) == 2
    assert cursor['rebuild_state']['delivery_retry']['through'] == 4
    assert cursor['rebuild_state']['delivery_retry']['limit'] == 1
    encoder.reject = False
    with repo._transaction():
        repo._db.execute("""
            UPDATE projection_cursors SET rebuild_state=jsonb_set(
                rebuild_state, '{delivery_retry,retry_at}', to_jsonb(?::text))
            WHERE project_id=? AND target='milvus'
        """, ('2000-01-01T00:00:00Z', project))
    assert int(sync.drain_once(project, 'milvus')) == 1
    assert int(sync.drain_once(project, 'milvus')) == 1
    cursor = repo.projections.cursor(project, 'milvus')
    assert cursor['applied_seq'] == 4 and 'delivery_retry' not in cursor['rebuild_state']
    assert [row['record_id'] for row in native.writes] == ['a', 'b', 'c', 'd']


class RejectingEncoder(Encoder):
    def encode(self, texts):
        if any('rejected content' in text for text in texts):
            raise RuntimeError('embedding API HTTP 400; local encoding failed')
        return super().encode(texts)


@pytest.mark.parametrize('pending_same_record', [False, True])
def test_document_audit_only_waits_for_changes_to_its_records(tmp_path, pending_same_record):
    from knowledge_service.services.projection_audit import IndexChangedDuringAudit, reconcile_milvus_index

    repo = Repository(tmp_path / 'document-audit-scope')
    project = repo.create_project('document audit scope')['id']
    native = MemoryMilvus()
    adapter = MilvusProjectionAdapter(native, encoder=Encoder())
    sync = ProjectionSync(repo.projections, {'milvus': adapter}, schema_version=3)
    record = repo.put_record(project, {'id': 'target', 'kind': 'chunk', 'text': 'indexed'})
    generation = sync.rebuild(project, 'milvus')['index_version']
    if pending_same_record:
        repo.put_record(project, {'id': 'target', 'kind': 'chunk', 'text': 'pending'},
                        expected_version=record['version'])
    else:
        repo.put_record(project, {'id': 'other', 'kind': 'chunk', 'text': 'pending'})
    request = {'scope': 'document', 'record_ids': ['target']}
    if pending_same_record:
        with pytest.raises(IndexChangedDuringAudit):
            reconcile_milvus_index(repo, sync, project, request, lambda *_: None)
    else:
        result = reconcile_milvus_index(repo, sync, project, request, lambda *_: None)
        assert (result['generation'], result['checked_records'], result['difference_count']) == (generation, 1, 0)


@pytest.mark.parametrize('same_record', [False, True])
def test_document_audit_fences_changes_delivered_during_native_read(tmp_path, monkeypatch, same_record):
    from knowledge_service.services.projection_audit import IndexChangedDuringAudit, reconcile_milvus_index

    repo = Repository(tmp_path / 'document-audit-race')
    project = repo.create_project('document audit race')['id']
    native = MemoryMilvus()
    adapter = MilvusProjectionAdapter(native, encoder=Encoder())
    sync = ProjectionSync(repo.projections, {'milvus': adapter}, schema_version=3)
    record = repo.put_record(project, {'id': 'target', 'kind': 'chunk', 'text': 'indexed'})
    sync.rebuild(project, 'milvus')
    read = adapter.read_records

    def read_then_update(*args, **kwargs):
        native_rows = read(*args, **kwargs)
        if same_record:
            repo.put_record(project, {'id': 'target', 'kind': 'chunk', 'text': 'new'},
                            expected_version=record['version'])
        else:
            repo.put_record(project, {'id': 'other', 'kind': 'chunk', 'text': 'new'})
        sync.drain_once(project, 'milvus')
        return native_rows

    monkeypatch.setattr(adapter, 'read_records', read_then_update)
    request = {'scope': 'document', 'record_ids': ['target']}
    if same_record:
        with pytest.raises(IndexChangedDuringAudit):
            reconcile_milvus_index(repo, sync, project, request, lambda *_: None)
    else:
        assert reconcile_milvus_index(repo, sync, project, request, lambda *_: None)['difference_count'] == 0


def test_document_audit_retries_when_a_new_chunk_joins_its_selection(tmp_path, monkeypatch):
    from knowledge_service.services.projection_audit import IndexChangedDuringAudit, reconcile_milvus_index

    repo = Repository(tmp_path / 'document-audit-membership')
    project = repo.create_project('document audit membership')['id']
    adapter = MilvusProjectionAdapter(MemoryMilvus(), encoder=Encoder())
    sync = ProjectionSync(repo.projections, {'milvus': adapter}, schema_version=3)
    document = repo.put_record(project, {'kind': 'document', 'text': 'document'})
    repo.put_record(project, {'kind': 'chunk', 'text': 'first', 'source_id': document['id']})
    sync.rebuild(project, 'milvus')
    read = adapter.read_records

    def read_then_add(*args, **kwargs):
        native_rows = read(*args, **kwargs)
        repo.put_record(project, {'kind': 'chunk', 'text': 'second', 'source_id': document['id']})
        return native_rows

    monkeypatch.setattr(adapter, 'read_records', read_then_add)
    with pytest.raises(IndexChangedDuringAudit, match='范围在校验期间有变化'):
        reconcile_milvus_index(repo, sync, project, {'scope': 'document', 'identifier': document['id']},
                               lambda *_: None)


def test_document_repair_requires_complete_index_for_its_verification(tmp_path, monkeypatch):
    from knowledge_service.services import projection_audit

    repo = Repository(tmp_path / 'document-repair-fence')
    project = repo.create_project('document repair fence')['id']
    native = MemoryMilvus()
    adapter = MilvusProjectionAdapter(native, encoder=Encoder())
    sync = ProjectionSync(repo.projections, {'milvus': adapter}, schema_version=3)
    repo.put_record(project, {'id': 'target', 'kind': 'chunk', 'text': 'repair me'})
    sync.rebuild(project, 'milvus')
    native.rows.clear()

    def nudge(project_id):
        sync.drain_once(project_id, 'milvus')
        repo.put_record(project_id, {'id': 'other', 'kind': 'chunk', 'text': 'not delivered yet'})

    moments = iter((0, 0, 91))
    monkeypatch.setattr(projection_audit, 'monotonic', lambda: next(moments))
    monkeypatch.setattr(projection_audit, 'sleep', lambda _: None)
    request = {'scope': 'document', 'record_ids': ['target'], 'repair': True}
    result = projection_audit.reconcile_milvus_index(repo, sync, project, request, lambda *_: None, nudge=nudge)
    assert result['repair_pending'] is True


def test_single_failed_event_leaves_a_durable_gap_and_later_events_can_finish(tmp_path):
    from knowledge_service.services.api_workflows import ApplicationData
    from knowledge_service.services.projection_audit import reconcile_milvus_index

    repo = Repository(tmp_path / 'isolated-projection-event')
    project = repo.create_project('isolated projection event')['id']
    native = MemoryMilvus()
    adapter = MilvusProjectionAdapter(native, encoder=RejectingEncoder())
    sync = ProjectionSync(repo.projections, {'milvus': adapter}, schema_version=3)
    for identity in ('stable', 'bad'):
        repo.put_record(project, {'id': identity, 'kind': 'chunk', 'text': 'previous'})
    generation = sync.rebuild(project, 'milvus')['index_version']
    repo.put_record(project, {'id': 'bad', 'kind': 'chunk', 'text': 'rejected content'},
                    expected_version=1)
    repo.put_record(project, {'id': 'next', 'kind': 'chunk', 'text': 'healthy'})
    assert int(sync.drain_once(project, 'milvus', limit=1)) == 1  # old version tombstone
    sync.drain_once(project, 'milvus', limit=1)
    sync.drain_once(project, 'milvus')

    index = repo.projections.published_search_index(project, 3)
    assert index['index_version'] == generation and not index['index_pending']
    assert {row['record_id'] for row in native.rows.values()} == {'stable', 'next'}
    assert set(repo.projections.receipts.for_record_ids(project, generation, ['stable', 'bad', 'next'])) == {
        'stable', 'next'}
    status = ApplicationData(repo).projection_status(project, sync)
    assert status['searchable'] and status['encoding_failure_count'] == 1
    assert status['encoding_failures'][0]['record_id'] == 'bad'
    assert 'local encoding failed' in status['encoding_failures'][0]['error']
    audit = reconcile_milvus_index(repo, sync, project, {'scope': 'full'}, lambda *_: None)
    assert [row['record_id'] for row in audit['differences']] == ['bad']

    adapter._encoder = Encoder()
    repaired = reconcile_milvus_index(repo, sync, project,
        {'scope': 'full', 'record_ids': ['bad'], 'repair': True}, lambda *_: None,
        nudge=lambda project_id: sync.drain_once(project_id, 'milvus'))
    assert repaired['generation'] == generation and repaired['difference_count'] == 0
    assert repo.get_record(project, 'bad')['version'] == 2
    assert ApplicationData(repo).projection_status(project, sync)['encoding_failure_count'] == 0
    assert {row['record_id'] for row in native.rows.values()} == {'stable', 'bad', 'next'}


def test_rebuild_isolates_encoding_failures_in_snapshot_and_catchup(tmp_path, monkeypatch):
    repo = Repository(tmp_path / 'isolated-projection-build')
    project = repo.create_project('isolated projection build')['id']
    native = MemoryMilvus()
    adapter = MilvusProjectionAdapter(native, encoder=RejectingEncoder())
    sync = ProjectionSync(repo.projections, {'milvus': adapter}, schema_version=3)
    repo.put_record(project, {'id': 'bad-snapshot', 'kind': 'chunk', 'text': 'rejected content'})
    repo.put_record(project, {'id': 'healthy-snapshot', 'kind': 'chunk', 'text': 'healthy'})
    validate = adapter.validate

    def validate_with_new_delta(*args, **kwargs):
        repo.put_record(project, {'id': 'bad-delta', 'kind': 'chunk', 'text': 'rejected content'})
        repo.put_record(project, {'id': 'healthy-delta', 'kind': 'chunk', 'text': 'healthy'})
        return validate(*args, **kwargs)

    monkeypatch.setattr(adapter, 'validate', validate_with_new_delta)
    result = sync.rebuild(project, 'milvus')
    generation = result['index_version']
    assert result['ready'] and result['applied_seq'] == 4
    assert {row['record_id'] for row in native.rows.values()} == {'healthy-snapshot', 'healthy-delta'}
    assert repo.projections.receipts.count(project, generation) == 2
    assert {row['record_id'] for row in repo.projections.encoding_failures.summary(project, generation)[1]} == {
        'bad-snapshot', 'bad-delta'}


def test_failed_window_keeps_other_vectors_for_the_same_record(tmp_path):
    class WindowMilvus(MemoryMilvus):
        def upsert_rows(self, rows, *, project_id, index_version, catalog):
            for row in rows:
                self.rows[project_id, index_version, row['record_id'], row['vector_id']] = dict(row)

    repo = Repository(tmp_path / 'isolated-projection-window')
    project = repo.create_project('isolated projection window')['id']
    native = WindowMilvus()
    adapter = MilvusProjectionAdapter(native, encoder=RejectingEncoder())
    sync = ProjectionSync(repo.projections, {'milvus': adapter}, schema_version=3)
    repo.put_record(project, {'id': 'owner', 'kind': 'entity', 'type': 'Owner', 'text': 'owner'})
    generation = sync.rebuild(project, 'milvus')['index_version']
    value = 'A' * 6500 + 'rejected content'
    repo.put_record(project, {'id': 'attr', 'kind': 'attribute', 'type': 'description',
                              'subject_id': 'owner', 'datatype': 'http://www.w3.org/2001/XMLSchema#string',
                              'text': value, 'value': value})
    while repo.projections.cursor(project, 'milvus')['applied_seq'] < repo.projections.project_watermark(project):
        assert int(sync.drain_once(project, 'milvus', limit=1)) == 1

    windows = [row['window_index'] for row in native.rows.values() if row['record_id'] == 'attr']
    assert windows == [0]
    count, failures = repo.projections.encoding_failures.summary(project, generation)
    assert count == 1 and failures[0]['record_id'] == 'attr' and failures[0]['missing'] == 1
    assert len(repo.projections.receipts.vectors_for_records(project, generation, ['attr'])) == 1


def test_snapshot_resume_keeps_confirmed_rows_and_isolated_failures(tmp_path, monkeypatch):
    import knowledge_service.services.projection_runtime as runtime

    monkeypatch.setattr(runtime, 'UPSERT_BATCH_ROWS', 2)
    repo = Repository(tmp_path / 'isolated-projection-resume')
    project = repo.create_project('isolated projection resume')['id']
    native = MemoryMilvus()
    adapter = MilvusProjectionAdapter(native, encoder=RejectingEncoder())
    sync = ProjectionSync(repo.projections, {'milvus': adapter}, schema_version=3)
    for identity, text in [('a', 'healthy'), ('b', 'rejected content'), ('c', 'healthy')]:
        repo.put_record(project, {'id': identity, 'kind': 'chunk', 'text': text})
    upsert = native.upsert_rows
    stop_once = True

    def stop_after_first_page(rows, **kwargs):
        nonlocal stop_once
        if stop_once and rows[0]['record_id'] == 'c':
            stop_once = False
            raise OSError('interrupted before the second page')
        return upsert(rows, **kwargs)

    monkeypatch.setattr(native, 'upsert_rows', stop_after_first_page)
    with pytest.raises(OSError, match='second page'):
        sync.rebuild(project, 'milvus')
    interrupted = repo.projections.cursor(project, 'milvus')['rebuild_state']['index_version']
    resumed = sync.rebuild(project, 'milvus')
    assert resumed['index_version'] == interrupted
    assert [row['record_id'] for row in native.writes] == ['a', 'c']
    assert repo.projections.encoding_failures.summary(project, interrupted)[0] == 1


@pytest.mark.parametrize('worker_checks_expired_claim', [False, True])
def test_expired_snapshot_lease_resumes_after_process_exit(tmp_path, monkeypatch, worker_checks_expired_claim):
    import knowledge_service.services.projection_runtime as runtime

    class ProcessExited(BaseException):
        pass

    monkeypatch.setattr(runtime, 'UPSERT_BATCH_ROWS', 2)
    repo = Repository(tmp_path / 'expired-snapshot-restart')
    project = repo.create_project('expired snapshot restart')['id']
    native = MemoryMilvus()
    adapter = MilvusProjectionAdapter(native, encoder=Encoder())
    for identity in ('a', 'b', 'c'):
        repo.put_record(project, {'id': identity, 'kind': 'chunk', 'text': identity})
    upsert = native.upsert_rows

    def exit_before_receipt(rows, **kwargs):
        upsert(rows, **kwargs)
        if rows[0]['record_id'] == 'c':
            raise ProcessExited()

    monkeypatch.setattr(native, 'upsert_rows', exit_before_receipt)
    old = ProjectionSync(repo.projections, {'milvus': adapter}, schema_version=3)
    with pytest.raises(ProcessExited):
        old.rebuild(project, 'milvus')
    cursor = repo.projections.cursor(project, 'milvus')
    generation = cursor['rebuild_state']['index_version']
    assert cursor['claim_token'] and repo.projections.receipts.count(project, generation) == 2
    with repo._transaction():
        repo._db.execute("UPDATE projection_cursors SET claim_until='2000-01-01' "
                         "WHERE project_id=? AND target='milvus'", (project,))

    monkeypatch.setattr(native, 'upsert_rows', upsert)
    restarted = ProjectionSync(repo.projections, {'milvus': adapter}, schema_version=3)
    if worker_checks_expired_claim:
        restarted.drain_once(project, 'milvus')
    resumed = restarted.rebuild(project, 'milvus')
    assert resumed['index_version'] == generation
    assert resumed['indexed'] == 3
    assert [row['record_id'] for row in native.writes] == ['a', 'b', 'c', 'c']
