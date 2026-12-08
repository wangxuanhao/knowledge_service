from knowledge_service.services.discovery_context import (
    EvidenceIndex, RegulatoryReferences, adaptive_windows, bind_candidates, plan_windows, window_budget,
)


def test_model_token_budget_sizes_chinese_windows_independently_of_utf8_bytes():
    from knowledge_service.services.discovery_context import plan_token_windows

    source = '平台规则' * 6000
    counted = []

    def count_tokens(value):
        counted.append(len(value))
        return len(value) // 2

    assert plan_token_windows(source, [], 18000, count_tokens) == [(0, len(source))]
    assert len(source.encode()) > 18000 and counted == [len(source)]


def chunks(text, ranges):
    return [{'id': f'chunk-{index}', 'text': text[start:end],
             'metadata': {'start_char': start, 'end_char': end}}
            for index, (start, end) in enumerate(ranges)]


def test_whole_document_and_budgeted_windows_keep_retrieval_ranges():
    text = '第一条规定。\n第二条规定。\n第三条规定。'
    first, second = text.index('第二条'), text.index('第三条')
    retrieval = chunks(text, [(0, first), (first, second), (second, len(text))])
    assert plan_windows(text, retrieval, 100) == [(0, len(text))]
    planned = plan_windows(text, retrieval, 25)
    assert planned == [(0, first), (first, second), (second, len(text))]
    assert all(len(text[start:end].encode()) <= 25 for start, end in planned)
    assert len(retrieval) == 3


def test_window_budget_uses_eighty_percent_of_available_input_and_default_cap():
    assert window_budget(96_000) == 18_000
    assert window_budget(96_000, 100_000) == 76_800
    assert window_budget(10_000) == 8_000
    assert window_budget(None) == 18_000
    assert window_budget(None, 50_000) == 18_000
    assert window_budget(None, 12_000) == 12_000


def test_context_limit_retries_at_eighty_percent_without_dropping_the_tail():
    text = '甲' * 1_000
    calls = []

    def extract(start, end, ordinal, root, total, can_split, tail):
        calls.append((end - start, ordinal))
        return None if end - start > 700 else []

    result = list(adaptive_windows(text, [(0, len(text))], extract))
    assert [size for size, ordinal in calls] == [1000, 800, 640, 160, 200]
    assert len({ordinal for size, ordinal in calls}) == len(calls)
    assert ''.join(text[start:end] for (start, end), _ in result) == text


def test_evidence_index_uses_original_offsets_and_requires_full_coverage():
    text = '快手说明\n快手提供服务\n例外说明'
    second, third = text.index('快手提供'), text.index('例外')
    index = EvidenceIndex(text, chunks(text, [(0, second), (second, third), (third, len(text))]))
    assert index.locate('快手提供服务', 0, len(text)) == [('chunk-1', second, third - 1)]
    assert index.locate('快手', 0, len(text)) == [('chunk-0', 0, 2), ('chunk-1', second, second + 2)]
    assert index.locate('服务\n例外', 0, len(text)) == []
    assert index.locate('快手', second, third) == [('chunk-1', second, second + 2)]


def test_regulatory_context_only_includes_complete_unambiguous_referenced_articles():
    paragraphs = ['第一条 适用范围。\n', '第二条 依照本办法第一条和本办法第三条办理。\n', '第三条 例外。']
    text = ''.join(paragraphs)
    first, second = len(paragraphs[0]), len(paragraphs[0]) + len(paragraphs[1])
    rows = chunks(text, [(0, first), (first, second), (second, len(text))])
    for row, label in zip(rows, ('第一条', '第二条', '第三条')):
        row['metadata']['article_number'] = label
    refs = RegulatoryReferences(text, rows)
    assert refs.outside((first, second), 200) == [paragraphs[0], paragraphs[2]]
    assert refs.outside((0, len(text)), 200) == []
    assert refs.outside((first, second), 3) == []


def test_evidence_crossing_two_retrieval_slices_is_not_an_adoptable_fact():
    text = '平台提供服务\n例外说明'
    boundary = text.index('例外')
    evidence = EvidenceIndex(text, chunks(text, [(0, boundary), (boundary, len(text))]))
    candidates = [
        {'id': 'subject', 'kind': 'entity', 'text': '平台', 'proposed_type': '平台'},
        {'id': 'fact', 'kind': 'attribute', 'entity_id': 'subject', 'evidence': '服务\n例外'},
    ]
    entity, fact = bind_candidates(candidates, evidence, (0, len(text)), 'frozen')
    assert entity['chunk_id'] == 'chunk-0'
    assert fact['kind'] == 'exception' and fact['reason_code'] == 'unlocated_window_fact'
