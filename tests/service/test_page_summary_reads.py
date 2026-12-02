"""Page reads stay bounded to relevant facts and preserve scope/provenance."""
import json

from fastapi.testclient import TestClient
import pytest

from knowledge_service.api import create_app
from knowledge_service.integrations.embeddings import HashingEncoder
from knowledge_service.repository import Repository
from knowledge_service.services.explorer import Explorer
from knowledge_service.services.ontology_discovery_workflow import OntologyDiscoveryWorkflow
from knowledge_service.services.service import KnowledgeService


def record(repo, project, id, kind='document', **extra):
    return repo.put_record(project, {'id': id, 'kind': kind, 'text': 'body '+id,
        'valid_from': None, 'valid_until': None, 'metadata': {}, **extra})


def assertion(repo, project, id, record_id, document_id):
    document = repo.get_record(project, document_id)
    repo.create_assertion(project, {'id': id, 'kind': 'entity',
        'document_id': document_id, 'document_version_id': document['version_id'],
        'payload': {'text': id}, 'actor': 'test'})
    return accept_assertion(repo, project, id, record_id)


def accept_assertion(repo, project, assertion_id, record_id):
    accepted = repo.transition_assertion(project, assertion_id, 1, 'accepted', 'confirmed', 'test',
                                         canonical_record_id=record_id)
    event, = [event for event in repo.list_assertion_events(project, assertion_id)
              if event['to_status'] == 'accepted']
    record_version = repo.get_record(project, record_id)['version_id']
    repo.add_record_version_assertion(project, record_id, record_version, assertion_id,
                                      event['id'], created_at=accepted['decided_at'])
    return accepted


def test_dashboard_aggregates_without_materializing_project_records(tmp_path, monkeypatch):
    repo=Repository(tmp_path/'dashboard');p=repo.create_project('dashboard')['id']
    record(repo,p,'doc')
    record(repo,p,'chunk','chunk',source_id='doc')
    record(repo,p,'a','entity',type='Person')
    record(repo,p,'b','entity',type='Person')
    record(repo,p,'r','relation',type='knows',subject_id='a',object_id='b')
    record(repo,p,'attr','attribute',type='age',subject_id='a',value=18,datatype='http://www.w3.org/2001/XMLSchema#integer')
    service=KnowledgeService(repo,HashingEncoder())
    monkeypatch.setattr(service,'scoped',lambda *a,**k:pytest.fail('dashboard materialized the entire project'))
    result=Explorer(service).dashboard(p,{})
    assert result=={'counts':{'document':1,'total_documents':1,'chunk':1,'entity':2,'relation':1},
        'types':{'Person':2},'predicates':{'knows':1},'unknown_validity':6}


def test_dashboard_counts_accepted_source_assertions_without_top_level_source_id(tmp_path):
    repo=Repository(tmp_path/'dashboard-provenance');p=repo.create_project('p')['id']
    record(repo,p,'doc-a');record(repo,p,'doc-b');record(repo,p,'empty')
    record(repo,p,'shared','entity',type='Person')
    assertion(repo,p,'a','shared','doc-a');assertion(repo,p,'b','shared','doc-b')
    result=Explorer(KnowledgeService(repo,HashingEncoder())).dashboard(p,{})
    assert result['counts']=={'document':2,'total_documents':3,'chunk':0,'entity':1,'relation':0}


@pytest.mark.parametrize('scope',[
    {},{'filters':{'field':'metadata.region','op':'eq','value':'east'}},
    {'valid_at':'2030-01-01','include_unknown':False},
    {'kinds':['entity']},{'kinds':['relation']},{'kinds':['attribute']},{'kinds':[]},
    {'applicability':{'platforms':{'mode':'specific','values':['one']}}},
    {'ontology_scope':'ids','ontology_ids':['version-one']},
    {'kinds':['relation'],'_type_iris':['knows']},
])
def test_dashboard_aggregate_preserves_qualified_scope(tmp_path,scope):
    from collections import Counter
    repo=Repository(tmp_path/'dashboard-scope');p=repo.create_project('p')['id']
    for id,region,platform in [('a','east','one'),('b','west','two')]:
        record(repo,p,id,'entity',type='Person',ontology_id='version-one',valid_from='2020-01-01',
            metadata={'region':region,'applicability':{'platforms':{'mode':'specific','values':[platform]}}})
    record(repo,p,'r','relation',type='knows',subject_id='a',object_id='b',metadata={'region':'east'})
    record(repo,p,'attr','attribute',type='age',subject_id='a',value=18,
        datatype='http://www.w3.org/2001/XMLSchema#integer',metadata={'region':'east'})
    record(repo,p,'audit','entity',metadata={'_audit':True})
    record(repo,p,'deleted','entity',metadata={'_deleted':True})
    service=KnowledgeService(repo,HashingEncoder())
    rows=service.scoped(p,scope)
    actual=Explorer(service).dashboard(p,scope)
    assert actual['counts']=={'document':0,'total_documents':0,
        **{kind:sum(r['kind']==kind for r in rows) for kind in ('entity','relation','chunk')}}
    assert actual['types']==dict(Counter(r.get('type','') for r in rows if r['kind']=='entity'))
    assert actual['predicates']==dict(Counter(r.get('type','') for r in rows if r['kind']=='relation'))
    assert actual['unknown_validity']==sum(r.get('valid_from') is None for r in rows)


