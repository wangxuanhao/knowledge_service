"""Build review candidates incrementally from a project's delivered search index."""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from ..core.logging import copy_log_context
from ..core.time import utc_now
from ..integrations.milvus_search_batch import MilvusSearchBatch
from ..repository.regulatory_sync import RegulatorySyncStore
from .regulatory_comparison import RegulatoryComparison, synchronized_scope_key


JOB_KIND = 'regulatory_sync'
ACTIVE = {'queued', 'running', 'retry_wait'}
STOPPED = {'failed', 'cancelled', 'interrupted'}
PAGE_SIZE = 64
EMBEDDING_BATCH_SIZE = 16
SEARCH_WORKERS = 4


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
            if state['index_seq'] is None or state['index_seq'] < state['project_seq']:
                status = 'waiting_index'
            elif not state['baseline_done'] or state['processed_seq'] < state['project_seq']:
                status = 'pending'
            else:
                status = 'synced'
        return {'status': status, 'baseline_done': state['baseline_done'], 'checked_chunks': state['checked_chunks'],
                'created_candidates': state['created_candidates'], 'processed_seq': state['processed_seq'],
                'stage': job.get('stage'), 'error': job.get('error') if status == 'failed' else None}

    def schedule(self, project, *, manual=False):
        with self.repo.unit_of_work():
            if manual:
                self.repo.get_project(project)
                self.store.enable(project)
            state = self.store.state(project, lock=True)
            if state is None:
                return None
            prior = state['job'] or {}
            status = prior.get('status')
            if status in ACTIVE:
                return prior
            watermark = state['index_seq']
            if watermark is None or watermark < state['project_seq']:
                return None
            if state['baseline_done'] and watermark <= state['processed_seq']:
                return None
            if status in STOPPED and not manual and watermark <= prior['payload']['watermark']:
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

    def run(self, project, payload, progress, job_id):
        state = self.store.state(project)
        if state is None or state['job_id'] != job_id:
            raise RuntimeError('同步任务已由其他任务接管。')
        watermark = payload['watermark']
        baseline = not state['baseline_done']
        position = state['baseline_after'] if baseline else state['processed_seq']
        if baseline:
            rows = self.store.baseline(project, position, PAGE_SIZE)
        else:
            rows = self.store.changes(project, position, watermark, PAGE_SIZE)
        documents = self.comparison.store.regulatory_document_ids(project) if rows else []
        native_batch = MilvusSearchBatch()
        created = 0
        with ThreadPoolExecutor(max_workers=self.search_workers) as pool:
            for start in range(0, len(rows), EMBEDDING_BATCH_SIZE):
                batch = rows[start:start + EMBEDDING_BATCH_SIZE]
                progress(f'批量准备片段向量 {start + 1}–{start + len(batch)}/{len(rows)}',
                         5 + start * 90 // len(rows))
                anchors = [self.comparison.synchronized_anchor(project, row['version_id'], row['side'])
                           for row in batch]
                embeddings = self.comparison.synchronized_query_embeddings(project, anchors)
                # Submit equivalent scopes next to each other to give Milvus
                # a chance to receive several of their query vectors together.
                order = sorted(range(len(batch)), key=lambda i: synchronized_scope_key(anchors[i], batch[i]['side']))
                searches = {i: pool.submit(copy_log_context().run, self.comparison.synchronized_pairs,
                                          project, anchors[i], batch[i]['side'], documents, embeddings, native_batch)
                            for i in order}
                # Later searches may finish first. Persist in checkpoint order so a
                # failure leaves the cursor before the failed fragment.
                for offset, row in enumerate(batch):
                    pairs = searches[offset].result()
                    index = start + offset
                    progress(f'核对{"存量法规" if baseline else "新增及新版资料"}片段 {index + 1}/{len(rows)}',
                             5 + index * 90 // len(rows))
                    next_position = row['version_id'] if baseline else row['event_seq']
                    with self.repo.unit_of_work():
                        count = self.comparison.store.add_synchronized(project, pairs)
                        self.store.advance(project, job_id, expected=position, next_position=next_position,
                                           baseline=baseline, count=count)
                    position = next_position
                    created += count
        if len(rows) < PAGE_SIZE:
            self.store.advance(project, job_id, expected=position, next_position=position if baseline else watermark,
                               baseline=baseline, end=True)
        return {'checked_chunks': len(rows), 'created_candidates': created}
