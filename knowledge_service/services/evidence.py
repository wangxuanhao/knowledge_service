"""Resolve formal facts and assertions to immutable source evidence."""

import hashlib

from ..core.time import normalize_time
from ..repository.scoped_reads import ScopedReads, business_scope_snapshot
from .chunking import verified_chunk_body
from .source_scope import document_effective_time_source


_WARNING_MESSAGES = {
    'document_version_missing': '断言固定的文档版本不存在。',
    'document_version_mismatch': '断言固定版本不是所声明的来源文档。',
    'chunk_history_missing': '断言所引用的片段没有历史记录。',
    'chunk_history_mismatch': '片段历史与断言固定的来源文档版本不匹配。',
    'chunk_history_ambiguous': '多个片段历史版本匹配断言来源，无法安全选择。',
    'chunk_bounds_invalid': '片段保存的字符范围无效或超出固定文档版本。',
    'chunk_text_mismatch': '片段文本与固定文档版本中的字符范围不一致。',
    'source_hash_unavailable': (
        '该历史断言未保存来源文档哈希，无法进行额外的哈希一致性校验；'
        '固定文档版本与历史切片仍可正常溯源。'),
    'source_hash_mismatch': '断言来源哈希与固定文档版本不一致。',
}


def _warning(code):
    return {'code': code, 'message': _WARNING_MESSAGES[code]}


def _unlocated(reason='source_unavailable'):
    return {
        'mode': 'unlocated', 'reason': reason,
        'start_char': None, 'end_char': None,
        'before': '', 'highlight': '', 'after': '',
    }


def _chunk_location():
    return {
        'mode': 'chunk', 'reason': 'highlight_not_unique',
        'start_char': None, 'end_char': None,
        'before': '', 'highlight': '', 'after': '',
    }


def _located(reason, chunk_text, chunk_start, local_start, local_end):
    return {
        'mode': 'exact',
        'reason': reason,
        'start_char': chunk_start + local_start,
        'end_char': chunk_start + local_end,
        'before': chunk_text[:local_start],
        'highlight': chunk_text[local_start:local_end],
        'after': chunk_text[local_end:],
    }


def _payload(assertion):
    payload = assertion.get('payload')
    return payload if isinstance(payload, dict) else {}


def _payload_metadata(assertion):
    metadata = _payload(assertion).get('metadata')
    return metadata if isinstance(metadata, dict) else {}


def _preferred_evidence(assertion):
    payload = _payload(assertion)
    metadata = _payload_metadata(assertion)
    if assertion['kind'] == 'attribute':
        return (payload.get('attribute_evidence') or metadata.get('attribute_evidence')
                or payload.get('evidence') or metadata.get('evidence'))
    return (payload.get('evidence') or metadata.get('evidence')
            or payload.get('text'))


def _new_resolution(assertion):
    return {
        'assertion': assertion,
        'document': None,
        'chunk': {
            'id': assertion.get('chunk_id'),
            'start_char': None, 'end_char': None, 'text': None,
        },
        'location': _unlocated(),
        'source_location': {'code': 'source_mapping_unavailable'},
        'integrity': {
            'complete': False,
            'source_hash_status': 'unavailable',
            'warnings': [],
        },
    }


def _source_location(repository, project_id, document, chunk):
    """Only follow identities pinned on the immutable document and chunk versions."""
    version_id = (document.get('metadata') or {}).get('source_document_version_id')
    chunk_version_id = chunk.get('version_id')
    if not version_id or not chunk_version_id:
        return {'code': 'source_mapping_unavailable'}
    from ..repository.source_store import SourceStore
    try:
        result = SourceStore(repository).locate(project_id, version_id, chunk_version_id=chunk_version_id)
        return {**result, 'precision': 'chunk'}
    except KeyError:
        return {'code': 'source_mapping_unavailable'}


