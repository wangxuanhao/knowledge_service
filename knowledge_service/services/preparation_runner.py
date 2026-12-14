"""Bounded parse workers with PostgreSQL leases and independent heartbeats."""
# 后台解析受并发限制，独立心跳为耗时的 OCR、ASR 和解析操作维持续租。
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import hashlib
import logging
import os
from pathlib import Path
import tempfile
import threading
import time

from ..core.logging import copy_log_context, failure_location, log_context, log_operation
from ..integrations.document_parser import DOCLING_EXTENSIONS, DocumentParser
from ..integrations.document_package import SingleDocumentPackageReader
from .preparations import fingerprint, recognition_error
from .source_ingest import prepare_source_ingest
from .ingest_retry import classify_error

LOG=logging.getLogger(__name__)


class CachedDocumentParser(DocumentParser):
    """Converters are isolated to one worker thread and one OCR configuration."""
    def __init__(self, *, ocr_semaphore=None, **kwargs):
        super().__init__(**kwargs)
        self.converters={}
        self.ocr_semaphore = ocr_semaphore
        self._pdf_ocr_guard = None

    @contextmanager
    def guard_pdf_ocr(self, guard):
        self._pdf_ocr_guard = guard
        try:
            yield
        finally:
            self._pdf_ocr_guard = None

    def _parse_docling(self, path):
        if path.suffix.lower() != '.pdf' or self.ocr_mode != 'auto' or self.ocr_semaphore is None:
            return super()._parse_docling(path)
        with ExitStack() as resources:
            with log_operation(LOG, '等待 PDF OCR 并发名额'):
                resources.enter_context(self.ocr_semaphore)
            if self._pdf_ocr_guard is not None:
                self._pdf_ocr_guard()
            return super()._parse_docling(path)

    def _new_docling_parser(self,extension=None):
        if extension not in self.converters:
            with log_operation(LOG, f'初始化 Docling 转换器（{extension}）'):
                self.converters[extension]=super()._new_docling_parser(extension)
        return self.converters[extension]


