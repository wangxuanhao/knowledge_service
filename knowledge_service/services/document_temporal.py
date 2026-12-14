"""Conservative, deterministic document dates with normalized-search-text evidence.

Only explicit leading metadata and clauses about this document are eligible.
Offsets refer to the supplied search text, including any appended OCR text. The
immutable source version and its existing span maps remain the reading authority.
"""
from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
import re
from zoneinfo import ZoneInfo

from ..core.time import normalize_time


RESOLVER_VERSION = 'document-temporal-v4'
TIMEZONE = 'Asia/Shanghai'
_DATE = (r'\d{4}(?:年\d{1,2}月\d{1,2}日|[-/]\d{1,2}[-/]\d{1,2})'
         r'(?:[T \t]?\d{1,2}[:：]\d{2}(?:[:：]\d{2}(?:\.\d{1,6})?)?'
         r'(?:Z|[+-]\d{2}:?\d{2})?)?')
_DATES = re.compile(_DATE)
_SPACED_CHINESE_DATE = r'\d{4}[ \t]*年[ \t]*\d{1,2}[ \t]*月[ \t]*\d{1,2}[ \t]*日'
_PUBLICATION_BYLINE = re.compile(
    rf'[ \t]*(?:#{{1,6}}[ \t]+)?(?P<date>{_DATE}|{_SPACED_CHINESE_DATE})'
    r'[ \t]*(?:首次[ \t]*)?(?:发布|公布)(?:[ \t]*[。.])?[ \t]*')
_FIELDS = ('published_at', 'valid_from', 'valid_until', 'revised_at')
_HEADERS = {'发布日期': 'published_at', '发布时间': 'published_at',
            '公布日期': 'published_at', '公布时间': 'published_at',
            '生效日期': 'valid_from', '生效时间': 'valid_from',
            '施行日期': 'valid_from', '施行时间': 'valid_from',
            '实施日期': 'valid_from', '实施时间': 'valid_from',
            '失效日期': 'valid_until', '失效时间': 'valid_until',
            '废止日期': 'valid_until', '废止时间': 'valid_until',
            '修订日期': 'revised_at', '修订时间': 'revised_at',
            '修正日期': 'revised_at', '修正时间': 'revised_at',
            '版本生效日期': 'valid_from', '版本生效时间': 'valid_from',
            '本版本生效日期': 'valid_from', '本版本生效时间': 'valid_from',
            '版本更新日期': 'revised_at', '版本更新时间': 'revised_at'}
_HEADER = re.compile(r'^[ \t]*(?:[-*]\s+)?(?:\*\*)?('
                     + '|'.join(_HEADERS) + r'|是否生效)(?:\*\*)?\s*[：:]\s*(?:\*\*)?')
_HEADER_SEPARATOR = re.compile(r'[，,；;、（）()]')
_HEADER_DATE_PREFIX = re.compile(r'\s*(?:于|自)?\s*')
_HEADER_ACTION = re.compile(
    r'[ \t]*(?:起|开始)?[ \t]*(?:正式)?'
    r'(?:(?P<published_at>发布|公布)|(?P<valid_from>施行|实施|生效|执行|试行)'
    r'|(?P<valid_until>失效|废止|终止)|(?P<revised_at>修订|修正|修改))'
    r'(?=\s*(?:$|[，,；;、。.（）()*]))')
_SUBJECT = r'本(?:规则|表|规范|办法|细则|制度|公告|通知|规定|指引|协议|标准|说明|法律|法|条例)'
_DISCOVERY_START = re.compile(
    rf'生效(?:日期|时间)\s*[：:]\s*(?P<header>{_DATE})(?!\d)'
    rf'|(?:于|自)\s*(?P<clause>{_DATE})\s*(?:起|开始)?\s*(?:正式)?(?:生效|施行|实施|执行|试行)')
_SENTENCE_BREAK = re.compile(r'[。；;！!？?\n]')
_TENTATIVE_START = re.compile(r'预计|计划|原定|暂定|拟(?:于|自|定|将)|征求意见|公示期|尚未|待定|取消|暂缓')


