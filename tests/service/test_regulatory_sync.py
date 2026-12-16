from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from knowledge_service.api.regulatory_comparison import install
from knowledge_service.repository.core import Repository
from knowledge_service.repository.regulatory_comparison import RegulatoryComparisonStore
from knowledge_service.repository.regulatory_sync import RegulatorySyncStore
from knowledge_service.services.jobs import Jobs
from knowledge_service.services.regulatory_comparison import RegulatoryComparison
from knowledge_service.services.regulatory_sync import JOB_KIND, RegulatorySync


def test_mapping_retains_prefix_during_long_graph_write(monkeypatch):
    from contextlib import nullcontext
    from knowledge_service.services import regulatory_sync as module

    clock = [0.]
    monkeypatch.setattr(module, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(module, 'sleep', lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    saved, checkpoints, heartbeats = [], [], []
    sync = object.__new__(RegulatorySync)
    sync.repo = SimpleNamespace(unit_of_work=nullcontext)
    sync.store = SimpleNamespace(try_project_write=lambda project: clock[0] >= 110,
        advance=lambda *args, **kw: checkpoints.append(kw))
    sync.comparison = SimpleNamespace(store=SimpleNamespace(
        add_synchronized=lambda project, pairs, **kw: saved.append(pairs) or 1))
    assert sync._commit_prefix('p', 'j', ['candidate'], 45, heartbeats.append, expected=3) == 1
    assert saved == [['candidate']] and checkpoints == [{'expected': 3, 'count': 1}]
    assert heartbeats
    sync.store.try_project_write = lambda project: False
    with pytest.raises(RuntimeError, match='lock timeout'):
        sync._commit_prefix('p', 'j', ['other'], 45, heartbeats.append, expected=4)
    assert len(checkpoints) == len(saved) == 1


@pytest.mark.parametrize('outcome', ['completed', 'failed', 'cancelled'])
def test_durable_regulatory_sync_queues_next_page_after_success(tmp_path, outcome):
    repo = Repository(tmp_path / 'regulatory-sync-next-page')
    project = repo.create_project('法规同步')['id']
    sync = RegulatorySync(SimpleNamespace(repository=repo))
    repo.put_record(project, {'id': 'initial-doc', 'kind': 'document', 'text': '本轮资料'})
    watermark = repo.projections.project_watermark(project)
    repo._db.execute("""INSERT INTO projection_cursors
        (project_id,target,schema_version,applied_seq,status,active_destination)
        VALUES (?,'milvus',1,?,'ready','test')""", (project, watermark))
    first = sync.schedule(project, manual=True)

    repo.put_record(project, {'id': 'new-doc', 'kind': 'document', 'text': '新资料'})
    later_watermark = repo.projections.project_watermark(project)
    repo._db.execute("""UPDATE projection_cursors SET applied_seq=?
        WHERE project_id=? AND target='milvus'""", (later_watermark, project))

    def process_page(payload, project_id, progress, task_id):
        if task_id == first['id']:
            if outcome == 'failed':
                raise RuntimeError('本批检索失败')
            if outcome == 'cancelled':
                jobs.control(task_id, 'cancel')
                return {}
            sync.store.advance(project_id, task_id, expected='', next_position='page-one',
                               baseline=True)
        else:
            sync.store.advance(project_id, task_id, expected='page-one', next_position='page-one',
                               baseline=True, end=True)
        return {'checked_chunks': 0}

    jobs = Jobs(repo, handlers={JOB_KIND: process_page}, workers=1)
    jobs.completion_handlers = {JOB_KIND: sync.schedule}
    try:
        jobs._run_durable(repo.claim_task('job', jobs.owner, task_id=first['id']))
        assert repo.get_artifact('job', first['id'])['status'] == outcome
        current = sync.store.state(project)['job']
        if outcome != 'completed':
            assert current['id'] == first['id']
            assert sync.schedule(project) is None
            return

        assert current['id'] != first['id']
        assert current['status'] == 'queued'
        assert current['payload']['watermark'] == watermark
        assert sync.schedule(project, completed_job_id=first['id']) is None

        jobs._run_durable(repo.claim_task('job', jobs.owner, task_id=current['id']))
        assert sync.store.state(project)['job']['id'] == current['id']
        assert sync.status(project)['status'] == 'awaiting_request'
        sync.schedule_delivered()
        assert sync.store.state(project)['job']['id'] == current['id']
        assert sync.schedule(project, manual=True)['payload']['watermark'] == later_watermark
    finally:
        jobs.close()


def test_manual_request_waits_for_its_original_index_watermark(tmp_path, monkeypatch):
    repo = Repository(tmp_path / 'regulatory-sync-manual-watermark')
    project = repo.create_project('法规同步')['id']
    monkeypatch.setattr('knowledge_service.services.regulatory_comparison.controls', lambda text: {'control'})
    searched = []

    def search(project, request, **options):
        searched.append(request['query'])
        return {'hits': [], 'complete': False, 'incomplete_reason': 'index_catching_up',
                'index_coverage': {'applied_seq': requested}}

    sync = RegulatorySync(SimpleNamespace(repository=repo, search=search,
                                          embedding_for=lambda *a, **k: None))
    metadata = {'status': 'ready', 'material_category': 'regulatory'}
    repo.put_record(project, {'id': 'law', 'kind': 'document', 'text': '法规', 'metadata': metadata})
    repo.put_record(project, {'id': 'first', 'kind': 'chunk', 'source_id': 'law',
                              'text': '第一条', 'metadata': metadata})
    requested = repo.projections.project_watermark(project)
    assert sync.schedule(project, manual=True) is None
    assert sync.status(project)['status'] == 'waiting_index'

    repo.put_record(project, {'id': 'later', 'kind': 'chunk', 'source_id': 'law',
                              'text': '第二条', 'metadata': metadata})
    repo._db.execute("""INSERT INTO projection_cursors
        (project_id,target,schema_version,applied_seq,status,active_destination)
        VALUES (?,'milvus',1,?,'ready','test')""", (project, requested))
    sync.schedule_delivered()
    job = sync.store.state(project)['job']
    assert job['payload']['watermark'] == requested
    result = sync.run(project, job['payload'], lambda *args: None, job['id'])
    assert result['checked_chunks'] == 1
    assert set(searched) == {'第一条'}


def test_delivered_mapping_continues_during_later_incremental_delivery(tmp_path):
    from knowledge_service.domain.search_projection import PROJECTION_SCHEMA_VERSIONS

    repo = Repository(tmp_path / 'regulatory-incremental')
    project = repo.create_project('法规同步')['id']
    sync = RegulatorySync(SimpleNamespace(repository=repo))
    repo.put_record(project, {'id': 'law', 'kind': 'document', 'text': '法规'})
    requested = repo.projections.project_watermark(project)
    assert sync.schedule(project, manual=True) is None
    repo.put_record(project, {'id': 'later', 'kind': 'document', 'text': '后续操作'})
    repo._db.execute("""INSERT INTO projection_cursors
        (project_id,target,schema_version,applied_seq,status,active_destination,
         rebuild_state,claim_token,claim_until,claimed_from_seq,claimed_to_seq)
        VALUES (?,'milvus',?,?,'applying','test','{"phase":"ready","index_version":21}',
                'owner',now()-interval '1 minute',?,?)""",
        (project, PROJECTION_SCHEMA_VERSIONS['milvus'], requested, requested + 1, requested + 1))
    sync.schedule_delivered()
    assert sync.status(project)['status'] == 'waiting_index'
    repo._db.execute("""UPDATE projection_cursors SET claim_until=now()+interval '5 minutes',
                        applied_seq=? WHERE project_id=?""", (requested - 1, project))
    sync.schedule_delivered()
    assert sync.status(project)['status'] == 'waiting_index'
    repo._db.execute('UPDATE projection_cursors SET applied_seq=? WHERE project_id=?', (requested, project))
    sync.schedule_delivered()
    job = sync.store.state(project)['job']
    assert job and job['payload'] == {'watermark': requested}


def test_sync_inserts_candidates_without_changing_manual_mapping_history(tmp_path):
    repo = Repository(tmp_path / 'regulatory-sync-manual-history')
    project = repo.create_project('法规同步')['id']
    store = RegulatoryComparisonStore(repo)

    def add(name, category):
        metadata = {'status': 'ready', 'material_category': category}
        repo.put_record(project, {'id': name, 'kind': 'document', 'text': name, 'metadata': metadata})
        return repo.put_record(project, {'id': name + '-chunk', 'kind': 'chunk', 'source_id': name,
                                         'text': name, 'metadata': metadata})

    law = add('法规', 'regulatory')
    original = add('原关联', 'platform_rule')
    replacement = add('已更正关联', 'platform_rule')
    candidate = add('本轮候选', 'platform_rule')
    assert store.link(project, law, original, '', '手工确认', 'operator')
    original_id = store.listing(project, status='confirmed')[0]['id']
    assert store.replace(project, original_id, law, replacement, '', '已人工更正', 'operator')
    reviewed = {row['id']: row for row in store.listing(project)}

    watermark = repo.projections.project_watermark(project)
    later = add('下轮新增', 'platform_rule')
    pairs = [(law, rule, '') for rule in (original, replacement, candidate, later)]
    assert store.add_synchronized(project, pairs, watermark=watermark) == 1
    results = {row['id']: row for row in store.listing(project)}
    assert {row_id: results[row_id] for row_id in reviewed} == reviewed
    pending, = store.listing(project, status='pending')
    assert pending['rule_chunk_version'] == candidate['version_id']


def test_sync_change_page_can_read_while_another_project_owns_the_writer(tmp_path):
    repo = Repository(tmp_path / 'regulatory-sync-reader')
    project = repo.create_project('法规')['id']
    other = repo.create_project('其他项目')['id']
    repo.put_record(project, {'id': 'source', 'kind': 'document', 'text': '法规',
                              'metadata': {'status': 'ready'}})
    chunk = repo.put_record(project, {'id': 'chunk', 'kind': 'chunk', 'text': '条款',
                                      'source_id': 'source',
                                      'metadata': {'material_category': 'regulatory'}})
    watermark = repo.projections.project_watermark(project)

    with ThreadPoolExecutor(max_workers=1) as workers:
        with repo.unit_of_work():
            repo.rename_project(other, '更新中的项目')
            page = workers.submit(RegulatorySyncStore(repo).changes, project, 0, watermark, 1)
            rows = page.result(timeout=3)

    assert [(row['version_id'], row['side']) for row in rows] == [(chunk['version_id'], 'regulation')]


def test_project_sync_checkpoints_and_matches_updates_from_both_sides(tmp_path, monkeypatch):
    from knowledge_service.services.regulatory_sync import RegulatorySync

    monkeypatch.setattr('knowledge_service.services.regulatory_comparison.controls', lambda text: {'control'})
    monkeypatch.setattr('knowledge_service.services.regulatory_comparison.match_basis', lambda law, rule: 1)
    repo = Repository(tmp_path / 'regulatory-sync')
    project = repo.create_project('法规同步')['id']
    chunks = {}
    calls = []
    encoded = []
    received_vectors = []
    fail_batch = False

    def add(name, category, previous=None, *, text=None, valid_from=None):
        metadata = {'status': 'ready', 'material_category': category, 'title': name}
        if previous is None:
            repo.put_record(project, {'id': name, 'kind': 'document', 'text': name, 'metadata': metadata})
        chunks[name] = repo.put_record(project, {'id': name + '-chunk', 'kind': 'chunk',
            'source_id': name, 'text': text or name, 'metadata': metadata, 'valid_from': valid_from},
            expected_version=previous)

    def indexed():
        seq = repo.projections.project_watermark(project)
        repo._db.execute("""INSERT INTO projection_cursors(project_id,target,schema_version,applied_seq,status,active_destination)
            VALUES (?,'milvus',1,?,'ready','test') ON CONFLICT (project_id,target)
            DO UPDATE SET applied_seq=EXCLUDED.applied_seq""", (project, seq))
        return seq

    def encode(texts):
        encoded.append(tuple(texts))
        if fail_batch:
            raise RuntimeError('batch unavailable')
        return [[len(text)] for text in texts]

    def search(p, request, *, include_presentation, query_embedding=None, native_batch=None):
        assert p == project
        assert not include_presentation
        assert native_batch is not None
        calls.append(request['query'])
        received_vectors.append((request['query'], query_embedding))
        if request['query'] == '法规':
            assert request['filters'] == {'and': [{'and': [{'field': 'source_id', 'op': 'ne', 'value': '法规'}]}]}
        if request['query'] == '新版平台规则':
            assert request['filters']['and'][1]['or'][0] == {
                'field': 'valid_until', 'op': 'gt', 'value': '2026-12-07T00:00:00.000000Z',
            }
        return {'hits': list(chunks.values()), 'complete': request['query'] != '新版平台规则' or succeed}

    def finish(job):
        repo.save_artifact('job', {**job, 'status': 'completed'})

    add('法规', 'regulatory')
    add('存量规则', 'platform_rule')
    encoder = SimpleNamespace(identity='same-model', semantic=True, encode=encode)
    service = SimpleNamespace(repository=repo, search=search, embedding_for=lambda *args, **kwargs: encoder)
    sync = RegulatorySync(service)
    app = FastAPI()
    install(app, service)
    endpoint = f'/api/projects/{project}/regulatory-comparison/sync'
    client = TestClient(app)
    assert client.get(endpoint).json() == {'status': 'not_started'}
    started = client.post(endpoint, json={})
    assert started.status_code == 202 and started.json()['status'] == 'waiting_index'
    indexed()
    sync.schedule_delivered()
    first = sync.store.state(project)['job']
    assert first['id'] == sync.schedule(project, manual=True)['id']
    sync.run(project, first['payload'], lambda *args: None, first['id'])
    finish(first)
    assert calls == ['法规']
    assert received_vectors == [('法规', None)]
    queue = RegulatoryComparison(service)
    pair, = queue.listing(project, status='pending')['items']
    queue.decide(project, pair['id'], 'confirmed', '', 'operator')

    add('新增平台规则', 'platform_rule')
    add('新增法规', 'regulatory')
    indexed()
    sync.schedule_delivered()
    assert sync.store.state(project)['job']['id'] == first['id']
    next_job = sync.schedule(project, manual=True)
    updates = []
    attempts = []
    original_lock = sync.store.try_project_write
    def contend(project_id):
        attempts.append(project_id)
        return len(attempts) > 1 and original_lock(project_id)
    monkeypatch.setattr(sync.store, 'try_project_write', contend)
    advance = sync.store.advance
    def observed(*args, **kwargs):
        if not kwargs.get('end'):
            updates.append(kwargs.get('checked', 1))
        return advance(*args, **kwargs)
    monkeypatch.setattr(sync.store, 'advance', observed)
    sync.run(project, next_job['payload'], lambda *args: None, next_job['id'])
    assert updates == [2]
    assert attempts == [project, project]
    monkeypatch.setattr(sync.store, 'try_project_write', original_lock)
    assert sync.status(project)['checked_chunks'] == 3
    finish(next_job)
    assert sorted(calls[1:]) == sorted(['新增平台规则', '新增法规'])
    # Qualified keyword evidence already determined the same candidates.
    assert encoded == []
    assert len(queue.listing(project, status='pending')['items']) == 3
    assert len(queue.listing(project, status='confirmed')['items']) == 1
    assert sync.schedule(project, manual=True) is None

    add('同期平台规则', 'platform_rule')
    saved_seq = repo.projections.project_watermark(project)
    old_version = chunks['新增平台规则']['version_id']
    add('新增平台规则', 'platform_rule', chunks['新增平台规则']['version'],
        text='新版平台规则', valid_from='2026-12-07')
    indexed()
    failed = sync.schedule(project, manual=True)
    succeed = False
    fail_batch = True
    with pytest.raises(RuntimeError, match='检索尚未完成'):
        sync.run(project, failed['payload'], lambda *args: None, failed['id'])
    repo.save_artifact('job', {**failed, 'status': 'failed'})
    assert sync.status(project)['processed_seq'] == saved_seq
    assert sorted(calls[-2:]) == sorted(['同期平台规则', '新版平台规则'])
    assert all(vector is None for _, vector in received_vectors[-2:])
    assert all(row['rule_chunk_version'] != old_version for row in queue.listing(project, status='pending')['items'])
    assert sync.schedule(project) is None
    succeed = True
    fail_batch = False
    retry = sync.schedule(project, manual=True)
    sync.run(project, retry['payload'], lambda *args: None, retry['id'])
    finish(retry)
    assert calls[-1] == '新版平台规则'
    assert any(row['rule_chunk_version'] == chunks['新增平台规则']['version_id']
               for row in queue.listing(project, status='pending')['items'])
    assert sync.status(project)['status'] == 'synced'


def test_regulatory_batch_keeps_version_and_parent_checks_with_partial_directory(tmp_path):
    repo = Repository(tmp_path / 'regulatory-directory')
    project = repo.create_project('法规同步')['id']
    sync = RegulatorySync(SimpleNamespace(repository=repo))
    versions = []
    for name, status in [('甲', 'ready'), ('乙', 'failed')]:
        meta = {'status': status, 'material_category': 'regulatory'}
        doc = repo.put_record(project, {'id': name, 'kind': 'document', 'text': name, 'metadata': meta})
        chunk = repo.put_record(project, {'id': name + '条文', 'kind': 'chunk', 'source_id': name,
                                         'text': '第一条', 'metadata': meta})
        versions.append({'side': 'regulation', 'version_id': chunk['version_id']})
    repo._db.execute('DELETE FROM source_directory_fields WHERE project_id=? AND version_id=?',
                     (project, doc['version_id']))
    store = sync.comparison.store
    assert set(store.regulatory_document_ids(project)) == {'甲', '乙'}
    assert store.regulatory_document_ids(project, limit=1) is None
    rows = versions + [dict(versions[0], side='rule'), dict(versions[0], version_id='missing'), versions[0]]
    anchors = sync.comparison.synchronized_anchors(project, rows)
    assert [a and a['source_id'] for a in anchors] == ['甲', None, None, None, '甲']
    repo.put_record(project, {'id': '甲条文', 'kind': 'chunk', 'source_id': '甲',
                              'text': '新版', 'metadata': {'material_category': 'regulatory'}}, expected_version=1)
    assert sync.comparison.synchronized_anchors(project, rows) == [None] * len(rows)


def test_parallel_search_commits_only_through_the_first_failed_fragment(tmp_path, monkeypatch):
    from knowledge_service.services.regulatory_sync import RegulatorySync

    monkeypatch.setattr('knowledge_service.services.regulatory_comparison.controls', lambda text: {'control'})
    monkeypatch.setattr('knowledge_service.services.regulatory_comparison.match_basis', lambda law, rule: 1)
    repo = Repository(tmp_path / 'parallel-regulatory-sync')
    project = repo.create_project('并行法规同步')['id']
    for name, category in [('法规甲', 'regulatory'), ('法规乙', 'regulatory'),
                           ('法规丙', 'regulatory'), ('平台规则', 'platform_rule')]:
        metadata = {'status': 'ready', 'material_category': category}
        repo.put_record(project, {'id': name, 'kind': 'document', 'text': name, 'metadata': metadata})
        chunk = repo.put_record(project, {'id': name + '-chunk', 'kind': 'chunk',
            'source_id': name, 'text': name, 'metadata': metadata})
        if category == 'platform_rule':
            rule = chunk

    repo._db.execute("""INSERT INTO projection_cursors
        (project_id,target,schema_version,applied_seq,status,active_destination)
        VALUES (?,'milvus',1,?,'ready','test')""", (project, repo.projections.project_watermark(project)))
    peer_searched = Event()

    def search(_, request, **options):
        query = request['query']
        if query == first['text']:
            assert peer_searched.wait(3), '下一片段应在第一个片段检索完成前启动'
        elif query == failed['text']:
            peer_searched.set()
            return {'hits': [], 'complete': False}
        return {'hits': [rule], 'complete': True}

    service = SimpleNamespace(repository=repo, search=search, embedding_for=lambda *args, **kwargs: None)
    sync = RegulatorySync(service)
    job = sync.schedule(project, manual=True)
    first, failed, _ = [sync.comparison._chunk(project, row['version_id'], 'regulation')
                        for row in sync.store.baseline(project, '', 64)]

    with pytest.raises(RuntimeError, match='检索尚未完成'):
        sync.run(project, job['payload'], lambda *args: None, job['id'])

    state = sync.store.state(project)
    assert state['baseline_after'] == first['version_id']
    assert state['checked_chunks'] == state['created_candidates'] == 1
    pair, = sync.comparison.listing(project, status='pending')['items']
    assert pair['regulation_chunk_version'] == first['version_id']
