"""One leased document, immutable source and raw slice receipts."""
from contextlib import contextmanager,nullcontext
import hashlib
import logging
import os
from pathlib import Path
import tempfile

from ..models import Ingest, UploadOptions
from ..integrations.document_parser import DocumentParser
from .chunking import split_source_blocks, split_mapped_chunks
from .ingest_checkpoints import checkpoint_fingerprint
from ..core.llm_config import current_llm
from ..core.logging import log_operation
from ..core.time import utc_now
from ..utils.ingest_runs import readiness
from .llm_runtime import llm_operation

LOG = logging.getLogger(__name__)
_PUBLICATION_STAGE = 'document_publication'


def _publication_identity(item):
    return dict(project_id=item['project_id'], document_id=item['document_id'],
                batch_item_id=item['id'], document_generation=item.get('document_generation', 0),
                source_version_id=item['source_version_id'])


def _published_generation(document, item):
    metadata = (document or {}).get('metadata', {})
    return metadata.get('status') == 'ready' and metadata.get('document_generation', 0) == item.get('document_generation', 0)


class DocumentCheckpointContext:
    def __init__(self, store, checkpoints, item, owner, sources, chunks, halt=None, mode=None):
        self.store, self.checkpoints, self.item = store, checkpoints, item
        self.owner, self.sources, self.chunks = owner, sources, chunks
        self.file_hash = item['file_sha256']
        self.ontology_fingerprint = None
        self.halt=halt
        self.expected_active_ontology=None
        self.ontology_checked=False
        self.mode=mode
        self.runtime_identity=self._runtime_identity()
        self._progress = item.get('progress') or 0
        self._stage = None

    def _runtime_identity(self):
        root=Path(__file__).resolve().parents[1]
        versions=['integrations/markdown_parser.py','services/chunking.py','services/image_ocr.py',
                  'integrations/video_asr.py','integrations/video_asr_worker.py','services/video_asr.py']
        settings=()
        if self.mode!='documents':
            versions.append('integrations/semantica_adapter.py')
            config=current_llm()
            settings=(config.model,config.base_url,str(config.max_tokens))
        return settings,tuple((name,(root/name).stat().st_mtime_ns,(root/name).stat().st_size) for name in versions)

    def guard(self):
        if self.halt is not None and self.halt.is_set():
            raise InterruptedError('ingest worker shutdown')
        # 长任务运行期间可能切换模型或识别配置。发现配置变更时终止当前代际，避免把不同设定的切片混在同一个处理结果里。
        if self._runtime_identity()!=self.runtime_identity:
            error=ValueError('ingest configuration changed during execution')
            error.code='checkpoint_incompatible'
            raise error
        if not self.store.lease_valid(self.item['id'], self.owner, self.item['lease_token']):
            raise ValueError('stale ingest lease')

    def commit_guard(self):
        return self.store.commit_guard(self.item['id'], self.owner, self.item['lease_token'])

    def update_progress(self, stage, progress):
        progress = max(self._progress, progress)
        if stage == self._stage and progress == self._progress:
            return
        self.store.update_progress(self.item['id'], self.owner, self.item['lease_token'],
                                   stage=stage, progress=progress)
        self._stage, self._progress = stage, progress
        LOG.debug('摄取进度 · 阶段=%s 进度=%.1f%%', stage, progress)

    @contextmanager
    # 耗时阶段之后，在正式写入边界重新校验文档租约。
    def formal_guard(self):
        self.guard()
        with self.commit_guard():
            if self.ontology_checked:
                from ..repository import OntologyNotPublished
                try:active=self.store.repo.get_ontology(self.item['project_id'])['id']
                except OntologyNotPublished:active=None
                if active!=self.expected_active_ontology:
                    error=ValueError('ontology changed during extraction')
                    error.code='ontology_version_changed'
                    raise error
            yield
            self.guard()

    # 按切片序号和输入指纹复用成功的抽取回执，故障恢复时可跳过已完成的模型调用。
    def execute(self, ordinal, fingerprint, extract, *, window=None):
        self.guard()
        index, total = (window['root'], window['total']) if window else (ordinal, len(self.chunks))
        text = window['text'] if window else self.chunks[ordinal]['text']
        old = self.checkpoints.get(self.item['document_id'], ordinal, fingerprint)
        if old:
            from copy import deepcopy
            LOG.debug('已复用抽取检查点 · 范围=%d/%d', index+1, total)
            return deepcopy(old['output'])
        # 同一处理代际下的切片若发现另一配置留下的回执，就要求调用方明确重启或检查设置，避免错用旧输出。
        if self.checkpoints.has_other_configuration(self.item['document_id'],ordinal,
                self.item.get('document_generation',0),fingerprint):
            error=ValueError('checkpoint configuration changed')
            error.code='checkpoint_incompatible'
            raise error
        if (self.item.get('retry_mode')=='retry_failed_chunks'
                and ordinal!=self.item.get('failed_chunk_ordinal')):
            error=ValueError('未完成的切片需要从检查点继续')
            error.code='checkpoint_pending'
            raise error
        # Report the work already completed before blocking on the model.
        self.update_progress('extracting', 15 + 60 * index / total)
        try:
            with log_operation(LOG, f'抽取范围 {index+1}/{total}'):
                output = extract()
        except Exception as exc:
            exc.failed_chunk_ordinal = ordinal
            raise
        if self.halt is not None and self.halt.is_set():
            raise InterruptedError('ingest worker shutdown')
        # 模型调用期间可能丢失租约。写入抽取回执前重新锁定并核验领取权，成功的输出才为后续重试所用。
        with self.store.checkpoint_guard(self.item['id'],self.owner,self.item['lease_token']):
            self.checkpoints.put(self.item['document_id'], ordinal, fingerprint, output,
                batch_item_id=self.item['id'], attempt=self.item['attempt'],
                document_generation=self.item.get('document_generation',0),
                chunk_sha256=hashlib.sha256(text.encode()).hexdigest())
            if (window is None or (window['tail'] and not output.get('split_required'))) and self.store.lease_valid(
                    self.item['id'],self.owner,self.item['lease_token']):
                self.update_progress('extracting', 15 + 60 * (index + 1) / total)
        LOG.debug('已保存抽取检查点 · 范围=%d/%d', index+1, total)
        from copy import deepcopy
        return deepcopy(output)

    def discovery_window_plan(self, source_hash, budget, build):
        item=self.item
        repo=self.store.repo
        key=(item['source_version_id'],item['id'],'discovery_window_plan',
             checkpoint_fingerprint(text=source_hash,budget=budget,generation=item.get('document_generation',0)))
        saved=repo.get_ingest_stage_output(*key)
        if saved is not None:
            return saved
        self.guard()
        plan=build()
        with self.store.checkpoint_guard(item['id'],self.owner,item['lease_token']):
            return repo.store_ingest_stage_output(item['project_id'],*key,plan)

    def map_chunks(self, project_id, saved):
        for row, chunk in zip(saved, self.chunks):
            if chunk.get('source_spans'):
                self.sources.store.add_spans(project_id, self.item['source_version_id'],
                    row['version_id'], chunk['source_spans'])

    def record_publication(self, document, records, summary, settings):
        # The formal transaction owns the receipt. Retries need only immutable
        # output IDs, even if the original process did not finish its batch item.
        identity = _publication_identity(self.item)
        configuration = checkpoint_fingerprint(settings=settings, runtime=self.runtime_identity,
                                                active_ontology=self.expected_active_ontology)
        self.store.repo.store_ingest_stage_output(
            self.item['project_id'], document['version_id'], self.item['document_id'], _PUBLICATION_STAGE,
            checkpoint_fingerprint(**identity), {
                **identity, 'configuration_fingerprint': configuration,
                'document_version_id': document['version_id'],
                'output_version_ids': [row['version_id'] for row in records],
                'summary': summary,
            })