def _parse_date(raw, inclusive=False):
    raw = re.sub(r'[ \t]*([年月日])[ \t]*', r'\1', raw)
    value = raw.replace('：', ':').replace('年', '-').replace('月', '-').replace('日', '').replace('/', '-')
    match = re.match(r'^(\d{4})-(\d{1,2})-(\d{1,2})(.*)$', value)
    year, month, day, clock = match.groups()
    value = f'{int(year):04d}-{int(month):02d}-{int(day):02d}{clock}'
    if clock and clock[0].isdigit():
        value = value[:10] + 'T' + clock
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    zone = TIMEZONE
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(TIMEZONE))
    else:
        zone = 'UTC' if parsed.utcoffset() == timedelta(0) else parsed.strftime('%z')
        if zone != 'UTC':
            zone = zone[:3] + ':' + zone[3:]
    if inclusive and not clock:
        parsed += timedelta(days=1)
    return normalize_time(parsed), zone


def _eligible_text(text):
    """Mask examples, code and quotation without changing character positions."""
    pattern = re.compile(r'```[^\n]*\n[\s\S]*?(?:```|\Z)|~~~[^\n]*\n[\s\S]*?(?:~~~|\Z)'
                         r'|`[^`\n]*`|“[^“”]*”|‘[^‘’]*’|"[^"]*"|\'[^\']*\''
                         r'|^[ \t]*>[^\n]*|^(?: {4}|\t)[^\n]*'
                         r'|^[^\n]*(?:例如|示例|举例|样例)[^\n]*', re.MULTILINE)
    return pattern.sub(lambda match: ''.join('\n' if char == '\n' else ' ' for char in match[0]), text)


def temporal_evidence_text(text, excluded_ranges=()):
    """Mask ineligible evidence while retaining the original character offsets."""
    parts, cursor = [], 0
    for start, end in sorted(excluded_ranges):
        start, end = max(cursor, start), min(len(text), end)
        if start < end:
            parts.extend((text[cursor:start], ''.join('\n' if char == '\n' else ' ' for char in text[start:end])))
            cursor = end
    parts.append(text[cursor:])
    return _eligible_text(''.join(parts))


def discovery_effective_start(metadata, text, start, end):
    """Accept a candidate date only when an affirmative clause in its source supports it."""
    quote = metadata.get('temporal_source_text')
    confidence = metadata.get('temporal_confidence')
    claimed = metadata.get('valid_from')
    if (not isinstance(quote, str) or not quote.strip() or type(confidence) not in (int, float)
            or not 0.5 <= confidence <= 1 or not isinstance(claimed, str)
            or not _DATES.fullmatch(claimed.strip())):
        return None
    quote = quote.strip()
    offset = text.find(quote, start, end)
    if offset < 0:
        return None
    matches = list(_DISCOVERY_START.finditer(quote))
    if len(matches) != 1:
        return None
    match = matches[0]
    sentence_start = 1 + max(text.rfind(mark, 0, offset + match.start()) for mark in '。；;！!？?\n')
    sentence_end = _SENTENCE_BREAK.search(text, offset + match.end())
    context = text[sentence_start:sentence_end.start() if sentence_end else len(text)]
    if _TENTATIVE_START.search(context) or (sentence_end and sentence_end[0] in '？?'):
        return None
    if match['header'] and len(_DATES.findall(context)) != 1:
        return None
    raw = match['header'] or match['clause']
    try:
        verified, _ = _parse_date(raw)
        claimed_at, _ = _parse_date(claimed.strip())
        if verified == claimed_at:
            return verified
        if ':' not in raw and '：' not in raw:
            zone = ZoneInfo(TIMEZONE)
            actual_day = datetime.fromisoformat(verified).astimezone(zone).date()
            claimed_day = datetime.fromisoformat(claimed_at).astimezone(zone).date()
            if actual_day == claimed_day:
                return verified
    except (ValueError, OverflowError):
        return None
    return None


