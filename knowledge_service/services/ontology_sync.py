"""Durable ontology outbox consumer and project index reconciliation."""
# 以本体变更的持久化投递记录推动项目索引对账，后台重启后可以继续处理。
from datetime import datetime, timedelta, timezone
import logging
import hashlib
import json
import threading
from time import perf_counter
from uuid import uuid4

from ..core.time import utc_now
from ..core.logging import failure_location, log_context
from ..utils.diagnostics import redact
from .project_embeddings import encoder_for

LOG = logging.getLogger(__name__)


class OntologySync:
    def __init__(self, service, *, configured=False, poll_seconds=2):
        self.service = service
        self.repo = service.data
        self.configured = configured
        self.poll_seconds = poll_seconds
        self.owner = str(uuid4())
        self.stopped = threading.Event()
        self.thread = None

    def start(self):
        if self.configured:
            for task in self.repo.list_artifacts('ontology_sync_job'):
                legacy_wait = (task.get('status')=='failed'
                    and task.get('error')=='Milvus projection has not reached its watermark')
                if task.get('status') == 'disabled' or legacy_wait:
                    self.repo.control_task('ontology_sync_job', task['id'], 'retry')
        self.thread = threading.Thread(target=self._loop,
            name='ontology-outbox', daemon=True)
        self.thread.start()

    def close(self):
        self.stopped.set()
        if self.thread:
            self.thread.join(timeout=2)

    def _loop(self):
        while not self.stopped.is_set():
            if self.repo.closed:
                return
            try:
                if self.run_once():
                    continue
            except Exception:
                LOG.exception('本体索引同步轮询失败，稍后重试')
            self.stopped.wait(self.poll_seconds)

    def run_once(self):
        task = self.repo.claim_task('ontology_sync_job', self.owner,
                                    lease_seconds=300)
        if task is None:
            return False
        with log_context(project_id=task['project_id'], task_id=task['id'], task_kind='ontology_sync'):
            return self._sync_claimed(task)

    @staticmethod
    def _index_records(reader, project_id):
        records = reader.current_records(project_id, kinds=('entity', 'relation', 'attribute', 'chunk'))
        return [record for record in records if not record.get('metadata', {}).get('_deleted')]

    def _sync_claimed(self, task):
        started = perf_counter()
        project_id = task['project_id']
        LOG.debug('开始同步本体索引 · 尝试次数=%s', task.get('attempts', '-'))
        heartbeat_stop = threading.Event()

        def heartbeat():
            while not heartbeat_stop.wait(60):
                lease = (datetime.now(timezone.utc) + timedelta(seconds=300)).isoformat(
                    timespec='microseconds').replace('+00:00', 'Z')
                if self.repo.update_task('ontology_sync_job', task,
                                         {'lease_until': lease}) is None:
                    return

        monitor = threading.Thread(target=heartbeat, daemon=True)
        monitor.start()
        try:
            if not self.configured:
                self.repo.update_task('ontology_sync_job', task,
                    {'status': 'disabled', 'error': 'Milvus 未启用；索引未同步'})
                LOG.info('未启用 Milvus，已跳过本体索引同步')
                return True
            store = self.service.reconnect_vector_store()
            if store is None or not store.available:
                raise RuntimeError('Milvus 已配置但不可用')
            try:
                state = self.repo.get_artifact('ontology_index_state',
                                               'ontology-index:' + task['project_id'])
            except KeyError:
                state = {}
            if state.get('status') == 'rebuilding':
                raise RuntimeError('索引重建中，发布同步等待重建完成')
            worker = getattr(self.service, 'projection_worker', None)
            if worker is None:
                raise RuntimeError('Milvus projection worker is unavailable')
            worker.wake(project_id)
            schema = worker.sync.schema_for('milvus')
            # Waiting attempts only check the watermark. Capture the authority
            # and readiness in one private snapshot once the projection catches up.
            with self.repo.independent_read_view() as reader:
                ontology = reader.get_ontology(project_id)
                rows = (self._index_records(reader, project_id)
                        if reader.projection_ready(project_id, 'milvus', schema) else None)
            if rows is None:
                # A long, healthy build is waiting work rather than a failed
                # attempt. It must not exhaust the five-error retry budget.
                self.repo.update_task('ontology_sync_job', task, {
                    'status':'retry_wait', 'stage':'waiting_index', 'error':None,
                    'attempts':max(0,task['attempts']-1),
                    'next_attempt_at':(datetime.now(timezone.utc)+timedelta(seconds=5)).isoformat(
                        timespec='microseconds').replace('+00:00','Z')})
                LOG.debug('本体索引同步等待投影就绪 · 耗时=%.1f ms',
                          (perf_counter()-started)*1000)
                return True
            signature = self._signature(rows)
            with self.repo.independent_read_view() as reader:
                current = reader.get_ontology(project_id)
                latest_rows = self._index_records(reader, project_id)
            if (current['id'] != ontology['id']
                    or self._signature(latest_rows) != signature):
                raise RuntimeError('同步期间权威版本已变更，重新排队补偿')
            with self.repo.unit_of_work():
                result = self.repo.update_task('ontology_sync_job', task,
                    {'status': 'completed', 'completed_at': utc_now(), 'error': None,
                     'indexed_ontology_id': ontology['id'],
                     'embedding_model': encoder_for(self.service, task['project_id']).identity,
                     'record_count': len(rows), 'record_signature': signature})
                if result is not None:
                    try:
                        state = self.repo.get_artifact('ontology_index_state',
                                                       'ontology-index:' + task['project_id'])
                    except KeyError:
                        state = {}
                    if state.get('status') == 'rebuilding':
                        raise RuntimeError('索引重建中，不能覆盖重建状态')
                    self.repo.save_artifact('ontology_index_state', {
                        'id': 'ontology-index:' + task['project_id'],
                        'project_id': task['project_id'],
                        'status': 'completed',
                        'ontology_id': ontology['id'],
                        'record_signature': signature,
                        'embedding_model': encoder_for(self.service, task['project_id']).identity,
                        'updated_at': utc_now()})
            if result is not None:
                LOG.info('本体索引同步完成 · 记录数=%d 耗时=%.1f ms',
                         len(rows), (perf_counter()-started)*1000)
        except Exception as exc:
            attempts = task['attempts']
            delay = min(300, 2 ** min(attempts, 8))
            retry_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat(
                timespec='microseconds').replace('+00:00', 'Z')
            self.repo.update_task('ontology_sync_job', task, {
                'status': 'failed' if attempts >= 5 else 'retry_wait',
                'error': redact(exc), 'next_attempt_at': retry_at,
                'error_type': type(exc).__name__})
            LOG.warning('本体索引同步失败 · 尝试次数=%d 重试等待=%s 耗时=%.1f ms · %s',
                        attempts, f'{delay} 秒' if attempts < 5 else '已停止重试',
                        (perf_counter()-started)*1000, failure_location(exc))
        finally:
            heartbeat_stop.set()
        return True

    def reconcile(self, project_id):
        ontology = self.repo.get_ontology(project_id)
        try:
            index = self.repo.get_artifact('ontology_index_state',
                                          'ontology-index:' + project_id)
        except KeyError:
            index = None
        with self.repo.independent_read_view() as reader:
            rows = self._index_records(reader, project_id)
        ready = bool(self.configured and self.service.milvus_store is not None
                     and self.service.milvus_store.available
                     and index and index.get('ontology_id') == ontology['id']
                     and index.get('status') != 'rebuilding'
                     and index.get('embedding_model') == encoder_for(self.service, project_id).identity
                     and index.get('record_signature') == self._signature(rows))
        return {'authoritative_ontology_id': ontology['id'],
                'indexed_ontology_id': index.get('ontology_id') if index else None,
                'ready': ready, 'configured': self.configured,
                'tasks': self.repo.list_artifacts('ontology_sync_job', project_id)}

    @staticmethod
    def _signature(rows):
        encoded = json.dumps(sorted((r['id'], r['version_id']) for r in rows),
                             ensure_ascii=False).encode('utf-8')
        return hashlib.sha256(encoded).hexdigest()

    def repair(self, project_id):
        ontology = self.repo.get_ontology(project_id)
        task = {'id': 'ontology-repair:' + str(uuid4()), 'project_id': project_id,
                'ontology_id': ontology['id'], 'status': 'pending',
                'created_at': utc_now(), 'record_ids': [], 'attempts': 0}
        self.repo.save_artifact('ontology_sync_job', task)
        return task
