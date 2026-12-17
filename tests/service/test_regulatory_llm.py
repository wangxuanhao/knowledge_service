from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from knowledge_service.api.regulatory_comparison import install
from knowledge_service.repository.core import Repository
from knowledge_service.services.job_handlers import job_handlers
from knowledge_service.services.regulatory_comparison import RegulatoryComparison
from knowledge_service.services.regulatory_sync import RegulatorySync


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    repo = Repository(tmp_path / 'incremental-review')
    project = repo.create_project('增量试验')['id']
    monkeypatch.setattr('knowledge_service.services.regulatory_comparison.controls', lambda text: {'duty'})
    monkeypatch.setattr('knowledge_service.services.regulatory_comparison.match_basis', lambda *a: 1)
    chunks = {}

    def add(name, category='platform_rule'):
        meta = dict(status='ready', material_category=category, title=name)
        repo.put_record(project, dict(id=name, text=name, kind='document', metadata=meta))
        chunks[name] = repo.put_record(project, dict(
            id=name + '-part', kind='chunk', metadata=meta, source_id=name, text=name + '应当开具纸质或者电子发票'))

    def index():
        seq = repo.projections.project_watermark(project)
        repo._db.execute("""INSERT INTO projection_cursors(project_id,target,schema_version,applied_seq,status,active_destination)
            VALUES (?,'milvus',1,?,'ready','test') ON CONFLICT (project_id,target)
            DO UPDATE SET applied_seq=EXCLUDED.applied_seq""", (project, seq))

    service = SimpleNamespace(repository=repo, search=lambda *a, **kw: {'hits': list(chunks.values())},
                              embedding_for=lambda *a, **kw: None)
    sync = RegulatorySync(service)
    app = FastAPI()
    app.state.jobs = SimpleNamespace(start=lambda: None)
    install(app, service)
    client = TestClient(app)
    endpoint = f'/api/projects/{project}/regulatory-comparison'
    listing = RegulatoryComparison(service)

    def discover(enabled=True):
        body = {'llm_review': True} if enabled else {}
        result = client.post(endpoint + '/sync', json=body)
        assert result.status_code == 202
        return result.json()

    def jobs():
        return [r for r in repo.list_artifacts('job', project) if r['kind'] == 'regulatory_llm_review']

    def run():
        job = sync.store.state(project)['job']
        sync.run(project, job['payload'], lambda *a: None, job['id'])
        repo.save_artifact('job', {**job, 'status': 'completed'})

    def pending():
        return listing.listing(project, status='pending')['items']

    add('法规', 'regulatory')
    add('旧规则')
    index()
    discover()
    run()
    assert len(pending()) == 1 and not jobs()
    return SimpleNamespace(**locals())


def test_request_is_frozen_when_waiting_and_only_new_inserts_are_enqueued(scenario):
    s = scenario
    assert s.client.post(s.endpoint + '/sync', json={'llm_review': 'true'}).status_code == 422
    assert s.client.post(s.endpoint + '/sync').status_code == 202
    assert not s.jobs()
    s.add('新规则')
    assert s.discover()['llm_review_enabled']
    assert s.discover(False)['llm_review_enabled']
    s.index()
    s.sync.schedule_delivered()
    s.run()
    job, = s.jobs()
    rows = {r['rule_document_id']: r for r in s.pending()}
    assert job['payload']['ids'] == [rows['新规则']['id']]
    assert 'llm_review' not in rows['旧规则']
    assert rows['新规则']['llm_review'] == {'status': 'queued'}
    assert s.sync.schedule(s.project, manual=True, llm_review=True) is None
    s.add('默认关闭')
    s.index()
    assert not s.discover(False)['llm_review_enabled']
    s.run()
    assert len(s.jobs()) == 1
    assert 'llm_review' not in next(r for r in s.pending() if r['rule_document_id'] == '默认关闭')