class _AssertionEvidenceReads:
    """Share pinned source reads within a single project request."""

    def __init__(self, repository, project_id):
        self.repository = repository
        self.project_id = project_id
        self._documents = {}
        self._chunk_histories = {}
        self._document_hashes = {}

    def document(self, version_id):
        if version_id not in self._documents:
            try:
                self._documents[version_id] = self.repository.get_record_version(
                    self.project_id, version_id)
            except KeyError:
                self._documents[version_id] = None
        return self._documents[version_id]

    def chunk_history(self, chunk_id):
        if chunk_id not in self._chunk_histories:
            self._chunk_histories[chunk_id] = self.repository.history(self.project_id, chunk_id)
        return self._chunk_histories[chunk_id]

    def document_hash(self, document):
        version_id = document['version_id']
        if version_id not in self._document_hashes:
            self._document_hashes[version_id] = hashlib.sha256(
                document['text'].encode('utf-8')).hexdigest()
        return self._document_hashes[version_id]


def _clip_source_location(resolution):
    """Project verified assertion coordinates through the immutable chunk spans."""
    location = resolution['location']
    source = resolution['source_location']
    if location['mode'] != 'exact' or source.get('status') != 'available':
        return
    chunk_start = resolution['chunk']['start_char']
    # Source spans use retrieval coordinates, including any copied table header.
    prefix = len(resolution['chunk_version']['text']) - len(resolution['chunk']['text'])
    start = location['start_char'] - chunk_start + prefix
    end = location['end_char'] - chunk_start + prefix
    spans = []
    for span in source.get('spans', []):
        a, b = span.get('chunk_start_char'), span.get('chunk_end_char')
        block_start, block_end = span.get('block_start_char'), span.get('block_end_char')
        if not all(type(value) is int for value in (a, b, block_start, block_end)):
            continue
        left, right = max(start, a), min(end, b)
        if left >= right or b - a != block_end - block_start:
            continue
        spans.append({**span, 'chunk_start_char': left, 'chunk_end_char': right,
                      'block_start_char': block_start + left - a,
                      'block_end_char': block_start + right - a})
    if spans:
        from ..utils.source_locations import focus_source_location
        resolution['source_location']=focus_source_location({**source,'precision':'evidence'},spans=spans)
    else:
        resolution['source_location']={**source,'precision':'chunk'}


def _apply_hash_integrity(resolution, document, chunk_complete, reads):
    source_hash = resolution['assertion'].get('source_hash')
    integrity = resolution['integrity']
    if not isinstance(source_hash, str) or not source_hash:
        integrity['source_hash_status'] = 'unavailable'
        integrity['warnings'].append(_warning('source_hash_unavailable'))
        hash_complete = True
    elif reads.document_hash(document) != source_hash:
        integrity['source_hash_status'] = 'mismatched'
        integrity['warnings'].append(_warning('source_hash_mismatch'))
        hash_complete = False
    else:
        integrity['source_hash_status'] = 'matched'
        hash_complete = True
    integrity['complete'] = chunk_complete and hash_complete
    return hash_complete


def _select_chunk(reads, assertion, document, warnings):
    chunk_id = assertion.get('chunk_id')
    if not isinstance(chunk_id, str) or not chunk_id:
        warnings.append(_warning('chunk_history_missing'))
        return None
    history = reads.chunk_history(chunk_id)
    if not history:
        warnings.append(_warning('chunk_history_missing'))
        return None
    exact = [
        chunk for chunk in history
        if chunk.get('kind') == 'chunk'
        and chunk.get('source_id') == assertion.get('document_id')
        and isinstance(chunk.get('metadata'), dict)
        and chunk['metadata'].get('source_version_id') == document['version_id']]
    if len(exact) == 1:
        return exact[0]
    warnings.append(_warning(
        'chunk_history_ambiguous' if len(exact) > 1 else 'chunk_history_mismatch'))
    return None