class DocumentIngestRunner:
    def __init__(self, service, store, checkpoints, sources, ocr_semaphore=None, halt=None, file_limit=25_000_000):
        self.service, self.store, self.checkpoints, self.sources = service, store, checkpoints, sources
        self.ocr_semaphore = ocr_semaphore
        self.halt=halt
        self.file_limit=file_limit

    def run(self, item, settings, owner):
        if self.halt is not None and self.halt.is_set():
            raise InterruptedError('ingest worker shutdown')
        if item.get('source_version_id'):
            # A published retry can complete even when the provider used for
            # extraction is unavailable or the immutable original needs repair.
            try:
                document = self.store.repo.get_record(item['project_id'], item['document_id'])
            except KeyError:
                document = None
            if _published_generation(document, item):
                if not self.store.lease_valid(item['id'], owner, item['lease_token']):
                    raise ValueError('stale ingest lease')
                return self._replay_publication(item, document)
        return self._run(item, settings, owner)

    def _model_task_key(self, item):
        manager = getattr(self.service, 'llm_models', None)
        snapshots = getattr(manager, 'store', None)
        key = 'ingest-batch:' + item['batch_id']
        if snapshots and (snapshots.snapshot(key) or snapshots.revoked(key)):
            return key
        return 'document:' + item['id'] + ':' + str(item.get('document_generation', 0))

    @llm_operation(
        task_key=lambda self, item, settings, owner: self._model_task_key(item),
        uses_llm=lambda self, item, settings, owner:
            (item.get('options') or {}).get('extraction_mode', settings.get('extraction_mode', 'ontology')) != 'documents')
    def _run(self, item, settings, owner):
        prepared=item.get('prepared_result')
        if isinstance(prepared,str):
            import json
            prepared=json.loads(prepared)
        self.store.update_progress(item['id'], owner, item['lease_token'],
                                   stage='reusing_chunks' if prepared else 'parsing',
                                   progress=max(item.get('progress') or 0, 3))
        # 批次为大量文件提供默认设置，单个文件的选项可以覆盖默认值，例如文档标题、适用范围和解析方式。
        options = {**settings, **(item.get('options') or {})}
        options.pop('requested_concurrency', None)
        options.pop('llm_profile_id', None)
        title = options.pop('title', None) or item['original_name']
        if item.get('source_version_id'):
            source = self.sources.get(item['project_id'], item['source_version_id'])
        else:
            with log_operation(LOG, '解析并保存批次原始资料'):
                source = self._parse_source(item)
            item['source_version_id'] = source['id']
        metadata = {**options.get('metadata', {}),
                    **{k: v for k, v in source.get('parser_metadata', {}).items() if k != 'provenance'},
                    'source_document_version_id': source['id'], 'batch_id': item['batch_id'],
                    'batch_item_id': item['id'], 'file_sha256': item['file_sha256'],
                    'document_generation': item.get('document_generation', 0)}
        # A failed OCR still has a document receipt and a source-reader entry point.
        from ..core.ingest_context import ingest_commit_guard
        # 先在本次租约保护下建立资料回执。即使随后 OCR 或抽取失败，用户仍能在资料详情打开原件并重试。
        provisional=DocumentCheckpointContext(self.store,self.checkpoints,item,owner,self.sources,[],self.halt,options.get('extraction_mode'))
        guard_token=ingest_commit_guard.set(provisional.formal_guard)
        try:
            with self.service.repository._formal_write_transaction(item['project_id']):
                existing=self._ensure_receipt(item,source,options,title,metadata,prepared=bool(prepared))
        finally:
            ingest_commit_guard.reset(guard_token)
        # 同一代际已写入就直接复用回执，可处理正式写入成功后进程在保存任务状态之前中断的情况。
        if _published_generation(existing, item):
            return self._replay_publication(item, existing)
        from .source_ingest import contains_partial_image_ocr, prepare_source_ingest
        partial_ocr = bool(prepared and options.get('extraction_mode') != 'documents'
                           and contains_partial_image_ocr(prepared['chunks']))
        if prepared and prepared['source_version_id']!=source['id']:
            raise ValueError('Prepared source version mismatch')
        if prepared and not partial_ocr:
            # 预览结果包含用户确认过的正文、切片和警告。复用时核对固定来源版本，防止把一份文件的结果用于另一份资料。
            chunks,text,warnings=prepared['chunks'],prepared['text'],prepared['warnings']
        else:
            with log_operation(LOG, '准备可检索正文和切片'):
                chunks,text,warnings=prepare_source_ingest(self.sources,item['project_id'],source,options,
                    ocr_semaphore=self.ocr_semaphore, skip_small_icons=options.get('extraction_mode')=='documents',
                    cached_only=partial_ocr,
                    progress=lambda:self.store.update_progress(
                        item['id'], owner, item['lease_token'], stage='ocr', progress=max(item.get('progress') or 0, 8)))
        LOG.debug('摄取资料就绪 · 切片数=%d 字符数=%d 警告数=%d 复用准备结果=%s',
                  len(chunks or ()), len(text or ''), len(warnings or ()), bool(prepared))
        metadata['warnings'] = warnings
        if not text and options.get('extraction_mode')=='documents':
            # Media-only reading receipts can complete without inventing indexable text.
            payload = UploadOptions.model_validate(dict(options,title=title,metadata=metadata)).model_dump()
            payload['text']=text
        else:
            payload = Ingest.model_validate(dict(options, title=title, text=text, metadata=metadata)).model_dump()
        context = DocumentCheckpointContext(self.store,self.checkpoints,item,owner,self.sources,chunks,self.halt,payload.get('extraction_mode'))
        from .document_temporal import source_temporal_exclusions
        # 保留供内部摄取使用的固定文档 ID、切片与检查点上下文。识别文档时间时还会避开附图等不应参与日期判断的区域。
        payload.update(_document_id=item['document_id'], _checkpoint_context=context, _prepared_chunks=chunks,
            _document_temporal_exclusions=source_temporal_exclusions(source,chunks=chunks))
        if payload.get('extraction_context')=='adaptive' and current_llm().model=='dsv4':
            payload['_model_token_windows']=self._model_task_key(item).startswith('ingest-batch:')
        token=ingest_commit_guard.set(context.formal_guard)
        try:
            return self.service.ingest(item['project_id'], payload)
        finally:
            ingest_commit_guard.reset(token)

    def _replay_publication(self, item, document):
        from .service import public

        identity = _publication_identity(item)
        receipt = self.store.repo.get_ingest_stage_output(
            document['version_id'], item['document_id'], _PUBLICATION_STAGE, checkpoint_fingerprint(**identity))
        if receipt is None:
            # Old authoritative documents used ready status and generation as their receipt.
            return {'document': public(document), 'records': [], 'replayed': True}
        records = self.store.repo.records_by_version_ids(item['project_id'], receipt['output_version_ids'])
        return {'document': public(document), 'records': [public(row) for row in records],
                **receipt['summary'], 'replayed': True}

    # 先固定本次处理所依据的文档回执，让失败状态与后续重试都有对应的来源版本。
    def _ensure_receipt(self,item,source,options,title,metadata,*,prepared):
        # Formal table locks precede the lease lock; keep one order across document workers.
        try:document=self.service.repository.get_record(item['project_id'],item['document_id'])
        except KeyError:document=None
        if _published_generation(document, item):
            return document
        if document is None or document.get('metadata',{}).get('source_document_version_id')!=source['id']:
            extraction_mode = options.get('extraction_mode', 'ontology')
            processing_metadata = {**metadata, 'title': title, 'status': 'processing', 'uploaded_at': utc_now(),
                                   'readiness': readiness(document_ready=True), 'extraction_mode': extraction_mode,
                                   'active_stage': 'reusing_chunks' if prepared else 'ocr'}
            if extraction_mode in ('ontology', 'discovery'):
                processing_metadata['llm'] = current_llm().public_identity()
            record = dict(id=item['document_id'], kind='document', text=source['source_text'],
                          metadata=processing_metadata)
            return self.service.repository.put_record(item['project_id'], record,
                expected_version=document['version'] if document else 0)
        return document

    def _parse_source(self, item):
        prepared, original_object = self._prepare_source(item)

        def bind_source(version_id):
            self.store.update_progress(item['id'], item['lease_owner'], item['lease_token'],
                source_version_id=version_id, source_document_id=item['document_id'])

        return self.sources.publish(item['project_id'], item['document_id'], prepared,
            original_object=original_object, bind_source=bind_source)

    def _prepare_source(self,item):
        if item.get('source_restart_of'):
            previous=self.sources.source(item['project_id'],item['source_restart_of'])
            if previous.get('package_data'):
                previous_version=self.sources.get(item['project_id'],item['source_restart_of'])
                if previous_version.get('parser_metadata',{}).get('package_single_document'):
                    from ..integrations.document_package import SingleDocumentPackageReader
                    package=SingleDocumentPackageReader().read(previous['package_data'],item['original_name'])
                    prepared=self.sources.prepare_package(previous['package_data'],item['original_name'],package['documents'][0],package.get('root_prefix',''))
                    return prepared, None
                from ..integrations.markdown_package import MarkdownPackageReader
                package=MarkdownPackageReader().read(previous['package_data'])
                entry=next(row for row in package['documents'] if row['path']==item['original_name'])
                prepared=self.sources.prepare(previous['package_data'],item['original_name'],
                    text=entry['text'],assets=entry['assets'])
                return prepared, None
        data=item.get('content')
        obj=None
        if data is None:
            obj=self.sources.store.get_upload_object(item['project_id'],item['id'])
            data=self.sources.object_store.read(obj['storage_key'])
            if (len(data)!=obj['size_bytes'] or obj['sha256']!=item['file_sha256']
                    or hashlib.sha256(data).hexdigest()!=obj['sha256']):
                raise ValueError('Upload object checksum or size mismatch')
            if (item.get('options') or {}).get('metadata',{}).get('package_entry_path'):
                if item['options']['metadata'].get('package_single_document'):
                    from ..integrations.document_package import SingleDocumentPackageReader
                    package=SingleDocumentPackageReader().read(data,item['original_name'])
                    prepared=self.sources.prepare_package(data,item['original_name'],package['documents'][0],package.get('root_prefix',''))
                    return prepared, obj
                from ..integrations.markdown_package import MarkdownPackageReader
                package=MarkdownPackageReader().read(data)
                entry=next(row for row in package['documents'] if row['path']==item['original_name'])
                prepared=self.sources.prepare(data,item['original_name'],text=entry['text'],assets=entry['assets'])
                return prepared, obj
        with tempfile.TemporaryDirectory(prefix='knowledge-batch-') as directory:
            path=Path(directory)/('document'+Path(item['original_name']).suffix)
            path.write_bytes(data)
            parser=DocumentParser(max_upload_bytes=self.file_limit)
            slot=self.ocr_semaphore if path.suffix.lower()=='.pdf' and parser.ocr_mode=='auto' and self.ocr_semaphore is not None else nullcontext()
            with slot:
                verified={'size':obj['size_bytes'],'digest':obj['sha256']} if obj is not None else {}
                parsed=parser.parse(path,item['original_name'],**verified)
        prepared=self.sources.prepare(data,item['original_name'],text=parsed.text,assets=parsed.assets,
            metadata=parsed.metadata,provenance=parsed.provenance)
        return prepared, obj

    def mark_failure(self,item,owner,error):
        from ..core.ingest_context import ingest_commit_guard
        context=DocumentCheckpointContext(self.store,self.checkpoints,item,owner,self.sources,[],self.halt)
        token=ingest_commit_guard.set(context.formal_guard)
        try:
            with self.service.repository._formal_write_transaction(item['project_id']):
                try:document=self.service.repository.get_record(item['project_id'],item['document_id'])
                except KeyError:return
                if document.get('metadata',{}).get('status') in ('ready','failed'):return
                record=dict(id=document['id'],kind='document',text=document['text'],
                    metadata={**document.get('metadata',{}),'status':'failed','active_stage':error.stage,
                        'error_code':error.code,'public_error':error.message})
                self.service.repository.put_record(item['project_id'],record,expected_version=document['version'])
        finally:
            ingest_commit_guard.reset(token)
