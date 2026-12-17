"""Plan model input ranges over frozen text and map discovery evidence to retrieval slices."""
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import hashlib
from itertools import accumulate
import re

from ..core.net import external_client
from ..domain.applicability import PLATFORM_ALIASES
from ..domain.ontology_names import canonical_name
from .chunking import verified_chunk_body


_SECTION = re.compile(r'(?m)^[ \t]*(?:#{1,6}[ \t]+|第[一二三四五六七八九十百零〇0-9]+[编章节]|[一二三四五六七八九十]+、)')
_PLATFORM_TYPES = {'平台', '电商平台', '电子商务平台', '网络交易平台', 'platform'}
_GENERIC_PLATFORMS = _PLATFORM_TYPES | {'本平台', '该平台', '各平台', '第三方平台', '平台方', '上述平台', '某平台'}
_ARTICLE_NUMBER = r'第[一二三四五六七八九十百千零〇0-9]+条(?:之[一二三四五六七八九十0-9]+)?'
_INTERNAL_REFERENCE = re.compile(r'本(?:法|条例|办法|规定|规则|细则|标准)\s*(' + _ARTICLE_NUMBER + ')')
_DEFAULT_WINDOW_LIMIT = 18_000
_MAX_SPLIT_DEPTH = 10
_CHECKPOINT_STRIDE = 1 << (_MAX_SPLIT_DEPTH + 1)


class TokenizerUnavailable(RuntimeError):
    pass


def vllm_token_count(config, text):
    endpoint = config.base_url.rstrip('/').removesuffix('/v1') + '/tokenize'
    with external_client(timeout=15, proxy=config.proxy) as client:
        response = client.post(endpoint, headers={'Authorization': 'Bearer ' + config.api_key},
                               json={'model': config.model, 'prompt': text, 'add_special_tokens': False})
        if response.status_code in (404, 405, 501):
            raise TokenizerUnavailable('模型接口没有提供 Token 计数')
        response.raise_for_status()
        payload = response.json()
    count = payload.get('count') if isinstance(payload, dict) else None
    if type(count) is not int or count < 0:
        raise TokenizerUnavailable('模型接口未返回有效的 Token 数量')
    return count


class RegulatoryReferences:
    def __init__(self, text, chunks):
        self.text = text
        article_pieces = defaultdict(list)
        for chunk in chunks:
            metadata = chunk['metadata']
            if number := metadata.get('article_number'):
                article_pieces[number].append((metadata['start_char'], metadata['end_char']))
        self.articles = {}
        for number, parts in article_pieces.items():
            parts.sort()
            start, end = parts[0]
            if not text[start:end].lstrip(' #*\t').startswith(number):
                continue
            for next_start, next_end in parts[1:]:
                if next_start > end and text[end:next_start].strip():
                    break
                end = max(end, next_end)
            else:
                self.articles[number] = (start, end)

    def outside(self, window, budget):
        start, end = window
        references = dict.fromkeys(_INTERNAL_REFERENCE.findall(self.text[start:end]))
        fragments = []
        for number in references:
            span = self.articles.get(number)
            if not span or (start <= span[0] and span[1] <= end):
                continue
            fragment = self.text[span[0]:span[1]]
            size = len(fragment.encode())
            if size <= budget:
                fragments.append(fragment)
                budget -= size
                if len(fragments) == 2:
                    break
        return fragments


def window_budget(input_budget, target=None):
    limit = target if target is not None else _DEFAULT_WINDOW_LIMIT
    available = _DEFAULT_WINDOW_LIMIT if input_budget is None else input_budget * 4 // 5
    return min(limit, available)


def plan_windows(text, chunks, budget):
    """Use a conservative UTF-8 byte estimate and favor existing section boundaries."""
    if budget < 4:
        raise ValueError('LLM 抽取输入预算不足')
    if not text:
        return []
    if len(text.encode()) <= budget:
        return [(0, len(text))]
    offsets = list(accumulate((len(char.encode()) for char in text), initial=0))
    cuts = sorted({row['metadata']['end_char'] for row in chunks} | {len(text)})
    sections = [match.start() for match in _SECTION.finditer(text)]
    windows = []
    start = 0
    while start < len(text):
        limit = bisect_right(offsets, offsets[start] + budget) - 1
        if limit == len(text):
            stop = limit
        else:
            section = bisect_right(sections, limit) - 1
            cut = bisect_right(cuts, limit) - 1
            if section >= 0 and offsets[sections[section]] - offsets[start] >= budget // 2:
                stop = sections[section]
            elif cut >= 0 and cuts[cut] > start:
                stop = cuts[cut]
            else:
                stop = limit
        windows.append((start, stop))
        start = stop
    return windows


