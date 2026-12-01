"""Persist successful image text and explicit failure/ignore audit receipts."""
# 识别成功的文本和失败、忽略的处理回执分别保存，资料界面可以解释每个附件的状态。
import hashlib
import threading
import os
import json
import math
from uuid import uuid4
from ..core.time import utc_now
from ..integrations.image_ocr import RapidOCRAdapter, OCRError, OcrBlock

_PROCESS_LOCK = threading.RLock()


class ImageOCRService:
    def __init__(self, store, object_store, adapter=None, min_confidence=None, min_average_confidence=None,max_low_confidence_ratio=None,min_text_chars=None):
        min_confidence=float(os.getenv('KG_IMAGE_OCR_MIN_CONFIDENCE','0.6')) if min_confidence is None else min_confidence
        min_average_confidence=float(os.getenv('KG_IMAGE_OCR_MIN_AVERAGE_CONFIDENCE','0.75')) if min_average_confidence is None else min_average_confidence
        max_low_confidence_ratio=float(os.getenv('KG_IMAGE_OCR_MAX_LOW_CONFIDENCE_RATIO','0.25')) if max_low_confidence_ratio is None else max_low_confidence_ratio
        min_text_chars=int(os.getenv('KG_IMAGE_OCR_MIN_TEXT_CHARS','4')) if min_text_chars is None else min_text_chars
        if not (0 <= min_confidence <= 1 and 0 <= min_average_confidence <= 1 and 0<=max_low_confidence_ratio<=1):
            raise ValueError('OCR confidence thresholds must be within 0..1')
        if not isinstance(min_text_chars,int) or min_text_chars<1: raise ValueError('OCR minimum text length must be positive')
        self.store,self.object_store,self.adapter=store,object_store,adapter or RapidOCRAdapter()
        self.min_confidence,self.min_average_confidence=min_confidence,min_average_confidence
        self.max_low_confidence_ratio,self.min_text_chars=max_low_confidence_ratio,min_text_chars

    @property
    def quality_policy(self):
        return dict(min_confidence=self.min_confidence,min_average_confidence=self.min_average_confidence,max_low_confidence_ratio=self.max_low_confidence_ratio,min_text_chars=self.min_text_chars)

    def fingerprint(self,adapter_configuration):
        return hashlib.sha256(json.dumps(dict(adapter=adapter_configuration,quality=self.quality_policy,quality_version='accepted-blocks-v2'),sort_keys=True).encode()).hexdigest()

    def quality_check(self,output):
        accepted,average,_=self._quality_check(output)
        return accepted,average

    def _quality_check(self,output):
        try:
            blocks=[OcrBlock.model_validate(b).model_dump() for b in output['blocks']]
        except Exception as exc:
            raise OCRError('ocr_failed','图片识别返回了无效的文字或位置数据') from exc
        accepted=[b for b in blocks if b['confidence']>=self.min_confidence]
        average=sum(b['confidence'] for b in accepted)/len(accepted) if accepted else 0
        raw_average=sum(b['confidence'] for b in blocks)/len(blocks) if blocks else 0
        low_ratio=(len(blocks)-len(accepted))/len(blocks) if blocks else 1
        characters=sum(len(''.join(b['normalized_text'].split())) for b in accepted)
        quality=dict(version='accepted-blocks-v2',total_blocks=len(blocks),accepted_blocks=len(accepted),
            discarded_blocks=len(blocks)-len(accepted),accepted_characters=characters,
            average_confidence=average,raw_average_confidence=raw_average,low_confidence_ratio=low_ratio,
            review_recommended=low_ratio>self.max_low_confidence_ratio,policy=self.quality_policy)
        message=None
        if not blocks:message='图片未识别到文字，请核对原图；无文字图片可人工忽略。'
        elif not accepted:message='图片文字置信度不足，未获得可靠文字，请核对原图。'
        elif average<self.min_average_confidence:message='图片可用文字的平均识别置信度不足，请核对原图。'
        elif characters<self.min_text_chars:message=f'图片识别到的可靠文字不足 {self.min_text_chars} 个字符，请人工核对。'
        if message:
            error=OCRError('ocr_low_confidence',message)
            error.quality_details=quality
            raise error
        return accepted,average,quality

    def process_asset(self, project_id, version_id, asset_id, retry=False):
        # Serialize the entire check/recognize/receipt cycle, not only engine inference.
        with _PROCESS_LOCK:
            return self._process_asset(project_id,version_id,asset_id,retry)

    def _process_asset(self, project_id, version_id, asset_id, retry=False):
        asset=self.store.get_asset(project_id,version_id,asset_id)
        if asset['status']=='ignored': return dict(status='ignored',blocks=[])
        if asset['kind'] in {'external','unsafe'}: return dict(status=asset['status'],blocks=[])
        if not asset.get('storage_key'): raise OCRError('source_asset_missing','本地图片缺失')
        # Include quality policy in reuse identity, so changed gates cannot reuse unchecked output.
        configuration_error=None
        try:
            configuration=self.adapter.configuration_fingerprint
        except OCRError as exc:
            configuration='unavailable'
            configuration_error=exc
        except Exception as exc:
            configuration='unavailable'
            configuration_error=OCRError('ocr_engine_unavailable','OCR configuration is unavailable')
        fingerprint=self.fingerprint(configuration)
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
            self.store.update_asset_ocr(project_id,version_id,asset_id,'completed')
            return receipt
        run=dict(id=str(uuid4()),project_id=project_id,document_version_id=version_id,asset_id=asset_id,asset_sha256=asset['sha256'],status='failed',attempt=len(self.store.ocr_runs(project_id,version_id,asset_id))+1,engine=self.adapter.engine,engine_version='unknown',language_config=getattr(self.adapter,'languages','ch,en'),preprocess_fingerprint='pending',configuration_fingerprint=fingerprint,average_confidence=None,text_sha256=None,normalized_text='',error_code=None,public_error=None,started_at=utc_now(),completed_at=None)
        run['processing_details']={}
        blocks=[]
        prior_runs=self.store.ocr_runs(project_id,version_id,asset_id)
        resume=next((r.get('processing_details',{}).get('tiles',[]) for r in reversed(prior_runs)
                     if r.get('configuration_fingerprint')==fingerprint and r.get('status') in {'partial','processing'}),None)
        progress_tiles={}
        def progress(tile):
            progress_tiles[tile['id']]=tile
            tiles=sorted(progress_tiles.values(),key=lambda t:t.get('ordinal',0))
            run.update(status='processing',processing_details=dict(tiles=tiles,
                tiles_total=tile.get('tiles_total',len(tiles)),tiles_completed=sum(t['status']=='completed' for t in tiles)))
            self.store.save_ocr(run,[])
            self.store.update_asset_ocr(project_id,version_id,asset_id,'processing')
        def details(output):
            return {key:output[key] for key in ('tiles','tiles_total','tiles_completed','width','height') if key in output}
        def evidence(accepted):
            return [dict(b,id=str(uuid4()),project_id=project_id,document_version_id=version_id,
                         ocr_run_id=run['id'],ordinal=i) for i,b in enumerate(accepted)]
        try:
            if configuration_error: raise configuration_error
            try:
                raw = self.object_store.read(asset['storage_key'])
            except FileNotFoundError as exc:
                raise OCRError('source_asset_missing', '本地图片缺失') from exc
            if hasattr(self.adapter,'recognize_with_progress'):
                output=self.adapter.recognize_with_progress(raw,resume_tiles=resume,on_tile=progress)
            else:output=self.adapter.recognize(raw)
            run['processing_details']=details(output)
            raw_average=output.get('average_confidence')
            run.update(engine_version=output['engine_version'],preprocess_fingerprint=output['preprocess_fingerprint'],average_confidence=raw_average if isinstance(raw_average,(int,float)) and math.isfinite(raw_average) else None)
            accepted,average,quality=self._quality_check(output)
            run['processing_details']['quality']=quality
            run.update(engine_version=output['engine_version'],preprocess_fingerprint=output['preprocess_fingerprint'],average_confidence=average)
            text='\n'.join(b['normalized_text'] for b in accepted)
            run.update(status='completed',normalized_text=text,text_sha256=hashlib.sha256(text.encode()).hexdigest())
            blocks=evidence(accepted)
        except OCRError as exc:
            if getattr(exc,'quality_details',None):run['processing_details']['quality']=exc.quality_details
            partial=getattr(exc,'partial_result',None)
            if partial:
                accepted=[OcrBlock.model_validate(b).model_dump() for b in partial.get('blocks',[]) if b['confidence']>=self.min_confidence]
                text='\n'.join(b['normalized_text'] for b in accepted)
                run.update(status='partial',normalized_text=text,text_sha256=hashlib.sha256(text.encode()).hexdigest(),
                           engine_version=partial.get('engine_version','unknown'),preprocess_fingerprint=partial.get('preprocess_fingerprint','pending'),
                           processing_details=details(partial))
                blocks=evidence(accepted)
            else:run['status']='failed'
            run.update(error_code=exc.code,public_error=str(exc),completed_at=utc_now())
            receipt=self.store.save_ocr(run,blocks)
            exc.partial_receipt=receipt if partial else None
            self.store.update_asset_ocr(project_id,version_id,asset_id,'needs_attention')
            raise
        except Exception as exc:
            run.update(status='failed',error_code='ocr_failed',public_error='Image recognition failed',completed_at=utc_now())
            self.store.save_ocr(run,[])
            self.store.update_asset_ocr(project_id,version_id,asset_id,'needs_attention')
            raise OCRError('ocr_failed','Image recognition failed') from exc
        run['completed_at']=utc_now()
        receipt=self.store.save_ocr(run,blocks)
        self.store.update_asset_ocr(project_id,version_id,asset_id,'completed',output.get('width'),output.get('height'))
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
