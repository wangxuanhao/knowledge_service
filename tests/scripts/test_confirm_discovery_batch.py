import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import confirm_discovery_batch as review


def test_follow_reviews_scoped_relations_before_fresh_standalone_entities(tmp_path, monkeypatch):
    state_file = tmp_path / 'review.json'
    plan_file = tmp_path / 'plan.json'
    plan_file.write_text(json.dumps({'project': 'project', 'batches': {'1': {'id': 'batch'}}}),
                         encoding='utf-8')
    scope = {'plans': [str(plan_file.resolve())], 'historical_batches': []}
    state_file.write_text(json.dumps({'project': 'project', 'include_attributes': False, 'scope': scope,
                                      'reviewed_runs': ['old', 'contended'], 'finished_batches': {}}),
                          encoding='utf-8')
    batch = {'id': 'batch', 'status': 'completed', 'completed_at': 'timestamp'}
    active_release = 'v1'
    store = SimpleNamespace(discovery_confirmation_sources=lambda *_: [
        {'run_id': 'old'}, {'run_id': 'contended'}, {'run_id': 'new'},
    ], discovery_bound_relation_replays=lambda *_: [])
    def execute(sql, params):
        if 'FROM ingest_runs' in sql:
            assert params == ('project', ['contended', 'new', 'old'], ['entity', 'relation'])
            return SimpleNamespace(fetchall=lambda: [{'id': 'old'}, {'id': 'contended'}])
        assert params == ('project', ['batch'])
        assert "ORDER BY status='completed' DESC" in sql
        return SimpleNamespace(fetchall=lambda: [batch])

    repo = SimpleNamespace(
        _db=SimpleNamespace(execute=execute), read_snapshot=nullcontext,
        ingest_batches=store, current_ontology_id=lambda *_: active_release, close=lambda: None,
    )
    monkeypatch.syspath_prepend(str(Path(review.__file__).parent))
    monkeypatch.setattr(review, 'load_environment', lambda: None)
    monkeypatch.setattr(review, 'resolve_dsn', lambda: '')
    monkeypatch.setattr(review, 'Repository', lambda *_args, **_kwargs: repo)
    monkeypatch.setattr(review, 'monotonic', lambda: 0)
    calls = []

    def confirm(_repo, _project, _batch, *, source_run_ids, relations_only, **_kwargs):
        calls.append((source_run_ids, relations_only))
        return {'status': 'completed', 'reviewed_run_ids': sorted(source_run_ids - {'contended'}),
                'review_ontology_id': active_release,
                'deferred_run_ids': sorted(source_run_ids & {'contended'})}

    def stop_after_checkpoint(_seconds):
        nonlocal active_release
        if active_release == 'v1':
            active_release = 'v2'
            return
        raise StopIteration

    monkeypatch.setattr(review, 'confirm_batch_discovery', confirm)
    monkeypatch.setattr(review, 'sleep', stop_after_checkpoint)
    with pytest.raises(StopIteration):
        review.follow_project('project', state_file, include_attributes=False, poll_seconds=1,
                              plans=[plan_file], historical_batches=[], replay_relations=True)
    result = json.loads(state_file.read_text(encoding='utf-8'))
    assert calls == [({'old', 'contended', 'new'}, True), ({'new'}, False),
                     ({'old'}, True), ({'old'}, False)]
    assert result['relation_replay_ontology_id'] == 'v2'
    assert set(result['replayed_relation_runs']) == {'new', 'old'}
    assert result['finished_batches'] == {}
    assert set(result['reviewed_runs']) == {'new', 'old'}
    assert result['relation_replay_finished'] == {}


def test_endpoint_replay_reuses_checkpoint_and_reopens_when_binding_changes(tmp_path, monkeypatch):
    state_file = tmp_path / 'review.json'
    batch = {'id': 'batch', 'status': 'completed', 'completed_at': 'timestamp'}
    state_file.write_text(json.dumps({'project': 'project', 'include_attributes': False,
        'scope': {'plans': [], 'historical_batches': ['batch']},
        'reviewed_runs': ['old'], 'replayed_relation_runs': ['old'],
        'finished_batches': {'batch': 'timestamp'}, 'relation_replay_finished': {'batch': 'timestamp'},
        'relation_replay_ontology_id': 'published'}), encoding='utf-8')
    digest = 'first'

    def eligible(project, runs, batches):
        assert (project, runs, batches) == ('project', ['old'], ['batch'])
        return [{'run_id': 'old', 'batch_id': 'batch', 'digest': digest}]

    repo = SimpleNamespace(
        _db=SimpleNamespace(execute=lambda *_: SimpleNamespace(fetchall=lambda: [batch])),
        read_snapshot=nullcontext, current_ontology_id=lambda *_: 'published', close=lambda: None,
        ingest_batches=SimpleNamespace(discovery_bound_relation_replays=eligible),
    )
    monkeypatch.syspath_prepend(str(Path(review.__file__).parent))
    monkeypatch.setattr(review, 'load_environment', lambda: None)
    monkeypatch.setattr(review, 'resolve_dsn', lambda: '')
    monkeypatch.setattr(review, 'Repository', lambda *_args, **_kwargs: repo)
    calls = []

    def confirm(_repo, _project, _batch, **kwargs):
        calls.append((digest, kwargs))
        return {'status': 'completed', 'review_ontology_id': 'published', 'reviewed_run_ids': ['old']}

    def resume_once():
        def stop(_seconds):
            raise StopIteration
        monkeypatch.setattr(review, 'sleep', stop)
        with pytest.raises(StopIteration):
            review.follow_project('project', state_file, include_attributes=False, poll_seconds=1,
                                  plans=[], historical_batches=['batch'], replay_relations=True)

    monkeypatch.setattr(review, 'confirm_batch_discovery', confirm)
    resume_once()
    resume_once()
    digest = 'changed'
    resume_once()
    assert [value for value, _ in calls] == ['first', 'changed']
    assert all(opts['relations_only'] and opts['source_run_ids'] == {'old'} for _, opts in calls)
    assert json.loads(state_file.read_text(encoding='utf-8'))['relation_endpoint_replays'] == {'old': 'changed'}