def _resolve_assertion_evidence(reads, assertion):
    """Verify the immutable evidence span before fetching its source map."""
    resolution = _new_resolution(assertion)
    warnings = resolution['integrity']['warnings']
    document = reads.document(assertion.get('document_version_id'))
    if document is None:
        warnings.append(_warning('document_version_missing'))
        resolution['location'] = _unlocated('document_version_missing')
        return resolution
    if (document.get('kind') != 'document'
            or document.get('id') != assertion.get('document_id')):
        warnings.append(_warning('document_version_mismatch'))
        resolution['location'] = _unlocated('document_version_mismatch')
        return resolution
    resolution['document'] = document

    chunk = _select_chunk(reads, assertion, document, warnings)
    if chunk is None:
        resolution['location'] = _unlocated(warnings[-1]['code'])
        hash_complete = _apply_hash_integrity(resolution, document, False, reads)
        if not hash_complete:
            resolution['location'] = _unlocated('source_hash_mismatch')
        return resolution
    metadata = chunk.get('metadata')
    metadata = metadata if isinstance(metadata, dict) else {}
    start, end = metadata.get('start_char'), metadata.get('end_char')
    resolution['chunk'] = {
        'id': chunk['id'], 'start_char': start, 'end_char': end,
        'text': chunk.get('text'),
    }
    resolution['chunk_version'] = chunk
    if not (type(start) is int and type(end) is int
            and 0 <= start < end <= len(document['text'])):
        warnings.append(_warning('chunk_bounds_invalid'))
        resolution['location'] = _unlocated('chunk_bounds_invalid')
        hash_complete = _apply_hash_integrity(resolution, document, False, reads)
        if not hash_complete:
            resolution['location'] = _unlocated('source_hash_mismatch')
        return resolution
    body = verified_chunk_body(document['text'], chunk)
    if body is None:
        warnings.append(_warning('chunk_text_mismatch'))
        resolution['location'] = _unlocated('chunk_text_mismatch')
        hash_complete = _apply_hash_integrity(resolution, document, False, reads)
        if not hash_complete:
            resolution['location'] = _unlocated('source_hash_mismatch')
        return resolution
    if not _apply_hash_integrity(resolution, document, True, reads):
        resolution['location'] = _unlocated('source_hash_mismatch')
        return resolution

    resolution['chunk']['text'] = body
    quote = assertion.get('quote')
    assertion_start = assertion.get('start_char')
    assertion_end = assertion.get('end_char')
    coordinates_match = (
        isinstance(quote, str) and bool(quote)
        and type(assertion_start) is int and type(assertion_end) is int
        and start <= assertion_start < assertion_end <= end
        and document['text'][assertion_start:assertion_end] == quote)
    chunk_coordinates = (
        type(assertion_start) is int and type(assertion_end) is int
        and assertion_start == start and assertion_end == end)
    whole_slice_quote = isinstance(quote, str) and quote == body
    payload = _payload(assertion)
    evidence_status = (payload.get('evidence_status')
                       or _payload_metadata(assertion).get('evidence_status'))
    modern_whole_chunk = (
        coordinates_match and chunk_coordinates and whole_slice_quote
        and evidence_status == 'exact'
        and _preferred_evidence(assertion) == quote)
    unverified_chunk_anchor = chunk_coordinates and not modern_whole_chunk

    if coordinates_match and not unverified_chunk_anchor:
        resolution['location'] = _located(
            'stored_quote_verified', body, start,
            assertion_start - start, assertion_end - start)
    else:
        resolution['location'] = _chunk_location()
    return resolution


def _locate_assertion_source(reads, resolution):
    chunk = resolution.get('chunk_version')
    if chunk is not None:
        resolution['source_location'] = _source_location(
            reads.repository, reads.project_id, resolution['document'], chunk)
        _clip_source_location(resolution)


def _document_contract(resolution):
    assertion = resolution['assertion']
    document = resolution['document']
    if document is None:
        return {
            'id': assertion.get('document_id'),
            'version': None,
            'version_id': assertion.get('document_version_id'),
            'title': assertion.get('document_id'),
            'source_content': None,
        }
    metadata = document.get('metadata')
    metadata = metadata if isinstance(metadata, dict) else {}
    return {
        'id': document['id'], 'version': document['version'],
        'version_id': document['version_id'],
        'title': metadata.get('title') or metadata.get('source_file') or document['id'],
        'source_content': 'full_version',
    }


