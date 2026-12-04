"""Build searchable streams while keeping frozen reading media independent of OCR."""
from contextlib import nullcontext
import logging

from ..core.logging import log_context, log_operation
from ..integrations.image_ocr import OCRError
from ..integrations.video_asr import ASRError
from .chunking import split_source_blocks,split_mapped_chunks
from .source_media import media_scope

LOG = logging.getLogger(__name__)


def _table_fragment_payload(block,start,end):
    rows=[];offset=len(' | '.join(block['payload']['headers']))+1
    for ordinal,row in enumerate(block['payload']['rows']):
        stop=offset+len(' | '.join(row))
        if offset<end and stop>start:rows.append(ordinal)
        offset=stop+1
    first=rows[0] if rows else 0;last=rows[-1]+1 if rows else 0
    return dict(table_start_row=first,table_end_row=last,
        table_source_lines=block['payload'].get('row_source_lines',[])[first:last])


def _block_fragment(block,start,end,*,heading=False,inline=False):
    """Map an unsplit fragment; media and prose share the final text windows."""
    body=block['normalized_text'][start:end]
    if not body.strip():return []
    prefix='#'*block['payload'].get('level',1)+' ' if heading else ''
    payload={key:block['payload'][key] for key in ('source_locations','page_no') if key in block['payload']}
    if inline:payload['inline_media_fragment']=True
    if block['type']=='table':payload.update(_table_fragment_payload(block,start,end))
    return [dict(text=prefix+body,
        source_spans=[dict(block_id=block['block_id'],chunk_start_char=len(prefix),
            chunk_end_char=len(prefix)+len(body),block_start_char=start,block_end_char=end,payload=payload)],
        metadata=dict(source_kind='markdown',source_document_version_id=block['document_version_id'],
            heading_path=block['heading_path']))]


def contains_partial_image_ocr(chunks):
    for chunk in chunks:
        metadata = chunk.get('metadata') or {}
        if metadata.get('source_incomplete') and (
            metadata.get('ocr_block_ids') or metadata.get('source_kind') == 'image_ocr'
        ):
            return True
    return False


# 组织供检索使用的正文流与位置映射，原件和阅读媒体则沿用固定的来源版本。
def prepare_source_ingest(sources, project_id, source, options, *, ocr_semaphore=None, progress=None,
                          cached_only=False, strict_media=False, skip_small_icons=False, media_profile_ids=None):
    if media_profile_ids is None and not cached_only and hasattr(sources, 'media_profile_ids'):
        media_profile_ids = sources.media_profile_ids(project_id)
    with media_scope(project_id, media_profile_ids) if media_profile_ids else nullcontext():
        return _prepare_source_ingest(sources, project_id, source, options, ocr_semaphore=ocr_semaphore,
            progress=progress, cached_only=cached_only, strict_media=strict_media, skip_small_icons=skip_small_icons)


