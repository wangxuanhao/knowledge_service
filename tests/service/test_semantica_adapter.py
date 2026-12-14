import importlib.util
from threading import Event

import pytest


def adapter():
    assert importlib.util.find_spec('knowledge_service.integrations.semantica_adapter'), 'Semantica adapter is not implemented'
    from knowledge_service.integrations import semantica_adapter
    return semantica_adapter


def test_dsv4_open_discovery_reads_complete_streamed_facts(monkeypatch):
    import json

    import httpx
    import openai

    from knowledge_service.core.llm_config import LLMConfig, bound_llm

    observed = []
    entity_response = {'entities': [{'text': '平台甲', 'type': '平台'},
                                    {'text': '商家', 'type': '经营者'}]}
    fact_response = {'facts': [{'subject': '平台甲', 'predicate': '规范', 'object': '商家',
                                'fact_kind': 'relation', 'evidence': '平台甲规范商家。'}]}

    def respond(request):
        body = json.loads(request.content)
        if not body.get('stream'):
            observed.append('entities')
            return httpx.Response(200, json={
                'id': 'entities', 'object': 'chat.completion', 'created': 1, 'model': 'dsv4',
                'choices': [{'index': 0, 'finish_reason': 'stop', 'message': {
                    'role': 'assistant', 'content': json.dumps(entity_response, ensure_ascii=False)}}],
            })
        assert request.headers['Accept'] == 'text/event-stream'
        assert body['chat_template_kwargs']['thinking'] is False
        observed.append('streamed facts')
        content = json.dumps(fact_response, ensure_ascii=False)
        events = []
        for part, finish in ((content[:45], None), (content[45:], 'stop')):
            chunk = {'id': 'facts', 'object': 'chat.completion.chunk', 'created': 2, 'model': 'dsv4',
                     'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': part},
                                  'finish_reason': finish}]}
            events.append(f'data: {json.dumps(chunk)}\n\n')
        return httpx.Response(200, headers={'Content-Type': 'text/event-stream'},
                              text=''.join(events) + 'data: [DONE]\n\n')

    class LocalOpenAI(openai.OpenAI):
        def __init__(self, **options):
            if options.get('http_client') is None:
                options['http_client'] = httpx.Client(transport=httpx.MockTransport(respond))
            super().__init__(**options)

    monkeypatch.setattr(openai, 'OpenAI', LocalOpenAI)
    with bound_llm(LLMConfig(base_url='https://dsv4-fact-stream.test/v1', model='dsv4', api_key='test-key')):
        candidates = adapter().SemanticaExtractor().discover('平台甲规范商家。', include_attributes=True)

    assert observed == ['entities', 'streamed facts']
    relation, = [item for item in candidates if item['kind'] == 'relation']
    assert relation['evidence'] == '平台甲规范商家。'
    assert relation['evidence_status'] == 'exact'


def test_missing_llm_configuration_is_explicit(monkeypatch):
    for key in ['KG_LLM_API_KEY', 'KG_LLM_BASE_URL', 'KG_LLM_MODEL']:
        monkeypatch.delenv(key, raising=False)
    mod = adapter()
    with pytest.raises(mod.ExtractionModelNotConfigured) as exc:
        mod.SemanticaExtractor().extract('Alice', None)
    assert exc.value.code == 'llm_not_configured'


def test_snapshot_rejects_invalid_time_before_loading_context_graph(monkeypatch):
    import builtins

    mod = adapter()
    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name == 'semantica.context.context_graph':
            pytest.fail('An invalid snapshot request started the expensive ContextGraph import')
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', guarded_import)
    with pytest.raises(ValueError, match='ISO'):
        mod.snapshot([], 'invalid-time')


def test_snapshot_warmup_starts_once_and_does_not_wait_for_the_import(monkeypatch):
    mod = adapter()
    started = Event()
    release = Event()

    def load():
        started.set()
        assert release.wait(timeout=5)

    monkeypatch.setattr(mod, '_load_snapshot_context_graph', load, raising=False)
    monkeypatch.setattr(mod, '_snapshot_warmup', None, raising=False)
    start_warmup = getattr(mod, 'start_snapshot_warmup', None)
    assert callable(start_warmup)
    worker = start_warmup()
    try:
        assert started.wait(timeout=5)
        assert worker.is_alive()
        assert start_warmup() is worker
    finally:
        release.set()
        worker.join(timeout=5)
    assert not worker.is_alive()


@pytest.mark.parametrize(('requested', 'expected'), [
    (None, ['entity', 'relation']),
    (['attribute', 'entity'], ['entity']),
    (['chunk'], []),
    ([], []),
])
def test_snapshot_route_queries_only_requested_graph_kinds(requested, expected):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from knowledge_service.api.knowledge import install

    class GraphService:
        data = None

        def scoped(self, project_id, scope):
            assert project_id == 'project'
            assert scope['kinds'] == expected
            assert scope['valid_at'] == '2026-01-01'
            return []

        def semantica_snapshot(self, rows, valid_at):
            assert rows == []
            assert valid_at == '2026-01-01'
            return {'nodes': [], 'edges': []}

    app = FastAPI()
    install(app, GraphService())
    with TestClient(app) as client:
        response = client.post('/api/projects/project/graph/semantica',
                               json={'kinds': requested, 'valid_at': '2026-01-01'})
        assert response.status_code == 200
        assert response.json() == {'nodes': [], 'edges': []}


