from types import SimpleNamespace

import pytest

from knowledge_service.integrations.markdown_parser import parse_markdown
from knowledge_service.services.chunking import split_source_blocks
from knowledge_service.services.discovery_context import EvidenceIndex, bind_candidates
from knowledge_service.services.evidence import _clip_source_location, _resolve_assertion_evidence


@pytest.fixture
def table():
    markdown = '| 类目 | 要求 |\n| --- | --- |\n' + ''.join(
        f'| 品类{i:02} | 需提供资质{i:02} |\n' for i in range(20))
    parsed = parse_markdown(markdown, 'source')
    rows, text = split_source_blocks(
        parsed['blocks'], dict(chunk_size=100, chunk_overlap=0, chunk_strategy='fixed'),
        return_text=True)
    assert len(rows) > 1
    for i, row in enumerate(rows):
        assert row['metadata']['repeated_header']
        row.update(id=str(i), kind='chunk', source_id='doc')
        row['metadata'].update(start_char=row['start_char'], end_char=row['end_char'],
                               source_version_id='v1')
    return text, rows


def test_only_original_table_rows_can_anchor_relations(table):
    text, rows = table
    index = EvidenceIndex(text, rows)
    quote = '品类19 | 需提供资质19'
    assert not index.locate('类目 | 要求', 0, len(text))
    candidates = [dict(kind='entity', id='a', text='品类19'),
                  dict(kind='entity', id='b', text='资质19'),
                  dict(kind='relation', id='r', subject_id='a', object_id='b', evidence=quote),
                  dict(kind='relation', id='s', subject_id='a', object_id='b', evidence='需提供')]
    a, b, relation, ambiguous = bind_candidates(candidates, index, (0, len(text)), 'v1')
    assert relation['kind'] == 'relation'
    assert (relation['subject_id'], relation['object_id']) == (a['id'], b['id'])
    assert relation['chunk_id'] == rows[-1]['id']
    assert text[relation['start_char']:relation['end_char']] == quote
    assert ambiguous['reason_code'] == 'ambiguous_window_evidence'


def resolve(text, row, quote):
    reads = SimpleNamespace(
        document=lambda _: dict(kind='document', id='doc', version_id='v1', text=text),
        chunk_history=lambda _: [row])
    start = text.index(quote)
    return _resolve_assertion_evidence(reads, dict(
        document_id='doc', document_version_id='v1', chunk_id=row['id'], kind='relation',
        quote=quote, start_char=start, end_char=start + len(quote),
        payload=dict(evidence=quote, evidence_status='exact')))


def test_highlight_and_block_mapping_use_distinct_table_offsets(table):
    text, rows = table
    row = rows[-1]
    body = text[row['start_char']:row['end_char']]
    for quote in ('资质19', body):
        result = resolve(text, row, quote)
        assert result['integrity']['complete']
        assert result['chunk']['text'] == body
        assert result['location']['highlight'] == quote
        result['source_location'] = dict(status='available', spans=row['source_spans'])
        _clip_source_location(result)
        span, = result['source_location']['spans']
        assert row['text'][span['chunk_start_char']:span['chunk_end_char']] == quote
        assert text[span['block_start_char']:span['block_end_char']] == quote


@pytest.mark.parametrize('change', ['unmarked', 'body', 'prefix', 'source', 'extra_line'])
def test_invalid_table_chunks_remain_untrusted(table, change):
    text, rows = table
    row = rows[-1]
    if change == 'unmarked':
        row['metadata'].pop('repeated_header')
    elif change == 'body':
        row['text'] += '!'
    elif change == 'prefix':
        row['text'] = row['text'].replace('类目', '伪造')
    elif change == 'source':
        row['metadata']['source_kind'] = 'mixed'
    else:
        row['text'] = '多余\n' + row['text']
    assert not EvidenceIndex(text, [row]).ranges
    assert resolve(text, row, '资质19')['location']['reason'] == 'chunk_text_mismatch'
