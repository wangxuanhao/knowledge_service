import logging
import time
from threading import Event, current_thread

import pytest
from fastapi.testclient import TestClient
from psycopg.errors import LockNotAvailable

from knowledge_service.api import create_app
from knowledge_service.integrations.embeddings import HashingEncoder
from knowledge_service.repository import Repository
from knowledge_service.repository.pg_engine import SqliteishConnection
from knowledge_service.services.jobs import Jobs


def wait_job(repo, task_id, status):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        task = repo.get_artifact('job', task_id)
        if task['status'] == status:
            return task
        time.sleep(.02)
    raise AssertionError(task)


@pytest.fixture
def lease_logs(caplog, monkeypatch):
    loggers = [logging.getLogger(name) for name in (
        'knowledge_service.services.jobs', 'knowledge_service.repository.task_store')]
    for logger in loggers:
        caplog.set_level('INFO', logger=logger.name)
        monkeypatch.setattr(logger, 'propagate', False)
        logger.addHandler(caplog.handler)
    try:
        yield caplog
    finally:
        for logger in loggers:
            logger.removeHandler(caplog.handler)


def test_global_job_list_reads_only_latest_receipts(tmp_path, monkeypatch):
    app = create_app(tmp_path / 'recent-jobs', encoder=HashingEncoder(), auth_disabled=True)
    repo = app.state.service.repository
    first = repo.create_project('First')['id']
    second = repo.create_project('Second')['id']
    projects = (first, second, None)
    statuses = ('completed', 'queued', 'running', 'retry_wait', 'failed', 'cancelled')
    jobs = []
    for index in range(123):
        job = {'id': f'job-{index}', 'kind': 'ingest', 'project_id': projects[index % 3],
               'status': statuses[index % 6], 'logs': [f'log {index}']}
        if index % 2:
            job['payload'] = {'text': f'input {index}'}
        repo.save_artifact('job', job)
        jobs.append(job)
    repo.save_artifact('snapshot', {'id': 'different-kind', 'project_id': first})
    repo.save_artifact('job', {**jobs[0], 'status': 'running'})

    received_rows = []
    execute = SqliteishConnection.execute

    def track_job_select(connection, sql, params=()):
        cursor = execute(connection, sql, params)
        if sql.lstrip().lower().startswith('select') and 'from artifacts' in sql.lower():
            received_rows.append(cursor.rowcount)
        return cursor

    monkeypatch.setattr(SqliteishConnection, 'execute', track_job_select)
    # Avoid starting workers so the mixed test statuses remain stable.
    client = TestClient(app)
    response = client.get('/api/jobs')
    assert response.status_code == 200
    assert response.json() == {'jobs': jobs[-100:][::-1]}
    assert received_rows == [100]

    scoped = client.get(f'/api/projects/{first}/jobs')
    assert scoped.status_code == 200
    expected = [{**jobs[0], 'status': 'running'}, *jobs[3::3]]
    assert scoped.json() == {'jobs': expected[::-1]}


def test_startup_recovers_legacy_jobs_and_only_transfers_retained_upload_paths(tmp_path, monkeypatch):
    repo = Repository(tmp_path / 'startup-jobs')
    legacy = {'id': 'legacy', 'kind': 'ingest', 'status': 'running', 'logs': ['old log']}
    retained = {'id': 'retained', 'kind': 'ingest_upload', 'status': 'failed',
                'payload': {'staged': {'path': 'retain.md'}}}
    finished = {**retained, 'id': 'finished', 'status': 'completed',
                'payload': {'staged': {'path': 'remove.md'}}, 'logs': ['large receipt' * 2000]}
    for job in (legacy, retained, finished):
        repo.save_artifact('job', job)
    list_artifacts = Repository.list_artifacts

    def reject_full_job_read(repository, kind, *args, **kwargs):
        assert kind != 'job', 'startup loaded full job receipts'
        return list_artifacts(repository, kind, *args, **kwargs)

    monkeypatch.setattr(Repository, 'list_artifacts', reject_full_job_read)
    app = create_app(tmp_path / 'startup-jobs', encoder=HashingEncoder())
    paths = []
    monkeypatch.setattr(app.state.jobs, 'start', lambda: None)
    monkeypatch.setattr(app.state.document_uploads, 'cleanup_old',
                        lambda *, protected_paths: paths.extend(protected_paths))

    with TestClient(app) as client:
        assert client.get('/livez').status_code == 200

    recovered = repo.get_artifact('job', 'legacy')
    assert recovered['status'] == 'interrupted'
    assert recovered['logs'] == legacy['logs']
    assert recovered['updated_at'] and recovered['error']
    assert paths == ['retain.md']
    assert repo.get_artifact('job', 'retained') == retained
    assert repo.get_artifact('job', 'finished') == finished


