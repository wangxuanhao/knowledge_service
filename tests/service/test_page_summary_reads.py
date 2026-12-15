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


def test_dashboard_parsed_count_uses_indexable_proofs_and_excludes_interrupted_chunks(tmp_path, monkeypatch):
    from knowledge_service.repository.pg_engine import SqliteishConnection

    repo = Repository(tmp_path / 'dashboard-chunk-proof')
    project = repo.create_project('概览')['id']
    unfinished = record(repo, project, 'unfinished')
    run = repo.create_ingest_run(project, unfinished['id'], unfinished['version_id'])
    repo.update_ingest_run(project, run['id'], run['version'], status='interrupted')
    record(repo, project, 'unfinished-chunk', 'chunk', source_id='unfinished', metadata={'run_id': run['id']})
    with_chunk = record(repo, project, 'with-chunk')
    partial_run = repo.create_ingest_run(project, with_chunk['id'], with_chunk['version_id'])
    record(repo, project, 'uncommitted-sibling', 'chunk', source_id='with-chunk',
           metadata={'run_id': partial_run['id']})
    record(repo, project, 'visible-chunk', 'chunk', source_id='with-chunk')
    record(repo, project, 'with-assertion')
    record(repo, project, 'fact', 'entity')
    assertion(repo, project, 'accepted', 'fact', 'with-assertion')

    statements = []
    execute = SqliteishConnection.execute

    def observe(database, statement, *args, **kwargs):
        if "d.read_kind='document'" in statement or "'chunk' AS kind" in statement:
            statements.append(statement)
        return execute(database, statement, *args, **kwargs)

    monkeypatch.setattr(SqliteishConnection, 'execute', observe)
    scope = {'kinds': ['document', 'chunk', 'entity', 'relation', 'attribute']}
    counts = Explorer(KnowledgeService(repo, HashingEncoder())).dashboard(project, scope)['counts']
    assert counts == {'document': 2, 'total_documents': 3, 'chunk': 1, 'entity': 1, 'relation': 0}
    classification, proof = statements
    for statement in (classification, proof):
        assert 'excluded_chunks AS MATERIALIZED' in statement
        assert 'CROSS JOIN LATERAL' in statement
    assert 'CASE WHEN EXISTS (SELECT 1 FROM excluded_chunks) THEN NOT EXISTS' in proof
    assert "pending.id=c.payload::jsonb#>>'{metadata,run_id}'" in proof
    assert 'pending.project_id=c.project_id' in proof
    assert 'asserted_docs AS MATERIALIZED' in proof
    assert "c.payload::jsonb->>'source_id'=d.id" in proof
    assert proof.endswith(' OFFSET 0) END')


def test_default_dashboard_counts_document_proofs_in_classification_scan(tmp_path, monkeypatch):
    from knowledge_service.models import Scope
    from knowledge_service.repository.pg_engine import SqliteishConnection

    repo = Repository(tmp_path / 'dashboard-default-scan')
    project = repo.create_project('概览')['id']
    doc = record(repo, project, 'doc')
    run = repo.create_ingest_run(project, doc['id'], doc['version_id'])
    record(repo, project, 'legacy-chunk', 'chunk', source_id=doc['id'], metadata={'run_id': run['id']})
    record(repo, project, 'asserted-doc')
    record(repo, project, 'fact', 'entity')
    assertion(repo, project, 'accepted', 'fact', 'asserted-doc')
    record(repo, project, 'quarantined', metadata={'_quarantined': True})

    dashboard_sql = []
    execute = SqliteishConnection.execute

    def observe(database, statement, *args, **kwargs):
        if 'excluded_chunks AS MATERIALIZED' in statement:
            dashboard_sql.append(statement)
        return execute(database, statement, *args, **kwargs)

    monkeypatch.setattr(SqliteishConnection, 'execute', observe)
    explorer = Explorer(KnowledgeService(repo, HashingEncoder()))
    scope = Scope().model_dump()
    expected = {'document': 1, 'total_documents': 2, 'chunk': 0, 'entity': 1, 'relation': 0}
    assert explorer.dashboard(project, scope)['counts'] == expected
    assert len(dashboard_sql) == 1

    writer = Repository(tmp_path / 'dashboard-default-scan')
    current_run = writer.get_ingest_run(project, run['id'])
    writer.update_ingest_run(project, run['id'], current_run['version'], status='completed')
    assert explorer.dashboard(project, scope)['counts'] == {**expected, 'document': 2, 'chunk': 1}

    writer.transition_assertion(project, 'accepted', 2, 'superseded', 'withdrawn', 'test')
    record(writer, project, doc['id'], metadata={'_deleted': True})
    assert explorer.dashboard(project, scope)['counts'] == {
        'document': 0, 'total_documents': 1, 'chunk': 1, 'entity': 0, 'relation': 0}
    assert len(dashboard_sql) == 3