class PreparationRunner:
    def __init__(self,operations,limit=1,ocr_semaphore=None):
        self.operations=operations
        self.store=operations.store
        self.sources=operations.sources
        self.limit=max(1,limit)
        self.pool=ThreadPoolExecutor(max_workers=self.limit,thread_name_prefix='preparation-parse')
        self.docling_limit = max(1, self.limit - 1)
        self.docling_pool = self.pool if self.limit == 1 else ThreadPoolExecutor(
            max_workers=self.docling_limit, thread_name_prefix='preparation-docling')
        self.vector_pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='preparation-vector-warmup')
        self.vector_warmup=None
        self.stop=threading.Event()
        self.thread=None
        self.active={}
        self.local=threading.local()
        self.lock=threading.RLock()
        self.ocr_semaphore=ocr_semaphore
        self.timeout=float(os.getenv('KNOWLEDGE_PREPARATION_TIMEOUT_SECONDS','3600'))
        self.last_cleanup=0

    def start(self):
        if self.thread:return
        self.thread=threading.Thread(target=self._loop,daemon=True,name='preparation-dispatch')
        self.thread.start()

    def _loop(self):
        while not self.stop.is_set():
            try:self.run_once()
            except Exception:
                if not self.stop.is_set():LOG.exception('资料准备调度失败，稍后重试')
            self.stop.wait(.25)

    def run_once(self):
        with self.lock:
            if self.stop.is_set():return
            now=time.monotonic()
            for identifier,(future,task,started) in list(self.active.items()):
                if future.done():
                    del self.active[identifier]
                # 主调度循环可以检测工作线程超时。超时或取消后用状态和租约使迟到结果失效，用户可以修改配置或拆分文件后重试。
                elif now-started>self.timeout:
                    if self.store.update(task,'failed','timeout',error='解析超过服务端时间上限，请重试或拆分原文件'):
                        with log_context(project_id=task['project_id'], task_id=identifier):
                            LOG.warning('资料准备超时 · 耗时=%.1f ms · 上限=%s 秒',
                                        (now-started)*1000,self.timeout)
                else:self.store.heartbeat(task)
            if now-self.last_cleanup>60:
                if self.store.cleanup():self.sources.collect_unreferenced_objects()
                self.last_cleanup=now
            # Docling 的首次加载耗时。为其他格式留一个名额；有空闲时其他格式可使用全部名额。
            # 按最早可领取的任务调度，Docling 在自己的工作线程上复用转换器。
            docling_active = sum(Path(task['original_name']).suffix.lower() in DOCLING_EXTENSIONS
                                 for _, task, _ in self.active.values())
            while len(self.active)<self.limit:
                excluded = DOCLING_EXTENSIONS if docling_active >= self.docling_limit else ()
                task = self.store.claim(excluded_extensions=excluded)
                if not task:break
                uses_docling = Path(task['original_name']).suffix.lower() in DOCLING_EXTENSIONS
                pool = self.docling_pool if uses_docling else self.pool
                self.active[task['id']]=(pool.submit(self._run,task),task,time.monotonic())
                docling_active += uses_docling

    def _guard(self,task,stage=None):
        if self.stop.is_set() or not self.store.heartbeat(task,stage):raise InterruptedError('parse lease cancelled or expired')
        # 续租成功仍需确认配置一致。若模型或解析设置变了，已有预览不再代表这次请求，要让用户重新开始解析。
        current=fingerprint(task['options']['_file_sha256'],task['original_name'],task['options'].get('parse_config',{}),
                            media_profile_ids=task['options'].get('_media_profile_ids'))
        if current!=task['fingerprint']:raise ValueError('解析器或模型配置已变化，请重新开始解析')

    def _run(self,task):
        with log_context(project_id=task['project_id'], task_id=task['id'],
                         file_id=task['file_id'], task_kind='preparation'):
            return self._prepare(task)

    def _schedule_vector_warmup(self, task, encoder, heading, chunks):
        with self.lock:
            # Published chunks can always be encoded by normal index delivery.
            if self.stop.is_set() or (self.vector_warmup and not self.vector_warmup.done()):
                return
            self.vector_warmup = self.vector_pool.submit(
                copy_log_context().run, self._warm_vectors, task, encoder, heading, chunks)

    def _warm_vectors(self, task, encoder, heading, chunks):
        from .project_embeddings import use_encoder

        try:
            with log_operation(LOG, '预计算资料切片向量'), use_encoder(encoder):
                for start in range(0, len(chunks), 64):
                    if self.stop.is_set():
                        return
                    encoder.encode([heading + '\n' + chunk['text'] for chunk in chunks[start:start + 64]])
            outcome = {'status': 'ready', 'model': encoder.identity, 'chunks': len(chunks), 'heading': heading}
        except Exception as exc:
            from ..utils.diagnostics import redact
            outcome = {'status': 'failed', 'model': encoder.identity, 'error': redact(exc)}
            LOG.warning('切片向量预计算失败，提交后由索引任务重试: %s', redact(exc))

        if not self.stop.is_set():
            try:
                self.store.finish_vector_warmup(task, outcome)
            except Exception as exc:
                if not self.stop.is_set():
                    LOG.warning('切片向量预热状态保存失败 · %s', failure_location(exc))

    def _prepare(self, task):
        started = time.monotonic()
        suffix = Path(task['original_name']).suffix.lower()
        LOG.info('资料准备开始 · 格式=%s', suffix)
        from .project_embeddings import encoder_for, use_encoder
        embedding = ExitStack()
        try:
            with log_operation(LOG, '解析资料向量模型配置'):
                encoder = encoder_for(self.operations.service, task['project_id'], document=True)
            embedding.enter_context(use_encoder(encoder))
            with log_operation(LOG, '读取待解析文件'):
                data=self.store.file(task['file_id'])
                task['options']['_file_sha256']=hashlib.sha256(data).hexdigest()
            self._guard(task,'parsing')
            config=task['options'].get('parse_config',{})
            mode=config.get('ocr_mode',os.getenv('KG_DOCUMENT_OCR_MODE','auto'))
            runtime=fingerprint('','',config)
            # 解析器可能包含昂贵的加载状态，按工作线程和配置复用。线程间保持独立，更换配置时再初始化对应对象。
            if getattr(self.local,'runtime',None)!=runtime:
                self.local.parser=CachedDocumentParser(
                    ocr_mode=mode, max_upload_bytes=self.operations.batches.limits.max_file_bytes,
                    ocr_semaphore=self.ocr_semaphore,
                )
                from .source_documents import SourceDocumentService
                from ..integrations.image_ocr import RapidOCRAdapter
                from ..integrations.video_asr import FunASRAdapter
                ocr=self.sources.image_ocr.adapter
                asr=self.sources.video_asr.adapter
                self.local.sources=SourceDocumentService(self.operations.service.repository,self.sources.object_store,
                    ocr_adapter=RapidOCRAdapter() if type(ocr) is RapidOCRAdapter else ocr,
                    asr_adapter=FunASRAdapter() if type(asr) is FunASRAdapter else asr,
                    remote_image_importer=self.sources.remote_image_importer,
                    model_profiles=getattr(self.sources, 'model_profiles', None))
                self.local.runtime=runtime
            parser=self.local.parser
            sources=self.local.sources
            if suffix=='.zip':
                reader=SingleDocumentPackageReader(parser=parser)
                reader.validate_upload(data)
                with log_operation(LOG, '解析知识包'):
                    package=reader.read(data,task['original_name'])
                prepared=sources.prepare_package(data,task['original_name'],package['documents'][0],package.get('root_prefix',''))
            else:
                with tempfile.TemporaryDirectory(prefix='preparation-') as directory:
                    path=Path(directory)/('source'+suffix)
                    path.write_bytes(data)
                    self._guard(task,'parsing')
                    with parser.guard_pdf_ocr(lambda: self._guard(task, 'parsing')), log_operation(LOG, '解析文档结构和正文'):
                        parsed=parser.parse(path,task['original_name'])
                prepared=sources.prepare(data,task['original_name'],text=parsed.text,assets=parsed.assets,metadata=parsed.metadata,provenance=parsed.provenance)
            self._guard(task,'preparing_source')
            LOG.debug('文档解析完成，开始保存原文和附件')
            prepared['parsed'].setdefault('metadata',{})['preparation_task_id']=task['id']
            source=sources.publish(task['project_id'],'preparation-'+task['id'],prepared)
            self._guard(task,'preparing_text')
            def progress():
                media='transcribing' if suffix in ('.mp4','.webm') else 'ocr'
                self._guard(task,media)
            parse_options={key:value for key,value in task['options'].items() if not key.startswith('_') and key!='parse_config'}
            parse_options['title']=parse_options.get('title') or task['original_name']
            parse_options['parse_config']={'ocr_mode':mode}
            # Preparation produces reviewable content regardless of the later
            # knowledge extraction mode. Recognition failures block publication.
            # 准备阶段只生产可核对的正文、媒体与切片。正式抽取模式由用户之后确认的设置决定，准备任务不会提前写入实体或关系。
            parse_options['extraction_mode']='documents'
            with log_operation(LOG, '识别附件并生成切片'):
                chunks,text,warnings=prepare_source_ingest(sources,task['project_id'],source,parse_options,
                    ocr_semaphore=self.ocr_semaphore,progress=progress,strict_media=True,
                    media_profile_ids=task['options'].get('_media_profile_ids'))
            self._guard(task,'saving_result')
            LOG.debug('资料切片完成 · 字符数=%d 切片数=%d 警告数=%d',
                      len(text),len(chunks),len(warnings))
            error=recognition_error({'warnings':warnings})
            # 附件识别失败会阻止准备结果完成。保留具体错误可以让用户修复原件或识别环境，补齐正文后再确认入库。
            if error:
                from ..integrations.document_parser import DocumentParseError
                raise DocumentParseError(error['code'],error.get('message') or '附件识别未完成，请重试')
            if not text.strip() and not source['assets']:
                from ..integrations.document_parser import DocumentParseError
                error=next((w for w in warnings if isinstance(w,dict) and w.get('code','').startswith(('ocr_','asr_')) and w.get('code')!='ocr_disabled'),None)
                if error:raise DocumentParseError(error['code'],error.get('message') or '识别未完成，请检查模型后重试')
                raise ValueError('未识别到可审核的正文，请检查原件或识别模型')
            result=dict(text=text,chunks=chunks,warnings=warnings,source_version_id=source['id'],
                chunk_settings={k:parse_options[k] for k in ('chunk_size','chunk_overlap','chunk_strategy')})
            can_warm_vectors = encoder is not None and getattr(encoder, 'semantic', False)
            result['vectorization'] = {'status': 'pending' if can_warm_vectors else 'unavailable'}
            # Store the reviewable result before warming the index cache.
            with log_operation(LOG, '保存资料准备结果'):
                saved = self.store.update(task,'completed','completed',result=result)
            if saved:
                LOG.info('资料准备完成 · 耗时=%.1f ms', (time.monotonic()-started)*1000)
            else:
                LOG.info('资料准备结果未保存，任务状态已变化 · 耗时=%.1f ms',
                         (time.monotonic()-started)*1000)
                return
            if can_warm_vectors:
                from ..domain.search_projection import document_heading
                # Use the uploaded container name for both ZIP preview and publication.
                heading = document_heading(parse_options['title'], task['original_name'])
                self._schedule_vector_warmup(task, encoder, heading, chunks)
        except InterruptedError:
            self.store.acknowledge_cancel(task)
            LOG.info('资料准备中断 · 耗时=%.1f ms', (time.monotonic()-started)*1000)
        except Exception as exc:
            public=classify_error(exc)
            LOG.warning('资料准备失败 · 阶段=%s 错误码=%s 耗时=%.1f ms · %s',
                        public.stage, public.code, (time.monotonic()-started)*1000,
                        failure_location(exc))
            message=public.message
            from ..integrations.document_parser import DocumentParseError
            if isinstance(exc,DocumentParseError):message=exc.message
            from ..integrations.image_ocr import OCRError
            from ..integrations.video_asr import ASRError
            if isinstance(exc,(OCRError,ASRError)):message=str(exc)
            if isinstance(exc,ValueError) and '未识别' in str(exc):message=str(exc)
            self.store.update(task,'failed','failed',error=message)
        finally:
            embedding.close()

    def close(self):
        self.stop.set()
        if self.thread:self.thread.join(timeout=3)
        with self.lock:
            for future,task,started in self.active.values():self.store.interrupt(task)
        self.pool.shutdown(wait=False,cancel_futures=True)
        if self.docling_pool is not self.pool:
            self.docling_pool.shutdown(wait=False,cancel_futures=True)
        self.vector_pool.shutdown(wait=False,cancel_futures=True)