def test_real_snapshot_preserves_types_parallel_edges_and_end_boundary():
    pytest.importorskip('semantica.context.context_graph')
    records = [
        dict(id='a', kind='entity', type='Person', text='Alice', metadata={'type': 'untrusted'}),
        dict(id='b', kind='entity', type='Company', text='Acme', metadata={}),
        dict(id='old', kind='relation', type='worksAt', text='Alice at Acme', subject_id='a', object_id='b',
             valid_from='2020-01-01T00:00:00+00:00', valid_until='2025-01-01T00:00:00+00:00', metadata={}),
        dict(id='other', kind='relation', type='worksAt', text='parallel evidence', subject_id='a', object_id='b', metadata={}),
        dict(id='dangling', kind='relation', type='worksAt', text='', subject_id='a', object_id='missing', metadata={}),
    ]
    before = adapter().snapshot(records, '2024-01-01T00:00:00+00:00')
    after = adapter().snapshot(records, '2025-01-01T00:00:00+00:00')
    assert before['backend'] == 'semantica'
    assert {n['id']: n['type'] for n in before['nodes']} == {'a': 'Person', 'b': 'Company'}
    assert {e['id'] for e in before['edges']} == {'old', 'other'}
    assert {e['id'] for e in after['edges']} == {'other'}


def test_extraction_uses_ontology_ids_and_linked_stable_ids(monkeypatch):
    mod = adapter()
    from knowledge_service.services.ontology import Ontology
    ont = Ontology('@prefix ex: <https://test/> . @prefix owl: <http://www.w3.org/2002/07/owl#> . ex:Person a owl:Class . ex:Company a owl:Class . ex:worksAt a owl:ObjectProperty .')
    for key, val in [('KG_LLM_API_KEY', 'test-key'), ('KG_LLM_BASE_URL', 'http://localhost:1/v1'), ('KG_LLM_MODEL', 'test')]:
        monkeypatch.setenv(key, val)
    methods = pytest.importorskip('semantica.semantic_extract.methods')
    from semantica.semantic_extract.types import Entity, Relation
    a = Entity('Alice', 'Person', 0, 5, .9)
    b = Entity('Acme', 'Company', 15, 19, .8)
    def entities(text, **kw):
        assert set(kw['entity_types']) == {'Person', 'Company'}
        assert kw['silent_fail'] is False
        return [a, b]
    def relations(text, entities, summary, relation_types, config):
        assert relation_types == ['worksAt']
        return [Relation(a, 'worksAt', b, .7)]
    monkeypatch.setattr(methods, 'extract_entities_llm', entities)
    monkeypatch.setattr(mod, '_extract_relations_guided', relations)
    results = mod.SemanticaExtractor().extract('Alice works at Acme', ont)
    assert results == mod.SemanticaExtractor().extract('Alice works at Acme', ont)
    assert [r['type'] for r in results] == ['https://test/Person', 'https://test/Company', 'https://test/worksAt']
    assert results[2]['subject_id'] == results[0]['id']
    assert results[2]['object_id'] == results[1]['id']
    assert results[2]['metadata']['confidence'] == .7
    monkeypatch.setattr(mod, '_extract_relations_guided', lambda *a, **k: [])
    assert len(mod.SemanticaExtractor().extract('Alice works at Acme', ont)) == 2
    def failure(*args, **kwargs):
        raise RuntimeError('provider failed')
    monkeypatch.setattr(methods, 'extract_entities_llm', failure)
    with pytest.raises(RuntimeError, match='抽取失败'):
        mod.SemanticaExtractor().extract('Alice works at Acme', ont)


def test_unknown_relation_queued_and_next_ontology_accepts_it(monkeypatch):
    mod=adapter()
    from knowledge_service.services.ontology import Ontology
    methods=pytest.importorskip('semantica.semantic_extract.methods')
    from semantica.semantic_extract.types import Entity,Relation
    for key in ['KG_LLM_API_KEY','KG_LLM_BASE_URL','KG_LLM_MODEL']:
        monkeypatch.setenv(key,'test')
    a,b=Entity('甲','Person',0,1,.9),Entity('乙','Person',3,4,.9)
    monkeypatch.setattr(methods,'extract_entities_llm',lambda *args,**kw:[a,b])
    monkeypatch.setattr(mod,'_extract_relations_guided',lambda *args,**kw:[Relation(a,'knows',b,.9),Relation(a,'isSubordinateTo',b,.8)])
    turtle='@prefix : <https://test/> . @prefix owl: <http://www.w3.org/2002/07/owl#> . :Person a owl:Class . :knows a owl:ObjectProperty .'
    extractor=mod.SemanticaExtractor()
    rows=extractor.extract('甲属于乙',Ontology(turtle))
    assert len(rows)==3 and len(extractor.review_candidates)==1
    assert extractor.review_candidates[0]['predicate']=='isSubordinateTo'
    assert extractor.review_candidates[0]['subject_id']==rows[0]['id']
    rows=extractor.extract('甲属于乙',Ontology(turtle+' :isSubordinateTo a owl:ObjectProperty .'))
    assert len(rows)==4 and extractor.review_candidates==[]