def _serialize_assertion_resolution(resolution):
    assertion = resolution['assertion']
    return {
        'assertion_id': assertion['id'],
        'assertion_status': assertion['status'],
        'candidate_kind': assertion['kind'],
        'document': _document_contract(resolution),
        'chunk': dict(resolution['chunk']),
        'location': dict(resolution['location']),
        'source_location': dict(resolution['source_location']),
        'integrity': {
            **resolution['integrity'],
            'warnings': [dict(warning) for warning in resolution['integrity']['warnings']],
        },
    }


def resolve_assertion_evidence(repository, project_id, assertion_id):
    """Return immutable, project-isolated evidence for one assertion."""
    assertion = repository.get_assertion(project_id, assertion_id)
    reads = _AssertionEvidenceReads(repository, project_id)
    resolution = _resolve_assertion_evidence(reads, assertion)
    _locate_assertion_source(reads, resolution)
    return _serialize_assertion_resolution(resolution)


def frozen_assertion_source(repository, project_id, assertion_id, *, quote_limit=800):
    """Only freeze source spans verified against an immutable document version."""
    assertion = repository.get_assertion(project_id, assertion_id)
    reads = _AssertionEvidenceReads(repository, project_id)
    resolution = _resolve_assertion_evidence(reads, assertion)
    if not resolution['integrity']['complete']:
        return None
    _locate_assertion_source(reads, resolution)
    document, chunk, location = (resolution[key] for key in ('document', 'chunk', 'location'))
    if location['mode'] == 'exact':
        start, end = location['start_char'], location['end_char']
    else:
        start, end = chunk['start_char'], chunk['end_char']
    end = min(end, start + quote_limit)
    return {
        'assertion_id': assertion_id,
        'document_id': document['id'],
        'document_version_id': document['version_id'],
        'source_version_id': (document.get('metadata') or {}).get('source_document_version_id'),
        'source_location': resolution['source_location'],
        'chunk_id': chunk['id'],
        'chunk_version_id': resolution['chunk_version']['version_id'],
        'title': str(_document_contract(resolution)['title'])[:240],
        'quote': document['text'][start:end], 'start_char': start, 'end_char': end,
        'precision': location['mode'],
    }


def _serialize_formal_document(resolution):
    public = _serialize_assertion_resolution(resolution)
    document = resolution['document']
    location = resolution['location']
    text = document['text'] if document is not None else ''
    start, end = location['start_char'], location['end_char']
    if location['mode'] == 'exact':
        before, highlight, after = text[:start], text[start:end], text[end:]
    elif location['mode'] == 'chunk':
        before, highlight, after = text, '', ''
    else:
        before = highlight = after = ''
    reasons = {
        'exact': '按断言保存并核验的原文字符范围定位。',
        'chunk': '片段已核验，断言未保存可核验的原文字符范围。',
        'unlocated': '固定来源无法完整核验，未提供推测定位。',
    }
    metadata = document.get('metadata', {}) if document else {}
    return {
        'id': public['document']['id'],
        'version': public['document']['version'],
        'version_id': public['document']['version_id'],
        'assertion_id': public['assertion_id'],
        'assertion_status': public['assertion_status'],
        'title': public['document']['title'],
        'source_content': public['document']['source_content'],
        'mode': location['mode'], 'reason': reasons[location['mode']],
        'start_char': start, 'end_char': end,
        'before': before, 'highlight': highlight, 'after': after,
        'preview': (text[max(0, (start or 0) - 100):min(len(text), (start or 0) + 500)]
                    if document is not None else ''),
        'chunk': public['chunk'], 'integrity': public['integrity'],
        'source_location': public['source_location'],
        **{key: metadata[key] for key in ('material_category', 'regulatory_type', 'regulatory_issuer')
           if metadata.get(key)},
    }


def _resolution_score(resolution):
    location_rank = {
        'unlocated': 0, 'chunk': 1, 'exact': 2,
    }
    return (
        int(resolution['integrity']['complete']),
        location_rank[resolution['location']['mode']],
    )