def _prepare_source_ingest(sources,project_id,source,options,*,ocr_semaphore,progress,cached_only,strict_media,skip_small_icons):
    chunks,text=[],''
    warnings=list(source.get('parser_metadata',{}).get('warnings',[]))
    has_body=skip_small_icons and any(block['normalized_text'].strip() for block in source['blocks'])
    skipped_icons=0
    extraction_preparation = strict_media or options.get('extraction_mode') != 'documents'
    skipped_ocr_error = None
    def append(rows,body):
        nonlocal text
        if not body:return
        offset=len(text)+2 if text else 0
        for chunk in rows:
            chunk['start_char']+=offset;chunk['end_char']+=offset
            chunk['id']='source-'+str(len(chunks));chunk['ordinal']=len(chunks)
            chunks.append(chunk)
        text=text+'\n\n'+body if text else body
    def warn_missing_image(asset):
        path = asset.get('resolved_path') or asset.get('original_path')
        warning = dict(code='source_asset_missing', severity='warning', asset_id=asset['id'],
                       message='本地图片缺失，已跳过。')
        if path:
            # Replace the package parser's generic warning for this reference.
            warnings[:] = [w for w in warnings if not (isinstance(w, dict)
                and w.get('code') == 'source_asset_missing' and w.get('path') == path
                and not w.get('asset_id'))]
            warning.update(path=path, message=f'本地图片缺失，已跳过「{path[:300]}」。')
        warnings.append(warning)

    def skip_failed_ocr(asset, error):
        nonlocal skipped_ocr_error
        skipped_ocr_error = skipped_ocr_error or error
        warnings.append(dict(code=error.code, severity='warning',
                             asset_id=asset['id'], message=str(error)))

    def media(asset,heading_path=None):
        nonlocal skipped_icons
        if asset['kind'] not in {'local','base64'} or asset['status']=='ignored':return
        is_video=asset.get('provenance',{}).get('media_type')=='video'
        if not is_video and asset['status'] == 'missing':
            warn_missing_image(asset)
            return
        if not is_video and options.get('parse_config',{}).get('ocr_mode')=='disabled':
            warnings.append(dict(code='ocr_disabled',asset_id=asset['id'],message='已按解析设置禁用图片文字识别'))
            return
        small_icon=False
        if has_body and not is_video and not cached_only:
            width,height=asset.get('width'),asset.get('height')
            # DeepSeek rejects a side of 28 px or less. Keep narrow banners
            # and image-only sources on the normal recognition path.
            small_icon=(type(width) is int and type(height) is int
                        and 0<min(width,height)<=28 and max(width,height)<=64)
        if progress and not small_icon:progress()
        processor=sources.video_asr if is_video else sources.image_ocr
        try:
            if small_icon and asset['status']=='available':
                run={}
            elif cached_only or small_icon:
                receipt=sources.asr(project_id,source['id'],asset['id']) if is_video else sources.ocr(project_id,source['id'],asset['id'])
                run=receipt.get('run') or {'status':'pending'}
            else:
                slot = ocr_semaphore if ocr_semaphore is not None and not is_video else nullcontext()
                with log_context(project_id=project_id, asset_id=asset['id']), log_operation(
                        LOG, '视频语音转写' if is_video else '图片文字识别'), slot:
                    run=processor.process_asset(project_id,source['id'],asset['id'])
        except (OCRError,ASRError) as exc:
            if not is_video and exc.code == 'source_asset_missing':
                warn_missing_image(asset)
                return
            if not is_video and extraction_preparation:
                skip_failed_ocr(asset, exc)
                return
            if (options.get('extraction_mode')!='documents' or
                    strict_media and exc.code not in {'asr_no_audio','asr_no_speech'}):raise
            warnings.append(dict(code=exc.code,asset_id=asset['id'],message=str(exc)))
            run=getattr(exc,'partial_receipt',None)
            if not run or run.get('status')!='partial':return
        if not is_video and run.get('error_code') == 'source_asset_missing':
            warn_missing_image(asset)
            return
        if not is_video and extraction_preparation and run.get('status') in {'failed', 'partial'}:
            skip_failed_ocr(asset, OCRError(run.get('error_code') or 'ocr_failed',
                run.get('public_error') or '图片识别未完成'))
            return
        if run.get('status') not in {'completed','partial'} or (small_icon and not run.get('blocks')):
            if small_icon:skipped_icons+=1
            return
        quality=run.get('processing_details',{}).get('quality',{})
        if quality.get('discarded_blocks',0):
            warnings.append(dict(code='ocr_text_filtered',severity='warning',asset_id=asset['id'],
                message=f"图片识别完成：已保留 {quality['accepted_blocks']} 块可靠文字，{quality['discarded_blocks']} 块模糊文字未采用，请核对原图。"))
        length=sum(len(block['normalized_text'])+1 for block in run.get('segments' if is_video else 'blocks',[]))
        if not length:return
        ocr_chunks=processor.chunks(run,max(1,length))
        if heading_path:
            for chunk in ocr_chunks:chunk['metadata']['heading_path']=heading_path
        if run.get('status')=='partial':
            for chunk in ocr_chunks:chunk['metadata']['source_incomplete']=True
        pending.extend(ocr_chunks)
    pending=[];used=set()
    def flush():
        if pending:
            append(*split_mapped_chunks(pending,options,return_text=True))
            pending.clear()
    def match_reference(block,ref):
        available=[asset for asset in source['assets'] if asset['id'] not in used]
        ordinal=ref.get('source_image_ordinal')
        if ordinal is not None:
            exact=next((asset for asset in available if
                        asset.get('provenance',{}).get('source_image_ordinal')==ordinal),None)
            if exact is not None:return exact
        keys={ref.get('path'),ref.get('url')} - {None}
        matching=[asset for asset in available if
                  {asset.get('original_path'),asset.get('resolved_path')} & keys]
        # Older frozen sources have no occurrence ordinal. Match their path and
        # source block before falling back to their recorded line range.
        in_block=lambda asset:asset.get('source_start_line') is not None and (
            block.get('source_start_line',0)<=asset['source_start_line']<=block.get('source_end_line',0))
        return next((asset for asset in matching if in_block(asset)),None) or (
            matching[0] if matching else next((asset for asset in available if in_block(asset)),None))
    for block in source['blocks']:
        references=block.get('payload',{}).get('images',[])
        if not references:
            if block['type']=='table':
                flush()
                append(*split_source_blocks([block],options,return_text=True))
            else:pending.extend(_block_fragment(block,0,len(block['normalized_text']),heading=block['type']=='heading'))
            continue
        positioned=all(type(ref.get('block_text_offset')) is int and
                       0<=ref['block_text_offset']<=len(block['normalized_text']) for ref in references)
        if not positioned:pending.extend(_block_fragment(block,0,len(block['normalized_text']),heading=block['type']=='heading',inline=True))
        cursor=0;heading=block['type']=='heading'
        ordered=sorted(references,key=lambda ref:ref['block_text_offset']) if positioned else references
        for ref in ordered:
            if positioned:
                position=ref['block_text_offset']
                rows=_block_fragment(block,cursor,position,heading=heading,inline=True)
                pending.extend(rows)
                if rows:heading=False
                cursor=position
            asset=match_reference(block,ref)
            if asset is not None:
                used.add(asset['id']);media(asset,block['heading_path'])
        if positioned:
            pending.extend(_block_fragment(block,cursor,len(block['normalized_text']),heading=heading,inline=True))
    for asset in source['assets']:
        if asset['id'] not in used:
            used.add(asset['id']);media(asset)
    flush()
    tables={b['block_id']:b for b in source['blocks'] if b['type']=='table'}
    for chunk in chunks:
        for span in chunk['source_spans']:
            block=tables.get(span.get('block_id'))
            if block and span['payload'].get('inline_media_fragment'):
                span['payload'].update(_table_fragment_payload(block,span['block_start_char'],span['block_end_char']))
    if not chunks:
        if skipped_ocr_error is not None:
            raise skipped_ocr_error
        if options.get('extraction_mode')!='documents' or not source['assets']:
            raise ValueError('document contains no text')
        # Reading uses the stored source HTML. An image without usable OCR
        # contributes neither extracted body text nor searchable chunks.
        warnings.append(dict(code='no_searchable_text',severity='warning',message='媒体正文尚无可检索文字'))
    if skipped_icons:
        warnings.append(dict(code='ocr_skipped_small_icons',severity='info',count=skipped_icons,
                             message=f'已跳过 {skipped_icons} 张小图标的文字识别，原图保留。'))
    return chunks,text,warnings[:100]