def test_open_discovery_uses_domain_specific_entity_types(monkeypatch):
    mod=adapter()
    for key,val in [('KG_LLM_API_KEY','test-key'),('KG_LLM_BASE_URL','http://localhost:1/v1'),('KG_LLM_MODEL','test')]:
        monkeypatch.setenv(key,val)
    methods=pytest.importorskip('semantica.semantic_extract.methods')
    providers=pytest.importorskip('semantica.semantic_extract.providers')
    monkeypatch.setattr(methods,'extract_relations_llm',lambda *a,**k:[])
    captured={}
    class FakeProvider:
        def generate_typed(self,prompt,schema,**kw):
            if schema.__name__=='_OpenEntities':
                captured['prompt']=prompt
                return schema(entities=[{'text':'美团直播平台','type':'直播平台','confidence':.95}])
            return schema(facts=[])
    monkeypatch.setattr(providers,'create_provider',lambda *a,**k:FakeProvider())
    candidates=mod.SemanticaExtractor().discover('美团直播平台开展直播业务')
    assert len(candidates)==1
    assert candidates[0]['kind']=='entity'
    assert candidates[0]['proposed_type']=='直播平台'
    assert candidates[0]['proposed_type']!='CONCEPT'
    assert candidates[0]['metadata']['extraction_method']=='llm_open_typed'
    assert 'DOMAIN-SPECIFIC' in captured['prompt']
    assert 'Use the exact published class name for type' in captured['prompt']
    assert 'For a new class in a Chinese document, write the type in Chinese' in captured['prompt']
    assert 'Prefer the full name that appears in SOURCE_DOCUMENT' in captured['prompt']
    assert 'Keep a generic role when the clause applies to that role as a group' in captured['prompt']
    assert 'named laws, regulations, standards and cited provisions' in captured['prompt']
    assert 'distinct platforms, operators, business lines and rule versions' in captured['prompt']


def test_open_discovery_matches_relations_by_text_when_types_differ(monkeypatch):
    mod=adapter()
    for key,val in [('KG_LLM_API_KEY','test-key'),('KG_LLM_BASE_URL','http://localhost:1/v1'),('KG_LLM_MODEL','test')]:
        monkeypatch.setenv(key,val)
    methods=pytest.importorskip('semantica.semantic_extract.methods')
    providers=pytest.importorskip('semantica.semantic_extract.providers')
    from semantica.semantic_extract.types import Entity, Relation
    class FakeProvider:
        def generate_typed(self,prompt,schema,**kw):
            if schema.__name__=='_OpenEntities':
                return schema(entities=[{'text':'美团直播平台','type':'直播平台','confidence':.95},
                                        {'text':'主播','type':'主播','confidence':.9}])
            return schema(facts=[{'subject':'美团直播平台','predicate':'包含','object':'主播',
                'fact_kind':'relation','confidence':.8,'evidence':'美团直播平台包含主播'}])
    # Relation discovery resolves its endpoint back to the open entity candidates.
    monkeypatch.setattr(providers,'create_provider',lambda *a,**k:FakeProvider())
    candidates=mod.SemanticaExtractor().discover('美团直播平台包含主播')
    kinds=[c['kind'] for c in candidates]
    assert kinds.count('relation')==1
    assert next(c for c in candidates if c['kind']=='relation')['proposed_type']=='包含'


def test_open_discovery_routes_entity_objects_and_scalar_values_once(monkeypatch):
    mod=adapter()
    for key in ['KG_LLM_API_KEY','KG_LLM_BASE_URL','KG_LLM_MODEL']:
        monkeypatch.setenv(key,'test')
    providers=pytest.importorskip('semantica.semantic_extract.providers')
    calls=[]
    class FakeProvider:
        def generate_typed(self,prompt,schema,**kw):
            calls.append(schema.__name__)
            if schema.__name__=='_OpenEntities':
                return schema(entities=[{'text':'账号甲','type':'账号','confidence':.95},
                    {'text':'抖音','type':'直播平台','confidence':.94}])
            return schema(facts=[
                {'subject':'账号甲','predicate':'使用平台','object':'抖音','fact_kind':'attribute',
                 'literal_type':'text','confidence':.9,'evidence':'账号甲使用抖音'},
                {'subject':'账号甲','predicate':'封禁期限','object':'7天','fact_kind':'attribute',
                 'literal_type':'duration','confidence':.88,'evidence':'封禁期限为7天'},
            ])
    monkeypatch.setattr(providers,'create_provider',lambda *a,**k:FakeProvider())
    result=mod.SemanticaExtractor().discover('账号甲使用抖音，封禁期限为7天',include_attributes=True)
    assert calls==['_OpenEntities','_OpenFacts']
    assert [item['kind'] for item in result].count('relation')==0
    attributes=[item for item in result if item['kind']=='attribute']
    assert len(attributes)==2
    platform=next(item for item in attributes if item['proposed_type']=='使用平台')
    duration=next(item for item in attributes if item['proposed_type']=='封禁期限')
    assert platform['value']=='抖音' and platform['value_type']=='text'
    assert platform['metadata']['classification_reason']=='scalar_literal'
    assert duration['value']=='7天' and duration['value_type']=='duration'
    assert all(item.get('evidence_status')=='exact' for item in attributes)