def test_checkpoint_and_review_assignment_roll_back_together(scenario, monkeypatch):
    s = scenario
    s.add('新规则')
    s.index()
    s.discover()
    original = s.sync.store.advance

    def fail(*args, **kwargs):
        original(*args, **kwargs)
        raise ValueError('checkpoint failed')

    monkeypatch.setattr(s.sync.store, 'advance', fail)
    with pytest.raises(ValueError, match='checkpoint failed'):
        s.run()
    assert not s.jobs() and len(s.pending()) == 1
    monkeypatch.setattr(s.sync.store, 'advance', original)
    s.run()
    assert len(s.jobs()) == 1


def review(s, monkeypatch, send):
    from knowledge_service.services import regulatory_llm as module
    monkeypatch.setattr(module, 'review_batch', send)
    monkeypatch.setattr(module, 'pin_project_llm', lambda *a: SimpleNamespace(model='example', configured=True))
    s.service.llm_models = SimpleNamespace()
    job, = s.jobs()
    if job['status'] == 'queued':
        job = s.repo.claim_task('job', 'test-owner', task_id=job['id'])
    return job_handlers(s.service, None)[job['kind']](job['payload'], s.project, lambda *args: None, job['id'])


def suggestion(r):
    return dict(verdict='partial', reason='双方都要求开具发票', law_quote=r['law_text'], rule_quote=r['rule_text'])


def test_registered_worker_saves_only_suggestions(scenario, monkeypatch):
    from knowledge_service.services.jobs import Jobs
    from knowledge_service.services import regulatory_llm

    s = scenario
    s.add('新规则')
    s.index()
    s.discover()
    s.run()
    job, = s.jobs()
    pins = []

    def pin(task_id, *, project_id):
        pins.append((task_id, project_id))
        return SimpleNamespace(configured=True, model='test-model')

    from contextlib import nullcontext
    s.service.llm_models = SimpleNamespace(pin=pin, catalog=SimpleNamespace(using=lambda config: nullcontext()))
    monkeypatch.setattr(regulatory_llm, 'review_batch', lambda config, items: {i['id']: suggestion(i) for i in items})
    worker = Jobs(s.repo, handlers=job_handlers(s.service, None))
    try:
        worker._run_durable(s.repo.claim_task('job', worker.owner, task_id=job['id']))
    finally:
        worker.close()
    assert pins == [('job:' + job['id'], s.project)]
    stored = s.repo.get_artifact('job', job['id'])
    assert stored['status'] == 'completed' and stored['result']['reviewed'] == 1
    rows = {r['rule_document_id']: r for r in s.pending()}
    assert rows['新规则']['llm_review']['model'] == 'test-model'
    assert 'llm_review' not in rows['旧规则']


def test_review_is_advisory_batched_and_resumable(scenario, monkeypatch):
    s = scenario
    for i in range(5):
        s.add('新增' + str(i))
    s.index()
    s.discover()
    s.run()
    calls = []

    def send(config, items):
        assert not s.repo._db.in_transaction
        calls.append(len(items))
        if len(calls) == 2:
            raise KeyboardInterrupt
        return {r['id']: suggestion(r) for r in items}

    with pytest.raises(KeyboardInterrupt):
        review(s, monkeypatch, send)
    assert sum(r.get('llm_review', {}).get('status') == 'completed' for r in s.pending()) == 4
    review(s, monkeypatch, send)
    review(s, monkeypatch, send)
    assert calls == [4, 1, 1]
    hints = [r['llm_review'] for r in s.pending() if 'llm_review' in r]
    assert len(hints) == 5 and all(h['verdict'] == 'partial' and h['model'] == 'example' for h in hints)
    assert all(not r['reason'] and not r['reviewed_by'] for r in s.pending())
    assert s.listing.listing(s.project, document='新增0')['items'] == []