def test_dashboard_historical_assertion_decisions_and_record_revisions(tmp_path):
    repo=Repository(tmp_path/'dashboard-history');p=repo.create_project('p')['id']
    document=record(repo,p,'doc');record(repo,p,'e','entity',type='Original')
    candidate=repo.create_assertion(p,{'id':'candidate','kind':'entity','document_id':'doc',
        'document_version_id':document['version_id'],'payload':{},'actor':'test'})
    before=candidate['created_at']
    accepted=accept_assertion(repo,p,'candidate','e')
    after=accepted['decided_at']
    repo.put_record(p,{'id':'e','kind':'entity','text':'revised','type':'Revised',
        'valid_from':None,'valid_until':None,'metadata':{}},expected_version=1)
    explorer=Explorer(KnowledgeService(repo,HashingEncoder()))
    assert explorer.dashboard(p,{'known_at':before})['counts']['document']==0
    historic=explorer.dashboard(p,{'known_at':after})
    assert historic['counts']['document']==1
    assert historic['types']=={'Original':1}
    assert explorer.dashboard(p,{})['types']=={'Revised':1}


def test_source_directory_pages_metadata_and_counts_all_states(tmp_path, monkeypatch):
    repo = Repository(tmp_path/'sources')
    p = repo.create_project('sources')['id']
    platforms = {'mode':'specific','values':['美团']}
    for id, status in [('a','completed'), ('b','failed'), ('c','processing')]:
        record(repo,p,id,metadata={'status':status,'title':id,'discovery_candidates':[{'text':'large'}],
                                  'applicability':{'platforms':platforms}})
    service=KnowledgeService(repo,HashingEncoder())
    monkeypatch.setattr(service,'scoped',lambda *a,**k:pytest.fail('directory scanned whole project'))
    explorer=Explorer(service)
    first=explorer.sources(p,{},limit=1,summary_only=True)
    assert len(first['documents'])==1 and first['total']==3 and first['next_cursor']
    assert first['counts']=={'all':3,'ready':1,'failed':1,'processing':1}
    assert 'text' not in first['documents'][0]
    assert 'discovery_candidates' not in first['documents'][0]['metadata']
    assert first['documents'][0]['metadata']['applicability']['platforms']==platforms
    from knowledge_service.repository.page_reads import PageReads
    hydrated = PageReads(repo).source_summaries(p, {}, ['a'])
    assert hydrated[0]['metadata']['applicability']['platforms']==platforms
    second=explorer.sources(p,{},limit=1,summary_only=True,cursor=first['next_cursor'])
    assert second['documents'][0]['id']!=first['documents'][0]['id']
    failed=explorer.sources(p,{},summary_only=True,state='failed')
    assert [d['id'] for d in failed['documents']]==['b']
    assert failed['total']==1 and failed['counts']['all']==3


def test_sources_count_shared_assertion_provenance_and_skip_unrelated_legacy_rows(tmp_path):
    repo=Repository(tmp_path/'provenance');p=repo.create_project('p')['id']
    for id in ['doc-a','doc-b']:record(repo,p,id,metadata={'region':'east'})
    record(repo,p,'shared','entity',metadata={'region':'east'})
    record(repo,p,'hidden','entity',metadata={'region':'west'})
    record(repo,p,'chunk','chunk',source_id='doc-a',metadata={'region':'east'})
    record(repo,p,'unrelated','entity')
    # Retained pre-schema/capacity fixtures can omit optional validity bounds.
    repo._db.execute("UPDATE record_versions SET payload=(payload::jsonb-'valid_from'-'valid_until')::text WHERE project_id=? AND id='unrelated'",(p,))
    assertion(repo,p,'a1','shared','doc-a');assertion(repo,p,'a2','shared','doc-b')
    assertion(repo,p,'a3','hidden','doc-a')
    scope={'filters':{'field':'metadata.region','op':'eq','value':'east'}}
    docs=Explorer(KnowledgeService(repo,HashingEncoder())).sources(p,scope)['documents']
    by_id={d['id']:d for d in docs}
    assert by_id['doc-a']['derived_breakdown']=={'entity':1,'relation':0,'attribute':0,'chunk':1}
    assert by_id['doc-b']['derived_breakdown']['entity']==1
    assert [e['text'] for e in by_id['doc-a']['derived_entities']]==['body shared']


