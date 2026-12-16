from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from knowledge_service.integrations.milvus_search_batch import MilvusSearchBatch
from knowledge_service.repository.core import Repository
from knowledge_service.repository.scoped_reads import _filter_sql, ScopedReads
from knowledge_service.services.regulatory_sync import RegulatorySync
from knowledge_service.services.retrieval import RetrievalEngine


def test_source_in_reads_json_once_and_preserves_typed_equality(tmp_path):
    db = Repository(tmp_path / 'reg-source-array')._db
    values = [f"law-{i}" for i in range(370)] + [None, 4, 'law-2', "a'b"]
    sql, params = _filter_sql({'field': 'source_id', 'op': 'in', 'value': values}, 'r')
    assert 'ANY' in sql and sql.count('payload') == len(params) == 1
    result = db.execute(f"""SELECT name FROM (VALUES
        ('missing','{{}}'), ('null','{{"source_id":null}}'), ('number','{{"source_id":4}}'),
        ('string','{{"source_id":"4"}}'), ('match','{{"source_id":"law-369"}}'),
        ('other','{{"source_id":"other"}}')) r(name,payload) WHERE {sql} ORDER BY name""",params)
    assert [x['name'] for x in result.fetchall()] == ['match', 'null', 'number']
    assert _filter_sql({'field': 'source_id', 'op': 'in', 'value': []}, 'r') == ('FALSE', [])


@pytest.mark.parametrize('broken_encoder', [False, True])
def test_only_unresolved_controls_use_batched_semantics(monkeypatch, broken_encoder):
    from knowledge_service.services import regulatory_comparison as comparison
    monkeypatch.setattr(comparison, 'controls', lambda text: text != '无要求')
    monkeypatch.setattr(comparison, 'match_basis', lambda law, rule: int(rule['id'] == 'valid'))
    calls, encoded = [], []

    def chunk(key, text, category):
        return dict(id=key, version_id=key, source_id=key, kind='chunk', text=text,
                    metadata={'material_category': category})

    def search(project, request, **opts):
        q, mode = request['query'], request['retrieval_mode']
        calls.append((mode, q))
        if mode == 'semantic':
            assert opts['query_embedding'] == (None if broken_encoder else ('model', [len(q)]))
            return {'hits': [chunk('valid', q, 'platform_rule')]}
        return {'hits': [chunk('valid' if q == '成功' else 'rejected', q, 'platform_rule')]}

    def encode(texts):
        encoded.append(texts)
        if broken_encoder:
            raise RuntimeError('batch failed')
        return [[len(q)] for q in texts]

    encoder = SimpleNamespace(encode=encode, semantic=True, identity='model')
    sync = RegulatorySync(SimpleNamespace(repository=SimpleNamespace(_db=None), search=search,
                                           embedding_for=lambda *a, **kw: encoder))
    anchors = [chunk(str(i), text, 'regulatory')
               for i, text in enumerate(['成功', '待补', '无要求', '待补', '另一条'])]
    batch = [{'side': 'regulation'} for _ in anchors]
    with ThreadPoolExecutor(4) as pool:
        pairs, checked, error = sync._match_batch('p', batch, anchors, [], 12, pool, Counter())
    assert error is None and checked == 5
    assert [law['id'] for law, _, _ in pairs] == ['0', '1', '3', '4']
    assert encoded == [['待补', '另一条']]
    assert sorted(q for mode, q in calls if mode == 'semantic') == ['另一条', '待补', '待补']
    assert all(q != '无要求' for _, q in calls)


def test_combined_chunk_reads_are_scoped_and_keep_per_query_ranking(monkeypatch):
    calls = []
    barrier = Barrier(3)
    batch = MilvusSearchBatch(max_queries=3, read_wait_seconds=.2)

    def read(self, project, scope, ids, *, kinds):
        calls.append((scope['_platform_match'], set(ids)))
        return [dict(id=i, kind='chunk', version_id=i) for i in sorted(ids)]

    monkeypatch.setattr(ScopedReads, 'by_ids', read)
    def search(project, query, **kw):
        barrier.wait(timeout=4)
        return [dict(record_id=k, version_id=k, score=i) for i, k in enumerate(query)]

    engine = RetrievalEngine(SimpleNamespace(), None, SimpleNamespace(search=search))
    def run(query, platform):
        with batch.activate():
            hits, _, _ = engine._rank_current('p', query, 'keyword', ['chunk'], 2, {}, {},
                                              platform, {'index_version': 2}, None, None)
            return [x['id'] for x in hits]

    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(run, ['ba', 'cb', 'aa'], ['all_only', 'all_only', 'unknown_only']))
    assert results == [['b', 'a'], ['c', 'b'], ['a']]
    assert sorted(calls) == [('all_only', {'a', 'b', 'c'}), ('unknown_only', {'a'})]


def test_semantic_failure_stops_at_first_unfinished_fragment(monkeypatch):
    from knowledge_service.services import regulatory_comparison as comparison
    monkeypatch.setattr(comparison, 'controls', lambda text: True)
    monkeypatch.setattr(comparison, 'match_basis', lambda law, rule: 1)
    rule = dict(id='r', version_id='v', source_id='rule', kind='chunk', metadata={'material_category': 'platform_rule'})

    def search(project, request, **opts):
        mode, q = request['retrieval_mode'], request['query']
        if mode == 'semantic' and q == '失败':
            return {'complete': False, 'hits': []}
        return {'hits': [rule] if mode == 'semantic' or q == '已匹配' else []}

    service = SimpleNamespace(repository=SimpleNamespace(_db=None), search=search,
                              embedding_for=lambda *a, **kw: None)
    anchors = [dict(source_id=str(i), text=q, metadata={'material_category': 'regulatory'})
               for i, q in enumerate(['需语义', '已匹配', '失败', '已匹配'])]
    with ThreadPoolExecutor(4) as pool:
        pairs, checked, error = RegulatorySync(service)._match_batch(
            'p', [{'side': 'regulation'}] * 4, anchors, [], 1, pool, Counter())
    assert isinstance(error, RuntimeError) and checked == 2
    assert [law['source_id'] for law, _, _ in pairs] == ['0', '1']


def test_same_query_is_shared_only_in_one_compatible_native_batch():
    class Store:
        _client = SimpleNamespace(search=None)
        calls = []

        def _search_rpc(self, fn, **options):
            self.calls.append(options['data'])
            return [[text] for text in options['data']]

    store = Store()
    batch = MilvusSearchBatch(max_queries=3, wait_seconds=.5)
    def run(q):
        return batch.search(store, dict(anns_field='sparse', data=[q], filter='same'))
    with ThreadPoolExecutor(3) as pool:
        assert list(pool.map(run, ['甲', '乙', '甲'])) == [[['甲']], [['乙']], [['甲']]]
    assert len(store.calls) == 1 and sorted(store.calls[0]) == sorted(['甲', '乙'])
    assert run('甲') == [['甲']] and len(store.calls) == 2


def test_read_failure_releases_all_waiters_and_does_not_cache():
    batch = MilvusSearchBatch(max_queries=2, read_wait_seconds=.3)
    def fail(ids):
        raise RuntimeError('PG read failed')
    with ThreadPoolExecutor(2) as pool:
        waits = [pool.submit(batch.read_rows, 'scope', [key], fail) for key in ('a', 'b')]
        for future in waits:
            with pytest.raises(RuntimeError, match='PG read failed'):
                future.result(timeout=2)
    assert batch.read_rows('scope', ['a'], lambda ids: [dict(id='a')]) == [dict(id='a')]