@pytest.mark.parametrize('race', ['decide', 'replace', 'unready', 'scope'])
def test_recheck_after_model_and_before_retry(scenario, monkeypatch, race):
    s = scenario
    s.add('新规则')
    s.index()
    s.discover()
    s.run()
    calls = []

    def send(config, items):
        r, = items
        calls.append(r['id'])
        if race == 'decide':
            s.listing.decide(s.project, r['id'], 'rejected', '人工核查', 'reviewer')
        elif race == 'scope':
            s.repo.save_artifact('regulatory_comparison_scope_review', {
                'id': 'comparison-scope-review:' + s.project + ':' + r['id'],
                'project_id': s.project, 'status': 'needs_review'})
        elif race == 'replace':
            old = s.chunks['新规则']
            s.repo.put_record(s.project, dict(id=old['id'], source_id='新规则', kind='chunk',
                text='换版', metadata=old['metadata']), expected_version=old['version'])
        else:
            old = s.repo.get_record(s.project, '新规则')
            s.repo.put_record(s.project, dict(id='新规则', kind='document', text='回退',
                metadata={**old['metadata'], 'status': 'processing'}), expected_version=old['version'])
        return {r['id']: suggestion(r)}

    review(s, monkeypatch, send)
    review(s, monkeypatch, send)
    assert len(calls) == 1
    assert not any('llm_review' in r for r in s.pending())
    if race == 'decide':
        row, = s.listing.listing(s.project, status='rejected')['items']
        assert row['reason'] == '人工核查' and 'llm_review' not in row


def test_partial_model_failure_retries_only_missing_and_never_decides(scenario, monkeypatch):
    s = scenario
    s.add('增量甲')
    s.add('增量乙')
    s.index()
    s.discover()
    s.run()
    calls = []

    def send(config, items):
        calls.append([r['id'] for r in items])
        if len(calls) == 1:
            return {items[0]['id']: suggestion(items[0])}
        raise RuntimeError('secret from transport')

    review(s, monkeypatch, send)
    assert calls[1:] == [calls[0][1:]]
    hints = [r['llm_review'] for r in s.pending() if 'llm_review' in r]
    assert sorted(x['status'] for x in hints) == ['completed', 'unavailable']
    assert 'secret' not in str(hints)
    assert len(s.pending()) == 3


def test_slow_reviews_leave_capacity_for_discovery(scenario):
    s = scenario
    for name in ('甲', '乙'):
        s.add(name)
        s.index()
        s.discover()
        s.run()
    first, second = s.jobs()
    assert s.repo.claim_task('job', 'worker1', task_id=first['id'])
    assert s.repo.claim_task('job', 'worker2', task_id=second['id']) is None
    s.add('丙')
    s.index()
    s.discover()
    job = s.sync.store.state(s.project)['job']
    assert s.repo.claim_task('job', 'worker2', task_id=job['id'])
    s.repo.control_task('job', first['id'], 'cancel')
    assert s.repo.claim_task('job', 'worker2', task_id=second['id'])


def test_cancelled_job_cannot_publish_after_model_returns(scenario, monkeypatch):
    s = scenario
    s.add('增量候选')
    s.index()
    s.discover()
    s.run()

    def send(config, items):
        job, = s.jobs()
        s.repo.control_task('job', job['id'], 'cancel')
        return {r['id']: suggestion(r) for r in items}

    review(s, monkeypatch, send)
    hint, = [r['llm_review'] for r in s.pending() if 'llm_review' in r]
    assert hint == {'status': 'unavailable'}


def test_failed_sync_retry_keeps_original_choice_and_existing_decisions(scenario):
    s = scenario
    old, = s.pending()
    s.listing.decide(s.project, old['id'], 'rejected', '人工驳回', 'operator')
    s.add('新增规则')
    s.index()
    s.discover()
    original = s.sync.store.state(s.project)['job']
    s.repo.save_artifact('job', {**original, 'status': 'failed'})
    assert s.discover(False)['llm_review_enabled']
    s.run()
    assert len(s.jobs()) == 1
    assert s.jobs()[0]['payload']['ids'] == [s.pending()[0]['id']]
    rejected, = s.listing.listing(s.project, status='rejected')['items']
    assert rejected['reason'] == '人工驳回' and rejected['reviewed_by'] == 'operator'