def test_source_directory_limits_jit_override_to_derivative_read(tmp_path, monkeypatch):
    from knowledge_service.repository.page_reads import PageReads
    from knowledge_service.repository.pg_engine import SqliteishConnection

    repo = Repository(tmp_path / 'directory-jit')
    project = repo.create_project('目录')['id']
    record(repo, project, 'doc')
    record(repo, project, 'chunk', 'chunk', source_id='doc')
    execute = SqliteishConnection.execute
    jit_settings = []

    def observe(database, statement, *args, **kwargs):
        if 'linked AS MATERIALIZED' in statement:
            jit_settings.append(execute(database, 'SHOW jit').fetchone()[0])
        return execute(database, statement, *args, **kwargs)

    monkeypatch.setattr(SqliteishConnection, 'execute', observe)
    with repo.independent_read_view() as reader:
        reader._db.execute('SET LOCAL jit = on')
        page = PageReads(reader).sources(project, {}, summary_only=True)
        assert page['documents'][0]['derived_count'] == 1
        assert jit_settings == ['off']
        assert reader._db.execute('SHOW jit').fetchone()[0] == 'on'


def test_source_directory_point_and_cursor_respect_project_scope_and_history(tmp_path):
    repo=Repository(tmp_path/'scope');p=repo.create_project('p')['id'];q=repo.create_project('q')['id']
    first=record(repo,p,'doc',metadata={'region':'east'})
    repo.put_record(p,{'id':'doc','kind':'document','text':'revised','valid_from':None,
        'valid_until':None,'metadata':{'region':'west'}},expected_version=1)
    record(repo,q,'other')
    explorer=Explorer(KnowledgeService(repo,HashingEncoder()))
    old=explorer.sources(p,{'known_at':first['recorded_at']},document_id='doc')
    assert old['documents'][0]['text']=='body doc'
    hidden=explorer.sources(p,{'filters':{'field':'metadata.region','op':'eq','value':'east'}},document_id='doc')
    assert hidden['documents']==[]
    assert explorer.sources(p,{},document_id='other')['documents']==[]


def test_library_search_matches_name_filename_and_body_across_pages(tmp_path, monkeypatch):
    repo=Repository(tmp_path/'source-search');p=repo.create_project('p')['id']
    record(repo,p,'a',metadata={'title':'退款规则','status':'ready'})
    record(repo,p,'b',metadata={'source_file':'退款说明.PDF','status':'failed'})
    record(repo,p,'z',text='正文中的退款流程',metadata={'status':'processing'})
    record(repo,p,'other',metadata={'title':'无关资料'})
    record(repo,p,'chunk','chunk',source_id='a',text='不同关键词的正文切片')
    service=KnowledgeService(repo,HashingEncoder())
    monkeypatch.setattr(service,'scoped',lambda *a,**k:pytest.fail('search loaded the entire project'))
    explorer=Explorer(service)
    first=explorer.sources(p,{},summary_only=True,limit=1,query='  退款  ')
    assert first['total']==3 and first['counts']=={'all':3,'ready':1,'failed':1,'processing':1}
    assert [d['id'] for d in first['documents']]==['a']
    assert 'text' not in first['documents'][0]
    assert first['documents'][0]['derived_count']==1, '文档搜索不能过滤派生知识摘要'
    second=explorer.sources(p,{},summary_only=True,limit=1,query='退款',cursor=first['next_cursor'])
    third=explorer.sources(p,{},summary_only=True,limit=1,query='退款',cursor=second['next_cursor'])
    assert [d['id'] for d in second['documents']+third['documents']]==['b','z']
    assert third['next_cursor'] is None
    failed=explorer.sources(p,{},summary_only=True,state='failed',query='退款')
    assert failed['total']==1 and failed['counts']['all']==3
    assert [d['id'] for d in failed['documents']]==['b']
    assert explorer.sources(p,{},query='pdf')['documents'][0]['id']=='b'