def _legacy_effective_time_source(reads, record, known_at):
    metadata = record.get('metadata') or {}
    if ('effective_time_source' in metadata or not record.get('valid_from')
            or not (metadata.get('discovery_candidate_id') or metadata.get('discovery_candidate_ids'))):
        return None
    repository, project_id = reads.repository, reads.project_id
    cutoff = normalize_time(known_at)
    mappings = repository.list_record_version_assertions(project_id, record_version_id=record['version_id'])
    assertion_ids = {item['assertion_id'] for item in mappings
                     if cutoff is None or normalize_time(item['created_at']) <= cutoff}
    if not assertion_ids:
        return None
    assertions = repository.get_assertions(project_id, assertion_ids)
    if assertions.keys() != assertion_ids:
        return None
    sources = set()
    for assertion in assertions.values():
        version_id = assertion.get('document_version_id')
        if not version_id:
            return None
        document = reads.document(version_id)
        if (document is None or document['kind'] != 'document'
                or document['id'] != assertion.get('document_id')):
            return None
        source = document_effective_time_source(record, document)
        if source is None:
            return None
        sources.add(source)
    return sources.pop() if len(sources) == 1 else None


def evidence(service, project_id, record_id, scope):
    repo = service.repository
    if scope.get('source_material'):
        with repo.independent_read_view() as reader, business_scope_snapshot(reader, scope):
            return _record_evidence(reader, project_id, record_id, scope)
    return _record_evidence(repo, project_id, record_id, scope)


def _record_evidence(repo, project_id, record_id, scope):
    scoped_reads = ScopedReads(repo)
    rows = scoped_reads.by_ids(project_id, scope, [record_id])
    row = next((record for record in rows if record['id'] == record_id), None)
    if row is None:
        raise KeyError(record_id)
    if scope.get('source_material'):
        decisions = scoped_reads.material_assertion_decisions(project_id, scope, row)
        if not decisions and row['kind'] == 'entity':
            from ..repository.material_contexts import MaterialContexts
            proof = MaterialContexts(repo).representatives(project_id, scope, ['entity'],
                                                           [row['version_id']]).get(row['version_id'])
            if proof and proof['support_fact_id']:
                event = next((item for item in repo.list_assertion_events(project_id, proof['assertion_id'])
                              if item['id'] == proof['id']), None)
                if event:
                    decisions[proof['assertion_id']] = {
                        'decision_version': event['decision_version'], 'decision_reason': event['reason'],
                        'actor': event['actor'], 'decided_at': event['created_at'],
                        'canonical_record_id': proof['support_fact_id'],
                        'support_fact_version_id': proof['support_fact_version_id']}
        records = repo.get_assertions(project_id, list(decisions)) if decisions else {}
        assertions = [{**records[key], 'canonical_record_id': record_id, **decision, 'status': 'accepted'}
                      for key, decision in decisions.items() if key in records]
    else:
        assertions = repo.list_assertions(project_id, canonical_record_id=record_id)
    reads = _AssertionEvidenceReads(repo, project_id)
    documents = []
    if assertions:
        selected = []
        version_indexes = {}
        for assertion in assertions:
            resolution = _resolve_assertion_evidence(reads, assertion)
            document = resolution['document']
            if document is None:
                selected.append(resolution)
                continue
            version_id = document['version_id']
            index = version_indexes.get(version_id)
            if index is None:
                version_indexes[version_id] = len(selected)
                selected.append(resolution)
            elif _resolution_score(resolution) > _resolution_score(selected[index]):
                selected[index] = resolution
        ranked = sorted(selected, key=_resolution_score, reverse=True)
        for resolution in ranked[:20]:
            _locate_assertion_source(reads, resolution)
            documents.append(_serialize_formal_document(resolution))
    counts = {
        status: sum(item['status'] == status for item in assertions)
        for status in ('accepted', 'pending', 'contradicting', 'rejected', 'superseded')}
    return {
        'record_id': record_id, 'record_version': row['version'],
        'record_version_id': row['version_id'],
        'effective_time_source': _legacy_effective_time_source(
            reads, row, scope.get('known_at')),
        'documents': documents,
        'assertions': [
            {key: value for key, value in item.items() if key != 'payload'}
            for item in assertions],
        'support_counts': counts,
        'message': '' if documents else (
            '当前筛选下没有可定位的直接来源，关联关系可能有自己的证据。'
            if scope.get('source_material') else '这条知识没有保存可解析的来源断言，无法定位来源文档。'),
    }
