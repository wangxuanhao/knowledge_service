"""Create explicit, auditable processing generations from a document's frozen source."""
# 重新处理会启动新的处理代际，并继续引用已有的固定来源与项目归属。
from copy import deepcopy
from hashlib import sha256
import json

from ..models import IngestBatchSettings


class DocumentReprocessingError(ValueError):
    def __init__(self, code, message, status_code=422, details=None):
        super().__init__(message)
        self.code, self.status_code, self.details = code, status_code, details or {}


def _context_options(mode, context, window):
    if context == 'adaptive' and mode != 'discovery':
        raise DocumentReprocessingError('unsupported_extraction_context', '按文档抽取目前仅支持开放发现。')
    if window is not None and context != 'adaptive':
        raise DocumentReprocessingError('unsupported_extraction_context', '抽取窗口预算只适用于按文档抽取。')
    return {'extraction_context': context, 'extraction_window_tokens': window} if context is not None else {}


class DocumentReprocessing:
    def __init__(self, service, batches, sources):
        self.service, self.batches, self.sources = service, batches, sources
        self.store = batches.store

    def create(self, project_id, document_id, extraction_mode, idempotency_key, actor=None, *,
               extraction_context=None, extraction_window_tokens=None):
        self.service.repository.get_project(project_id)
        overrides = _context_options(extraction_mode, extraction_context, extraction_window_tokens)
        with self.store.document_reprocessing_guard(project_id, document_id):
            document = self.service.repository.get_record(project_id, document_id)
            if document.get('kind') != 'document' or document.get('metadata', {}).get('_deleted'):
                raise KeyError(document_id)
            previous = self.store.reprocessing_operation(project_id, document_id, idempotency_key)
            if previous:
                submitted = previous['batch']['settings']
                if submitted.get('extraction_mode') != extraction_mode or any(
                        submitted.get(key) != value for key, value in overrides.items()):
                    raise DocumentReprocessingError('reprocess_idempotency_conflict',
                        '此请求编号已用于其他抽取设置，请刷新后重新选择。', 409)
                return previous
            active = self.store.active_document_item(project_id, document_id)
            if active:
                raise DocumentReprocessingError('document_reprocessing_active',
                    '此资料已有未结束的处理任务，请先完成或取消该任务。', 409,
                    {'batch_id': active['batch_id'], 'item_id': active['id']})
            metadata = document.get('metadata') or {}
            receipt_item = self.store.document_item(project_id, document_id, metadata.get('batch_item_id'))
            if metadata.get('status') == 'processing' and receipt_item is None:
                raise DocumentReprocessingError('document_reprocessing_active',
                    '此资料的原上传任务仍在处理中，请先完成或取消该任务。', 409)
            task_id = metadata.get('durable_task_id')
            if task_id:
                try:
                    task = self.service.repository.get_artifact('job', task_id)
                except KeyError:
                    task = None
                if (task and task.get('project_id') == project_id
                        and task.get('status') in ('queued', 'running')):
                    raise DocumentReprocessingError('document_reprocessing_active',
                        '此资料的原上传任务仍未结束，请先完成或取消该任务。', 409,
                        {'job_id': task_id})
            version_id = metadata.get('source_document_version_id')
            if not version_id:
                raise DocumentReprocessingError('reprocess_source_missing',
                    '此旧资料没有关联固定原始来源，请重新上传原文件并选择处理方式。')
            source = self.sources.get(project_id, version_id)
            if source['document_id'] != document_id:
                raise KeyError('Source version does not belong to this document')
            settings = self.store.latest_document_settings(project_id, document_id)
            ontology_id = self._ontology_id(project_id, extraction_mode, extraction_context)
            settings = self._settings(document, settings, extraction_mode, ontology_id,
                                      concurrency=1, overrides=overrides)
            batch = self.batches.create(project_id, settings, actor)
            item = self.store.add_existing_source(project_id, batch['id'], document_id, version_id,
                idempotency_key, options={'title': metadata.get('title') or source['original_name']},
                generation_floor=document.get('metadata', {}).get('document_generation', 0))
            batch = self.batches.control(project_id, batch['id'], 'start')
            return {'batch': batch, 'item': item}

    def create_bulk(self, project_id, document_ids, extraction_mode, idempotency_key, actor=None, *,
                    extract_attributes=None, extraction_context=None, extraction_window_tokens=None,
                    requested_concurrency=None, llm_profile_id=None):
        """Register selected immutable sources and commit the retry receipt with their batch."""
        repo = self.service.repository
        repo.get_project(project_id)
        overrides = _context_options(extraction_mode, extraction_context, extraction_window_tokens)
        requested_options = {'extract_attributes': extract_attributes, 'extraction_context': extraction_context,
                             'extraction_window_tokens': extraction_window_tokens,
                             'requested_concurrency': requested_concurrency, 'llm_profile_id': llm_profile_id}
        if extract_attributes is not None:
            overrides['extract_attributes'] = extract_attributes
        document_ids = sorted(set(document_ids))
        key_digest = sha256(json.dumps([project_id, idempotency_key]).encode()).hexdigest()
        receipt_id = 'bulk-document-reprocess:' + key_digest
        receipt_kind = 'bulk_document_reprocessing'
        with self.store.bulk_reprocessing_guard(receipt_id):
            try:
                previous = repo.get_artifact(receipt_kind, receipt_id)
            except KeyError:
                previous = None
            if previous:
                if (previous['document_ids'] != document_ids or previous['extraction_mode'] != extraction_mode
                        or any(previous.get(key) != value for key, value in requested_options.items())):
                    raise DocumentReprocessingError('reprocess_idempotency_conflict',
                        '此请求编号已用于其他资料或抽取设置，请刷新后重新选择。', 409)
                batch = self.store.get_batch(project_id, previous['batch_id']) if previous['batch_id'] else None
                return {'batch': batch, 'accepted_count': previous['accepted_count'], 'skipped': previous['skipped']}

            if llm_profile_id is not None:
                manager = getattr(self.service, 'llm_models', None)
                if extraction_mode == 'documents' or manager is None:
                    raise DocumentReprocessingError('invalid_llm_profile', '当前处理方式不支持指定抽取模型。')
                try:
                    manager.resolve_batch_profile(llm_profile_id)
                except (KeyError, ValueError):
                    raise DocumentReprocessingError('invalid_llm_profile', '请选择可用的大语言模型配置。') from None

            limit = self.batches.limits.max_batch_items
            if len(document_ids) > limit:
                raise DocumentReprocessingError('reprocess_batch_limit', f'每批最多重新处理 {limit} 份资料。')
            documents = self.store.bulk_reprocessing_inputs(project_id, document_ids)
            eligible, skipped = [], []
            for document_id in document_ids:
                document = documents.get(document_id)
                reason = self._skip_reason(document)
                if reason:
                    code, message = reason
                    skipped.append({'document_id': document_id, 'code': code, 'message': message})
                else:
                    eligible.append(document)

            batch = None
            if eligible:
                ontology_id = self._ontology_id(project_id, extraction_mode, extraction_context)
                batch_settings = IngestBatchSettings(extraction_mode=extraction_mode, ontology_id=ontology_id,
                    llm_profile_id=llm_profile_id,
                    requested_concurrency=requested_concurrency if requested_concurrency is not None else
                        (1 if len(eligible) == 1 else 'auto')).model_dump()
                batch_settings.update(overrides)
                inputs = []
                for document in eligible:
                    metadata = document['metadata']
                    previous_settings = {**(document['settings'] or {}), **(document['options'] or {})}
                    options = self._settings(document, previous_settings, extraction_mode, ontology_id,
                                             overrides=overrides)
                    options.pop('requested_concurrency')
                    options['title'] = metadata.get('title') or document['original_name']
                    generation = max(int(document['latest_generation'] or 0), int(metadata.get('document_generation', 0))) + 1
                    inputs.append({'document_id': document['id'], 'source_version_id': document['source_version_id'],
                                   'generation': generation, 'options': options})
                batch = self.batches.create(project_id, batch_settings, actor)
                self.store.add_existing_sources(project_id, batch['id'], inputs, key_digest)
                batch = self.batches.control(project_id, batch['id'], 'start')
            repo.save_artifact(receipt_kind, {'id': receipt_id, 'project_id': project_id,
                'document_ids': document_ids, 'extraction_mode': extraction_mode,
                **overrides, 'requested_concurrency': requested_concurrency, 'llm_profile_id': llm_profile_id,
                'batch_id': batch['id'] if batch else None, 'accepted_count': len(eligible), 'skipped': skipped})
            return {'batch': batch, 'accepted_count': len(eligible), 'skipped': skipped}

    def _ontology_id(self, project_id, extraction_mode, extraction_context=None):
        if extraction_mode == 'ontology':
            return self.service.repository.get_ontology(project_id)['id']
        if extraction_context == 'adaptive':
            from ..repository import OntologyNotPublished
            try:
                return self.service.repository.get_ontology(project_id)['id']
            except OntologyNotPublished:
                pass
        return None

    @staticmethod
    def _skip_reason(document):
        if not document or (document['metadata'] or {}).get('_deleted'):
            return 'reprocess_document_missing', '资料已不存在或不属于当前项目。'
        if document['active']:
            return 'document_reprocessing_active', '此资料已有未结束的处理任务，请先完成或取消该任务。'
        if not document['source_version_id']:
            return 'reprocess_source_missing', '此资料缺少可复用的固定原件，请重新上传原文件。'
        return None

    @staticmethod
    def _settings(document, previous, extraction_mode, ontology_id, *, concurrency='auto', overrides=None):
        settings = {key: value for key, value in previous.items() if key in IngestBatchSettings.model_fields}
        settings.pop('llm_profile_id', None)
        metadata = deepcopy(document.get('metadata') or {})
        # Preserve applicability and business dates without carrying over previous execution outputs.
        for field in ('status', 'active_stage', 'readiness', 'run_id', 'warnings', 'batch_id',
                      'batch_item_id', 'uploaded_at', 'indexed_at', 'reprocessing',
                      'discovery_candidates', 'review_candidates', 'durable_task_id',
                      'retry_of_documents', 'error_code', 'public_error', 'error_type',
                      'failed_at', 'validation_error_count', 'validation_errors'):
            metadata.pop(field, None)
        metadata['reprocessing'] = {'kind': 'document_reprocessing', 'extraction_mode': extraction_mode,
            'source_version_id': metadata['source_document_version_id'],
            'previous_document_version_id': document['version_id']}
        settings.update(extraction_mode=extraction_mode, requested_concurrency=concurrency, metadata=metadata,
            applicability=metadata.get('applicability'), published_at=metadata.get('published_at'),
            valid_from=document.get('valid_from'), valid_until=document.get('valid_until'), ontology_id=ontology_id)
        settings.update(overrides or {})
        if extraction_mode != 'discovery':
            settings['extraction_context'] = 'chunks'
        if settings.get('extraction_context', 'chunks') == 'chunks':
            settings['extraction_window_tokens'] = None
        correction = metadata.get('scope_correction')
        if isinstance(correction, dict) and correction.get('date_overrides'):
            settings['document_time_mode'] = 'manual'
        return IngestBatchSettings.model_validate(settings).model_dump()