def test_open_discovery_isolates_missing_source_and_unresolved_facts(monkeypatch):
    mod=adapter()
    for key in ['KG_LLM_API_KEY','KG_LLM_BASE_URL','KG_LLM_MODEL']:
        monkeypatch.setenv(key,'test')
    providers=pytest.importorskip('semantica.semantic_extract.providers')
    class FakeProvider:
        def generate_typed(self,prompt,schema,**kw):
            if schema.__name__=='_OpenEntities':
                return schema(entities=[{'text':'账号甲','type':'账号'},
                    {'text':'正文中不存在的人','type':'负责人'}])
            return schema(facts=[
                {'subject':'账号甲','predicate':'状态','object':'封禁','fact_kind':'attribute',
                 'literal_type':'status','evidence':'伪造的证据'},
                {'subject':'账号甲','predicate':'负责人','object':'张三','fact_kind':'relation',
                 'evidence':'账号甲当前封禁'},
            ])
    monkeypatch.setattr(providers,'create_provider',lambda *a,**k:FakeProvider())
    result=mod.SemanticaExtractor().discover('账号甲当前封禁',include_attributes=True)
    assert [item['kind'] for item in result].count('entity')==1
    assert not any(item['kind'] in {'relation','attribute'} for item in result)
    exceptions=[item for item in result if item['kind']=='exception']
    assert {item['reason_code'] for item in exceptions}=={
        'entity_not_in_source','evidence_not_in_source','relation_object_not_resolved'}


def test_open_fact_predicate_matching_entity_type_becomes_exception():
    mod = adapter()
    entities = [
        {'id': 'account', 'kind': 'entity', 'text': '账号甲',
         'proposed_type': 'Ａccount   Type'},
        {'id': 'platform', 'kind': 'entity', 'text': '平台乙',
         'proposed_type': 'Platform'},
    ]
    fact = {
        'subject': '账号甲', 'predicate': 'account type', 'object': '平台乙',
        'fact_kind': 'relation', 'confidence': .87, 'evidence': '账号甲属于平台乙',
        'valid_from': '2025-01-01', 'source_context': {'page': 7},
    }

    accepted, exceptions = mod._route_open_facts(
        '账号甲属于平台乙', entities, [fact], reserved_class_names=frozenset())

    assert accepted == []
    assert len(exceptions) == 1
    exception = exceptions[0]
    assert exception['reason_code'] == 'entity_property_name_collision'
    assert exception['subject'] == '账号甲'
    assert exception['object'] == '平台乙'
    assert exception['proposed_type'] == 'account type'
    assert exception['evidence'] == '账号甲属于平台乙'
    assert exception['payload'] == fact


def test_relation_attribute_collision_quarantines_both_predicates():
    mod = adapter()
    entities = [
        {'id': 'account', 'kind': 'entity', 'text': '账号甲', 'proposed_type': '账号'},
        {'id': 'platform', 'kind': 'entity', 'text': '平台乙', 'proposed_type': '平台'},
    ]
    relation = {
        'subject': '账号甲', 'predicate': 'Ｓtatus', 'object': '平台乙',
        'fact_kind': 'relation', 'confidence': .81, 'evidence': '账号甲关联平台乙',
        'source_context': {'sentence': 1},
    }
    attribute = {
        'subject': '账号甲', 'predicate': 'status', 'object': '封禁',
        'fact_kind': 'attribute', 'literal_type': 'status', 'confidence': .92,
        'evidence': '账号甲状态为封禁', 'source_context': {'sentence': 2},
    }
    unrelated = {
        'subject': '账号甲', 'predicate': '关联', 'object': '平台乙',
        'fact_kind': 'relation', 'confidence': .95, 'evidence': '账号甲关联平台乙',
    }

    accepted, exceptions = mod._route_open_facts(
        '账号甲关联平台乙，账号甲状态为封禁', entities,
        [relation, unrelated, attribute])

    assert [(item['kind'], item['proposed_type']) for item in accepted] == [('relation', '关联')]
    assert len(exceptions) == 2
    assert {item['reason_code'] for item in exceptions} == {'relation_attribute_name_collision'}
    assert [item['payload'] for item in exceptions] == [relation, attribute]
    assert exceptions[0]['object'] == '平台乙'
    assert exceptions[1]['value'] == '封禁'


