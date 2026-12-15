"""Build review candidates incrementally from a project's delivered search index."""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

from ..core.logging import copy_log_context
from ..core.time import utc_now
from ..integrations.milvus_search_batch import MilvusSearchBatch
from ..repository.regulatory_comparison import RegulatoryComparisonStore
from ..repository.regulatory_sync import RegulatorySyncStore
from .regulatory_comparison import RegulatoryComparison, synchronized_scope_key


JOB_KIND = 'regulatory_sync'
ACTIVE = {'queued', 'running', 'retry_wait'}
STOPPED = {'failed', 'cancelled', 'interrupted'}
PAGE_SIZE = 64
EMBEDDING_BATCH_SIZE = 16
SEARCH_WORKERS = 4
# A formal graph adoption can hold the project lock for several minutes.
# Keep one already ranked prefix in memory, outside any database transaction.
PREFIX_LOCK_BUDGET_SECONDS = 600


def _has_requested_work(state):
    target = state['requested_seq']
    return target is not None and (not state['baseline_done'] or state['processed_seq'] < target)


class RegulatorySync:
    def __init__(self, service, *, search_workers=SEARCH_WORKERS):
        self.repo = service.repository
        self.store = RegulatorySyncStore(self.repo)
        self.comparison = RegulatoryComparison(service)
        self.search_workers = search_workers

    def status(self, project):
        state = self.store.state(project)
        if state is None:
            self.repo.get_project(project)
            return {'status': 'not_started'}
        job = state['job'] or {}
        status = job.get('status')
        if status not in ACTIVE | STOPPED:
            if _has_requested_work(state):
                ready = state['index_seq'] is not None and state['index_seq'] >= state['requested_seq']
                status = 'pending' if ready else 'waiting_index'
            elif not state['baseline_done'] or state['processed_seq'] < state['project_seq']:
                status = 'awaiting_request'
            else:
                status = 'synced'
        return {'status': status, 'baseline_done': state['baseline_done'], 'checked_chunks': state['checked_chunks'],
                'created_candidates': state['created_candidates'], 'processed_seq': state['processed_seq'],
                'stage': job.get('stage'), 'error': job.get('error') if status == 'failed' else None}

    def schedule(self, project, *, manual=False, completed_job_id=None):
        with self.repo.unit_of_work():
            if manual:
                self.repo.get_project(project)
                self.store.enable(project)
            state = self.store.state(project, lock=True)
            if state is None:
                return None
            prior = state['job'] or {}
            status = prior.get('status')
            # The polling worker or the user may already have queued a page.
            if completed_job_id is not None and (state['job_id'] != completed_job_id or status != 'completed'):
                return None
            if status in ACTIVE:
                return prior
            pending = _has_requested_work(state)
            watermark = state['requested_seq']
            if manual and (not pending or status in STOPPED):
                # Freeze the scope at the click, even if indexing is behind.
                # Retrying a stopped request keeps its original scope.
                if not pending:
                    watermark = state['project_seq']
                    if state['baseline_done'] and watermark <= state['processed_seq']:
                        return None
                self.store.request(project, watermark)
            elif not pending or status in STOPPED:
                return None
            if state['index_seq'] is None or state['index_seq'] < watermark:
                return None
            job = {'id': str(uuid4()), 'kind': JOB_KIND, 'project_id': project, 'payload': {'watermark': watermark},
                   'status': 'queued', 'progress': 0, 'logs': ['法规对照同步已排队'],
                   'created_at': utc_now(), 'attempts': 0}
            self.repo.save_artifact('job', job)
            self.store.bind_job(project, job['id'])
        return job

    def schedule_delivered(self):
        for project in self.store.projects_to_schedule():
            self.schedule(project)

    def _commit_prefix(self, project, job_id, pairs, watermark, progress, **checkpoint):
        # Do not sleep with an open transaction or retry embedding/search on
        # contention. The progress callback rechecks the live task lease.
        deadline = monotonic() + PREFIX_LOCK_BUDGET_SECONDS
        delay = 0.25
        while True:
            with self.repo.unit_of_work():
                if not pairs or self.store.try_project_write(project):
                    count = self.comparison.store.add_synchronized(project, pairs, watermark=watermark)
                    self.store.advance(project, job_id, count=count, **checkpoint)
                    return count
            if monotonic() >= deadline:
                raise RuntimeError('法规同步等待项目写锁超时 (lock timeout)，可从上次检查点继续')
            sleep(delay)
            delay = min(5, delay * 2)
            progress('等待项目写锁，保留已检索的候选')

    def run(self, project, payload, progress, job_id):
        watermark = payload['watermark']
        with self.repo.independent_read_view() as reader:
            store = RegulatorySyncStore(reader)
            state = store.state(project)
            if state is None or state['job_id'] != job_id:
                raise RuntimeError('同步任务已由其他任务接管。')
            baseline = not state['baseline_done']
            position = state['baseline_after'] if baseline else state['processed_seq']
            if baseline:
                rows = store.baseline(project, position, PAGE_SIZE, watermark=watermark)
            else:
                rows = store.changes(project, position, watermark, PAGE_SIZE)
            documents = RegulatoryComparisonStore(reader).regulatory_document_ids(project) if rows else []
        native_batch = MilvusSearchBatch()
        created = 0
        with ThreadPoolExecutor(max_workers=self.search_workers) as pool:
            for start in range(0, len(rows), EMBEDDING_BATCH_SIZE):
                batch = rows[start:start + EMBEDDING_BATCH_SIZE]
                progress(f'批量准备片段向量 {start + 1}–{start + len(batch)}/{len(rows)}',
                         5 + start * 90 // len(rows))
                anchors = self.comparison.synchronized_anchors(project, batch)
                embeddings = self.comparison.synchronized_query_embeddings(project, anchors)
                # Submit equivalent scopes next to each other to give Milvus
                # a chance to receive several of their query vectors together.
                order = sorted(range(len(batch)), key=lambda i: synchronized_scope_key(anchors[i], batch[i]['side']))
                searches = {i: pool.submit(copy_log_context().run, self.comparison.synchronized_pairs,
                                          project, anchors[i], batch[i]['side'], documents, embeddings, native_batch,
                                          watermark=watermark)
                            for i in order}
                # Commit only the contiguous successful prefix. Never wait
                # for a search while holding the project write lock.
                pairs = []
                checked = 0
                failure = None
                for offset in range(len(batch)):
                    try:
                        pairs.extend(searches[offset].result())
                    except Exception as exc:
                        failure = exc
                        break
                    checked += 1
                if checked:
                    index = start + checked
                    progress(f'核对{"存量法规" if baseline else "新增及新版资料"}片段 {index}/{len(rows)}',
                             5 + index * 90 // len(rows))
                    last = batch[checked - 1]
                    next_position = last['version_id'] if baseline else last['event_seq']
                    count = self._commit_prefix(project, job_id, pairs, watermark, progress,
                                                expected=position, next_position=next_position,
                                                baseline=baseline, checked=checked)
                    position = next_position
                    created += count
                if failure is not None:
                    raise failure
        if len(rows) < PAGE_SIZE:
            self.store.advance(project, job_id, expected=position, next_position=position if baseline else watermark,
                               baseline=baseline, end=True)
        return {'checked_chunks': len(rows), 'created_candidates': created}
