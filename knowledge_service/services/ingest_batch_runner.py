"""Application-owned worker pool, lease heartbeat and durable retries."""
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import logging
import os
import threading
from time import perf_counter
from uuid import uuid4

from ..core.logging import failure_location, log_context
from .document_ingest_runner import DocumentIngestRunner
from .ingest_retry import classify_error, retry_delay, should_pause

LOG = logging.getLogger(__name__)
_UNCONFIGURED_MODEL_LIMIT = 2


class IngestBatchRunner:
    def __init__(self, service, store, checkpoints, sources, *, document_limit=4, llm_limit=None,
                 ocr_limit=1, lease_seconds=None, clock=None, file_limit=25_000_000):
        lease_seconds = (int(os.getenv('KNOWLEDGE_INGEST_LEASE_SECONDS', '120'))
                         if lease_seconds is None else lease_seconds)
        if lease_seconds <= 0:
            raise ValueError('KNOWLEDGE_INGEST_LEASE_SECONDS must be positive')
        self.service, self.store = service, store
        self.document_limit, self.lease_seconds = document_limit, lease_seconds
        self.owner = 'batch-' + uuid4().hex
        self.clock = clock or (lambda:datetime.now(timezone.utc))
        self.pool = ThreadPoolExecutor(max_workers=document_limit, thread_name_prefix='ingest-document')
        # 文档线程池限制同时运行的资料数，模型和 OCR 还有独立资源上限。多份资料并行时，耗时或昂贵的识别过程仍能按单项资源限流。
        self.ocr_semaphore = threading.BoundedSemaphore(ocr_limit)
        saved = store.llm_concurrency_settings()
        self.llm_limit = saved['shared_limit'] if saved is not None else llm_limit
        self.llm_limit_source = ('system' if saved is not None else
                                 'legacy_environment' if llm_limit is not None else 'default')
        self._llm_slots_changed = threading.Condition()
        self._llm_slots_active = Counter()
        self._llm_slot_limits = {}
        service.llm_extraction_slot = self.llm_extraction_slot
        self.active = {}
        self.prefer_small = True
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.document_runner = DocumentIngestRunner(service,store,checkpoints,sources,self.ocr_semaphore,self.stop,file_limit)
        self.thread = None

    def llm_concurrency_settings(self):
        with self._llm_slots_changed:
            return {'shared_limit': self.llm_limit,
                    'unconfigured_model_limit': _UNCONFIGURED_MODEL_LIMIT,
                    'source': self.llm_limit_source}

    def configure_llm_concurrency(self, shared_limit):
        with self._llm_slots_changed:
            self.store.save_llm_concurrency_settings(shared_limit)
            self.llm_limit = shared_limit
            self.llm_limit_source = 'system'
            self._llm_slots_changed.notify_all()
            return self.llm_concurrency_settings()

    @contextmanager
    def llm_extraction_slot(self, config):
        # Revisions sharing an endpoint and model share slots, including older saved
        # tasks. Admit work only when both quotas have free slots.
        key = (config.base_url.rstrip('/'), config.model)
        limit = config.extraction_concurrency
        changed = self._llm_slots_changed
        with changed:
            limits = self._llm_slot_limits.setdefault(key, Counter())
            limits[limit] += 1
        entered = False

        def can_admit():
            shared = self.llm_limit
            default = shared or _UNCONFIGURED_MODEL_LIMIT
            return (self._llm_slots_active[key] < min(value or default for value in limits)
                    and (shared is None or self._llm_slots_active.total() < shared))

        try:
            with changed:
                changed.wait_for(lambda: self.stop.is_set() or can_admit())
                if self.stop.is_set():
                    raise InterruptedError('ingest worker shutdown')
                self._llm_slots_active[key] += 1
                entered = True
            yield
        finally:
            with changed:
                if entered:
                    self._llm_slots_active[key] -= 1
                    if not self._llm_slots_active[key]:
                        del self._llm_slots_active[key]
                limits[limit] -= 1
                if not limits[limit]:
                    del limits[limit]
                if not limits:
                    del self._llm_slot_limits[key]
                changed.notify_all()

    def _stopped(self):
        if getattr(getattr(self.store,'repo',None),'closed',False):
            self.stop.set()
            self.pool.shutdown(wait=False,cancel_futures=True)
        return self.stop.is_set()

    def start(self):
        if self._stopped():
            return
        if self.thread is not None:
            return
        self.store.recover_expired()
        self.thread = threading.Thread(target=self._loop, name='ingest-dispatch', daemon=True)
        self.thread.start()

    def _loop(self):
        while not self._stopped():
            try:
                self.run_once()
            except Exception:
                if self._stopped():
                    break
                LOG.exception('批量摄取调度失败，稍后重试')
            self.stop.wait(1)

    def run_once(self):
        with self.lock:
            if self._stopped():return
            for item_id,(future,item) in list(self.active.items()):
                if future.done():
                    del self.active[item_id]
                else:
                    self.store.heartbeat(item_id,self.owner,item['lease_token'],self.lease_seconds)
            self.store.recover_expired()
            if self._stopped() or len(self.active) >= self.document_limit:
                return
            candidates = {True: deque(), False: deque()}
            for batch in self.store.running_batches():
                candidates[batch['small']].append(batch)
            while len(self.active) < self.document_limit and not self._stopped():
                group = candidates[self.prefer_small] or candidates[not self.prefer_small]
                if not group:
                    break
                batch = group[0]
                item = self.store.claim(batch['id'], self.owner, self.lease_seconds)
                if item is None:
                    group.popleft()
                    continue
                future = self.pool.submit(self._run, item, batch['settings'])
                self.active[item['id']] = (future, item)
                # Alternate successful claims across size groups. Idle capacity can
                # be borrowed by either group, and no in-flight work is preempted.
                self.prefer_small = not batch['small']
                group.rotate(-1)

    def _run(self,item,settings):
        with log_context(project_id=item['project_id'], batch_id=item['batch_id'],
                         item_id=item['id'], document_id=item.get('document_id')):
            return self._process_document(item, settings)

    # 文档级执行期间持续续租。重试与失败的状态更新必须由当前持有者提交。
    def _process_document(self, item, settings):
        started = perf_counter()
        LOG.info('批量摄取开始 · 已自动重试=%s 次', item.get('auto_retry_count', 0))
        try:
            if self._stopped():return
            result=self.document_runner.run(item,settings,self.owner)
            if self._stopped():return
            # 完成状态必须和这次领取对应。即使后台已计算出结果，租约失效后也交由接管者决定最后状态。
            saved = self.store.finish(item['id'],self.owner,item['lease_token'],'succeeded',
                result=result, stage='completed', progress=100)
            LOG.info('%s · 耗时=%.1f ms · 复用已有结果=%s',
                     '批量摄取完成' if saved else '摄取结果未保存，租约已失效',
                     (perf_counter() - started) * 1000, result.get('replayed', False))
        except Exception as exc:
            if self._stopped():return
            error=classify_error(exc)
            if self.store.lease_valid(item['id'],self.owner,item['lease_token']):
                try:self.document_runner.mark_failure(item,self.owner,error)
                except (ValueError,RuntimeError):pass
            count=item['auto_retry_count']
            # 短暂的外部故障安排有上限的退避重试，输入或配置不合适则进入失败状态，用户可先处理原因。
            delay=retry_delay(count) if error.retryable else None
            status='retry_wait' if delay is not None else 'failed'
            next_time=(self.clock()+timedelta(seconds=delay)).isoformat() if delay is not None else None
            saved=self.store.finish(item['id'],self.owner,item['lease_token'],status,
                stage=error.stage,error_code=error.code,error_message=error.message,public_error=error.message,
                failed_chunk_ordinal=getattr(exc,'failed_chunk_ordinal',None),
                auto_retry_count=count+(1 if delay is not None else 0), next_retry_at=next_time)
            LOG.warning('%s · 阶段=%s 错误码=%s 重试等待=%s 秒 耗时=%.1f ms · %s',
                        '摄取等待重试' if delay is not None else '摄取失败',
                        error.stage, error.code, delay if delay is not None else '-',
                        (perf_counter() - started) * 1000, failure_location(exc))
            if saved:
                # 只有当前执行者成功保存了结果才统计。如果最近过多文件遇到同类故障，就暂停整个批次，避免继续消耗相同依赖。
                observations=self.store.recent_outcomes(item['batch_id'])
                if should_pause(observations,
                    minimum=max(5,int(os.getenv('KNOWLEDGE_INGEST_CIRCUIT_MINIMUM','5'))),
                    ratio=float(os.getenv('KNOWLEDGE_INGEST_CIRCUIT_RATIO','.6'))):
                    self.store.pause_for_error(item['project_id'],item['batch_id'],error.code)
                    LOG.warning('批次因同类错误频繁发生而暂停 · 错误码=%s', error.code)
        finally:
            if not self._stopped():
                self.store.release_paused(item['id'],self.owner,item['lease_token'])
            else:
                LOG.info('摄取执行器正在停止 · 耗时=%.1f ms', (perf_counter() - started) * 1000)

    def close(self):
        self.stop.set()
        with self._llm_slots_changed:
            self._llm_slots_changed.notify_all()
        if self.thread is not None:
            self.thread.join(timeout=5)
        # Wait while retaining the repository and heartbeat, so in-flight commits stay fenced.
        with self.lock:
            pending=[future for future,item in self.active.values() if not future.done()]
        if pending:
            wait(pending,timeout=float(os.getenv('KNOWLEDGE_INGEST_SHUTDOWN_SECONDS','5')))
        try:
            if not getattr(getattr(self.store,'repo',None),'closed',False):
                self.store.interrupt_owner(self.owner)
        finally:
            self.pool.shutdown(wait=False,cancel_futures=True)