def test_open_fact_predicate_matching_reserved_baseline_class_uses_canonical_name():
    mod = adapter()
    entities = [
        {'id': 'account', 'kind': 'entity', 'text': '账号甲', 'proposed_type': '账号'},
        {'id': 'platform', 'kind': 'entity', 'text': '平台乙', 'proposed_type': '平台'},
    ]
    fact = {
        'subject': '账号甲', 'predicate': 'rule class', 'object': '平台乙',
        'fact_kind': 'relation', 'evidence': '账号甲关联平台乙',
    }

    accepted, exceptions = mod._route_open_facts(
        '账号甲关联平台乙', entities, [fact],
        reserved_class_names=frozenset({'Ｒule   Class'}))

    assert accepted == []
    assert [item['reason_code'] for item in exceptions] == ['entity_property_name_collision']


def test_open_fact_prompt_contains_normalized_reserved_names(monkeypatch):
    mod = adapter()
    captured = {}

    class FakeProvider:
        def generate_typed(self, prompt, schema, **kwargs):
            captured['prompt'] = prompt
            return schema(facts=[])

    monkeypatch.setattr(mod, '_open_fact_provider', lambda config: FakeProvider())
    entity = type('Entity', (), {'text': '账号甲', 'label': '账号'})()

    mod._extract_facts_open(
        '账号甲当前封禁', [entity],
        {'provider': 'fake', 'llm_model': 'fake', 'api_key': 'fake', 'base_url': 'fake'},
        include_attributes=False,
        reserved_class_names=frozenset({'Ｒule   Class', '账号'}))

    assert 'RESERVED_CLASS_NAMES' in captured['prompt']
    assert '"reserved_class_names": ["rule class", "账号"]' in captured['prompt']
    assert '"classify_relations_and_attributes": true' in captured['prompt']
    assert '"include_attributes": false' in captured['prompt']
    assert 'Omit scalar attributes when INCLUDE_ATTRIBUTES is false' in captured['prompt']
    assert 'Review every substantive clause and list or table entry' in captured['prompt']
    assert 'Keep distinct supported relations' in captured['prompt']
    assert 'Copy evidence that includes any condition' in captured['prompt']
    assert 'Entity co-occurrence alone is insufficient' in captured['prompt']
    assert 'Resolve references to the exact text of an entity in ENTITIES only when the source identifies a unique referent' in captured['prompt']
    assert 'Omit a relation whose subject or object cannot be identified from the source' in captured['prompt']
    assert 'Keep conditions and consequences in the evidence for the relation they qualify' in captured['prompt']
    assert 'legal basis, citation and compliance obligations' in captured['prompt']
    assert 'explicit cross-platform and cross-business links' in captured['prompt']
    assert 'publication, effective date, expiry, transition period and relative deadlines' in captured['prompt']
    assert 'A deadline for performing an action is not the validity of the rule' in captured['prompt']
    assert 'responsible party, required or prohibited action, and affected object' in captured['prompt']
    assert 'starting event, amount of time and unit' in captured['prompt']
    assert 'working days from calendar days' in captured['prompt']


def test_open_discovery_reuses_published_names_and_deduplicates_aliases(monkeypatch):
    import json
    from knowledge_service.services.ontology import Ontology

    mod = adapter()
    providers = pytest.importorskip('semantica.semantic_extract.providers')
    for key, value in [('KG_LLM_API_KEY', 'test-key'), ('KG_LLM_BASE_URL', 'http://localhost:1/v1'),
                       ('KG_LLM_MODEL', 'test')]:
        monkeypatch.setenv(key, value)
    ontology = Ontology('''
        @prefix ex: <https://test/> .
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
        @prefix skos: <http://www.w3.org/2004/02/skos/core#> .
        ex:Merchant a owl:Class ; rdfs:label "商户"@zh ; skos:altLabel "店家"@zh ; rdfs:comment "经营门店的主体" .
        ex:Service a owl:Class ; rdfs:label "服务"@zh .
        ex:Retired a owl:Class ; owl:deprecated true .
        ex:offers a owl:ObjectProperty ; rdfs:label "提供"@zh ; skos:altLabel "供应"@zh ;
            rdfs:domain ex:Merchant ; rdfs:range ex:Service .
        ex:limit a owl:DatatypeProperty ; rdfs:label "次数上限"@zh .
    ''')
    source = '甲商铺提供上门维修，核销凭证是售后审核凭据。'
    prompts = []

    class FakeProvider:
        def generate_typed(self, prompt, schema, **kwargs):
            prompts.append((prompt, json.loads(prompt.split('INPUT_JSON:\n', 1)[1])))
            if schema is mod._OpenEntities:
                return schema(entities=[dict(text='甲商铺', type='店家'), dict(text='甲商铺', type='商户'),
                                        dict(text='上门维修', type='服务'), dict(text='核销凭证', type='审核凭据')])
            fact = dict(subject='甲商铺', object='上门维修', fact_kind='relation', evidence='甲商铺提供上门维修')
            return schema(facts=[dict(fact, predicate='供应'), dict(fact, predicate='提供')])

    monkeypatch.setattr(providers, 'create_provider', lambda *a, **k: FakeProvider())
    result = mod.SemanticaExtractor().discover(
        source, ontology_summary=ontology.summary(active_only=True),
        detailed_iris={'https://test/Merchant'})

    assert [(item['kind'], item['proposed_type']) for item in result] == [
        ('entity', '商户'), ('entity', '服务'), ('entity', '审核凭据'), ('relation', '提供')]
    entity_prompt, entity_data = prompts[0]
    assert entity_data['source_document'] == source
    assert 'Copy its name field even when the source or its aliases use a different language or spelling' in entity_prompt
    assert entity_data['published_class_guidance'][0] == {
        'name': '商户', 'aliases': ['Merchant', '店家'], 'description': '经营门店的主体'}
    assert all(item['name'] != 'Retired' for item in entity_data['published_class_guidance'])
    fact_prompt, fact_data = prompts[1]
    assert fact_data['published_relation_guidance'][0] == {
        'name': '提供', 'aliases': ['offers', '供应'], 'domain': ['商户'], 'range': ['服务']}
    assert not fact_data['published_attribute_guidance']
    assert 'compatible published predicate' in fact_prompt