def source_temporal_exclusions(source,*,chunks=None):
    """Map exclusions into original block text, before window/header repetition."""
    from ..integrations.markdown_parser import MarkdownParser, temporal_excluded_ranges

    excluded = [];by_block={}
    parser = None
    offset = 0
    for block in source['blocks']:
        text = block['normalized_text']
        if not text:
            continue
        prefix = '#' * block['payload'].get('level', 1) + ' ' if block['type'] == 'heading' else ''
        if block['type'] in {'code', 'blockquote'}:
            ranges = [[0, len(text)]]
        elif 'temporal_excluded_ranges' in block['payload']:
            ranges = block['payload']['temporal_excluded_ranges']
        else:
            # Sources frozen before parser 1.1 retain their original Markdown.
            parser = parser or MarkdownParser()
            raw = source['source_text'][block['source_start_char']:block['source_end_char']]
            ranges = temporal_excluded_ranges(parser.md.parse(raw), text)
        by_block[block['block_id']]=ranges
        excluded.extend((offset + len(prefix) + start, offset + len(prefix) + end) for start, end in ranges)
        offset += len(prefix) + len(text) + 2
    if chunks is None:return excluded
    mapped=[]
    block_types={block['block_id']:block['type'] for block in source['blocks']}
    for chunk in chunks:
        for span in chunk.get('source_spans',[]):
            if block_types.get(span.get('block_id'))=='table' and not span.get('payload',{}).get('inline_media_fragment'):
                if span.get('payload',{}).get('table_header'):continue
                # Repeated table headers exist only in windows. The document
                # stream retains the original table once, at its row offset.
                base=chunk['start_char']-span['block_start_char']
                mapped.extend((base+start,base+end) for start,end in by_block.get(span.get('block_id'),[]))
                continue
            for start,end in by_block.get(span.get('block_id'),[]):
                first=max(start,span['block_start_char']);last=min(end,span['block_end_char'])
                if first<last:
                    base=chunk['start_char']+span['chunk_start_char']-span['block_start_char']
                    mapped.append((base+first,base+last))
    merged=[]
    for start,end in sorted(set(mapped)):
        if merged and start<=merged[-1][1]:merged[-1]=(merged[-1][0],max(end,merged[-1][1]))
        else:merged.append((start,end))
    return merged


def _header_dates(line, header):
    """Assign leading metadata dates using nearby labels and explicit annotations."""
    field = _HEADERS[header[1]]
    previous_end = header.end()
    for date in _DATES.finditer(line, previous_end):
        prefix = _HEADER_SEPARATOR.split(line[previous_end:date.start()])[-1]
        previous_end = date.end()
        label = _HEADER.fullmatch(prefix)
        if label and label[1] in _HEADERS:
            field = _HEADERS[label[1]]
        if _TENTATIVE_START.search(prefix):
            continue
        action = _HEADER_ACTION.match(line, date.end()) if _HEADER_DATE_PREFIX.fullmatch(prefix) else None
        yield action.lastgroup if action else field, date


def _leading_publication(text, masked, supplied_title):
    """Find an unmasked publication byline at the start or just below the title."""
    lines = re.finditer(r'^[ \t]*\S[^\r\n]*', text, re.MULTILINE)
    first = next(lines, None)
    if first is None:
        return None
    publication = _PUBLICATION_BYLINE.fullmatch(text, *first.span())
    if publication is None:
        title = masked[first.start():first.end()].strip()
        if not title or not (title == supplied_title or re.match(r'#{1,6}[ \t]+\S', title)):
            return None
        second = next(lines, None)
        if second is not None:
            publication = _PUBLICATION_BYLINE.fullmatch(text, *second.span())
    if publication and publication[0] == masked[publication.start():publication.end()]:
        return publication
    return None


