"""Persisted tasks with PostgreSQL leases and bounded local consumers.

Application jobs use registered handlers and durable inputs. The callable
submit/_run seam remains for old in-process diagnostic consumers only.
SSE is local to an instance; persisted receipts remain the shared truth.
"""
# PostgreSQL 管理任务领取和续租，本地执行器限制同时处理的任务数量。
from concurrent.futures import ThreadPoolExecutor
import logging
import queue as queue_lib
import threading
import time
import sys
import traceback
from pathlib import Path
from uuid import uuid4
from datetime import datetime, timedelta, timezone
from ..core.database_errors import InterfaceError, OperationalError
from ..core.time import utc_now
from ..core.logging import copy_log_context, failure_location, log_context
from ..repository.task_store import TaskStore
from ..utils.diagnostics import redact

LOG = logging.getLogger(__name__)
TASK_LEASE_SECONDS = 180


class _SyncShutdown(RuntimeError):
    """An incremental regulatory sync stopped at a progress checkpoint."""


def concise(value,limit=1200):
    text=redact(value)
    return text if len(text)<=limit else text[:limit]+'…（详细信息已保存在文档收据）'


class Jobs:
    def __init__(self,repository,heartbeat_seconds=30, *, handlers=None, workers=2, llm_models=None):
        self.llm_models = llm_models
        self.repo=repository
        self.lock=threading.RLock()
        self.heartbeat_seconds=heartbeat_seconds
        self.executor=ThreadPoolExecutor(max_workers=workers,thread_name_prefix='knowledge-job')
        self.handlers = dict(handlers or {})
        self.completion_handlers = {}
        self.owner = str(uuid4())
        self.stopped = threading.Event()
        self.workers = []
        self.worker_count = workers
        # 发布-订阅：job_id -> [Queue,...]；跨线程传递进度事件
        self._subscribers={}

    def start(self):
        with self.lock:
            if self.workers or not self.handlers or self.stopped.is_set():
                return
            for index in range(self.worker_count):
                worker = threading.Thread(target=self._consume,
                    name=f'knowledge-durable-{index}', daemon=True)
                worker.start()
                self.workers.append(worker)

    def enqueue(self, kind, payload, project_id=None):
        if kind not in self.handlers:
            raise ValueError('任务类型没有注册持久处理器')
        job = dict(id=str(uuid4()), kind=kind, project_id=project_id,
                   payload=payload, status='queued', progress=0, logs=['已排队'],
                   created_at=utc_now(), attempts=0)
        self.repo.save_artifact('job', job)
        with log_context(task_id=job['id'], project_id=project_id, task_kind=kind):
            LOG.info('后台任务已排队')
        self.start()
        return job

    def recent(self, *, limit):
        return TaskStore(self.repo).recent_jobs(limit=limit)

    def control(self, job_id, action):
        job = self.repo.get_artifact('job', job_id)
        if action != 'cancel' and job.get('kind') not in self.handlers:
            raise ValueError('旧任务缺少持久参数，需重新提交')
        return self.repo.control_task('job', job_id, action)

    def enqueue_index(self, project_id, *, automatic=False):
        job = dict(id=str(uuid4()), kind='semantic_index', project_id=project_id,
            payload={'rebuild': True}, status='queued', progress=0,
            logs=['自动建立检索索引' if automatic else '已提交检索索引重建'],
            created_at=utc_now(), attempts=0)
        result = self.repo.projections.enqueue_index_job(job, automatic=automatic)
        if result is not None:
            with log_context(task_id=job['id'], project_id=project_id, task_kind=job['kind']):
                LOG.info('索引任务已排队 · 自动提交=%s', automatic)
            self.start()
        return result

    def enqueue_index_reconciliation(self, project_id, payload):
        job = dict(id=str(uuid4()), kind='index_reconciliation', project_id=project_id,
                   payload=payload, status='queued', progress=0, logs=['检索索引校验已排队'],
                   created_at=utc_now(), attempts=0)
        result = self.repo.projections.enqueue_reconciliation(job)
        self.start()
        return result

    def _consume(self):
        while not self.stopped.is_set():
            if getattr(self.repo, 'closed', False):
                return
            try:
                task = self.repo.claim_task('job', self.owner, lease_seconds=TASK_LEASE_SECONDS)
                if task is not None:
                    self._run_durable(task)
                    continue
            except Exception:
                if getattr(self.repo, 'closed', False):
                    return
                # A transient DB failure must not terminate a queue consumer.
                LOG.exception('领取或执行后台任务失败，稍后重试')
            self.stopped.wait(1)

    def _run_durable(self, task):
        with log_context(task_id=task['id'], project_id=task.get('project_id'),
                         task_kind=task['kind']):
            return self._execute_durable(task)

    def _execute_durable(self, task):
        started = time.monotonic()
        is_index = task['kind'] == 'semantic_index'
        last_progress_at = started
        last_progress = None
        progress_lock = threading.Lock()
        LOG.info('开始执行后台任务 · 尝试次数=%s', task.get('attempts', '-'))
        heartbeat_stop = threading.Event()
        lost = threading.Event()

        def persist(updates):
            saved = self.repo.update_task('job', task, updates)
            if saved is None:
                LOG.warning('后台任务进度或结果写入被拒绝 · 阶段=%s · 请求状态=%s',
                            redact(task.get('stage', '-')), updates.get('status', '-'))
                lost.set()
                raise RuntimeError('任务已取消或租约已失效')
            task.update(saved)

        def progress(stage, percent=None):
            nonlocal last_progress_at, last_progress
            stage = redact(stage)
            percent = percent if percent is not None else task['progress']
            with progress_lock:
                if task['kind'] in ('regulatory_sync', 'regulatory_llm_review') and self.stopped.is_set() and not lost.is_set():
                    raise _SyncShutdown('执行器关闭，法规对照将从检查点继续')
                if lost.is_set() or self.stopped.is_set():
                    raise RuntimeError('任务已取消或执行器已关闭')
                if is_index and (stage, percent) != last_progress:
                    last_progress = (stage, percent)
                    last_progress_at = time.monotonic()
            task['logs'].append(f'[{utc_now()}] {stage}')
            persist({'stage': stage, 'stage_started_at': utc_now(),
                     'logs': task['logs'][-2000:],
                     'progress': percent,
                     'elapsed_seconds': round(time.monotonic() - started, 1)})
            self._publish(task['id'], 'progress', {
                'stage': stage, 'percent': task['progress']})
            LOG.debug('任务进度 · 阶段=%s 进度=%s%% 已运行=%.1f ms', redact(stage),
                      task['progress'], (time.monotonic() - started) * 1000)

        def heartbeat():
            interval = min(self.heartbeat_seconds, 30)
            wait_seconds = interval
            lease_until = datetime.fromisoformat(task['lease_until'])
            failed_renewals = 0
            while not heartbeat_stop.wait(wait_seconds):
                if self.stopped.is_set() or lost.is_set():
                    return
                if datetime.now(timezone.utc) >= lease_until:
                    LOG.warning('后台任务租约到期 · 租约截止=%s · 连续续租异常=%s · 阶段=%s · 进度=%s%%',
                                lease_until.isoformat(), failed_renewals,
                                redact(task.get('stage', '-')), task.get('progress', '-'))
                    lost.set()
                    return
                with progress_lock:
                    idle_seconds = time.monotonic() - (last_progress_at if is_index else started)
                    timed_out = idle_seconds > 3600
                    if timed_out:
                        lost.set()
                if timed_out:
                    error = '索引任务超过 3600 秒无进展，需重试' if is_index else '任务执行超过 3600 秒，需重试'
                    LOG.warning('后台任务超时 · 原因=%s · 计时=%.1f 秒 · 阶段=%s · 进度=%s%%',
                                'no_progress' if is_index else 'execution_timeout', idle_seconds,
                                redact(task.get('stage', '-')), task.get('progress', '-'))
                    try:
                        self.repo.update_task('job', task,
                            {'status': 'failed', 'error': error, 'error_type': 'TaskTimeout'})
                    except (OperationalError, InterfaceError) as exc:
                        LOG.warning('后台任务超时状态写入失败 · SQLSTATE=%s · %s',
                                    getattr(exc, 'sqlstate', None) or '-', failure_location(exc))
                    return
                lease = (datetime.now(timezone.utc) + timedelta(seconds=TASK_LEASE_SECONDS)).isoformat(
                    timespec='microseconds').replace('+00:00', 'Z')
                renewal_started = time.monotonic()
                try:
                    saved = self.repo.update_task('job', task,
                        {'lease_until': lease, 'heartbeat_at': utc_now()})
                except (OperationalError, InterfaceError) as exc:
                    failed_renewals += 1
                    remaining = max(0, (lease_until - datetime.now(timezone.utc)).total_seconds())
                    wait_seconds = min(interval, 5, remaining)
                    LOG.warning(
                        '后台任务续租暂时失败 · SQLSTATE=%s · 连续异常=%s · 租约剩余=%.1f 秒 '
                        '· 续租耗时=%.1f ms · %s',
                        getattr(exc, 'sqlstate', None) or '-', failed_renewals, remaining,
                        (time.monotonic() - renewal_started) * 1000, failure_location(exc))
                    continue
                if heartbeat_stop.is_set():
                    return
                if saved is None:
                    LOG.warning('后台任务续租被拒绝 · 上次确认的租约截止=%s · 续租耗时=%.1f ms',
                                lease_until.isoformat(), (time.monotonic() - renewal_started) * 1000)
                    lost.set()
                    return
                lease_until = datetime.fromisoformat(saved['lease_until'])
                if failed_renewals:
                    LOG.info('后台任务续租恢复 · 连续异常=%s · 新租约截止=%s',
                             failed_renewals, lease_until.isoformat())
                failed_renewals = 0
                wait_seconds = interval
                LOG.debug('任务仍在执行 · 阶段=%s 进度=%s%% 已运行=%.1f ms',
                          redact(task.get('stage', '-')), task.get('progress', '-'),
                          (time.monotonic() - started) * 1000)

        monitor = threading.Thread(target=copy_log_context().run, args=(heartbeat,), daemon=True)
        monitor.start()
        try:
            progress('开始执行', 5)
            fn = self.handlers[task['kind']]
            completion = queue_lib.Queue(maxsize=1)

            def execute():
                try:
                    from ..core.llm_config import bound_llm
                    from contextlib import nullcontext
                    binding = nullcontext()
                    usage = nullcontext()
                    options = task['payload'].get('options', task['payload'])
                    if (self.llm_models is not None and task['kind'] in ('ingest', 'ingest_upload')
                            and options.get('extraction_mode', 'ontology') != 'documents'):
                        from .llm_runtime import pin_project_llm, using_llm
                        config = pin_project_llm(self.llm_models, 'job:' + task['id'], task.get('project_id'))
                        persist({'llm': config.public_identity()})
                        binding = bound_llm(config)
                        usage = using_llm(self, config)
                    with usage, binding:
                        value = fn(task['payload'], task.get('project_id'), progress, task['id'])
                    completion.put((True, value))
                except BaseException as exc:
                    completion.put((False, exc))

            # Blocking integrations cannot monopolize a consumer slot forever.
            # Cancellation is cooperative at their next progress checkpoint.
            threading.Thread(target=copy_log_context().run, args=(execute,), daemon=True,
                             name='knowledge-task-' + task['id']).start()
            status_read_failed = False
            while True:
                if lost.is_set() or self.stopped.is_set():
                    return
                try:
                    success, result = completion.get(timeout=1)
                    break
                except queue_lib.Empty:
                    try:
                        current = self.repo.get_artifact('job', task['id'])
                    except (OperationalError, InterfaceError) as exc:
                        if not status_read_failed:
                            LOG.warning('后台任务状态查询暂时失败 · SQLSTATE=%s · %s',
                                        getattr(exc, 'sqlstate', None) or '-', failure_location(exc))
                        status_read_failed = True
                        continue
                    except KeyError:
                        LOG.warning('后台任务停止 · 原因=task_missing')
                        lost.set()
                        return
                    status_read_failed = False
                    status = current['status']
                    reason = None
                    if status != 'running':
                        reason = 'status_changed'
                    elif current.get('lease_token') != task['lease_token']:
                        reason = 'lease_replaced'
                    if reason:
                        LOG.info('后台任务停止 · 原因=%s · 当前状态=%s · 租约截止=%s · 最后心跳=%s',
                                 reason, status, current.get('lease_until') or '-',
                                 current.get('heartbeat_at') or '-')
                        lost.set()
                        return
            if not success:
                raise result
            if lost.is_set():
                return
            # The result is ready. The store checks the lease again during the final write.
            heartbeat_stop.set()
            persist({'status': 'completed', 'result': result, 'progress': 100,
                     'completed_at': utc_now()})
            self._publish(task['id'], 'completed', {'status': 'completed', 'progress': 100})
            LOG.info('后台任务完成 · 耗时=%.1f ms', (time.monotonic() - started) * 1000)
            follow_up = self.completion_handlers.get(task['kind'])
            if follow_up is not None and not self.stopped.is_set():
                try:
                    follow_up(task.get('project_id'), completed_job_id=task['id'])
                except Exception as exc:
                    # The result is already committed. A dispatch failure must
                    # not turn it into a failed job.
                    LOG.warning('后续任务排队失败 · %s', failure_location(exc))
        except _SyncShutdown:
            # Only release after the handler stopped. A still-running handler
            # keeps its lease until expiry. The store also fences user cancellation.
            heartbeat_stop.set()
            if not lost.is_set():
                self.repo.update_task('job', task, {
                    'status': 'queued', 'owner': None, 'lease_token': None, 'lease_until': None,
                    'stage': '等待从法规对照检查点继续'})
        except Exception as exc:
            LOG.warning('后台任务失败 · 耗时=%.1f ms · %s',
                        (time.monotonic() - started) * 1000, failure_location(exc))
            if not lost.is_set():
                self.repo.update_task('job', task, {
                    'status': 'failed', 'error': concise(exc),
                    'error_type': type(exc).__name__, 'failed_stage': task.get('stage')})
                self._publish(task['id'], 'failed', {'status': 'failed', 'error': concise(exc)})
        finally:
            heartbeat_stop.set()
            if self.stopped.is_set() and not lost.is_set():
                LOG.info('后台任务执行器正在关闭 · 耗时=%.1f ms',
                         (time.monotonic() - started) * 1000)

    # ------------------------------------------------------------- 发布-订阅
    def subscribe(self,job_id):
        """订阅某个任务的实时事件，返回一个线程安全队列。"""
        q=queue_lib.Queue(maxsize=2000)
        with self.lock:
            self._subscribers.setdefault(job_id,[]).append(q)
        return q

    def unsubscribe(self,job_id,q):
        """取消订阅（客户端断开时务必调用，避免泄漏）。"""
        with self.lock:
            subs=self._subscribers.get(job_id,[])
            if q in subs:subs.remove(q)
            if not subs:self._subscribers.pop(job_id,None)

    def _publish(self,job_id,event_type,payload):
        """把一个事件广播给该任务的所有订阅者；队列满则跳过（不拖慢任务）。"""
        with self.lock:
            subs=list(self._subscribers.get(job_id,[]))
        message={'event':event_type,**payload}
        for q in subs:
            try:
                q.put_nowait(message)
            except queue_lib.Full:
                pass

    def submit(self,kind,fn,project_id=None):
        with self.lock:
            pending=[j for j in self.repo.list_artifacts('job') if j['status'] in ('queued','running')]
            if len(pending)>=100: raise RuntimeError('任务队列已满')
            job=dict(id=str(uuid4()),kind=kind,project_id=project_id,status='queued',progress=0,logs=['已排队'],created_at=utc_now())
            self.repo.save_artifact('job',job)
            with log_context(task_id=job['id'], project_id=project_id, task_kind=kind):
                LOG.info('进程内任务已排队')
                self.executor.submit(copy_log_context().run,self._run,job,fn)
            return dict(job)

    def _run(self,job,fn):
        started=time.monotonic()
        worker_id=threading.get_ident()
        stopped=threading.Event()
        job_id=job['id']
        def append(message):
            line=f'[{utc_now()}] +{time.monotonic()-started:.1f}s {redact(message)}'
            job['logs'].append(line)
            job['logs']=job['logs'][-2000:]
            LOG.debug('进程内任务进度 · %s', line)
        def progress(stage,percent=None):
            with self.lock:
                append(stage)
                job.update(updated_at=utc_now(),stage=redact(stage),stage_started_at=utc_now(),elapsed_seconds=round(time.monotonic()-started,1))
                if percent is not None: job['progress']=percent
                self.repo.save_artifact('job',job)
            # 实时推给 SSE 订阅者（在锁外，避免阻塞任务线程）
            self._publish(job_id,'progress',{
                'stage':redact(stage),'percent':percent if percent is not None else job['progress'],
                'elapsed_seconds':round(time.monotonic()-started,1)})
        def heartbeat():
            while not stopped.wait(self.heartbeat_seconds):
                frame=sys._current_frames().get(worker_id)
                locations=[] if frame is None else [f'{Path(f.filename).name}:{f.lineno}:{f.name}' for f in traceback.extract_stack(frame)[-8:]]
                del frame
                with self.lock:
                    if job['status']!='running':return
                    job.update(heartbeat_at=utc_now(),elapsed_seconds=round(time.monotonic()-started,1),worker_stack=locations)
                    append('仍在等待当前步骤（非完成进度） · '+job.get('stage','')+' · 执行位置 '+ ' → '.join(locations))
                    self.repo.save_artifact('job',job)
        monitor=threading.Thread(target=copy_log_context().run,args=(heartbeat,),
                                 name='knowledge-job-heartbeat',daemon=True)
        try:
            job['status']='running';progress('开始执行',5)
            monitor.start()
            result=fn(progress)
            with self.lock:job.update(status='completed',result=result)
            progress('处理完成',100)
            # 通知订阅者任务已完成（轻量信号；完整结果前端自行查询，避免大对象/序列化问题）
            self._publish(job_id,'completed',{
                'status':'completed','progress':100,'updated_at':utc_now()})
        except Exception as exc:
            LOG.warning('进程内任务失败 · 耗时=%.1f ms · %s',
                        (time.monotonic()-started)*1000, failure_location(exc))
            with self.lock:
                job.update(status='failed',error=concise(exc),failed_stage=job.get('stage'),error_type=type(exc).__name__,
                           failure_stack=[f'{Path(f.filename).name}:{f.lineno}:{f.name}' for f in traceback.extract_tb(exc.__traceback__)])
            progress('处理失败 · '+type(exc).__name__+' · '+concise(exc))
            self._publish(job_id,'failed',{
                'status':'failed','error':concise(exc),'error_type':type(exc).__name__,
                'updated_at':utc_now()})
        finally:
            stopped.set()

    def close(self):
        self.stopped.set()
        self.executor.shutdown(wait=False, cancel_futures=True)
        for worker in self.workers:
            worker.join(timeout=1)
