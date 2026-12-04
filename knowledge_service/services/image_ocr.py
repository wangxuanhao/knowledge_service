"""Persist successful image text and explicit failure/ignore audit receipts."""
# 识别成功的文本和失败、忽略的处理回执分别保存，资料界面可以解释每个附件的状态。
import hashlib
import threading
import os
import json
import math
from uuid import uuid4
from weakref import WeakValueDictionary
from ..core.time import utc_now
from ..integrations.image_ocr import ExternalOCRAdapter, ExternalOCRError, OCRError, OcrBlock, RapidOCRAdapter, image_ocr_adapter
from .source_media import use_media_adapter

_SLOTS_LOCK = threading.Lock()
_IMAGE_LOCKS = WeakValueDictionary()
_REMOTE_SLOTS = {}
_LOCAL_SLOT = threading.Lock()
_SCORED_QUALITY_VERSION = 'accepted-blocks-v2'
_GROUNDED_QUALITY_VERSION = 'grounded-unscored-v1'


class ImageOCRService:
    def __init__(self, store, object_store, adapter=None, min_confidence=None, min_average_confidence=None,
                 max_low_confidence_ratio=None, min_text_chars=None, *, model_profiles=None):
        min_confidence=float(os.getenv('KG_IMAGE_OCR_MIN_CONFIDENCE','0.6')) if min_confidence is None else min_confidence
        min_average_confidence=float(os.getenv('KG_IMAGE_OCR_MIN_AVERAGE_CONFIDENCE','0.75')) if min_average_confidence is None else min_average_confidence
        max_low_confidence_ratio=float(os.getenv('KG_IMAGE_OCR_MAX_LOW_CONFIDENCE_RATIO','0.25')) if max_low_confidence_ratio is None else max_low_confidence_ratio
        min_text_chars=int(os.getenv('KG_IMAGE_OCR_MIN_TEXT_CHARS','4')) if min_text_chars is None else min_text_chars
        if not (0 <= min_confidence <= 1 and 0 <= min_average_confidence <= 1 and 0<=max_low_confidence_ratio<=1):
            raise ValueError('OCR confidence thresholds must be within 0..1')
        if not isinstance(min_text_chars,int) or min_text_chars<1: raise ValueError('OCR minimum text length must be positive')
        self.store, self.object_store = store, object_store
        self.model_profiles = model_profiles
        self.adapter = adapter
        self._default_adapter = (RapidOCRAdapter(check_environment_backend=False)
                                 if model_profiles is not None else image_ocr_adapter())
        remote_limit = int(os.getenv('KNOWLEDGE_OCR_CONCURRENCY', '1'))
        if remote_limit < 1:
            raise ValueError('KNOWLEDGE_OCR_CONCURRENCY must be positive')
        with _SLOTS_LOCK:
            self._remote_slots = _REMOTE_SLOTS.setdefault(remote_limit, threading.BoundedSemaphore(remote_limit))
        self.min_confidence,self.min_average_confidence=min_confidence,min_average_confidence
        self.max_low_confidence_ratio,self.min_text_chars=max_low_confidence_ratio,min_text_chars

    def adapter_for(self, project_id=None, profile=None):
        if self.adapter is not None:
            return self.adapter
        if profile is None and self.model_profiles is not None and project_id is not None:
            profile = self.model_profiles.resolve(project_id, 'ocr')
        return image_ocr_adapter(profile) if profile is not None and profile.backend == 'api' else self._default_adapter

    @property
    def quality_policy(self):
        return dict(min_confidence=self.min_confidence,min_average_confidence=self.min_average_confidence,max_low_confidence_ratio=self.max_low_confidence_ratio,min_text_chars=self.min_text_chars)

    def fingerprint(self, adapter_configuration, *, grounded_unscored=False):
        quality_version = _GROUNDED_QUALITY_VERSION if grounded_unscored else _SCORED_QUALITY_VERSION
        payload = dict(adapter=adapter_configuration, quality=self.quality_policy, quality_version=quality_version)
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    def quality_check(self, output):
        accepted, average, _ = self._quality_check(
            output, grounded_unscored=getattr(self.adapter_for(), 'grounded_unscored', False))
        return accepted, average

    def _quality_check(self, output, *, grounded_unscored=False):
        try:
            blocks=[OcrBlock.model_validate(b).model_dump() for b in output['blocks']]
        except Exception as exc:
            raise OCRError('ocr_failed','图片识别返回了无效的文字或位置数据') from exc
        if any((block['confidence'] is None) != grounded_unscored for block in blocks):
            raise OCRError('ocr_failed', '图片识别返回了与后端不一致的置信度数据')
        if grounded_unscored:
            accepted = blocks
            average = raw_average = low_ratio = None
        else:
            accepted = [block for block in blocks if block['confidence'] >= self.min_confidence]
            average = sum(block['confidence'] for block in accepted) / len(accepted) if accepted else 0
            raw_average = sum(block['confidence'] for block in blocks) / len(blocks) if blocks else 0
            low_ratio = (len(blocks) - len(accepted)) / len(blocks) if blocks else 1
        characters=sum(len(''.join(b['normalized_text'].split())) for b in accepted)
        quality=dict(version=_GROUNDED_QUALITY_VERSION if grounded_unscored else _SCORED_QUALITY_VERSION,
            total_blocks=len(blocks),accepted_blocks=len(accepted),
            discarded_blocks=len(blocks)-len(accepted),accepted_characters=characters,
            average_confidence=average,raw_average_confidence=raw_average,low_confidence_ratio=low_ratio,
            review_recommended=grounded_unscored or low_ratio>self.max_low_confidence_ratio,policy=self.quality_policy)
        if grounded_unscored:
            quality['confidence_source'] = 'not_reported'
        message=None
        if not blocks:message='图片未识别到文字，请核对原图；无文字图片可人工忽略。'
        elif not accepted:message='图片文字置信度不足，未获得可靠文字，请核对原图。'
        elif average is not None and average<self.min_average_confidence:message='图片可用文字的平均识别置信度不足，请核对原图。'
        elif characters<self.min_text_chars:message=f'图片识别到的可靠文字不足 {self.min_text_chars} 个字符，请人工核对。'
        if message:
            error=OCRError('ocr_low_confidence',message)
            error.quality_details=quality
            raise error
        return accepted,average,quality

    def process_asset(self, project_id, version_id, asset_id, retry=False):
        asset = self.store.get_asset(project_id, version_id, asset_id)
        # Keep recognition and receipt reuse atomic for matching image bytes.
        key = (project_id, asset.get('sha256') or asset_id)
        with _SLOTS_LOCK:
            image_lock = _IMAGE_LOCKS.setdefault(key, threading.Lock())
        with image_lock:
            asset = self.store.get_asset(project_id, version_id, asset_id)
            return self._process_asset(project_id, version_id, asset_id, asset, retry)

    def _process_asset(self, project_id, version_id, asset_id, asset, retry=False):
        if asset['status']=='ignored': return dict(status='ignored',blocks=[])
        if asset['kind'] in {'external','unsafe'}: return dict(status=asset['status'],blocks=[])
        if not asset.get('storage_key'): raise OCRError('source_asset_missing','本地图片缺失')
        models = self.model_profiles if self.adapter is None else None
        with use_media_adapter(project_id, 'ocr', models, self.adapter_for) as adapter:
            return self._recognize_asset(project_id, version_id, asset_id, asset, adapter, retry)

    def _recognize_asset(self, project_id, version_id, asset_id, asset, adapter, retry):
        # Include quality policy in reuse identity, so changed gates cannot reuse unchecked output.
        configuration_error=None
        try:
            configuration=adapter.configuration_fingerprint
        except OCRError as exc:
            configuration='unavailable'
            configuration_error=exc
        except Exception as exc:
            configuration='unavailable'
            configuration_error=OCRError('ocr_engine_unavailable','OCR configuration is unavailable')
        fingerprint = self.fingerprint(configuration, grounded_unscored=getattr(adapter, 'grounded_unscored', False))
        previous=self.store.reusable_ocr(project_id,asset['sha256'],fingerprint)
        if previous and not retry:
            if previous['asset_id']==asset_id and previous['document_version_id']==version_id:
                return previous
            # Create an asset-scoped receipt with new IDs; evidence never crosses versions.
            result=dict(previous)
            blocks=result.pop('blocks')
            result.update(id=str(uuid4()),asset_id=asset_id,document_version_id=version_id,started_at=utc_now(),completed_at=utc_now(),attempt=len(self.store.ocr_runs(project_id,version_id,asset_id))+1)
            blocks=[dict(b,id=str(uuid4()),document_version_id=version_id,ocr_run_id=result['id']) for b in blocks]
            receipt=self.store.save_ocr(result,blocks)
            if receipt['status'] == 'ignored':
                return receipt
            status = 'available' if receipt['status'] == 'skipped' else 'completed'
            self.store.update_asset_ocr(project_id,version_id,asset_id,status)
            return receipt
        prior_runs = self.store.ocr_runs(project_id, version_id, asset_id)
        run=dict(id=str(uuid4()),project_id=project_id,document_version_id=version_id,asset_id=asset_id,asset_sha256=asset['sha256'],status='failed',attempt=len(prior_runs)+1,engine=adapter.engine,engine_version='unknown',language_config=getattr(adapter,'languages','ch,en'),preprocess_fingerprint='pending',configuration_fingerprint=fingerprint,average_confidence=None,text_sha256=None,normalized_text='',error_code=None,public_error=None,started_at=utc_now(),completed_at=None)
        run['processing_details']={}
        blocks=[]
        fallback = adapter.fallback_adapter if isinstance(adapter, ExternalOCRAdapter) else None
        fallback_details = {}

        def details(output):
            return fallback_details | {key:output[key] for key in ('tiles','tiles_total','tiles_completed','width','height') if key in output}

        def evidence(accepted):
            return [dict(b,id=str(uuid4()),project_id=project_id,document_version_id=version_id,
                         ocr_run_id=run['id'],ordinal=i) for i,b in enumerate(accepted)]

        def recognize(adapter, raw):
            if hasattr(adapter, 'recognize_with_progress'):
                resume = next((previous.get('processing_details', {}).get('tiles', []) for previous in reversed(prior_runs)
                               if previous.get('configuration_fingerprint') == run['configuration_fingerprint']
                               and previous.get('status') in {'partial', 'processing'}), None)
                progress_tiles = {}

                def progress(tile):
                    progress_tiles[tile['id']] = tile
                    tiles = sorted(progress_tiles.values(), key=lambda item: item.get('ordinal', 0))
                    run.update(status='processing', processing_details=details(dict(
                        tiles=tiles, tiles_total=tile.get('tiles_total', len(tiles)),
                        tiles_completed=sum(item['status'] == 'completed' for item in tiles))))
                    receipt = self.store.save_ocr(run, [])
                    if receipt['status'] != 'ignored':
                        self.store.update_asset_ocr(project_id, version_id, asset_id, 'processing')

                with _LOCAL_SLOT:
                    output = adapter.recognize_with_progress(raw, resume_tiles=resume, on_tile=progress)
            else:
                slot = self._remote_slots if isinstance(adapter, ExternalOCRAdapter) else _LOCAL_SLOT
                with slot:
                    output = adapter.recognize(raw)
            run['processing_details'] = details(output)
            raw_average = output.get('average_confidence')
            run.update(engine_version=output['engine_version'], preprocess_fingerprint=output['preprocess_fingerprint'],
                       average_confidence=raw_average if isinstance(raw_average, (int, float)) and math.isfinite(raw_average) else None)
            return output, self._quality_check(output, grounded_unscored=getattr(adapter, 'grounded_unscored', False))

        try:
            if configuration_error and fallback is None:
                raise configuration_error
            try:
                raw = self.object_store.read(asset['storage_key'])
            except FileNotFoundError as exc:
                raise OCRError('source_asset_missing', '本地图片缺失') from exc
            try:
                if configuration_error:
                    raise configuration_error
                output, (accepted, average, quality) = recognize(adapter, raw)
            except OCRError as error:
                if fallback is None or not (
                    isinstance(error, ExternalOCRError) or error.code in {'ocr_engine_unavailable', 'ocr_low_confidence'}
                ):
                    raise
                # Keep provider-fault receipts under the actual engine's identity so a
                # later operation can attempt the external provider again.
                fallback_details['fallback'] = {'engine': adapter.engine, 'error_code': error.code}
                run.update(engine=fallback.engine, engine_version='unknown', language_config=fallback.languages,
                           preprocess_fingerprint='pending', configuration_fingerprint=self.fingerprint('unavailable'),
                           average_confidence=None, processing_details=details({}))
                run['configuration_fingerprint'] = self.fingerprint(fallback.configuration_fingerprint)
                output, (accepted, average, quality) = recognize(fallback, raw)
            run['processing_details']['quality']=quality
            run.update(engine_version=output['engine_version'],preprocess_fingerprint=output['preprocess_fingerprint'],average_confidence=average)
            text='\n'.join(b['normalized_text'] for b in accepted)
            run.update(status='completed',normalized_text=text,text_sha256=hashlib.sha256(text.encode()).hexdigest())
            blocks=evidence(accepted)
        except OCRError as exc:
            if getattr(exc,'quality_details',None):run['processing_details']['quality']=exc.quality_details
            partial=getattr(exc,'partial_result',None)
            if exc.code == 'ocr_low_confidence' and not partial:
                run.update(status='skipped', average_confidence=None)
                run['processing_details']['skip_reason'] = str(exc)
            else:
                if partial:
                    accepted=[OcrBlock.model_validate(b).model_dump() for b in partial.get('blocks',[]) if b['confidence'] is not None and b['confidence']>=self.min_confidence]
                    text='\n'.join(b['normalized_text'] for b in accepted)
                    run.update(status='partial',normalized_text=text,text_sha256=hashlib.sha256(text.encode()).hexdigest(),
                               engine_version=partial.get('engine_version','unknown'),preprocess_fingerprint=partial.get('preprocess_fingerprint','pending'),
                               processing_details=details(partial))
                    blocks=evidence(accepted)
                else:run['status']='failed'
                run.update(error_code=exc.code,public_error=str(exc),completed_at=utc_now())
                receipt=self.store.save_ocr(run,blocks)
                if receipt['status'] == 'ignored':
                    return receipt
                exc.partial_receipt=receipt if partial else None
                self.store.update_asset_ocr(project_id,version_id,asset_id,'needs_attention')
                raise
        except Exception as exc:
            run.update(status='failed',error_code='ocr_failed',public_error='Image recognition failed',completed_at=utc_now())
            receipt = self.store.save_ocr(run, [])
            if receipt['status'] == 'ignored':
                return receipt
            self.store.update_asset_ocr(project_id,version_id,asset_id,'needs_attention')
            raise OCRError('ocr_failed','Image recognition failed') from exc
        run['completed_at']=utc_now()
        receipt=self.store.save_ocr(run,blocks)
        if receipt['status'] == 'ignored':
            return receipt
        status = 'available' if receipt['status'] == 'skipped' else 'completed'
        media = run['processing_details']
        self.store.update_asset_ocr(project_id,version_id,asset_id,status,media.get('width'),media.get('height'))
        return receipt

    def ignore(self,project_id,version_id,asset_id,actor,reason):
        return self.store.ignore_asset(project_id,version_id,asset_id,actor,reason)

    @staticmethod
    def chunks(run,max_chars=2000):
        """Each OCR chunk keeps the asset/run/block identity for all extraction modes."""
        chunks=[]; group=[]; length=0
        def emit():
            text='\n'.join(b['normalized_text'] for b in group)
            spans=[];offset=0
            for b in group:
                stop=offset+len(b['normalized_text'])
                spans.append(dict(ocr_block_id=b['id'],chunk_start_char=offset,chunk_end_char=stop,block_start_char=0,block_end_char=len(b['normalized_text']),payload={'source_kind':'image_ocr','asset_id':run['asset_id'],'ocr_run_id':run['id']}))
                offset=stop+1
            chunks.append(dict(id='ocr-'+run['id']+'-'+str(len(chunks)),text=text,source_spans=spans,metadata=dict(source_kind='image_ocr',source_document_version_id=run['document_version_id'],source_asset_id=run['asset_id'],ocr_run_id=run['id'],ocr_block_ids=[b['id'] for b in group],average_confidence=run['average_confidence'],ocr_configuration_fingerprint=run.get('configuration_fingerprint'))))
        for block in run.get('blocks',[]):
            if group and length+len(block['normalized_text'])+1>max_chars: emit(); group=[]; length=0
            group.append(block); length+=len(block['normalized_text'])+1
        if group: emit()
        return chunks
