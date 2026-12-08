"""A thousand durable items stay bounded at the API and worker boundaries."""
import hashlib
from concurrent.futures import Future
import threading
import time

from fastapi.testclient import TestClient
from knowledge_service.api import create_app
from knowledge_service.integrations.embeddings import HashingEncoder
from knowledge_service.models import IngestBatchSettings


def test_small_batches_share_next_free_slots_with_older_bulk_work(tmp_path, monkeypatch):
    from knowledge_service.services.ingest_batch_runner import IngestBatchRunner

    app = create_app(tmp_path / 'fair-scheduling', encoder=HashingEncoder())
    service = app.state.service
    store = service.data.ingest_batches

    def start_batch(name, size):
        project = service.data.create_project(name)['id']
        batch = store.create_batch(project, {'extraction_mode': 'documents'})
        for index in range(size):
            store.add_item(project, batch['id'], f'{index}.md', b'rule', 'hash', str(index), 20, 1000)
        store.set_concurrency(batch['id'], 2)
        store.transition(project, batch['id'], 'start')
        return batch['id']

    bulk = start_batch('Bulk', 9)
    runner = IngestBatchRunner(service, store, service.data.ingest_checkpoints,
                              app.state.source_documents, document_limit=2)
    claimed = []

    def submit(fn, item, settings):
        future = Future()
        claimed.append((item, future))
        return future

    def finish(index):
        item, future = claimed[index]
        assert store.finish(item['id'], runner.owner, item['lease_token'], 'succeeded')
        future.set_result(None)

    monkeypatch.setattr(runner.pool, 'submit', submit)
    try:
        runner.run_once()
        assert [item['batch_id'] for item, _ in claimed] == [bulk, bulk]
        first_small = start_batch('Interactive one', 2)
        second_small = start_batch('Interactive two', 1)
        runner.run_once()
        assert len(claimed) == 2
        finish(0)
        runner.run_once()
        assert claimed[2][0]['batch_id'] == first_small
        finish(1)
        runner.run_once()
        assert claimed[3][0]['batch_id'] == bulk
        finish(2)
        runner.run_once()
        assert claimed[4][0]['batch_id'] == first_small
        finish(3)
        runner.run_once()
        assert claimed[5][0]['batch_id'] == bulk
        finish(4)
        runner.run_once()
        assert claimed[6][0]['batch_id'] == second_small
    finally:
        for _, future in claimed:
            if not future.done():
                future.cancel()
        runner.close()
        service.data.close()


def test_thousand_items_are_paged_and_idempotent(tmp_path):
    app = create_app(tmp_path / 'capacity', encoder=HashingEncoder())
    with TestClient(app) as client:
        project = client.post('/api/projects', json={'name': 'capacity'}).json()['id']
        batch = client.post(f'/api/projects/{project}/ingest-batches', json={
            'settings': {'extraction_mode': 'documents', 'requested_concurrency': 8}}).json()
        store = app.state.service.data.ingest_batches
        content = b'# Capacity\n\nDeterministic rule.'
        digest = hashlib.sha256(content).hexdigest()
        for i in range(1000):
            store.add_item(project, batch['id'], f'{i:04}.md', content, digest,
                           f'key-{i}', 1000, 1_000_000_000)
        repeated = store.add_item(project, batch['id'], '0000.md', content, digest,
                                  'key-0', 1000, 1_000_000_000)
        assert repeated['id']
        base = f'/api/projects/{project}/ingest-batches/{batch["id"]}'
        summary = client.get(base).json()
        assert sum(summary['counts'].values()) == 1000
        identifiers = set()
        cursor = ''
        for _ in range(20):
            response = client.get(base + '/items?limit=50' + (f'&cursor={cursor}' if cursor else ''))
            assert response.status_code == 200, response.text
            page = response.json()
            assert len(page['items']) == 50
            assert len(response.content) < 100_000
            assert all('content' not in item for item in page['items'])
            identifiers.update(item['id'] for item in page['items'])
            cursor = page['next_cursor']
        assert len(identifiers) == 1000 and cursor is None
        too_many = client.post(base + '/files', files={'file': ('extra.md', content)},
                               headers={'Idempotency-Key': 'extra'})
        assert too_many.status_code == 422