def test_guided_entities_receive_definitions_without_source_contamination(monkeypatch):
    mod=adapter()
    providers=pytest.importorskip('semantica.semantic_extract.providers')
    captured={}
    class FakeProvider:
        def generate_typed(self,prompt,schema,**kw):
            captured['prompt']=prompt
            return schema(entities=[{'text':'测试商户','type':'Merchant','confidence':.96,
                                     'evidence':'平台审核'}])
    monkeypatch.setattr(providers,'create_provider',lambda *a,**k:FakeProvider())
    summary={'classes':[{'id':'urn:test:Merchant','name':'Merchant','label':'Merchant',
                         'label_zh':'商户','label_en':'Merchant','description':'提供商品或服务的经营主体',
                         'parents':[]} ]}
    entities=mod._extract_entities_guided('平台审核测试商户',summary,['Merchant'],{
        'provider':'openai','llm_model':'test','api_key':'test','base_url':'http://test'})
    assert [(x.text,x.label) for x in entities]==[('测试商户','Merchant')]
    assert 'ONTOLOGY_ENTITY_GUIDANCE' in captured['prompt']
    assert 'Use only the allowed types. Omit an entity if none fits.' in captured['prompt']
    assert '提供商品或服务的经营主体' in captured['prompt']
    assert 'distinct platforms, operators, business lines and rule versions' in captured['prompt']
    assert entities[0].metadata['extraction_method']=='llm_typed_guided'
    assert entities[0].metadata['evidence']=='测试商户'


def test_guided_entities_keep_novel_type_for_human_review(monkeypatch):
    mod=adapter()
    providers=pytest.importorskip('semantica.semantic_extract.providers')
    class FakeProvider:
        def generate_typed(self,prompt,schema,**kw):
            return schema(entities=[{'text':'直播封面','type':'NEW:直播内容要素',
                                     'confidence':.88,'evidence':'直播封面'}])
    monkeypatch.setattr(providers,'create_provider',lambda *a,**k:FakeProvider())
    result=mod._extract_entities_guided('直播封面不得包含二维码',{
        'classes':[{'id':'urn:test:Merchant','name':'Merchant','label_zh':'商户',
                    'description':'经营主体','parents':[]}]},['Merchant'],{
        'provider':'openai','llm_model':'test','api_key':'test','base_url':'http://test'})
    assert len(result)==1 and result[0].label=='直播内容要素'


