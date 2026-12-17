from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from knowledge_service.services.jobs import Jobs


def run_task(handler, *, stopping=False):
    repo = Mock()
    writes = []

    def update(_, task, changes):
        writes.append(changes)
        return {**task, **changes}

    repo.update_task.side_effect = update
    jobs = Jobs(repo, handlers={'regulatory_sync': handler})
    task = dict(id='sync', kind='regulatory_sync', status='running', lease_token='old',
                lease_until=(datetime.now(timezone.utc) + timedelta(seconds=180)).isoformat(),
                payload={'watermark': 100}, project_id='p', logs=[], progress=0)
    if stopping:
        jobs.stopped.set()
    try:
        jobs._execute_durable(task)
    finally:
        jobs.close()
    return writes


def test_sync_claimed_during_shutdown_is_requeued_without_running_handler():
    handler = Mock()
    writes = run_task(handler, stopping=True)
    handler.assert_not_called()
    assert writes[-1]['status'] == 'queued'
    assert writes[-1]['lease_token'] is None
    assert writes[-1]['lease_until'] is None


def test_actual_sync_failure_is_not_automatically_requeued():
    writes = run_task(Mock(side_effect=RuntimeError('mapping failed')))
    assert writes[-1]['status'] == 'failed'
    assert writes[-1]['error'] == 'mapping failed'