def test_dashboard_chunk_proof_respects_project_run_status_and_record_version(tmp_path):
    repo = Repository(tmp_path / 'dashboard-chunk-history')
    project = repo.create_project('概览')['id']
    other_project = repo.create_project('其他项目')['id']
    other_source = record(repo, other_project, 'source')
    other_run = repo.create_ingest_run(other_project, 'source', other_source['version_id'])

    source = record(repo, project, 'source')
    incomplete = repo.create_ingest_run(project, 'source', source['version_id'])
    revision = record(repo, project, 'revision', 'chunk', source_id='source',
                      metadata={'run_id': incomplete['id']})
    record(repo, project, 'cross-project')
    record(repo, project, 'foreign-run', 'chunk', source_id='cross-project',
           metadata={'run_id': other_run['id']})
    record(repo, project, 'revision', 'chunk', source_id='source', metadata={'run_id': 'missing-run'})

    explorer = Explorer(KnowledgeService(repo, HashingEncoder()))
    scope = {'kinds': ['document', 'chunk']}
    assert explorer.dashboard(project, {**scope, 'known_at': revision['recorded_at']})['counts'] == {
        'document': 0, 'total_documents': 1, 'chunk': 0, 'entity': 0, 'relation': 0}
    assert explorer.dashboard(project, scope)['counts'] == {
        'document': 2, 'total_documents': 2, 'chunk': 2, 'entity': 0, 'relation': 0}

    repo.update_ingest_run(project, incomplete['id'], incomplete['version'], status='completed')
    assert explorer.dashboard(project, {**scope, 'known_at': revision['recorded_at']})['counts'] == {
        'document': 1, 'total_documents': 1, 'chunk': 1, 'entity': 0, 'relation': 0}


def test_record_counts_use_one_indexed_exclusion_scan_and_preserve_history(tmp_path, monkeypatch):
    from knowledge_service.repository.pg_engine import SqliteishConnection
    from knowledge_service.repository.scoped_reads import ScopedReads

    repo = Repository(tmp_path / 'ledger-count-chunk-history')
    project = repo.create_project('台账计数')['id']
    source = record(repo, project, 'source')
    unfinished = repo.create_ingest_run(project, source['id'], source['version_id'])
    original = record(repo, project, 'revised', 'chunk', source_id='source',
                      metadata={'run_id': unfinished['id']})
    record(repo, project, 'revised', 'chunk', source_id='source', metadata={'run_id': 'unknown-run'})
    record(repo, project, 'excluded', 'chunk', source_id='source', metadata={'run_id': unfinished['id']})
    record(repo, project, 'visible', 'chunk', source_id='source')

    captured = []
    execute = SqliteishConnection.execute

    def observe(database, statement, *args, **kwargs):
        if 'count(*)' in statement and 'record_versions r WHERE' in statement:
            captured.append(statement)
        return execute(database, statement, *args, **kwargs)

    monkeypatch.setattr(SqliteishConnection, 'execute', observe)
    reads = ScopedReads(repo)
    assert reads.count(project, {}) == 3
    assert reads.count(project, {'known_at': original['recorded_at']}, kinds=['chunk']) == 0
    assert reads.counts_by_kind(project, {}, kinds=['chunk', 'document']) == {'chunk': 2, 'document': 1}
    assert len(captured) == 3
    for statement in captured:
        assert statement.count('FROM ingest_runs') == 1
        assert 'excluded_chunks AS MATERIALIZED' in statement
        assert 'WHERE excluded.id=r.id AND excluded.version=r.version' in statement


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
    from knowledge_service.repository.scoped_reads import ScopedReads
    count = ScopedReads.count
    count_calls = []

    def observe_count(reads, *args, **kwargs):
        count_calls.append(1)
        return count(reads, *args, **kwargs)

    monkeypatch.setattr(ScopedReads, 'count', observe_count)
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
    assert count_calls == []
    point=explorer.sources(p,{},summary_only=True,document_id='b')
    assert point['total']==1 and point['counts']['all']==3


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


