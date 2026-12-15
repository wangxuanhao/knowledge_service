from types import SimpleNamespace
import pytest
from knowledge_service.repository import Repository
from knowledge_service.repository.scoped_reads import ScopedReads
from knowledge_service.services.service import KnowledgeService
from knowledge_service.services.explorer import Explorer
from knowledge_service.domain.search_filter_catalog import FilterCatalog


def setup(tmp_path, monkeypatch):
    repo=Repository(tmp_path/'semantic');p=repo.create_project('semantic')['id']
    rows={}
    for id,status in [('a','completed'),('b','failed'),('c','processing')]:
        rows[id]=repo.put_record(p,{'id':id,'kind':'document','text':'FULL BODY'*1000,
            'metadata':{'title':'Title '+id,'status':status,'region':'east' if id!='c' else 'west'}})
    for id,source,score in [('a1','a',.8),('a2','a',.9),('b1','b',.7),('c1','c',.99),('orphan','missing',1)]:
        row=repo.put_record(p,{'id':id,'kind':'chunk','source_id':source,'text':'<script>'+id*200,
            'metadata':{}})
        rows[id]={**row,'score':score}
    encoder=SimpleNamespace(identity='semantic-test',semantic=True,encode=lambda texts:[[1.,0.] for _ in texts])
    service=KnowledgeService(repo,encoder)
    index={'index_version':7,'catalog':FilterCatalog(1,()).to_dict(),'embedding_model':encoder.identity,'dim':2,'watermark':1}
    monkeypatch.setattr(type(repo.projections),'search_index',lambda *args, **kwargs:index)
    monkeypatch.setattr(type(repo.projections),'search_index_is_current',lambda *args:True)
    calls=[]
    def search(project,query,**kwargs):
        calls.append(kwargs)
        eligible=kwargs.get('eligible_version_ids',[])
        return [{'record_id':r['id'],'version_id':r['version_id'],'score':r['score']}
                for r in sorted([r for r in rows.values() if 'score' in r],key=lambda r:-r['score'])
                if r['version_id'] in eligible][:kwargs['k']]
    service.milvus_store=SimpleNamespace(available=True,search=search)
    return repo,p,rows,Explorer(service),calls


