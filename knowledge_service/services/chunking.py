"""保留来源的服务端切片器，预览与摄取共用。"""
import logging
import re

from ..models import Ingest

LOG = logging.getLogger('knowledge_service.chunking')
_HEADING_PREFIX = r'(?m)^[ \t\u3000]*(?:#{1,6}[ \t]+)?(?:\*\*|__)?'
_NUMBER = r'[一二三四五六七八九十百千万零〇两\d]+'
_ARTICLE_HEADING = re.compile(_HEADING_PREFIX + rf'(第{_NUMBER}条(?:之{_NUMBER})?)')
_REGULATORY_DIVISION = re.compile(_HEADING_PREFIX + rf'第{_NUMBER}[编章节]')


# Some imported statutes have lost all paragraph breaks. Require a sentence
# boundary (or a short chapter heading) and whitespace after the article number.
# A cross-reference such as “本法第三十四条第一款” must stay in its paragraph.
_INLINE_DIVISION = rf'第{_NUMBER}[编章节][ \t\u3000]*[\u4e00-\u9fff、]{{1,32}}[ \t\u3000]+'
_INLINE_ARTICLE = re.compile(
    rf'(?<=[。！？])[ \t\u3000]+(?P<division>{_INLINE_DIVISION})?'
    rf'(?P<number>第{_NUMBER}条(?:之{_NUMBER})?)[ \t\u3000]+(?=[\u4e00-\u9fff（(])'
)


def verified_chunk_body(text, chunk):
    """Return only the frozen document span, excluding a verified retrieval header."""
    meta = chunk.get('metadata') or {}
    start, end = meta.get('start_char'), meta.get('end_char')
    if not (type(start) is int and type(end) is int and 0 <= start < end <= len(text)):
        return None
    body = text[start:end]
    stored = chunk.get('text')
    if stored == body:
        return body
    if not (meta.get('source_kind') == 'markdown' and meta.get('repeated_header') is True
            and isinstance(stored, str) and stored.endswith(body)):
        return None
    # split_source_blocks separates blocks with a blank line. Only the first
    # line of this same table can be copied into its retrieval chunks.
    separator = text.rfind('\n\n', 0, start)
    table_start = 0 if separator < 0 else separator + 2
    header_end = text.find('\n', table_start, start)
    if header_end > table_start and stored[:-len(body)] == text[table_start:header_end + 1]:
        return body
    return None


def structural_boundaries(text):
    numeral = r'[一二三四五六七八九十百千万零〇两\d]+'
    prefix = r'(?m)^[ \t]*(?:\*\*|__)?'
    primary = [m.start() for m in re.finditer(prefix + rf'(?:第{numeral}[章节条]|[一二三四五六七八九十百千万零〇两]+[、．.])', text)]
    headings = [m.start() for m in re.finditer(r'(?m)^[ \t]*#{1,6}[ \t]+', text)]
    # 编号证据列表与其所在的中文分句保持在一起。
    fallback = [] if primary else [m.start() for m in re.finditer(prefix + rf'(?:[（(]{numeral}[）)]|\d+[、．.]\s*)', text)]
    return sorted(set([0, *headings, *primary, *fallback, len(text)]))


def split_document(text, options):
    config = Ingest.model_validate({**{k:v for k,v in options.items() if k in Ingest.model_fields}, 'text': text, 'title': options.get('title', '预览')})
    size, overlap, strategy = config.chunk_size, config.chunk_overlap, config.chunk_strategy
    LOG.debug('切片：策略=%s 字符数=%d 块大小=%d 重叠=%d', strategy, len(text), size, overlap)
    if strategy in {'structural', 'regulatory'}:
        articles = {}
        if strategy == 'regulatory':
            articles = {match.start(): match[1] for match in _ARTICLE_HEADING.finditer(text)}
            divisions = {heading.start() for heading in _REGULATORY_DIVISION.finditer(text)}
            for match in _INLINE_ARTICLE.finditer(text):
                if match['division']:
                    divisions.add(match.start('division'))
                articles[match.start('number')] = match['number']
        if articles:
            boundaries = sorted({0, *articles, *divisions, len(text)})
        else:
            boundaries = structural_boundaries(text)
        rows = []
        for start, stop in zip(boundaries, boundaries[1:]):
            article = articles.get(start)
            while start < stop:
                end = min(start + size, stop)
                row = {'text': text[start:end], 'start_char': start, 'end_char': end}
                if article:
                    row['metadata'] = {'article_number': article}
                rows.append(row)
                if end == stop:
                    break
                start = end - overlap
        return rows
    boundaries = []
    if strategy == 'paragraph':
        boundaries = [m.end() for m in re.finditer(r'\n\s*\n|[。！？!?；;]\s*', text)]
    rows, start = [], 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text) and boundaries:
            choices = [b for b in boundaries if start + overlap < b <= end]
            if choices:
                end = choices[-1]
        rows.append({'text': text[start:end], 'start_char': start, 'end_char': end})
        if end == len(text):
            break
        start = end - overlap
    return rows


