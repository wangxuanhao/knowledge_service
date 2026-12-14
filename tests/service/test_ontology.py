import pytest
from pathlib import Path
from rdflib import Literal, URIRef
from rdflib.namespace import XSD

from knowledge_service.services.ontology import Ontology

TTL = '''@prefix ex: <https://example.org/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
ex:Actor a owl:Class . ex:Merchant a owl:Class; rdfs:subClassOf ex:Actor .
ex:Rule a owl:Class .
ex:appliesTo a owl:ObjectProperty; rdfs:domain ex:Rule; rdfs:range ex:Actor .
'''


def test_ontology_accepts_subclass_and_rejects_wrong_relation():
    ontology = Ontology(TTL)
    records = [dict(id='r', kind='entity', type='Rule', text='规则'),
               dict(id='m', kind='entity', type='Merchant', text='商户'),
               dict(id='a', kind='relation', type='appliesTo', subject_id='r', object_id='m')]
    assert ontology.validate(records)['conforms']
    records[-1]['subject_id'] = 'm'
    assert not ontology.validate(records)['conforms']


def test_ontology_validates_attribute_domain_range_and_emits_typed_literal():
    ttl = TTL + '''@prefix sh: <http://www.w3.org/ns/shacl#> .
    @prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
    ex:employeeCount a owl:DatatypeProperty; rdfs:domain ex:Merchant; rdfs:range xsd:integer .
    ex:MerchantShape a sh:NodeShape; sh:targetClass ex:Merchant;
      sh:property [sh:path ex:employeeCount; sh:maxCount 1; sh:datatype xsd:integer] .'''
    ontology = Ontology(ttl)
    records = [
        dict(id='merchant', kind='entity', type='Merchant', text='商户'),
        dict(id='headcount', kind='attribute', type='employeeCount', text='员工数 20',
             subject_id='merchant', value=20,
             datatype='http://www.w3.org/2001/XMLSchema#integer'),
    ]

    assert ontology.validate(records)['conforms']
    assert ontology.attribute_max_count_one('employeeCount', 'Merchant')
    assert (URIRef('urn:knowledge:merchant'), URIRef('https://example.org/employeeCount'),
            Literal(20, datatype=XSD.integer)) in ontology.dataset(records)

    records[0]['type'] = 'Rule'
    assert not ontology.validate(records)['conforms']
    records[0]['type'] = 'Merchant'
    records[1]['value'] = '20'
    records[1]['datatype'] = 'http://www.w3.org/2001/XMLSchema#string'
    range_result = ontology.validate(records)
    assert not range_result['conforms']
    assert 'range' in range_result['errors'][0]['message']


def test_formal_attribute_shadows_all_legacy_values_and_satisfies_max_count():
    ttl = TTL + '''@prefix sh: <http://www.w3.org/ns/shacl#> .
    @prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
    ex:employeeCount a owl:DatatypeProperty; rdfs:domain ex:Merchant; rdfs:range xsd:integer .
    ex:MerchantShape a sh:NodeShape; sh:targetClass ex:Merchant;
      sh:property [sh:path ex:employeeCount; sh:maxCount 1; sh:datatype xsd:integer] .'''
    ontology = Ontology(ttl)
    subject = URIRef('urn:knowledge:merchant')
    predicate = URIRef('https://example.org/employeeCount')
    records = [
        dict(id='merchant', kind='entity', type='Merchant', text='商户',
             properties={'employeeCount': 1}),
        dict(id='headcount', kind='attribute', type='employeeCount', text='员工数 2',
             subject_id='merchant', value=2, datatype=str(XSD.integer)),
    ]

    graph = ontology.dataset(records)

    assert ontology.validate(records)['conforms']
    assert list(graph.objects(subject, predicate)) == [Literal(2, datatype=XSD.integer)]