def test_parent_scope_is_applied_before_chunk_ranking_and_summary_is_bounded(tmp_path, monkeypatch):
    import base64
    import hashlib
    import json

    from knowledge_service.repository.page_reads import PageReads
    from knowledge_service.repository.pg_engine import SqliteishConnection
    from knowledge_service.utils.filters import encode_filter_json

    repo,p,rows,explorer,calls=setup(tmp_path, monkeypatch)
    run = repo.create_ingest_run(p, 'a', rows['a']['version_id'])
    repo.update_ingest_run(p, run['id'], run['version'], status='interrupted')
    interrupted = repo.put_record(p, {'id': 'unfinished', 'kind': 'chunk', 'source_id': 'a',
        'text': 'unfinished', 'metadata': {'run_id': run['id']}})
    rows['unfinished'] = {**interrupted, 'score': 1.0}
    scope={'filters':{'field':'metadata.region','op':'eq','value':'east'}}
    full_chunk_reads, summary_reads, chunk_text_reads = [], [], []
    original_by_ids = ScopedReads.by_ids
    original_summaries = PageReads.source_summaries
    original_execute = SqliteishConnection.execute

    def by_ids(reader, project, selected, ids, **kwargs):
        if kwargs.get('kinds') == ['chunk']:
            full_chunk_reads.extend(ids)
        return original_by_ids(reader, project, selected, ids, **kwargs)

    def summaries(reader, project, selected, ids, **kwargs):
        if not kwargs.get('headers_only'):
            summary_reads.extend(ids)
        return original_summaries(reader, project, selected, ids, **kwargs)

    def execute(database, statement, params=(), **kwargs):
        if ' AS chunk_text' in statement:
            chunk_text_reads.extend(params[-1])
        return original_execute(database, statement, params, **kwargs)

    monkeypatch.setattr(ScopedReads, 'by_ids', by_ids)
    monkeypatch.setattr(PageReads, 'source_summaries', summaries)
    monkeypatch.setattr(SqliteishConnection, 'execute', execute)
    result=explorer.sources(p,scope,query='meaning',retrieval_mode='semantic',limit=1)
    assert [d['id'] for d in result['documents']]==['a']
    assert result['documents'][0]['match']['chunk_id']=='a2'
    assert len(result['documents'][0]['match']['text'])<=280
    assert 'text' not in result['documents'][0]
    assert result['counts']=={'all':2,'ready':1,'failed':1,'processing':0}
    assert result['total']==2 and result['matched_chunk_count']==3
    assert result['total_is_exact'] is False and result['result_limit']==100 and result['complete']
    assert all(call['kinds']==['chunk'] and '_source_document_scope' not in call['scope'] for call in calls)
    assert all('text' not in call['lexical_outputs'] for call in calls)
    assert set(calls[0]['eligible_version_ids'])=={rows[x]['version_id'] for x in ('a1','a2','b1')}
    assert not full_chunk_reads
    assert summary_reads == ['a']
    assert chunk_text_reads == [rows['a2']['version_id']]
    second=explorer.sources(p,scope,query='meaning',retrieval_mode='semantic',limit=1,cursor=result['next_cursor'])
    assert second['documents'][0]['id']=='b'
    legacy_identity=[p,scope,'meaning','semantic',repo.projections.search_index(), 'all',
        [(d['id'],d['version_id'],d['match']) for d in result['documents']+second['documents']],
        [(id,rows[id]['version_id'],rows[id]['score']) for id in ('a2','a1','b1')]]
    legacy_fingerprint=hashlib.sha256(encode_filter_json(legacy_identity).encode()).hexdigest()
    legacy_cursor=base64.urlsafe_b64encode(json.dumps({'fingerprint':legacy_fingerprint,'offset':1}).encode()).decode()
    assert explorer.sources(p,scope,query='meaning',retrieval_mode='semantic',limit=1,
        cursor=legacy_cursor)['documents']==second['documents']
    failed=explorer.sources(p,scope,query='meaning',retrieval_mode='semantic',state='failed')
    assert failed['total']==1 and failed['counts']['all']==2
    with pytest.raises(ValueError,match='游标'):
        explorer.sources(p,scope,query='changed',retrieval_mode='semantic',cursor=result['next_cursor'])
    rows['a2']['score']=.1
    with pytest.raises(ValueError,match='游标'):
        explorer.sources(p,scope,query='meaning',retrieval_mode='semantic',cursor=result['next_cursor'])


def test_parent_id_gate_qualifies_document_id_instead_of_chunk_id(tmp_path, monkeypatch):
    repo,p,rows,explorer,calls=setup(tmp_path, monkeypatch)
    result=explorer.sources(p,{'filters':{'field':'id','op':'eq','value':'a'}},query='meaning',retrieval_mode='semantic')
    assert [d['id'] for d in result['documents']]==['a']
    assert set(calls[0]['eligible_version_ids'])=={rows[x]['version_id'] for x in ('a1','a2')}


@pytest.mark.parametrize('mode', ['keyword', 'semantic', 'hybrid'])
def test_regulatory_multi_select_qualifies_parent_documents(tmp_path, monkeypatch, mode):
    repo, project, rows, explorer, calls = setup(tmp_path, monkeypatch)
    for doc_id, category, kind, issuer in [
        ('a', 'regulatory', 'law', '甲机关'), ('b', 'regulatory', 'standard', '乙机关'),
        ('c', 'platform_rule', 'standard', '乙机关'),
    ]:
        repo.put_record(project, {'id': doc_id, 'kind': 'document', 'text': '统一检索',
            'metadata': {'material_category': category, 'regulatory_type': kind, 'regulatory_issuer': issuer}},
            expected_version=1)
    filters = {'and': [
        {'field': 'metadata.material_category', 'op': 'eq', 'value': 'regulatory'},
        {'field': 'metadata.regulatory_type', 'op': 'in', 'value': ['law', 'standard']},
        {'field': 'metadata.regulatory_issuer', 'op': 'in', 'value': ['乙机关', '丙机关']},
    ]}
    result = explorer.sources(project, {'filters': filters}, query='统一检索', retrieval_mode=mode)
    assert [doc['id'] for doc in result['documents']] == ['b']
    if mode != 'keyword':
        assert calls and all(call['eligible_version_ids'] == [rows['b1']['version_id']] for call in calls)