def split_mapped_chunks(chunks, options, return_text=False):
    """Apply normal ingest windows while retaining every intersecting source span."""
    text_parts, spans, segments, offset = [], [], [], 0
    for chunk in chunks:
        text_parts.append(chunk['text'])
        segments.append((offset, offset + len(chunk['text']), chunk.get('metadata', {})))
        for span in chunk.get('source_spans', []):
            spans.append({**span, 'chunk_start_char': offset + span['chunk_start_char'],
                          'chunk_end_char': offset + span['chunk_end_char']})
        offset += len(chunk['text']) + 2
    text = '\n\n'.join(text_parts)
    rows = []
    for row in split_document(text, options):
        mapped = []
        for span in spans:
            start = max(row['start_char'], span['chunk_start_char'])
            end = min(row['end_char'], span['chunk_end_char'])
            if start >= end:
                continue
            mapped.append({**span, 'chunk_start_char': start - row['start_char'],
                           'chunk_end_char': end - row['start_char'],
                           'block_start_char': span['block_start_char'] + start - span['chunk_start_char'],
                           'block_end_char': span['block_start_char'] + end - span['chunk_start_char']})
        intersecting = [metadata for start, end, metadata in segments
                        if start < row['end_char'] and end > row['start_char']]
        current_metadata = {**(intersecting[0] if intersecting else {}), **row.get('metadata', {})}
        paths = [metadata['heading_path'] for metadata in intersecting if metadata.get('heading_path')]
        if paths:
            current_metadata['heading_paths'] = paths
        kinds=list(dict.fromkeys('image_ocr' if s.get('ocr_block_id') else
            'video_asr' if s.get('asr_segment_id') else 'markdown' for s in mapped))
        if kinds:
            current_metadata['source_kind']='mixed' if len(kinds)>1 else kinds[0]
            current_metadata['source_kinds']=kinds
        # A mixed window cannot inherit one attachment's identity/confidence.
        media_fields=('source_asset_id','ocr_run_id','asr_run_id','ocr_block_ids','asr_segment_ids',
            'average_confidence','ocr_configuration_fingerprint','asr_configuration_fingerprint','start_ms','end_ms')
        assets=list(dict.fromkeys(s.get('payload',{}).get('asset_id') for s in mapped if s.get('payload',{}).get('asset_id')))
        if len(kinds)>1 or len(assets)>1:
            for key in media_fields:current_metadata.pop(key,None)
        if assets:
            current_metadata['source_asset_ids']=assets
            if len(assets)==1:current_metadata['source_asset_id']=assets[0]
        for key,field,run_key in (('ocr_block_id','ocr_block_ids','ocr_run_id'),('asr_segment_id','asr_segment_ids','asr_run_id')):
            relevant=[s for s in mapped if s.get(key)]
            if not relevant:continue
            current_metadata[field]=list(dict.fromkeys(s[key] for s in relevant))
            runs=list(dict.fromkeys(s.get('payload',{}).get(run_key) for s in relevant if s.get('payload',{}).get(run_key)))
            if runs:
                current_metadata[run_key+'s']=runs
                if len(runs)==1:current_metadata[run_key]=runs[0]
        speech=[s for s in mapped if s.get('asr_segment_id') and 'start_ms' in s.get('payload',{})]
        speech_assets={s.get('payload',{}).get('asset_id') for s in speech}
        if speech and len(speech_assets)==1:
            current_metadata['start_ms']=min(s['payload']['start_ms'] for s in speech)
            current_metadata['end_ms']=max(s['payload']['end_ms'] for s in speech)
        if any(metadata.get('source_incomplete') for metadata in intersecting):
            current_metadata['source_incomplete']=True
        rows.append({**row, 'source_spans': mapped, 'metadata': current_metadata})
    return (rows, text) if return_text else rows


def split_source_blocks(blocks, options, return_text=False):
    """Normal windows span prose blocks; tables retain row-aware special windows."""
    from ..integrations.markdown_parser import chunk_markdown_blocks
    rows, pending, text_parts = [], [], []
    stream_offset = 0
    def flush():
        nonlocal stream_offset
        if pending:
            mapped, text = split_mapped_chunks(pending, options, return_text=True)
            for row in mapped:
                row['start_char'] += stream_offset
                row['end_char'] += stream_offset
            rows.extend(mapped)
            text_parts.append(text)
            stream_offset += len(text) + 2
            pending.clear()
    for block in blocks:
        if block['type'] == 'table':
            flush()
            table_rows = chunk_markdown_blocks({'blocks': [block]}, options.get('chunk_size', 1800))
            for row in table_rows:
                # The last span maps the original content after any repeated header.
                span = row['source_spans'][-1]
                span['payload'].update({key:block['payload'][key] for key in ('source_locations','page_no') if key in block['payload']})
                row['start_char'] = stream_offset + span['block_start_char']
                row['end_char'] = stream_offset + span['block_end_char']
            rows.extend(table_rows)
            text_parts.append(block['normalized_text'])
            stream_offset += len(block['normalized_text']) + 2
            continue
        text = block['normalized_text']
        if not text:
            continue
        prefix = '#' * block['payload'].get('level', 1) + ' ' if block['type'] == 'heading' else ''
        pending.append(dict(text=prefix + text,
            source_spans=[dict(block_id=block['block_id'], chunk_start_char=len(prefix),
                chunk_end_char=len(prefix) + len(text), block_start_char=0, block_end_char=len(text),
                payload={key:block['payload'][key] for key in ('source_locations','page_no') if key in block['payload']})],
            metadata=dict(source_kind='markdown', source_document_version_id=block['document_version_id'],
                          heading_path=block['heading_path'])))
    flush()
    for ordinal, row in enumerate(rows):
        row.update(id='md-' + str(ordinal), ordinal=ordinal)
    return (rows, '\n\n'.join(text_parts)) if return_text else rows