def _candidates(text, supplied_title, excluded_ranges):
    masked = temporal_evidence_text(text, excluded_ranges)
    result = {name: [] for name in _FIELDS}
    source_status = None

    def add(name, match, kind, inclusive=False, base=0, *, group=0):
        start, end = base + match.start(group), base + match.end(group)
        raw = text[start:end]
        candidate = {'raw': raw, 'start_char': start, 'end_char': end, 'kind': kind,
                     'value': None, 'timezone': TIMEZONE}
        try:
            candidate['value'], candidate['timezone'] = _parse_date(raw, inclusive)
        except (ValueError, OverflowError):
            candidate['error'] = 'invalid_date'
        if inclusive:
            candidate['end_semantics'] = 'inclusive_day'
        if not any(item['start_char'] == start and item['end_char'] == end for item in result[name]):
            result[name].append(candidate)

    publication = _leading_publication(text, masked, supplied_title)
    if publication:
        add('published_at', publication, 'header', group='date')

    # Header fields are accepted only in the leading metadata area.
    offset = 0
    for line in masked[:2000].splitlines(keepends=True)[:20]:
        if re.match(r'^\s*##\s', line):
            break
        header = _HEADER.match(line)
        if header:
            if header[1] == '是否生效':
                raw = text[offset + header.end():offset + len(line)].strip().rstrip('*').rstrip()
                start = text.find(raw, offset + header.end(), offset + len(line))
                source_status = {'raw': raw, 'start_char': start, 'end_char': start + len(raw)}
            else:
                for field, date in _header_dates(line, header):
                    add(field, date, 'header', base=offset)
        offset += len(line)

    title = re.search(r'^#\s+([^\n]+)', masked[:2000], re.MULTILINE)
    notice = bool(re.search(r'通知|公告|公示', title[1] if title else supplied_title))
    subject = r'本(?:公告|通知)' if notice else _SUBJECT
    own_clause = re.compile(subject + r'\s*(?:的)?\s*(?:将|已)?\s*(?=于|自|有效)')
    for own in own_clause.finditer(masked):
        # A foreign titled rule ends this document's clause ownership.
        tail = re.split(r'[。；;\n《]', masked[own.end():own.end() + 240], maxsplit=1)[0]
        previous_end = 0
        for date in _DATES.finditer(tail):
            prefix = tail[previous_end:date.start()]
            # A continuation can omit the subject only immediately after the
            # prior date's action and comma. A new noun ends that ownership.
            prefix = re.sub(r'^[^，,]*[，,]\s*', '', prefix, count=1)
            suffix = tail[date.end():]
            kind = None
            name = None
            inclusive = False
            if re.fullmatch(r'有效至\s*', prefix):
                name, kind, inclusive = 'valid_until', 'valid_through', True
            elif re.fullmatch(r'有效期(?:为|自)?\s*', prefix):
                name, kind = 'valid_from', 'validity_range'
            elif re.fullmatch(r'(?:至|到)\s*', prefix) and '有效期' in tail[:date.start()]:
                name, kind, inclusive = 'valid_until', 'validity_range', True
            elif re.fullmatch(r'(?:于|自)\s*', prefix):
                effective = re.match(r'\s*(?:起|开始)?\s*(最新修订|最新|首次|正式)?(?:施行|实施|生效|执行|试行)', suffix)
                if effective:
                    name = 'valid_from'
                    kind = {'首次': 'first_effective', '最新修订': 'latest_effective',
                            '最新': 'latest_effective'}.get(effective[1], 'self_effective')
                elif re.match(r'\s*(?:起)?(?:正式)?(?:失效|废止|终止)', suffix):
                    name, kind = 'valid_until', 'self_expiry'
                elif re.match(r'\s*(?:进行)?(?:修订|修正)', suffix):
                    name, kind = 'revised_at', 'self_revision'
                elif re.match(r'\s*(?:首次)?发布\s*[，,]', suffix):
                    # Keep looking for an effective clause after the publication date.
                    previous_end = date.end()
                    continue
            if name:
                add(name, date, kind, inclusive, own.end())
            else:
                break
            previous_end = date.end()

    # Only the document's own H1 may carry the explicit expired title marker.
    if title:
        marker = re.search(r'[\[【](' + _DATE + r')\s*已失效[\]】]', title[1])
        if marker:
            date = _DATES.match(text, title.start(1) + marker.start(1))
            add('valid_until', date, 'title_expiry')
    for candidates in result.values():
        candidates.sort(key=lambda item: (item['start_char'], item['end_char']))
    return result, source_status