def test_library_search_is_literal_and_cursor_is_bound_to_query(tmp_path):
    repo=Repository(tmp_path/'source-literal');p=repo.create_project('p')['id']
    record(repo,p,'a',metadata={'title':'ABC 100%_special'})
    record(repo,p,'b',text='abc second')
    explorer=Explorer(KnowledgeService(repo,HashingEncoder()))
    first=explorer.sources(p,{},limit=1,summary_only=True,query='aBc')
    assert first['total']==2 and first['next_cursor']
    with pytest.raises(ValueError,match='cursor|游标'):
        explorer.sources(p,{},limit=1,summary_only=True,query='other',cursor=first['next_cursor'])
    assert explorer.sources(p,{},query='%_')['total']==1
    assert explorer.sources(p,{},query="' OR TRUE --")['total']==0
    assert explorer.sources(p,{},query='   ')['total']==2


def test_library_search_preserves_project_metadata_and_historical_scope(tmp_path):
    repo=Repository(tmp_path/'source-search-scope');p=repo.create_project('p')['id'];q=repo.create_project('q')['id']
    old=record(repo,p,'one',text='old keyword',metadata={'region':'east'})
    record(repo,p,'two',text='keyword',metadata={'region':'west'})
    record(repo,q,'foreign',text='keyword')
    repo.put_record(p,{'id':'one','kind':'document','text':'new content',
        'metadata':{'region':'east'}},expected_version=1)
    explorer=Explorer(KnowledgeService(repo,HashingEncoder()))
    east={'filters':{'field':'metadata.region','op':'eq','value':'east'}}
    assert explorer.sources(p,east,query='keyword')['total']==0
    historical=explorer.sources(p,{**east,'known_at':old['recorded_at']},query='keyword',summary_only=True)
    assert [d['id'] for d in historical['documents']]==['one']
    assert explorer.sources(p,{},query='keyword')['total']==1


def test_library_search_api_and_length_validation(tmp_path):
    app=create_app(tmp_path/'source-search-api',encoder=HashingEncoder())
    with TestClient(app) as client:
        repo=app.state.service.repository;p=repo.create_project('p')['id']
        record(repo,p,'a',metadata={'title':'唯一名称'})
        record(repo,p,'b')
        url=f'/api/projects/{p}/sources'
        response=client.post(url,params={'summary_only':True,'query':'唯一'},json={})
        assert response.status_code==200,response.text
        assert response.json()['total']==1
        assert [d['id'] for d in response.json()['documents']]==['a']
        assert 'text' not in response.json()['documents'][0]
        assert client.post(url,params={'query':'x'*2001},json={}).status_code==422
        with pytest.raises(ValueError,match='搜索'):
            Explorer(app.state.service).sources(p,{},query='x'*2001)


def test_discovery_overview_never_materializes_unrelated_facts(tmp_path,monkeypatch):
    repo=Repository(tmp_path/'discovery');p=repo.create_project('p')['id']
    record(repo,p,'doc',metadata={'title':'source','discovery_candidates':[
        {'id':'candidate','kind':'entity','text':'name','proposed_type':'Thing'}]})
    record(repo,p,'formal','entity')
    assertion(repo,p,'candidate','formal','doc')
    record(repo,p,'unrelated','entity')
    monkeypatch.setattr(repo,'current_records',lambda *a,**k:pytest.fail('overview scanned all facts'))
    overview=OntologyDiscoveryWorkflow(KnowledgeService(repo,HashingEncoder())).overview(p)
    assert overview['candidate_count']==1
    assert overview['candidate_status_counts']=={'pending':0,'included_in_draft':0,'approved':0,'materialized':1}


def test_assertion_batch_is_project_bounded_deduplicated_and_reports_evidence_limits(tmp_path):
    app=create_app(tmp_path/'batch',encoder=HashingEncoder())
    with TestClient(app) as client:
        repo=app.state.service.repository;p=repo.create_project('p')['id'];q=repo.create_project('q')['id']
        record(repo,p,'doc');record(repo,q,'doc')
        record(repo,p,'e','entity');record(repo,q,'other','entity')
        for index in range(3):assertion(repo,p,f'a{index}','e','doc')
        assertion(repo,q,'q1','other','doc')
        url=f'/api/projects/{p}/assertions/batch'
        response=client.post(url,json={'record_ids':['e','e','missing','other']})
        assert response.status_code==200,response.text
        data=response.json()
        assert set(data['assertions_by_record'])=={'e','missing','other'}
        assert len(data['assertions_by_record']['e'])==3
        assert data['assertions_by_record']['missing']==data['assertions_by_record']['other']==[]
        assert data['total']==3 and data['truncated_record_ids']==[]
        assert client.post(url,json={'record_ids':['e']*101}).status_code==422
        from knowledge_service.repository.page_reads import PageReads
        capped=PageReads(repo).assertions_batch(p,['e'],per_record_limit=2)
        assert len(capped['assertions_by_record']['e'])==2
        assert capped['total']==3 and capped['truncated_record_ids']==['e']


