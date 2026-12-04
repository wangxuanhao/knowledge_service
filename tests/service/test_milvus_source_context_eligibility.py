"""Exercise the scope that reaches Milvus before native ranking."""
import re
from unittest.mock import Mock

import pytest

from knowledge_service.domain.search_filter_catalog import default_catalog
from knowledge_service.integrations.milvus_store import MilvusStore


def _row(record_id, version_id, context_id, context_version, **overrides):
    return {'record_id': record_id, 'version_id': version_id, 'support_context_id': context_id,
            'support_context_version': context_version, 'kind': 'chunk',
            'project_id': 'p', 'index_version': 2, **overrides}


class _NativeRanking:
    def __init__(self, rows, *, dense_rows=None):
        self.rows = rows
        self.dense_rows = rows if dense_rows is None else dense_rows
        self.calls = []

    def search(self, *, filter, filter_params, anns_field, limit, output_fields, **options):
        self.calls.append((anns_field, filter, filter_params))
        expression = re.sub(r'\{(\w+)\}', r'params["\1"]', filter)
        ranked_rows = self.dense_rows if anns_field == 'embedding' else self.rows
        rows = (row for row in ranked_rows if eval(expression, {'__builtins__': {}},
                                                  {'params': filter_params, **row}))
        grouped = {}
        for row in rows:
            grouped.setdefault(row['record_id'], row)
        return [[{'id': row['record_id'], 'distance': 0.9,
                  'entity': {field: row.get(field) for field in output_fields}}
                 for row in list(grouped.values())[:limit]]]


@pytest.mark.parametrize(('mode', 'strategy', 'channels'), [
    ('keyword', 'fusion', ['sparse']),
    ('semantic', 'fusion', ['embedding']),
    ('hybrid', 'fusion', ['embedding', 'sparse']),
    ('hybrid', 'keyword_rerank', ['sparse', 'embedding']),
])
def test_source_context_tuples_filter_each_native_ranking_before_top_k(mode, strategy, channels):
    context_id = 'support" or project_id != "p'
    rows = [
        _row('candidate', 'v1', context_id, 2),  # wrong context version
        _row('candidate', 'v1', 's2', 2),        # complete context for another record version
        _row('candidate', 'v1', None, None),      # legacy row without context
        _row('excluded', 'v2', 's2', 2),       # excluded by the simultaneous version filter
        _row('other-project', 'v1', context_id, 1, project_id='other'),
        _row('other-generation', 'v1', context_id, 1, index_version=1),
        _row('candidate', 'v1', context_id, 1),
    ]
    native = _NativeRanking(rows)
    store = MilvusStore(dim=2)
    store._client = native
    store._load_if_needed = Mock()

    hits = store.search('p', 'text', retrieval_mode=mode, query_vector=[1., 0.],
        k=1, scope={'hybrid_strategy': strategy}, index_version=2, catalog=default_catalog(),
        kinds=['chunk'], eligible_version_ids=['v1'],
        eligible_source_contexts=[('v1', context_id, 1), ('v2', 's2', 2), ('v3', 's2', 2),
                                  ('v4', context_id, 2), ('v3', 's2', 2)])

    assert [(hit['version_id'], hit['support_context_id'], hit['support_context_version'])
            for hit in hits] == [('v1', context_id, 1)]
    assert [channel for channel, _, _ in native.calls] == channels
    for channel, expression, params in native.calls:
        assert context_id not in expression
        assert context_id in params.values()
        if (strategy, channel) != ('keyword_rerank', 'embedding'):
            assert ['v2', 'v3'] in params.values()


def test_keyword_rerank_only_scores_contexts_that_matched_lexically():
    lexical_match = _row('candidate', 'v1', 'lexical', 1)
    dense_match = _row('candidate', 'v1', 'dense', 2)
    native = _NativeRanking([lexical_match, dense_match], dense_rows=[dense_match, lexical_match])
    store = MilvusStore(dim=2)
    store._client = native
    store._load_if_needed = Mock()

    hits = store.search('p', 'text', retrieval_mode='hybrid', query_vector=[1., 0.],
        scope={'hybrid_strategy': 'keyword_rerank'}, index_version=2, catalog=default_catalog(),
        eligible_source_contexts=[('v1', 'lexical', 1), ('v1', 'dense', 2)])

    assert [hit['support_context_id'] for hit in hits] == ['lexical']
    assert hits[0]['match_channels'] == ['keyword', 'semantic']


def test_empty_source_context_eligibility_skips_milvus_entirely():
    store = MilvusStore()
    store._client = Mock()
    assert store.search('p', 'text', retrieval_mode='hybrid', index_version=2,
                        catalog=default_catalog(), eligible_source_contexts=[]) == []
    assert not store._client.mock_calls


@pytest.mark.parametrize('contexts', [
    'v1', [('v1', 'support')], [('v1', None, 1)], [('', 'support', 1)],
    [('中' * 267, 'support', 1)], [('v1', '中' * 267, 1)],
    [('v1', 'support', True)], [('v1', 'support', 0)], [('v1', 'support', 2**63)],
    [('v1', 'support', 1)] * 1001,
])
def test_source_context_eligibility_rejects_invalid_or_unbounded_tuples(contexts):
    store = MilvusStore()
    store._client = Mock()
    with pytest.raises(ValueError):
        store.search('p', 'text', retrieval_mode='keyword', index_version=2,
                     catalog=default_catalog(), eligible_source_contexts=contexts)
    assert not store._client.mock_calls


def test_source_context_eligibility_keeps_maximal_batch_balanced():
    contexts = [('v1', f'support{i}', i + 1) for i in range(1000)]
    native = _NativeRanking([_row('candidate', 'v1', 'support999', 1000)])
    store = MilvusStore()
    store._client = native
    store._load_if_needed = Mock()

    assert len(store.search('p', 'text', retrieval_mode='keyword', index_version=2,
                            catalog=default_catalog(), eligible_source_contexts=contexts)) == 1
    _, expression, _ = native.calls[0]
    depth = max_depth = 0
    for char in expression:
        if char == '(':
            depth += 1
            max_depth = max(max_depth, depth)
        elif char == ')':
            depth -= 1
    assert depth == 0
    assert max_depth <= 12
