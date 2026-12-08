from threading import Event
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from knowledge_service.api.regulatory_comparison import install
from knowledge_service.repository.core import Repository
from knowledge_service.services.regulatory_comparison import RegulatoryComparison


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
    next_job = sync.store.state(project)['job']
    sync.run(project, next_job['payload'], lambda *args: None, next_job['id'])
    finish(next_job)
    assert sorted(calls[1:]) == sorted(['新增平台规则', '新增法规'])
    assert encoded == [('法规',), ('新增平台规则', '新增法规')]
    assert len(queue.listing(project, status='pending')['items']) == 3
    assert len(queue.listing(project, status='confirmed')['items']) == 1
    assert sync.schedule(project, manual=True) is None

    add('同期平台规则', 'platform_rule')
    saved_seq = repo.projections.project_watermark(project)
    old_version = chunks['新增平台规则']['version_id']
    add('新增平台规则', 'platform_rule', chunks['新增平台规则']['version'],
        text='新版平台规则', valid_from='2026-12-07')
    indexed()
    failed = sync.schedule(project)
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