def test_empty_and_point_queries_use_directory_but_nonempty_failure_is_explicit(tmp_path, monkeypatch):
    repo,p,rows,explorer,calls=setup(tmp_path, monkeypatch)
    explorer.service.milvus_store=None
    assert explorer.sources(p,{},query='',retrieval_mode='semantic')['total']==3
    assert explorer.sources(p,{},query='unrelated',document_id='a',retrieval_mode='semantic')['documents'][0]['id']=='a'
    with pytest.raises(RuntimeError,match='Milvus'):
        explorer.sources(p,{},query='meaning',retrieval_mode='semantic')
    with pytest.raises(ValueError,match='历史'):
        explorer.sources(p,{'known_at':rows['a']['recorded_at']},query='meaning',retrieval_mode='semantic')


def test_excluding_documents_returns_empty_without_vector_calls(tmp_path, monkeypatch):
    repo,p,rows,explorer,calls=setup(tmp_path,monkeypatch)
    explorer.service.milvus_store=None
    result=explorer.sources(p,{'kinds':['chunk']},query='meaning',retrieval_mode='semantic')
    assert result['documents']==[] and result['counts']['all']==0
    assert result['matched_chunk_count']==0 and result['complete']
    assert not calls


def test_deleted_parent_is_never_ranked_and_stale_projection_is_incomplete(tmp_path, monkeypatch):
    repo,p,rows,explorer,calls=setup(tmp_path,monkeypatch)
    repo.put_record(p,{'id':'a','kind':'document','text':'deleted','metadata':{'_deleted':True}},expected_version=1)
    result=explorer.sources(p,{},query='meaning',retrieval_mode='semantic')
    assert 'a' not in [d['id'] for d in result['documents']]
    assert not {rows[x]['version_id'] for x in ('a1','a2')} & set(calls[0]['eligible_version_ids'])
    store=explorer.service.milvus_store
    original=store.search
    store.search=lambda *args,**kwargs:[{**hit,'record_id':'stale'} for hit in original(*args,**kwargs)]
    result=explorer.sources(p,{},query='meaning',retrieval_mode='semantic')
    assert not result['complete'] and not result['documents']


def test_public_scope_rejects_private_parent_gate(tmp_path):
    from fastapi.testclient import TestClient
    from knowledge_service.api import create_app
    from knowledge_service.integrations.embeddings import HashingEncoder
    with TestClient(create_app(tmp_path/'public-scope',encoder=HashingEncoder())) as client:
        p=client.post('/api/projects',json={'name':'public'}).json()['id']
        url=f'/api/projects/{p}/sources'
        assert client.post(url,json={'_source_document_scope':{}}).status_code==422
        assert client.post(url,json={},params={'retrieval_mode':'hybrid'}).status_code==200
        assert client.post(url,json={},params={'retrieval_mode':'invalid'}).status_code==422


def test_hybrid_sources_fuses_both_milvus_channels_and_binds_cursor_to_mode(tmp_path,monkeypatch):
    repo,p,rows,explorer,calls=setup(tmp_path,monkeypatch)
    scope={'filters':{'field':'metadata.region','op':'eq','value':'east'}}
    result=explorer.sources(p,scope,query='meaning',retrieval_mode='hybrid',limit=1)
    assert result['search_mode']=='hybrid'
    assert result['documents'][0]['id']=='a'
    assert {call['retrieval_mode'] for call in calls}=={'semantic','keyword'}
    assert result['documents'][0]['match']['score']==pytest.approx(2/61)
    assert set(calls[0]['eligible_version_ids'])=={rows[x]['version_id'] for x in ('a1','a2','b1')}
    with pytest.raises(ValueError,match='游标'):
        explorer.sources(p,scope,query='meaning',retrieval_mode='semantic',limit=1,cursor=result['next_cursor'])


def test_keyword_rerank_page_reuses_order_but_rechecks_authority(tmp_path, monkeypatch):
    repo, project, rows, explorer, calls = setup(tmp_path, monkeypatch)
    scope = {'hybrid_strategy': 'keyword_rerank'}
    def page(cursor=None, query='meaning'):
        return explorer.sources(project, scope, query=query, retrieval_mode='hybrid',
                                limit=1, cursor=cursor)
    first = page()
    cursor = first['next_cursor']
    assert first['documents'][0]['id'] == 'c' and first['complete']
    rows['b1']['score'] = 1.
    before = len(calls)
    second = page(cursor)
    assert second['documents'][0]['id'] == 'a' and second['complete']
    assert page(second['next_cursor'])['documents'][0]['id'] == 'b'
    assert len(calls) == before
    assert page()['documents'][0]['id'] == 'b'
    with pytest.raises(ValueError, match='游标'):
        page(cursor, 'changed')
    # A new eligible chunk changes the candidate set even with a fixed test
    # index and no new hit. Replaying an earlier page must fail closed.
    repo.put_record(project, {'id': 'extra', 'kind': 'chunk', 'text': 'extra', 'source_id': 'a'})
    with pytest.raises(ValueError, match='游标'):
        page(cursor)