def test_metadata_facets_never_materializes_full_record_payloads(tmp_path,monkeypatch):
    app=create_app(tmp_path/'facets',encoder=HashingEncoder())
    with TestClient(app) as client:
        repo=app.state.service.repository;p=repo.create_project('facets')['id']
        record(repo,p,'a','entity',metadata={'region':'east','count':1})
        record(repo,p,'b','entity',metadata={'region':'east','count':1})
        def full_scan(*args,**kwargs):
            raise AssertionError('facets decoded all records')
        monkeypatch.setattr(app.state.service,'scoped',full_scan)
        r=client.post(f'/api/projects/{p}/metadata/facets',json={})
        assert r.status_code==200,r.text
        fields={row['field']:row for row in r.json()['fields']}
        assert r.json()['records']==2 and fields['metadata.region']['records']==2


def test_historical_source_links_do_not_precede_their_acceptance(tmp_path):
    repo=Repository(tmp_path/'source-link-history');p=repo.create_project('p')['id']
    record(repo,p,'doc');entity=record(repo,p,'e','entity')
    assertion(repo,p,'accepted-later','e','doc')
    explorer=Explorer(KnowledgeService(repo,HashingEncoder()))
    old=explorer.sources(p,{'known_at':entity['recorded_at']})
    assert old['documents'][0]['derived_count']==0
    assert explorer.sources(p,{})['documents'][0]['derived_count']==1


def test_sources_kind_scope_remains_effective(tmp_path):
    repo=Repository(tmp_path/'source-kinds');p=repo.create_project('p')['id']
    record(repo,p,'doc');record(repo,p,'e','entity',source_id='doc')
    explorer=Explorer(KnowledgeService(repo,HashingEncoder()))
    assert explorer.sources(p,{'kinds':['entity']})['documents']==[]
    docs=explorer.sources(p,{'kinds':['document']})['documents']
    assert len(docs)==1 and docs[0]['derived_count']==0


def test_source_associations_use_assertions_and_chunk_ownership_only(tmp_path):
    from knowledge_service.repository.page_reads import PageReads
    repo = Repository(tmp_path/'canonical-source-links')
    p = repo.create_project('source links')['id']
    record(repo, p, 'doc')
    record(repo, p, 'chunk', 'chunk', source_id='doc')
    record(repo, p, 'old-fact', 'entity', source_id='doc',
           metadata={'discovery_candidate_ids': ['old-pending']})
    repo.create_assertion(p, {'id': 'old-pending', 'kind': 'entity',
                             'document_id': 'doc', 'payload': {'text': 'pending'}})
    record(repo, p, 'current-fact', 'entity')
    assertion(repo, p, 'canonical', 'current-fact', 'doc')
    docs = Explorer(KnowledgeService(repo, HashingEncoder())).sources(p, {})['documents']
    assert docs[0]['derived_breakdown'] == {'entity': 1, 'relation': 0, 'attribute': 0, 'chunk': 1}
    assert [row['text'] for row in docs[0]['derived_entities']] == ['body current-fact']
    batch = PageReads(repo).assertions_batch(p, ['old-fact', 'current-fact'])
    assert batch['assertions_by_record']['old-fact'] == []
    assert [a['id'] for a in batch['assertions_by_record']['current-fact']] == ['canonical']


def test_obsolete_project_import_and_direct_ontology_writes_are_not_exposed(tmp_path):
    app = create_app(tmp_path/'current-routes', encoder=HashingEncoder())
    routes = app.openapi()['paths']
    assert '/api/local-projects' not in routes
    assert '/api/local-projects/import' not in routes
    assert 'post' not in routes.get('/api/projects/{project_id}/ontologies', {})


def test_batch_lineage_ignores_unbound_pending_candidate_metadata(tmp_path):
    from knowledge_service.repository.page_reads import PageReads
    repo=Repository(tmp_path/'lineage-bodies');p=repo.create_project('p')['id']
    record(repo,p,'e','entity',metadata={'discovery_candidate_id':'pending'})
    repo.create_assertion(p,{'id':'pending','kind':'entity','document_id':'doc',
        'payload':{'text':'x'*50000},'quote':'q'*50000,'actor':'test'})
    result=PageReads(repo).assertions_batch(p,['e'])
    assert result['assertions_by_record']['e']==[]
    assert len(json.dumps(result))<1000