def test_directory_derivatives_bound_current_support_without_narrowing_history(tmp_path, monkeypatch):
    from knowledge_service.repository.page_reads import PageReads
    from knowledge_service.repository.pg_engine import SqliteishConnection

    repo = Repository(tmp_path / 'directory-support')
    project = repo.create_project('目录')['id']
    app = {'businesses': {'mode': 'specific', 'values': ['电商']}}
    record(repo, project, 'doc', metadata={'applicability': app})
    chunk = record(repo, project, 'chunk', 'chunk', source_id='doc', metadata={'applicability': app})
    execute = SqliteishConnection.execute
    queries = []

    def capture(database, statement, *args, **kwargs):
        if 'linked AS MATERIALIZED' in statement:
            queries.append(statement)
        return execute(database, statement, *args, **kwargs)

    monkeypatch.setattr(SqliteishConnection, 'execute', capture)
    for known in (None, chunk['recorded_at']):
        docs = [{'id': 'doc'}]
        PageReads(repo)._source_derivatives(project, {'applicability': app, 'known_at': known}, docs)
        assert docs[0]['derived_breakdown']['chunk'] == 1
    current, historical = queries
    for key in ('subject_id', 'object_id'):
        lookup = f"f.payload::jsonb->>'{key}'=r.id"
        assert lookup in current and lookup not in historical
    assert 'OFFSET 0) support_fact' in current
    assert 'FROM record_versions support_fact' in historical


def test_source_directory_jit_override_stays_local_to_expensive_statements(tmp_path, monkeypatch):
    from knowledge_service.repository.page_reads import PageReads
    from knowledge_service.repository.pg_engine import SqliteishConnection

    repo = Repository(tmp_path / 'directory-jit')
    project = repo.create_project('目录')['id']
    record(repo, project, 'doc')
    record(repo, project, 'chunk', 'chunk', source_id='doc')
    execute = SqliteishConnection.execute
    jit_settings = []

    def observe(database, statement, *args, **kwargs):
        for fragment, operation in [('GROUP BY 1', 'states'), ('linked AS MATERIALIZED', 'derivatives'),
                                    ('jsonb_typeof(value.raw)', 'issuers')]:
            if fragment in statement:
                jit_settings.append((operation, execute(database, 'SHOW jit').fetchone()[0]))
                break
        return execute(database, statement, *args, **kwargs)

    monkeypatch.setattr(SqliteishConnection, 'execute', observe)
    with repo.independent_read_view() as reader:
        reader._db.execute('SET LOCAL jit = on')
        reads = PageReads(reader)
        page = reads.sources(project, {}, summary_only=True)
        assert page['documents'][0]['derived_count'] == 1
        reads.regulatory_issuer_options(project, None, '')
        assert jit_settings == [('states', 'off'), ('derivatives', 'off'), ('issuers', 'off')]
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