def plan_token_windows(text, chunks, budget, count_tokens):
    """Count only ranges that can exceed the window, keeping convenient source boundaries."""
    if not text:
        return []
    if len(text.encode())<=budget:
        return [(0,len(text))]
    boundaries=sorted({row['metadata']['end_char'] for row in chunks}
                      | {match.start() for match in _SECTION.finditer(text)})
    windows=[]
    start=0
    while start<len(text):
        stop=min(len(text),start+4*budget)
        while True:
            index=bisect_right(boundaries,stop)-1
            if stop<len(text) and index>=0 and boundaries[index]>start+(stop-start)*3//4:
                stop=boundaries[index]
            part=text[start:stop]
            if len(part.encode())<=budget:
                break
            tokens=count_tokens(part)
            if tokens<=budget:
                break
            if stop-start<=1:
                raise ValueError('抽取窗口不足以容纳单个字符')
            stop=start+max(1,min(stop-start-1,(stop-start)*budget//tokens))
        windows.append((start,stop))
        start=stop
    return windows


def adaptive_windows(text, windows, extract):
    """Replay a bounded split tree with stable checkpoint ordinals."""
    def visit(start, end, root, branch, tail):
        can_split = branch < _CHECKPOINT_STRIDE // 2 and end - start >= 200
        ordinal = root * _CHECKPOINT_STRIDE + branch - 1
        response = extract(start, end, ordinal, root, len(windows), can_split, tail)
        if response is not None:
            yield (start, end), response
            return
        if not can_split:
            raise RuntimeError('抽取范围已经无法继续拆分')
        encoded = text[start:end].encode('utf-8')
        limit = start + len(encoded[:len(encoded) * 4 // 5].decode('utf-8', errors='ignore'))
        # Prefer a nearby complete paragraph, while never exceeding the 80% target.
        newline = text.rfind('\n', limit - (limit - start) // 20, limit)
        cut = newline + 1 if newline >= 0 else limit
        yield from visit(start, cut, root, branch * 2, False)
        yield from visit(cut, end, root, branch * 2 + 1, tail)

    for root, (start, end) in enumerate(windows):
        yield from visit(start, end, root, 1, True)


class EvidenceIndex:
    def __init__(self, text, chunks):
        self.text = text
        self.ranges = sorted((row['metadata']['start_char'], row['metadata']['end_char'], row['id'])
                             for row in chunks if verified_chunk_body(text, row) is not None)
        self.starts = [start for start, _, _ in self.ranges]
        self.furthest_end = list(accumulate((end for _, end, _ in self.ranges), max))

    def locate(self, quote, start, end):
        if not isinstance(quote, str) or not quote.strip():
            return []
        matches = []
        cursor = start
        while (position := self.text.find(quote, cursor, end)) >= 0:
            stop = position + len(quote)
            first = bisect_left(self.furthest_end, stop)
            last = bisect_right(self.starts, position)
            for _, end_char, ident in self.ranges[first:last]:
                if end_char >= stop:
                    matches.append((ident, position, stop))
                    break
            cursor = position + 1
        return matches


def _platform_key(item):
    label = str(item.get('proposed_type') or '').rsplit('#', 1)[-1].rsplit('/', 1)[-1].rsplit(':', 1)[-1]
    name = str(item.get('text') or '').strip()
    normalized = canonical_name(name)
    if canonical_name(label) not in _PLATFORM_TYPES or not normalized or normalized in _GENERIC_PLATFORMS:
        return None
    return PLATFORM_ALIASES.get(normalized, normalized)


def bind_candidates(candidates, evidence, window, source_version):
    """Make source assertions from verified anchors and keep uncertain evidence out of adoption."""
    start, end = window
    bound, entities = [], {}
    duplicates = Counter(item['id'] for item in candidates if item['kind'] != 'exception')

    def make_id(item, location):
        payload = repr((source_version, item['id'], item['kind'], location)).encode()
        return 'discovery-context:' + hashlib.sha256(payload).hexdigest()

    def unresolved(item, reason):
        message = {
            'unlocated_window_entity': '实体提及无法在原文切片中确认',
            'unlocated_window_fact': '事实引文无法完整落到一个原文切片',
            'ambiguous_window_evidence': '事实的原文引文有多处或存在歧义',
            'unlocated_window_endpoint': '至少一个事实端点缺少可定位的原文提及',
        }.get(reason, '候选抽取异常')
        bound.append({**item, 'id': make_id(item, (start, end, reason)), 'kind': 'exception',
                      'source_kind': item.get('source_kind', item['kind']), 'reason_code': reason,
                      'reason': item.get('reason') or message})

    def anchored(item, quote, location):
        chunk_id, begin, stop = location
        return {**item, 'id': make_id(item, location), 'chunk_id': chunk_id, 'start_char': begin,
                'end_char': stop, 'evidence': quote, 'evidence_status': 'exact'}

    for item in candidates:
        if item['kind'] != 'entity':
            continue
        quote = item.get('evidence') or item.get('text')
        locations = evidence.locate(quote, start, end)
        if duplicates[item['id']] != 1 or not locations:
            unresolved(item, 'unlocated_window_entity')
            continue
        platform = _platform_key(item)
        if platform:
            # Keep one exact mention per retrieval slice, including repeated mentions in different slices.
            by_chunk = {}
            for location in locations:
                by_chunk.setdefault(location[0], location)
            locations = list(by_chunk.values())
        else:
            locations = locations[:1]
        rows = [anchored(item, quote, location) for location in locations]
        if platform:
            for row in rows:
                row['metadata'] = {**(row.get('metadata') or {}), 'document_platform_key': platform}
        entities[item['id']] = rows
        bound.extend(rows)

    for item in candidates:
        kind = item['kind']
        if kind == 'entity':
            continue
        if kind == 'exception':
            unresolved(item, item.get('reason_code', 'extraction_exception'))
            continue
        quote = item.get('attribute_evidence') or item.get('evidence')
        locations = evidence.locate(quote, start, end)
        if len(locations) != 1 or duplicates[item['id']] != 1:
            unresolved(item, 'unlocated_window_fact' if not locations else 'ambiguous_window_evidence')
            continue
        endpoints = ('subject_id', 'object_id') if kind == 'relation' else ('entity_id',)
        if any(item.get(key) not in entities for key in endpoints):
            unresolved(item, 'unlocated_window_endpoint')
            continue
        row = anchored(item, quote, locations[0])
        for key in endpoints:
            mentions = entities[item[key]]
            closest = min(mentions, key=lambda mention: (
                mention['chunk_id'] != row['chunk_id'], abs(mention['start_char'] - row['start_char'])))
            row[key] = closest['id']
        bound.append(row)
    return bound