def test_guided_relations_map_temporal_fields_into_metadata(monkeypatch):
    mod=adapter()
    from knowledge_service.services.ontology import Ontology
    from semantica.semantic_extract import providers
    from semantica.semantic_extract.types import Entity
    captured={}
    class FakeProvider:
        def generate_typed(self,prompt,schema,**kw):
            captured['prompt']=prompt
            return schema(relations=[{'subject':'张三','predicate':'worksAt','object':'甲公司',
                'confidence':.9,'evidence':'张三任职于甲公司',
                'valid_from':'2020-01-01','valid_until':'2022-01-01','temporal_confidence':.9,
                'temporal_source_text':'自2020年起'}])
    monkeypatch.setattr(providers,'create_provider',lambda *a,**k:FakeProvider())
    ttl='@prefix : <https://test/> . @prefix owl: <http://www.w3.org/2002/07/owl#> . :Person a owl:Class . :Company a owl:Class . :worksAt a owl:ObjectProperty .'
    entities=[Entity('张三','Person',0,2),Entity('甲公司','Company',5,8)]
    relations=mod._extract_relations_guided('张三任职于甲公司',entities,Ontology(ttl).summary(),['worksAt'],{
        'provider':'openai','llm_model':'test','api_key':'test','base_url':'http://test'})
    meta=relations[0].metadata
    assert meta['valid_from']=='2020-01-01'
    assert meta['valid_until']=='2022-01-01'
    assert meta['temporal_confidence']==.9
    assert meta['temporal_source_text']=='自2020年起'
    assert meta['extraction_method']=='llm_typed_guided'
    assert 'temporal_source_text' in captured['prompt']
    assert 'valid_from' in captured['prompt']
    assert 'Use only an allowed relation type' in captured['prompt']
    assert 'Review every substantive clause and list or table entry' in captured['prompt']
    assert 'Keep distinct supported relations' in captured['prompt']
    assert 'Copy evidence that includes any condition' in captured['prompt']
    assert 'legal basis, citation and compliance obligations' in captured['prompt']
    assert 'explicit cross-platform and cross-business links' in captured['prompt']
    assert 'A deadline for performing an action is not the validity of the rule' in captured['prompt']
    assert 'responsible party, required or prohibited action, and affected object' in captured['prompt']
    assert 'starting event, amount of time and unit' in captured['prompt']


@pytest.fixture
def machine_inspection(monkeypatch):
    from semantica.semantic_extract import providers

    for key in ('KG_LLM_API_KEY', 'KG_LLM_BASE_URL', 'KG_LLM_MODEL'):
        monkeypatch.setenv(key, 'test')
    source = '晨星视觉站使用巡检机器人 Aster-1204 扫描蓝桥输送线。'
    turtle = '''
        @prefix : <https://test/> . @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
        :Machine a owl:Class ; rdfs:label "机器"@zh .
        :Conveyor a owl:Class ; rdfs:label "输送线"@zh .
        :inspects a owl:ObjectProperty ; rdfs:domain :Machine ; rdfs:range :Conveyor .
    '''
    facts = []

    class Provider:
        def generate_typed(self, prompt, schema, **kwargs):
            if 'ontology_entity_guidance' in prompt:
                return schema(entities=[
                    {'text': '晨星视觉站', 'type': 'Machine'},
                    {'text': '巡检机器人 Aster-1204', 'type': 'Machine'},
                    {'text': '蓝桥输送线', 'type': 'Conveyor'},
                ])
            return schema(relations=[{
                'subject': subject, 'predicate': 'inspects', 'object': '蓝桥输送线',
                'evidence': evidence,
            } for subject, evidence in facts])

    monkeypatch.setattr(providers, 'create_provider', lambda *args, **kwargs: Provider())
    return source, turtle, facts


@pytest.mark.parametrize(('subject', 'evidence', 'outcome'), [
    ('晨星视觉站', '晨星视觉站使用巡检机器人 Aster-1204 扫描蓝桥输送线。', 'ambiguous_roles'),
    ('巡检机器人 Aster-1204', '巡检机器人 Aster-1204 扫描蓝桥输送线', 'accepted'),
    ('巡检机器人 Aster-1204', '巡检机器人 Aster-1204 正在扫描蓝桥输送线', 'unverified_evidence'),
    ('巡检机器人 Aster-1204', '巡检机器人 Aster-1204 扫描', 'unverified_evidence'),
    ('巡检机器人 Aster-1205', '巡检机器人 Aster-1204 扫描蓝桥输送线', 'missing_endpoint'),
])
def test_guided_relation_requires_grounded_evidence_and_unambiguous_roles(machine_inspection, subject, evidence, outcome):
    from knowledge_service.services.ontology import Ontology

    source, turtle, facts = machine_inspection
    facts.append((subject, evidence))
    extractor = adapter().SemanticaExtractor()
    rows = extractor.extract(source, Ontology(turtle))
    assert {row['text'] for row in rows if row['kind'] == 'entity'} == {
        '晨星视觉站', '巡检机器人 Aster-1204', '蓝桥输送线',
    }
    edges = [row for row in rows if row['kind'] == 'relation']
    if outcome == 'accepted':
        assert [row['text'] for row in edges] == ['巡检机器人 Aster-1204 inspects 蓝桥输送线']
        assert edges[0]['metadata']['evidence'] == evidence
        assert edges[0]['metadata']['evidence_status'] == 'exact'
        assert extractor.review_candidates == []
    else:
        assert edges == []
        if outcome == 'missing_endpoint':
            assert extractor.extraction_diagnostics['skipped_missing_relation_endpoint'] == 1
        else:
            candidate, = extractor.review_candidates
            assert (candidate['subject'], candidate['object']) == (subject, '蓝桥输送线')
            assert candidate['proposed_type'] == 'https://test/inspects'
            assert candidate['reason_code'] == outcome
            assert candidate['evidence'] == source
            assert candidate['evidence_status'] == ('exact' if outcome == 'ambiguous_roles' else 'derived_window')