def test_directory_hybrid_overlaps_only_the_two_milvus_channels(tmp_path, monkeypatch):
    from threading import Barrier
    repo, project, rows, explorer, calls = setup(tmp_path, monkeypatch)
    store = explorer.service.milvus_store
    original = store.search
    barrier = Barrier(2, timeout=3)
    def overlapping(*args, **kwargs):
        barrier.wait()
        return original(*args, **kwargs)
    store.search = overlapping
    result = explorer.sources(project, {}, query='meaning', retrieval_mode='hybrid')
    assert result['complete'] and len(calls) == 2
    assert calls[0]['eligible_version_ids'] == calls[1]['eligible_version_ids']
    assert {c['retrieval_mode'] for c in calls} == {'semantic', 'keyword'}


def test_local_query_cache_reuses_only_same_model_and_returns_independent_vectors(tmp_path, monkeypatch):
    from knowledge_service.integrations.embeddings import LocalEncoder
    from knowledge_service.services.retrieval import cached_query_vector
    encoder = LocalEncoder(tmp_path)
    encoder.dimension = 2
    encoder.runtime_ready = True
    calls = []
    def encode(texts):
        calls.extend(texts)
        return [[1., 2.]]
    monkeypatch.setattr(encoder, '_encode_locked', encode)
    cached_query_vector(encoder, '电商')[0] = 7.
    assert cached_query_vector(encoder, '电商') == [1., 2.]
    assert calls == ['电商']
    encoder.identity = 'other'
    cached_query_vector(encoder, '电商')
    assert calls == ['电商', '电商']


def test_directory_filters_qualify_only_source_bound_versions(tmp_path, monkeypatch):
    """Keep tag indexes outside the per-document lookup even for a broad tag."""
    from psycopg import ServerCursor

    repo, p, rows, explorer, calls = setup(tmp_path, monkeypatch)
    app = {'businesses': {'mode': 'specific', 'values': ['电商']},
           'audiences': {'mode': 'specific', 'values': ['商家']}}
    for key in ('a', 'b', 'a1', 'a2', 'b1', 'c1'):
        current = rows[key]
        scope = app if key != 'a2' else {'businesses': {'mode': 'specific', 'values': ['其他']}}
        saved = repo.put_record(p, {'id': key, 'kind': current['kind'], 'text': '同一关键词',
            **({'source_id': current['source_id']} if current['kind'] == 'chunk' else {}),
            'metadata': {'applicability': scope}}, expected_version=1)
        rows[key] = {**current, **saved}
    queries = []
    execute = ServerCursor.execute
    def capture(cursor, statement, *args, **kwargs):
        if 'eligible_documents' in statement:
            queries.append(' '.join(statement.split()))
        return execute(cursor, statement, *args, **kwargs)
    monkeypatch.setattr(ServerCursor, 'execute', capture)
    args = {'applicability': app, '_source_document_scope': {'applicability': app}}
    reads = ScopedReads(repo)
    for headers in (False, True):
        batches = list(reads.version_id_batches(p, args, kinds=['chunk'], batch_size=1, source_headers=headers))
        assert [len(page) for page in batches] == [1, 1]
        assert [page[0]['version_id'] if headers else page[0] for page in batches] == [
            rows[x]['version_id'] for x in ('a1', 'b1')]
        if headers:
            assert [page[0]['source_id'] for page in batches] == ['a', 'b']
    assert queries
    for query in queries:
        # OFFSET 0 must fence the source index lookup before applying tag predicates.
        lookup = query.split('FROM eligible_documents document')[-1].split('OFFSET 0')[0]
        assert "->>'source_id'=document.id" in lookup
        assert 'business_values' not in lookup and 'audience_values' not in lookup
        assert 'NOT IN (SELECT id,version FROM excluded_chunks)' not in query
