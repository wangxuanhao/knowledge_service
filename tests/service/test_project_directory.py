"""Project pickers must not aggregate unrelated projects' record inventories."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace
import threading

from fastapi import FastAPI
from fastapi.testclient import TestClient

from knowledge_service.api.projects import install
from knowledge_service.repository.core import Repository
from knowledge_service.repository.pg_engine import SqliteishConnection


def test_directory_repository_reads_only_project_rows():
    statements = []

    class Database:
        def execute(self, sql):
            statements.append(sql)
            assert 'record_versions' not in sql and 'ontologies' not in sql
            assert 'created_at' in sql
            return SimpleNamespace(fetchall=lambda: [
                {'id': 'p', 'name': 'Project', 'metadata': '{"ontology_mode":"discovery"}'}])

    repository = object.__new__(Repository)
    repository._lock = threading.RLock()
    repository._db = Database()
    assert repository.list_project_directory() == [
        {'id': 'p', 'name': 'Project', 'metadata': {'ontology_mode': 'discovery'}}]
    assert len(statements) == 1


def test_picker_uses_independent_directory_while_management_keeps_counts():
    calls = []

    class RepositoryStub:
        @contextmanager
        def independent_read_view(self):
            calls.append('snapshot')
            yield SimpleNamespace(
                list_project_directory=lambda: [{'id': 'p', 'name': 'Project'}],
                list_projects=self.list_projects,
                get_project=lambda project: {'id': project, 'name': 'Project'},
                project_has_documents=lambda project: project == 'p',
                distinct_applicability_values=lambda project: {'platforms': ['Example']},
            )

        def list_projects(self):
            calls.append('counts')
            return [{'id': 'p', 'counts': {'entities': 7}}]

    app = FastAPI()
    install(app, SimpleNamespace(data=RepositoryStub()))
    with TestClient(app) as client:
        response = client.get('/api/projects?include_counts=false')
        assert response.status_code == 200
        assert response.json() == {'projects': [{'id': 'p', 'name': 'Project'}]}
        assert calls == ['snapshot']
        response = client.get('/api/projects')
        assert response.json()['projects'][0]['counts']['entities'] == 7
        assert calls == ['snapshot', 'snapshot', 'counts']
        response = client.get('/api/projects/p/applicability-values')
        assert response.json() == {'platforms': ['Example']}
        assert calls[-1] == 'snapshot'
        assert client.get('/api/projects/p').json() == {'id': 'p', 'name': 'Project'}
        assert client.get('/api/projects/p?include_has_documents=true').json()['has_documents'] is True


def test_slow_project_statistics_have_a_shared_concurrency_budget():
    allow_finish = threading.Event()
    two_running = threading.Event()
    third_running = threading.Event()
    lock = threading.Lock()
    started = 0

    def slow_response(result):
        nonlocal started
        with lock:
            started += 1
            if started == 2:
                two_running.set()
            if started == 3:
                third_running.set()
        assert allow_finish.wait(5)
        return result

    class RepositoryStub:
        @contextmanager
        def independent_read_view(self):
            yield self

        def get_project(self, project):
            return {'id': project}

        def list_project_directory(self):
            return [{'id': 'p'}]

        def list_projects(self):
            return slow_response([{'id': 'p'}])

        def distinct_applicability_values(self, project):
            return slow_response({'platforms': []})

    app = FastAPI()
    install(app, SimpleNamespace(data=RepositoryStub()))
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=5) as executor:
        futures = [executor.submit(client.get, path) for path in (
            '/api/projects', '/api/projects/p/applicability-values',
            '/api/projects', '/api/projects/p/applicability-values',
        )]
        try:
            assert two_running.wait(3)
            fast = executor.submit(client.get, '/api/projects?include_counts=false')
            assert fast.result(timeout=3).json() == {'projects': [{'id': 'p'}]}
            assert not third_running.is_set()
        finally:
            allow_finish.set()
        assert all(future.result(timeout=4).status_code == 200 for future in futures)


def test_applicability_options_scan_once_and_preserve_deleted_flag_rules(tmp_path, monkeypatch):
    repository = Repository(tmp_path / 'applicability-options')
    project = repository.create_project('Scope choices')['id']
    for index, (label, flags) in enumerate([
        ('visible', {}),
        ('audit', {'_audit': True}),
        ('deleted', {'_deleted': True}),
        ('string-deleted', {'_deleted': 'true'}),
        ('legacy', {'_deleted': 1}),
    ]):
        repository.put_record(project, {
            'id': str(index), 'kind': 'document', 'text': label,
            'metadata': {**flags, 'applicability': {
                'platforms': {'mode': 'specific', 'values': [label]},
                'businesses': {'mode': 'specific', 'values': ['business']},
                'audiences': {'mode': 'specific', 'values': ['audience']},
            }},
        })
    statements = []
    execute = SqliteishConnection.execute

    def observe(database, statement, *args, **kwargs):
        if 'unnest(' in statement:
            statements.append(statement)
        return execute(database, statement, *args, **kwargs)

    monkeypatch.setattr(SqliteishConnection, 'execute', observe)
    assert repository.distinct_applicability_values(project) == {
        'platforms': ['audit', 'legacy', 'visible'],
        'businesses': ['business'], 'audiences': ['audience'],
    }
    assert len(statements) == 1
    assert 'CASE WHEN r.read_visible' in statements[0]