def test_ontology_ingestion_persists_ambiguous_inspection_as_pending(tmp_path, machine_inspection):
    from fastapi.testclient import TestClient
    from knowledge_service.api import create_app
    from knowledge_service.integrations.embeddings import HashingEncoder
    from ontology_seed import seed_project_ontology

    source, turtle, facts = machine_inspection
    robot_quote = '巡检机器人 Aster-1204 扫描蓝桥输送线'
    facts.extend([('晨星视觉站', source), ('巡检机器人 Aster-1204', robot_quote)])
    with TestClient(create_app(tmp_path / 'inspection.sqlite', HashingEncoder())) as client:
        created = client.post('/api/projects', json={'name': '设备巡检', 'use_default_ontology': False})
        assert created.status_code == 201, created.text
        project = created.json()['id']
        base = f'/api/projects/{project}'
        seed_project_ontology(client, base, turtle)
        profile = client.post('/api/model-profiles', json={
            'kind': 'llm', 'name': 'Inspection fixture', 'model': 'test',
            'base_url': 'https://example.invalid/v1', 'api_key': 'test',
        })
        assert profile.status_code == 201, profile.text
        binding = client.patch(base + '/model-config', json={'kind': 'llm', 'model_id': profile.json()['id']})
        assert binding.status_code == 200, binding.text
        response = client.post(base + '/documents', json={'title': '设备关系', 'text': source})
        repository = client.app.state.service.repository
        assert response.status_code == 201, (response.text, repository.list_ingest_runs(project))
        relations = [row for row in repository.current_records(project) if row['kind'] == 'relation']
        assert [row['text'] for row in relations] == ['巡检机器人 Aster-1204 inspects 蓝桥输送线']
        pending, = [row for row in repository.list_assertions(project, status='pending') if row['kind'] == 'relation']
        assert pending['payload']['subject'] == '晨星视觉站'
        assert pending['payload']['reason_code'] == 'ambiguous_roles'
        assert pending['quote'] == source
        accepted, = repository.list_assertions(project, canonical_record_id=relations[0]['id'], status='accepted')
        assert accepted['quote'] == robot_quote
        start = source.index(robot_quote)
        assert (accepted['start_char'], accepted['end_char']) == (start, start + len(robot_quote))


def test_extracted_validity_promotes_iso_and_guards_phrases_and_intervals():
    mod=adapter()
    iso=mod._extracted_validity({'valid_from':'2020-01-01','valid_until':'2022-01-01','temporal_confidence':.9})
    assert iso==('2020-01-01T00:00:00.000000Z','2022-01-01T00:00:00.000000Z')
    phrase={'valid_from':'自2020年起','valid_until':'2022-01-01','temporal_confidence':.9}
    vf,vu=mod._extracted_validity(phrase)
    assert vf is None and vu=='2022-01-01T00:00:00.000000Z'
    assert phrase['valid_from_text']=='自2020年起'
    inverted={'valid_from':'2022-01-01','valid_until':'2020-01-01','temporal_confidence':.9}
    assert mod._extracted_validity(inverted)==(None,None)
    low={'valid_from':'2020-01-01','valid_until':'2022-01-01','temporal_confidence':.4}
    assert mod._extracted_validity(low)==(None,None)
    assert mod._extracted_validity({})==(None,None)


def test_extract_relation_record_carries_extracted_validity(monkeypatch):
    mod=adapter()
    from knowledge_service.services.ontology import Ontology
    methods=pytest.importorskip('semantica.semantic_extract.methods')
    from semantica.semantic_extract.types import Entity,Relation
    for key in ['KG_LLM_API_KEY','KG_LLM_BASE_URL','KG_LLM_MODEL']:
        monkeypatch.setenv(key,'test')
    a,b=Entity('张三','Person',0,2,.9),Entity('甲公司','Company',5,8,.9)
    monkeypatch.setattr(methods,'extract_entities_llm',lambda *args,**kw:[a,b])
    def relations(text,entities,summary,relation_types,config):
        return [Relation(a,'worksAt',b,.9,metadata={
            'valid_from':'2020-01-01','valid_until':'2022-01-01','temporal_confidence':.9,
            'temporal_source_text':'自2020年起'})]
    monkeypatch.setattr(mod,'_extract_relations_guided',relations)
    ttl='@prefix : <https://test/> . @prefix owl: <http://www.w3.org/2002/07/owl#> . :Person a owl:Class . :Company a owl:Class . :worksAt a owl:ObjectProperty .'
    rows=mod.SemanticaExtractor().extract('张三任职于甲公司',Ontology(ttl))
    relation=next(r for r in rows if r['kind']=='relation')
    assert relation['valid_from']=='2020-01-01T00:00:00.000000Z'
    assert relation['valid_until']=='2022-01-01T00:00:00.000000Z'
    assert relation['metadata']['temporal_source_text']=='自2020年起'
    assert relation['metadata']['confidence']==.9