def resolve_document_temporal(text: str, settings: dict, *, excluded_ranges=()) -> dict:
    """Return resolved settings without changing input or consulting wall time."""
    output = dict(settings)
    metadata = deepcopy(settings.get('metadata') or {})
    output['metadata'] = metadata
    if settings.get('document_time_mode', 'manual') != 'auto':
        return output
    previous = metadata.get('document_temporal')
    previous_fields = previous.get('fields') if isinstance(previous, dict) else None
    if not isinstance(previous_fields, dict):
        previous_fields = {}
    candidates, source_status = _candidates(text, settings.get('title') or '', excluded_ranges)
    temporal = {'resolver_version': RESOLVER_VERSION, 'text_sha256': sha256(text.encode()).hexdigest(),
                'coordinate_basis': 'normalized_search_text', 'timezone': TIMEZONE,
                'fields': {}, 'warnings': []}
    for name in _FIELDS:
        supplied = settings.get(name)
        if supplied is None and name in ('published_at', 'revised_at'):
            supplied = metadata.get(name)
        prior = previous_fields.get(name)
        if name == 'revised_at' and supplied is None and isinstance(prior, dict):
            supplied = prior.get('supplied_value')
        invalid_revision = False
        try:
            supplied = normalize_time(supplied)
        except ValueError:
            if name != 'revised_at':
                raise
            invalid_revision = True
            raw_revision = supplied
            supplied = None
            temporal['warnings'].append('invalid_legacy_revised_at')
        # A prior automatic choice is evidence, not a newly supplied override.
        if (isinstance(prior, dict) and prior.get('status') != 'manual'
                and prior.get('value') == supplied):
            supplied = None
        choices = candidates[name]
        eligible = [item for item in choices if item['kind'] != 'first_effective']
        if not eligible:
            eligible = choices
        values = {item['value'] for item in eligible if item['value'] is not None}
        needs_review = invalid_revision or len(values) > 1 or any(item.get('error') for item in eligible)
        value = supplied or (next(iter(values)) if len(values) == 1 and not needs_review else None)
        status = 'manual' if supplied else 'review' if needs_review else 'extracted' if value else 'unknown'
        temporal['fields'][name] = {'value': value, 'status': status, 'candidates': choices[:40]}
        if invalid_revision:
            temporal['fields'][name]['supplied_value'] = raw_revision
        if len(choices) > 40:
            temporal['warnings'].append(f'{name}_candidate_limit')
            if not supplied:
                temporal['fields'][name].update(value=None, status='review')
    fields = temporal['fields']
    start, end = fields['valid_from'], fields['valid_until']
    if start['value'] and end['value'] and start['value'] >= end['value']:
        if start['status'] == end['status'] == 'manual':
            raise ValueError('失效时间必须晚于生效时间')
        temporal['warnings'].append('reversed_interval')
        for boundary in (start, end):
            if boundary['status'] != 'manual':
                boundary.update(value=None, status='review')
    if source_status:
        temporal['source_status'] = source_status
        if re.search(r'失效|废止|下线', source_status['raw']) and not end['value']:
            temporal['warnings'].append('expired_status_without_date')
        if (source_status['raw'] == '生效中'
                and any(item['kind'] == 'title_expiry' for item in end['candidates'])):
            temporal['warnings'].append('title_status_conflict')
    for name in ('published_at', 'valid_from', 'valid_until'):
        output[name] = fields[name]['value']
    for name in ('published_at', 'revised_at'):
        if fields[name]['value']:
            metadata[name] = fields[name]['value']
        else:
            metadata.pop(name, None)
    metadata['effective_time_source'] = {'manual': 'explicit', 'extracted': 'extracted'}.get(start['status'], 'unknown')
    metadata['document_temporal'] = temporal
    return output


def document_time_preview(text: str, settings: dict, *, excluded_ranges=()) -> dict:
    resolved = resolve_document_temporal(text, settings, excluded_ranges=excluded_ranges)
    dates = {key: resolved.get(key) for key in ('published_at', 'valid_from', 'valid_until')}
    metadata = resolved['metadata']
    temporal = metadata.get('document_temporal')
    if settings.get('document_time_mode', 'manual') == 'manual':
        temporal = {'fields': {key: {'value': value, 'status': 'manual'}
                               for key, value in dates.items() if value}}
    return {**dates, 'effective_time_source': metadata.get('effective_time_source'),
            'document_temporal': temporal}