def test_startup_failure_stops_started_workers_and_closes_repository(tmp_path, monkeypatch):
    app = create_app(tmp_path / 'startup-failure', encoder=HashingEncoder())

    def fail_start():
        raise RuntimeError('preparation startup failed')

    monkeypatch.setattr(app.state.preparation_runner, 'start', fail_start)
    try:
        with pytest.raises(RuntimeError, match='preparation startup failed'), TestClient(app):
            pytest.fail('the application started')
        assert app.state.jobs.stopped.is_set()
        assert app.state.community_refresh.stop.is_set()
        assert app.state.projection_worker.thread is None
        assert app.state.service.repository.closed
    finally:
        if not app.state.service.repository.closed:
            app.state.ingest_batch_runner.close()
            app.state.preparation_runner.close()
            app.state.community_refresh.close()
            app.state.jobs.close()
            app.state.ontology_sync.close()
            app.state.projection_worker.close()
            app.state.neo4j.close()


def test_new_worker_recovers_persisted_queued_input(tmp_path):
    repo = Repository(tmp_path / 'durable.sqlite')
    repo.save_artifact('job', {'id': 'queued', 'kind': 'echo', 'status': 'queued',
        'payload': {'value': 'source'}, 'logs': [], 'progress': 0})
    jobs = Jobs(repo, handlers={'echo': lambda payload, p, progress, key: payload})
    try:
        jobs.start()
        task = wait_job(repo, 'queued', 'completed')
        assert task['result'] == {'value': 'source'}
        assert task['attempts'] == 1
    finally:
        jobs.close()


def test_legacy_discovery_confirmation_routes_queued_batch_to_manual_review(tmp_path):
    app = create_app(tmp_path / 'legacy-discovery-job', encoder=HashingEncoder())
    repo = app.state.service.repository
    project = repo.create_project('Legacy discovery')['id']
    repo.save_artifact('job', {'id': 'legacy-confirmation', 'kind': 'discovery_confirmation',
        'project_id': project, 'status': 'queued', 'payload': {'batch_id': 'previous-batch'},
        'logs': [], 'progress': 0})
    jobs = app.state.jobs
    try:
        jobs.start()
        task = wait_job(repo, 'legacy-confirmation', 'completed')
        assert task['result'] == {'status': 'manual_review_required', 'batch_id': 'previous-batch'}
        assert any('人工审核' in line for line in task['logs'])
        assert repo.list_assertions(project) == []
    finally:
        jobs.close()
        repo.close()


def test_second_instance_does_not_interrupt_durable_ingestion(tmp_path):
    repo = Repository(tmp_path / 'shared.sqlite')
    project = repo.create_project('shared')['id']
    repo.save_artifact('job', {'id': 'active-task', 'kind': 'ingest', 'status': 'running',
                              'payload': {'text': 'source'}, 'project_id': project})
    document = repo.put_record(project, {'id': 'source', 'kind': 'document',
        'text': 'source', 'metadata': {'durable_task_id': 'active-task'}})
    run = repo.create_ingest_run(project, document['id'], document['version_id'])
    run = repo.update_ingest_run(project, run['id'], run['version'], status='running')
    Repository(tmp_path / 'shared.sqlite')
    assert repo.get_ingest_run(project, run['id'])['status'] == 'running'


def test_cancelled_handler_cannot_complete_and_does_not_block_next_job(tmp_path, lease_logs):
    repo = Repository(tmp_path / 'durable.sqlite')
    entered, release = Event(), Event()
    effects = []

    def handler(payload, p, progress, key):
        if payload['block']:
            entered.set()
            assert release.wait(5)
            progress('checkpoint', 50)
        effects.append(key)
        return {'done': key}

    jobs = Jobs(repo, handlers={'test': handler}, workers=1)
    try:
        first = jobs.enqueue('test', {'block': True})
        assert entered.wait(5)
        jobs.control(first['id'], 'cancel')
        second = jobs.enqueue('test', {'block': False})
        assert wait_job(repo, second['id'], 'completed')['result']['done'] == second['id']
        release.set()
        time.sleep(.1)
        assert first['id'] not in effects
        assert repo.get_artifact('job', first['id'])['status'] == 'cancelled'
        assert '原因=status_changed' in lease_logs.text
        assert '当前状态=cancelled' in lease_logs.text
    finally:
        release.set()
        jobs.close()


