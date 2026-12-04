"""PostgreSQL checks for the bounded attribute side of local graph reads."""
from types import SimpleNamespace

from knowledge_service.repository import Repository
from knowledge_service.repository.entity_attributes import EntityAttributeReads
from knowledge_service.repository.scoped_reads import ScopedReads
from knowledge_service.services.evidence import evidence
from knowledge_service.services.graph_sessions import GraphSessions


def test_graph_material_scope_matches_one_frozen_source_and_keeps_edge_endpoints(tmp_path):
    repo = Repository(tmp_path / 'graph-materials')
    project = repo.create_project('图谱来源')['id']
    repo.put_batch(project, [
        {'id': 'a', 'kind': 'entity', 'type': 'Thing', 'text': '甲'},
        {'id': 'b', 'kind': 'entity', 'type': 'Thing', 'text': '乙'},
        {'id': 'c', 'kind': 'entity', 'type': 'Thing', 'text': '无来源'},
    ])
    relation = repo.put_record(project, {
        'id': 'relation', 'kind': 'relation', 'type': 'appliesTo',
        'subject_id': 'a', 'object_id': 'b', 'text': '甲适用乙',
        'metadata': {'material_category': 'platform_rule'},
    })
    attribute = repo.put_record(project, {'id': 'value', 'kind': 'attribute', 'type': 'description',
        'subject_id': 'a', 'text': '说明', 'value': '说明',
        'datatype': 'http://www.w3.org/2001/XMLSchema#string'})
    for kind, issuer in [('law', '甲机关'), ('standard', '乙机关')]:
        doc = repo.put_record(project, {'id': kind, 'kind': 'document', 'text': '甲适用乙',
            'metadata': {'material_category': 'regulatory', 'regulatory_type': kind,
                         'regulatory_issuer': issuer}})
        for fact in (relation, attribute):
            assertion = repo.create_assertion(project, {'id': kind + '-' + fact['id'], 'kind': fact['kind'],
                'document_id': doc['id'], 'document_version_id': doc['version_id'],
                'payload': {}, 'actor': 'test'})
            repo.transition_assertion(project, assertion['id'], 1, 'accepted', 'approved', 'test',
                                      canonical_record_id=fact['id'])
            event = repo.list_assertion_events(project, assertion['id'])[-1]
            repo.add_record_version_assertion(project, fact['id'], fact['version_id'],
                                              assertion['id'], event['id'])
    reads = ScopedReads(repo)
    matched = {'source_material': {'category': 'regulatory', 'types': ['standard'], 'issuers': ['乙机关']}}
    assert {row['id'] for row in reads.page(project, matched, kinds=['entity', 'relation'])['records']} == {
        'a', 'b', 'relation'}
    assert [row['id'] for row in reads.neighbors(project, matched, ['a'])['records']
            if row['kind'] == 'relation'] == ['relation']
    sessions = GraphSessions(repo)
    session = sessions.create(project, matched)
    assert (session['entity_count'], session['relation_count']) == (2, 1)
    details = evidence(SimpleNamespace(repository=repo), project, 'relation', matched)
    assert [item['id'] for item in details['assertions']] == ['standard-relation']
    assert [item['regulatory_issuer'] for item in details['documents']] == ['乙机关']
    attributes = EntityAttributeReads(repo)
    _, (value,) = attributes.value_page(project, 'a', matched, limit=10, preview_length=100)
    assert (value['documents'], value['assertions']) == (1, 1)
    sources = attributes.source_page(project, 'value', attribute['version_id'], matched, limit=10)
    assert [source['assertion_id'] for source in sources] == ['standard-value']
    mismatched = {'source_material': {**matched['source_material'], 'issuers': ['甲机关']}}
    assert reads.page(project, mismatched, kinds=['entity', 'relation'])['records'] == []
    historical = {**matched, 'known_at': event['created_at']}
    repo.transition_assertion(project, 'standard-relation', 2, 'superseded', 'withdrawn', 'later')
    historical_details = evidence(SimpleNamespace(repository=repo), project, 'relation', historical)
    assert [(item['id'], item['status'], item['decision_reason']) for item in historical_details['assertions']] == [
        ('standard-relation', 'accepted', 'approved')]


def test_local_graph_attributes_keep_scope_seed_priority_and_historical_version(tmp_path):
    repo = Repository(tmp_path / 'local-graph-attributes')
    project = repo.create_project('局部图属性')['id']
    repo.put_batch(project, [
        {'id': 'a', 'kind': 'entity', 'text': '甲', 'metadata': {'region': '北京'}},
        {'id': 'b', 'kind': 'entity', 'text': '乙', 'metadata': {'region': '北京'}},
        {'id': 'c', 'kind': 'entity', 'text': '丙', 'metadata': {'region': '上海'}},
        {'id': 'attribute-a', 'kind': 'attribute', 'subject_id': 'a', 'type': 'urn:amount', 'text':'金额1',
         'value': 1, 'datatype': 'http://www.w3.org/2001/XMLSchema#integer', 'metadata': {'region': '北京'}},
        {'id': 'attribute-b', 'kind': 'attribute', 'subject_id': 'b', 'type': 'urn:amount', 'text':'金额2',
         'value': 2, 'datatype': 'http://www.w3.org/2001/XMLSchema#integer', 'metadata': {'region': '北京'}},
        {'id': 'attribute-c', 'kind': 'attribute', 'subject_id': 'c', 'type': 'urn:amount', 'text':'金额3',
         'value': 3, 'datatype': 'http://www.w3.org/2001/XMLSchema#integer', 'metadata': {'region': '北京'}},
    ])
    reads = ScopedReads(repo)
    scope = {'filters': {'field': 'metadata.region', 'op': 'eq', 'value': '北京'}}
    limited = reads.entity_attributes(project, scope, ['b', 'a', 'c'], limit=1)
    assert [row['id'] for row in limited['records']] == ['attribute-b']
    assert limited['truncated'] is True
    complete = reads.entity_attributes(project, scope, ['a', 'b', 'c'])
    assert [row['id'] for row in complete['records']] == ['attribute-a', 'attribute-b']
    assert complete['truncated'] is False
    original = repo.get_record(project, 'attribute-a')
    editable = {key:value for key,value in original.items()
                if key not in {'project_id','version','version_id','recorded_at','superseded_at'}}
    repo.put_record(project, {**editable, 'value': 10}, expected_version=original['version'])
    historical = reads.entity_attributes(project, {**scope, 'known_at': original['recorded_at']}, ['a'])
    assert historical['records'][0]['version_id'] == original['version_id']
    assert historical['records'][0]['value'] == 1