def test_identical_formal_string_replaces_plain_legacy_literal_with_one_typed_literal():
    ttl = TTL + '''@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
    ex:nickname a owl:DatatypeProperty; rdfs:domain ex:Merchant; rdfs:range xsd:string .'''
    ontology = Ontology(ttl)
    subject = URIRef('urn:knowledge:merchant')
    predicate = URIRef('https://example.org/nickname')
    records = [
        dict(id='merchant', kind='entity', type='Merchant', text='商户',
             properties={'nickname': '阿福'}),
        dict(id='nickname', kind='attribute', type='nickname', text='昵称阿福',
             subject_id='merchant', value='阿福', datatype=str(XSD.string)),
    ]

    values = list(ontology.dataset(records).objects(subject, predicate))

    assert values == [Literal('阿福', datatype=XSD.string)]
    assert values[0].datatype == XSD.string


def test_legacy_property_without_formal_attribute_remains_in_dataset():
    ttl = TTL + '''@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
    ex:employeeCount a owl:DatatypeProperty; rdfs:domain ex:Merchant; rdfs:range xsd:integer .'''
    ontology = Ontology(ttl)
    subject = URIRef('urn:knowledge:merchant')
    predicate = URIRef('https://example.org/employeeCount')
    records = [dict(id='merchant', kind='entity', type='Merchant', text='商户',
                    properties={'employeeCount': 1})]

    assert list(ontology.dataset(records).objects(subject, predicate)) == [Literal(1)]


def test_local_sparql_and_no_remote_service():
    ontology = Ontology(TTL)
    result = ontology.query([], 'SELECT ?c WHERE { ?c a <http://www.w3.org/2002/07/owl#Class> }')
    assert len(result['rows']) == 3
    with pytest.raises(ValueError):
        ontology.query([], 'SELECT * WHERE { SERVICE <https://example.org> { ?s ?p ?o } }')
    with pytest.raises(ValueError):
        ontology.query([], 'DELETE WHERE { ?s ?p ?o }')


def test_invalid_turtle_and_undeclared_types():
    with pytest.raises(ValueError):
        Ontology('this is not turtle')
    assert not Ontology(TTL).validate([dict(id='x', kind='entity', type='Alien')])['conforms']


def test_shacl_constraints_enforced():
    ttl = TTL + '''@prefix sh: <http://www.w3.org/ns/shacl#> .
    ex:NameShape a sh:NodeShape; sh:targetClass ex:Merchant;
    sh:property [sh:path ex:name; sh:minCount 1] .'''
    ontology = Ontology(ttl)
    assert not ontology.validate([dict(id='m', kind='entity', type='Merchant')])['conforms']
    assert ontology.validate([dict(id='m', kind='entity', type='Merchant', properties={'https://example.org/name':'店铺'})])['conforms']


def test_shacl_violation_exposes_record_constraint_path_and_message():
    ttl = TTL + '''@prefix sh: <http://www.w3.org/ns/shacl#> .
    ex:NameShape a sh:NodeShape; sh:targetClass ex:Merchant;
    sh:property [sh:path ex:name; sh:minCount 1] .'''
    result=Ontology(ttl).validate([dict(id='merchant-1',kind='entity',type='Merchant',text='店铺')])
    assert result['violations']==[{
        'record_id':'merchant-1','constraint':'MinCountConstraintComponent',
        'path':'https://example.org/name','path_label':'name','severity':'Violation',
        'message':'Less than 1 values on <urn:knowledge:merchant-1>->ex:name',
        'value':None,
    }]


def test_shacl_cardinality_respects_nonoverlapping_business_versions():
    ontology = Ontology(TTL + '''@prefix sh: <http://www.w3.org/ns/shacl#> .
    ex:Shape a sh:NodeShape; sh:targetClass ex:Rule;
    sh:property [sh:path ex:appliesTo; sh:maxCount 1] .''')
    records = [dict(id='rule',kind='entity',type='Rule'),
               dict(id='a',kind='entity',type='Merchant'),dict(id='b',kind='entity',type='Merchant'),
               dict(id='r1',kind='relation',type='appliesTo',subject_id='rule',object_id='a',valid_from='2020-01-01',valid_until='2022-01-01'),
               dict(id='r2',kind='relation',type='appliesTo',subject_id='rule',object_id='b',valid_from='2022-01-01',valid_until='2024-01-01')]
    assert ontology.validate_timeline(records)['conforms']
    records[-1]['valid_from'] = '2021-01-01'
    assert not ontology.validate_timeline(records)['conforms']