def test_library_file_type_qualifies_counts_pages_and_legacy_filenames(tmp_path):
    app=create_app(tmp_path/'source-file-type',encoder=HashingEncoder())
    with TestClient(app) as client:
        repo=app.state.service.repository;p=repo.create_project('p')['id']
        record(repo,p,'a',metadata={'source_file':'通知.PDF','status':'failed'})
        record(repo,p,'b',metadata={'source_format':'pdf','status':'ready'})
        record(repo,p,'c',metadata={'source_file':'通知.ZIP','source_format':'pdf'})
        record(repo,p,'d',metadata={'source_format':'zip-md'})
        record(repo,p,'e',metadata={'source_file':'通知.pdf.backup','source_format':'markdown'})
        record(repo,p,'f',metadata={'source_format':'image_pages'})
        record(repo,p,'g',metadata={'source_file':'通知.JPEG'})
        record(repo,p,'h')
        record(repo,p,'i',metadata={'source_file':'包内正文.md','source_format':'md',
            'original_zip_name':' 资料.ZIP '})
        record(repo,p,'j',metadata={'source_file':'旧资料.md','source_format':'md',
            'package_single_document':True})
        record(repo,p,'chunk','chunk',source_id='a')
        url=f'/api/projects/{p}/sources'
        def sources(**params):
            return client.post(url,params={'summary_only':'true',**params},json={})

        first=sources(file_type='pdf',query='body',limit=1).json()
        assert first['counts']=={'all':2,'ready':1,'failed':1,'processing':0}
        assert first['total']==2
        assert [(d['id'],d['derived_count']) for d in first['documents']]==[('a',1)]
        cursor=first['next_cursor']
        second=sources(file_type='pdf',query='body',limit=1,cursor=cursor).json()
        assert [d['id'] for d in second['documents']]==['b']
        assert sources(file_type='zip',query='body',limit=1,cursor=cursor).status_code==422
        for file_type,ids in [('zip',['c','d','i','j']),('markdown',['e']),('image',['f','g'])]:
            assert [d['id'] for d in sources(file_type=file_type).json()['documents']]==ids
        archives=sources(file_type='zip',limit=3).json()
        assert archives['counts']['all']==archives['total']==4
        assert archives['documents'][2]['metadata']['original_zip_name']==' 资料.ZIP '
        last=sources(file_type='zip',limit=3,cursor=archives['next_cursor']).json()['documents']
        assert last[0]['id']=='j' and last[0]['metadata']['package_single_document'] is True
        assert [d['id'] for d in sources(file_type='pdf',state='failed').json()['documents']]==['a']
        assert sources().json()['total']==10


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


def test_library_indexed_keywords_preserve_field_boundaries_versions_and_counts(tmp_path, monkeypatch):
    from knowledge_service.repository.pg_engine import SqliteishConnection

    repo = Repository(tmp_path / 'library-indexed-keywords')
    project = repo.create_project('资料关键词')['id']
    old = record(repo, project, 'body', text='宠物商品')
    record(repo, project, 'title', text='商品说明', metadata={'title': '宠物', 'status': 'processing'})
    record(repo, project, 'filename', metadata={'source_file': '宠物.csv'})
    record(repo, project, 'alias', metadata={'aliases': ['宠物'], 'status': 'failed'})
    record(repo, project, '宠物-ID')
    record(repo, project, 'split', metadata={'title': '宠', 'source_file': '物', 'aliases': ['宠', '物']})
    record(repo, project, 'nonadjacent', text='甲乙、乙丙')
    record(repo, project, 'exact', text='甲乙丙')
    explorer = Explorer(KnowledgeService(repo, HashingEncoder()))
    statements = []
    pages = []
    execute = SqliteishConnection.execute

    def observe(database, statement, *args, **kwargs):
        if 'SELECT CASE' in statement and 'GROUP BY 1' in statement:
            statements.append(statement)
        elif 'ORDER BY r.id,r.version' in statement and 'LIMIT' in statement:
            pages.append(statement)
        return execute(database, statement, *args, **kwargs)

    monkeypatch.setattr(SqliteishConnection, 'execute', observe)
    first = explorer.sources(project, {}, query='宠物', limit=2, summary_only=True)
    assert first['counts'] == {'all': 5, 'ready': 3, 'processing': 1, 'failed': 1}
    assert {doc['id'] for doc in first['documents']} == {'alias', 'body'}
    assert first['next_cursor']
    assert 'source_directory_name_bigrams' in statements[-1]
    assert pages and all('source_directory_name_bigrams' not in statement for statement in pages)

    narrowed = explorer.sources(project, {}, query='商品', summary_only=True,
                               search_steps=[{'query': '宠物', 'retrieval_mode': 'keyword'}])
    assert {doc['id'] for doc in narrowed['documents']} == {'body', 'title'}
    assert narrowed['total'] == 2
    pages.clear()
    assert [doc['id'] for doc in explorer.sources(project, {}, query='甲乙丙')['documents']] == ['exact']
    assert pages and 'source_directory_name_bigrams' in pages[-1]
    assert 'strpos(' in pages[-1]  # Non-adjacent bigrams must still fail the literal check.
    assert explorer.sources(project, {}, query='宠')['total'] == 6

    repo.put_record(project, {'id': 'body', 'kind': 'document', 'text': '其他商品'}, expected_version=1)
    assert explorer.sources(project, {}, query='宠物')['total'] == 4
    historical = explorer.sources(project, {'known_at': old['recorded_at']}, query='宠物')
    assert [doc['version_id'] for doc in historical['documents']] == [old['version_id']]