def test_model_extraction_shares_slots_across_revisions_without_blocking_other_models(tmp_path, monkeypatch):
    from dataclasses import replace
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    from knowledge_service.core.llm_config import LLMConfig, bound_llm

    monkeypatch.setenv('KNOWLEDGE_LLM_CONCURRENCY', '2')
    service = create_app(tmp_path / 'model-bound', encoder=HashingEncoder()).state.service
    model = LLMConfig(profile_id='revision-1', base_url='https://example.test/v1',
                      model='mock', extraction_concurrency=1)
    revision = replace(model, profile_id='revision-2')
    other = replace(model, profile_id='another-model', model='another')
    running, waiting, second_entered, release = (threading.Event() for _ in range(4))

    def extract(config, callback):
        with bound_llm(config):
            return service.extract_ingest_chunk(SimpleNamespace(extract=callback), 'body')

    def first(*_):
        running.set()
        assert release.wait(5)
        return []

    def second():
        waiting.set()
        return extract(revision, lambda *_: second_entered.set() or [])

    with ThreadPoolExecutor(max_workers=3) as pool:
        active = pool.submit(extract, model, first)
        try:
            assert running.wait(3)
            queued = pool.submit(second)
            assert waiting.wait(3)
            independent = pool.submit(extract, other, lambda *_: [])
            assert independent.result(timeout=3) == []
            assert not second_entered.wait(.1)
        finally:
            release.set()
        assert active.result(timeout=3) == []
        assert queued.result(timeout=3) == []
        assert second_entered.is_set()


def test_removing_shared_limit_releases_waiter_without_interrupting_active_extract(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from knowledge_service.core.llm_config import LLMConfig

    monkeypatch.setenv('KNOWLEDGE_LLM_CONCURRENCY', '1')
    app = create_app(tmp_path / 'system-concurrency', encoder=HashingEncoder())
    runner = app.state.ingest_batch_runner
    cfg = LLMConfig(model='fixture', base_url='https://model.example/v1', extraction_concurrency=2)
    second, third = threading.Event(), threading.Event()
    release = threading.Event()

    def use_slot(entered, wait=False):
        with runner.llm_extraction_slot(cfg):
            entered.set()
            if wait:
                assert release.wait(5)

    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            with runner.llm_extraction_slot(cfg):
                waiting = pool.submit(use_slot, second, True)
                assert not second.wait(.1)
                runner.configure_llm_concurrency(None)
                assert second.wait(2)
                runner.configure_llm_concurrency(1)
                queued = pool.submit(use_slot, third)
                assert not third.wait(.1)
            assert not third.wait(.1)
        finally:
            release.set()
        waiting.result(timeout=3)
        queued.result(timeout=3)
        assert third.is_set()


def test_shared_worker_and_llm_bounds_across_batches(tmp_path):
    from knowledge_service.core.llm_config import LLMConfig
    from knowledge_service.services.ingest_batch_runner import IngestBatchRunner
    app = create_app(tmp_path / 'bounds', encoder=HashingEncoder())
    store = app.state.service.data.ingest_batches
    project = app.state.service.data.create_project('bounds')['id']
    for b in range(2):
        batch = store.create_batch(project, IngestBatchSettings(
            extraction_mode='documents', requested_concurrency=8).model_dump())
        store.set_concurrency(batch['id'], 4)
        for i in range(8):
            store.add_item(project, batch['id'], f'{i}.md', b'rule', 'hash', f'{b}-{i}', 1000, 1000)
        store.transition(project, batch['id'], 'start')
    runner = IngestBatchRunner(app.state.service, store, app.state.service.data.ingest_checkpoints,
                              app.state.source_documents, document_limit=4, llm_limit=2)
    lock = threading.Lock()
    release = threading.Event()
    active = llm_active = peak = llm_peak = 0
    def process(item, settings, owner):
        nonlocal active, llm_active, peak, llm_peak
        with lock:
            active += 1; peak = max(peak, active)
        with runner.llm_extraction_slot(LLMConfig()):
            with lock:
                llm_active += 1; llm_peak = max(llm_peak, llm_active)
            release.wait(3)
            with lock:
                llm_active -= 1
        with lock:
            active -= 1
        return {'document': {'id': item['document_id']}}
    runner.document_runner.run = process
    try:
        runner.run_once()
        deadline = time.monotonic() + 3
        while peak < 4 and time.monotonic() < deadline:
            time.sleep(.01)
        assert peak == 4 and llm_peak == 2
    finally:
        release.set(); runner.close(); app.state.service.data.close()