def test_timeline_reuses_a_passing_fact_set_across_time_segments(monkeypatch):
    ontology = Ontology(TTL + '''@prefix sh: <http://www.w3.org/ns/shacl#> .
    ex:Shape a sh:NodeShape; sh:targetClass ex:Rule .''')
    validate = ontology.validate
    checked = []
    def capture(rows, **options):
        checked.append({row['id'] for row in rows})
        return validate(rows, **options)

    monkeypatch.setattr(ontology, 'validate', capture)
    records = [
        dict(id='persistent', kind='entity', type='Rule', metadata={'applicability': {
            'platforms': {'mode': 'specific', 'values': ['first']}}}),
        dict(id='temporary', kind='entity', type='Rule', valid_from='2025-01-01', valid_until='2026-01-01',
             metadata={'applicability': {'platforms': {'mode': 'specific', 'values': ['second']}}}),
    ]
    report = ontology.validate_timeline(records)
    assert report['conforms'] and report['segments_checked'] == 3
    assert checked == [{'persistent'}, {'temporary'}]


def test_timeline_proves_shape_free_facts_in_one_validation(monkeypatch):
    ontology = Ontology(TTL)
    validate = ontology.validate
    checked = []

    def capture(rows, **options):
        checked.append(len(rows))
        return validate(rows, **options)

    monkeypatch.setattr(ontology, 'validate', capture)
    rows = [dict(id='rule', kind='entity', type='Rule'),
            dict(id='store', kind='entity', type='Merchant', valid_from='2024-01-01'),
            dict(id='edge', kind='relation', type='appliesTo', subject_id='rule', object_id='store',
                 valid_from='2025-01-01', valid_until='2026-01-01')]
    assert ontology.validate_timeline(rows)['segments_checked'] == 4
    assert checked == [3]

    rows[-1]['valid_from'] = '2023-01-01'
    result = ontology.validate_timeline(rows)
    assert not result['conforms']
    assert result['valid_at'].startswith('2023-01-01')
    assert result['errors'][0]['record_id'] == 'edge'


def test_default_extraction_ontology_does_not_require_relations_from_every_mention():
    turtle=(Path(__file__).resolve().parents[2]/'knowledge_service'/'resources'/'default_ontology.ttl').read_text(encoding='utf-8')
    ontology=Ontology(turtle)
    records=[
        dict(id='document-mention',kind='entity',type='http://meituan.com/kg#RuleDocument',text='规则文档'),
        dict(id='violation-mention',kind='entity',type='http://meituan.com/kg#Violation',text='违规行为'),
    ]
    assert ontology.validate(records)['conforms']


def test_summary_exposes_label_zh_and_keeps_existing_keys():
    ttl = TTL + '''ex:Merchant rdfs:label "Merchant" ; rdfs:label "商家"@zh ; rdfs:comment "商家/商户（含主播、店铺经营者）" .
    ex:Rule rdfs:comment "平台规则" .'''
    summary = Ontology(ttl).summary()
    merchant = next(c for c in summary['classes'] if c['name'] == 'Merchant')
    assert merchant['id'] == 'https://example.org/Merchant'
    assert merchant['name'] == 'Merchant'
    assert merchant['label'] == 'Merchant'
    assert merchant['label_zh'] == '商家'
    assert merchant['label_en'] == ''
    assert merchant['description'] == '商家/商户（含主播、店铺经营者）'
    # No label at all: label falls back to the local name, Chinese lives in description.
    rule = next(c for c in summary['classes'] if c['name'] == 'Rule')
    assert rule['label'] == 'Rule' and rule['label_zh'] == '' and rule['description'] == '平台规则'


def test_summary_zh_only_label_falls_back_to_local_name():
    ttl = TTL + '''ex:Merchant rdfs:label "商家"@zh .'''
    merchant = next(c for c in Ontology(ttl).summary()['classes'] if c['name'] == 'Merchant')
    assert merchant['label'] == 'Merchant'
    assert merchant['label_zh'] == '商家'