def test_semantic_index_timeout_tracks_new_progress_only(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from knowledge_service.services import jobs as jobs_module

    repo = Repository(tmp_path / 'index-timeout')
    clock = SimpleNamespace(now=0)
    observed, reported, release = Event(), Event(), Event()
    repeat_requested, repeated = Event(), Event()
    update_task = repo.update_task

    def observe(kind, task, updates):
        result = update_task(kind, task, updates)
        if clock.now == 3800 and ('heartbeat_at' in updates or updates.get('error_type') == 'TaskTimeout'):
            observed.set()
        return result

    def handler(_payload, _project, progress, _task_id):
        clock.now = 3500
        progress('100 events applied', 86)
        clock.now = 3800
        progress('200 events applied', 86)
        reported.set()
        assert repeat_requested.wait(10)
        progress('200 events applied', 86)
        repeated.set()
        assert release.wait(10)

    monkeypatch.setattr(jobs_module, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(repo, 'update_task', observe)
    jobs = Jobs(repo, handlers={'semantic_index': handler}, heartbeat_seconds=.02, workers=1)
    try:
        task = jobs.enqueue('semantic_index', {})
        assert reported.wait(5)
        assert observed.wait(5)
        assert repo.get_artifact('job', task['id'])['status'] == 'running'
        clock.now = 7300
        repeat_requested.set()
        assert repeated.wait(5)
        clock.now = 7401
        assert wait_job(repo, task['id'], 'failed')['error_type'] == 'TaskTimeout'
    finally:
        repeat_requested.set()
        release.set()
        jobs.close()


def test_heartbeat_retries_a_transient_database_error(tmp_path, monkeypatch, lease_logs):
    repo = Repository(tmp_path / 'heartbeat-retry')
    repo_update_task = repo.update_task
    failed, renewed = Event(), Event()

    def update_task(kind, task, updates):
        if 'heartbeat_at' not in updates:
            return repo_update_task(kind, task, updates)
        if not failed.is_set():
            failed.set()
            raise LockNotAvailable('injected heartbeat lock timeout')
        saved = repo_update_task(kind, task, updates)
        if saved:
            renewed.set()
        return saved

    def handler(_payload, _project, _progress, _task_id):
        return {'renewed': renewed.wait(3)}

    monkeypatch.setattr(repo, 'update_task', update_task)
    jobs = Jobs(repo, handlers={'semantic_index': handler}, heartbeat_seconds=.02, workers=1)
    try:
        task = jobs.enqueue('semantic_index', {})
        completed = wait_job(repo, task['id'], 'completed')
        assert failed.is_set()
        assert completed['result'] == {'renewed': True}
        assert completed['attempts'] == 1
        assert 'SQLSTATE=55P03' in lease_logs.text
        assert '后台任务续租恢复' in lease_logs.text
    finally:
        jobs.close()


def test_expired_task_lease_logs_rejection_reason(tmp_path, lease_logs):
    repo = Repository(tmp_path / 'expired-lease')
    repo.save_artifact('job', {'id': 'expired', 'status': 'queued', 'kind': 'semantic_index'})
    task = repo.claim_task('job', 'test-worker')
    repo.save_artifact('job', {**task, 'lease_until': '2000-01-01T00:00:00.000000Z'})

    assert repo.update_task('job', task, {'status': 'completed'}) is None
    assert '原因=lease_expired' in lease_logs.text
    assert '租约截止=2000-01-01T00:00:00.000000Z' in lease_logs.text
    assert task['lease_token'] not in lease_logs.text


def test_job_status_poll_recovers_after_transient_database_error(tmp_path, monkeypatch, lease_logs):
    repo = Repository(tmp_path / 'status-poll-retry')
    repo_get_artifact = repo.get_artifact
    failed, polled = Event(), Event()

    def get_artifact(kind, task_id):
        if current_thread().name.startswith('knowledge-durable-'):
            if not failed.is_set():
                failed.set()
                raise LockNotAvailable('injected status poll timeout')
            polled.set()
        return repo_get_artifact(kind, task_id)

    def handler(_payload, _project, _progress, _task_id):
        return {'polled': polled.wait(4)}

    monkeypatch.setattr(repo, 'get_artifact', get_artifact)
    jobs = Jobs(repo, handlers={'semantic_index': handler}, workers=1)
    try:
        task = jobs.enqueue('semantic_index', {})
        completed = wait_job(repo, task['id'], 'completed')
        assert completed['result'] == {'polled': True}
        assert completed['attempts'] == 1
        assert '后台任务状态查询暂时失败' in lease_logs.text
    finally:
        jobs.close()