def test_projected_source_fields_preserve_history_and_partial_backfill(tmp_path):
    from knowledge_service.repository.page_reads import PageReads
    from knowledge_service.repository.source_directory_fields import backfill_source_fields

    repo = Repository(tmp_path / 'source-fields')
    project = repo.create_project('资料字段')['id']
    old = record(repo, project, 'a', metadata={'status': 'failed', 'title': '旧版',
        'material_category': 'regulatory', 'regulatory_issuer': '机关甲', 'regulatory_type': None})
    repo.put_record(project, {'id': 'a', 'kind': 'document', 'text': 'current body',
        'metadata': {'status': 'processing', 'material_category': 'regulatory',
                     'regulatory_issuer': '机关乙', 'source_file': 'a.docx'}}, expected_version=1)
    record(repo, project, 'b', metadata={'status': None, 'material_category': 'regulatory',
        'regulatory_issuer': '机关乙', 'regulatory_type': None, 'source_format': 'doc'})
    record(repo, project, 'c', metadata={'status': 'failed', 'material_category': 'platform_rule',
        'regulatory_issuer': '机关丙', 'source_file': 'p.pdf'})
    record(repo, project, 'entity', 'entity')

    def fields():
        return repo._db.execute('SELECT version_id FROM source_directory_fields WHERE project_id=?',
                                (project,)).fetchall()

    assert len(fields()) == 4
    reads = PageReads(repo)
    null_type = {'field': 'metadata.regulatory_type', 'op': 'eq', 'value': None}
    word = {'_source_file_type': 'word'}
    current_issuer = {'source_material': {'category': 'regulatory', 'issuers': ['机关乙']}}
    historical_issuer = {'known_at': old['recorded_at'], 'source_material': {
        'category': 'regulatory', 'issuers': ['机关甲']}}

    def observations():
        first = reads.sources(project, word, limit=1, summary_only=True)
        second = reads.sources(project, word, limit=1, cursor=first['next_cursor'], summary_only=True)
        return ([row['id'] for row in first['documents'] + second['documents']], first['counts'],
                [row['id'] for row in reads.sources(project, {'filters': null_type})['documents']],
                reads.regulatory_issuer_options(project, None, '机关'),
                reads.regulatory_issuer_options(project, old['recorded_at'], ''),
                [row['id'] for row in reads.sources(project, current_issuer)['documents']],
                [row['version_id'] for row in reads.sources(project, historical_issuer)['documents']])

    projected = observations()
    assert projected == (['a', 'b'], {'all': 2, 'ready': 1, 'processing': 1, 'failed': 0},
                         ['b'], {'values': ['机关乙'], 'has_more': False},
                         {'values': ['机关甲'], 'has_more': False}, ['a', 'b'], [old['version_id']])
    # Simulate an incomplete rollout, then resume in single-row transactions.
    repo._db.execute('DELETE FROM source_directory_fields WHERE project_id=?', (project,))
    assert observations() == projected
    assert backfill_source_fields(repo._db, project, batch_size=1) == 3
    assert observations() == projected
    assert backfill_source_fields(repo._db, project, batch_size=1, include_history=True) == 1
    assert backfill_source_fields(repo._db, project, batch_size=1, include_history=True) == 0
    assert observations() == projected
    repo.delete_project(project)
    assert fields() == []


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
