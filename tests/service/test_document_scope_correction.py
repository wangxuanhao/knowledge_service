"""Scope corrections preserve frozen sources and publish one atomic revision."""
import pytest
from fastapi.testclient import TestClient

from knowledge_service.api import create_app
from knowledge_service.integrations.embeddings import HashingEncoder
from knowledge_service.repository.regulatory_comparison import RegulatoryComparisonStore
from knowledge_service.repository.scoped_reads import ScopedReads
from knowledge_service.repository.source_store import SourceStore
from knowledge_service.utils.attributes import primitive_datatype
from test_document_reprocessing import saved_document, submit


@pytest.fixture
def setup(tmp_path):
    app = create_app(tmp_path / 'scope-correction', encoder=HashingEncoder())
    return app, TestClient(app), app.state.service.repository


def scope(platform):
    return {'platforms': {'mode': 'specific', 'values': [platform]}}


def request(client, project, document, action, changes, **kwargs):
    return client.post(f'/api/projects/{project}/documents/{document["id"]}/scope-correction/{action}',
        json={'expected_version': document['version'], 'changes': changes, **kwargs})


def apply(client, project, document, changes, preview):
    return request(client, project, document, 'apply', changes,
                   preview_fingerprint=preview['preview_fingerprint'], reason='纠正资料登记信息')


def test_preview_and_apply_revise_inherited_chunks_and_preserve_original_source(setup):
    app, client, repo = setup
    project, old, _, _ = saved_document(app)
    url = f'/api/projects/{project}/records/{old["id"]}'
    assert client.get(url).json()['scope_correction_available'] is True
    assert 'scope_correction_available' not in client.get(url, params={'known_at': old['recorded_at']}).json()
    original = old['metadata']['source_document_version_id']
    chunk, = repo.document_chunks(project, old['id'])
    source = SourceStore(repo)
    original_location = source.locate(project, original, chunk_version_id=chunk['version_id'])
    assert original_location['spans']
    overrides = repo.put_record(project, {'kind': 'chunk', 'text': '独立范围', 'source_id': old['id'],
        'metadata': {'applicability': scope('京东')}})
    changes = {'applicability': scope('淘宝'), 'valid_from': '2026-01-01', 'valid_until': '2027-01-01',
               'material_category': 'regulatory', 'regulatory_issuer': '国家市场监督管理总局'}
    response = request(client, project, old, 'preview', changes)
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview['after']['applicability']['platforms'] == scope('淘宝')['platforms']
    assert preview['impact']['chunks']['count'] == 2
    assert repo.get_record(project, old['id'])['version_id'] == old['version_id']

    response = apply(client, project, old, changes, preview)
    assert response.status_code == 200, response.text
    new = response.json()['document']
    current = repo.get_record(project, chunk['id'])
    assert new['version'] == old['version'] + 1
    assert new['recorded_at'] == current['recorded_at']
    assert current['valid_from'] == new['valid_from'] == '2026-01-01T00:00:00.000000Z'
    assert current['valid_until'] == new['valid_until'] == '2027-01-01T00:00:00.000000Z'
    assert new['metadata']['source_document_version_id'] == original
    assert current['metadata']['source_document_version_id'] == original
    assert current['metadata']['source_version_id'] == new['version_id']
    assert current['metadata']['material_category'] == 'regulatory'
    assert current['metadata']['regulatory_issuer'] == '国家市场监督管理总局'
    assert current['metadata']['applicability']['platforms'] == scope('淘宝')['platforms']
    assert repo.get_record(project, overrides['id'])['metadata']['applicability']['platforms'] == scope('京东')['platforms']
    archived = repo.get_record_version(project, chunk['version_id'])
    assert archived['valid_from'] is None and archived['text'] == current['text']
    assert archived['metadata']['source_version_id'] == chunk['metadata']['source_version_id']
    assert archived['superseded_at'] == new['recorded_at']
    assert source.locate(project, original, chunk_version_id=chunk['version_id']) == original_location
    assert len(source.locate(project, original, chunk_version_id=current['version_id'])['spans']) == len(original_location['spans'])
    assert app.state.source_documents.get(project, original)['document_id'] == old['id']
    assert apply(client, project, old, changes, preview).status_code == 409


def test_apply_rechecks_impact_and_queued_reprocessing(setup):
    app, client, repo = setup
    project, old, _, _ = saved_document(app)
    changes = {'applicability': scope('淘宝')}
    preview = request(client, project, old, 'preview', changes).json()
    repo.create_assertion(project, {'id': 'fresh-candidate', 'kind': 'entity',
        'document_id': old['id'], 'document_version_id': old['version_id'], 'payload': {'name': '候选'}})
    stale = apply(client, project, old, changes, preview)
    assert stale.status_code == 409, stale.text
    assert stale.json()['detail']['code'] == 'scope_correction_preview_changed'

    preview = request(client, project, old, 'preview', changes).json()
    assert preview['impact']['pending_assertions']['items'][0]['id'] == 'fresh-candidate'
    assert submit(client, project, old['id']).status_code == 202
    response = apply(client, project, old, changes, preview)
    assert response.status_code == 409, response.text
    assert response.json()['detail']['code'] == 'scope_correction_active_task'
    assert repo.get_record(project, old['id'])['version_id'] == old['version_id']


def test_scope_invalidates_current_comparison_but_preserves_confirmed_pinned_evidence(setup):
    app, client, repo = setup
    project, old, _, _ = saved_document(app)
    _, regulation, _, _ = saved_document(app, '监管条款', project=project)
    category = {'material_category': 'regulatory'}
    preview = request(client, project, regulation, 'preview', category).json()
    assert apply(client, project, regulation, category, preview).status_code == 200
    rule, = repo.document_chunks(project, old['id'])
    clause, = repo.document_chunks(project, regulation['id'])
    store = RegulatoryComparisonStore(repo)
    assert store.link(project, clause, rule, '淘宝', '人工确认', 'reviewer')
    historic, = store.listing(project, document=old['id'])

    changes = {'applicability': scope('京东')}
    preview = request(client, project, old, 'preview', changes).json()
    assert preview['impact']['regulatory_comparisons']['items'][0]['disposition'] == 'needs_review'
    assert preview['impact']['related_documents']['items'][0]['id'] == regulation['id']
    response = apply(client, project, old, changes, preview)
    assert response.status_code == 200, response.text
    active, = store.listing(project, document=old['id'], status='pending')
    assert active['id'] == historic['id']
    assert active['scope_review']['status'] == 'needs_review'
    assert active['status'] == 'confirmed'
    assert active['reviewed_by'] == 'reviewer'
    assert active['rule_chunk_version'] == rule['version_id']
    review_url = f'/api/projects/{project}/regulatory-comparison/reviews/{active["id"]}/scope-review'
    decision = {'expected_document_version_id': response.json()['document']['version_id'],
                'reason': '已使用当前切片重新对照'}
    reviewed = client.post(review_url, json=decision)
    assert reviewed.status_code == 200, reviewed.text
    assert store.listing(project, document=old['id'], status='pending') == []
    archived, = store.listing(project, document=old['id'], status='confirmed')
    assert archived['rule_chunk_version'] == rule['version_id']
    assert archived['scope_review']['status'] == 'reviewed'
    assert client.post(review_url, json=decision).status_code == 409

def test_business_and_audience_correction_preserves_confirmed_cross_role_evidence(setup):
    app, client, repo = setup
    project, old, _, _ = saved_document(app)
    _, regulation, _, _ = saved_document(app, '监管条款', project=project)
    law_scope = {**scope('淘宝'), 'businesses': {'mode': 'specific', 'values': ['电商平台治理']},
                 'audiences': {'mode': 'specific', 'values': ['网络交易平台经营者']}}
    changes = {'material_category': 'regulatory', 'applicability': law_scope}
    preview = request(client, project, regulation, 'preview', changes).json()
    assert apply(client, project, regulation, changes, preview).status_code == 200
    rule, = repo.document_chunks(project, old['id'])
    clause, = repo.document_chunks(project, regulation['id'])
    store = RegulatoryComparisonStore(repo)
    assert store.link(project, clause, rule, '淘宝', '人工确认', 'reviewer')
    confirmed, = store.listing(project, document=old['id'], status='confirmed')
    store.add(project, clause, '', '待审核候选', [rule], True)
    pending, = store.listing(project, document=old['id'], status='pending')

    changes = {'applicability': {**scope('淘宝'),
               'businesses': {'mode': 'specific', 'values': ['商户入驻']},
               'audiences': {'mode': 'specific', 'values': ['商户']}}}
    preview = request(client, project, old, 'preview', changes).json()
    impacts = {item['id']: item for item in preview['impact']['regulatory_comparisons']['items']}
    assert impacts[confirmed['id']]['disposition'] == 'preserve_pin'
    assert impacts[confirmed['id']]['basis'] is None
    assert impacts[pending['id']]['basis'] == 'source_revision'
    response = apply(client, project, old, changes, preview)
    assert response.status_code == 200, response.text
    active, = store.listing(project, document=old['id'], status='confirmed')
    assert active['id'] == confirmed['id'] and active['scope_review'] is None
    assert active['rule_chunk_version'] == rule['version_id']
    assert active['regulation_chunk_version'] == clause['version_id']


def test_filling_unknown_descriptive_tags_preserves_assertion_pins(setup):
    app, client, repo = setup
    project, document, _, _ = saved_document(app)
    chunk, = repo.document_chunks(project, document['id'])
    source_version = document['metadata']['source_document_version_id']
    original_location = SourceStore(repo).locate(project, source_version, chunk_version_id=chunk['version_id'])
    fact = repo.put_record(project, {'kind': 'entity', 'text': '餐饮食品经营者'})
    desired = {'businesses': {'mode': 'specific', 'values': ['餐饮']},
               'audiences': {'mode': 'specific', 'values': ['餐饮经营者']}}
    disjoint = {'businesses': {'mode': 'specific', 'values': ['个人数据保护']}}

    def assertion(identifier, applicability=None):
        payload = {'name': identifier}
        if applicability is not None:
            payload['metadata'] = {'applicability': applicability}
        return repo.create_assertion(project, {'id': identifier, 'kind': 'entity', 'document_id': document['id'],
            'document_version_id': document['version_id'], 'payload': payload, 'quote': document['text']})

    inferred = assertion('inherited')
    repo.transition_assertion(project, inferred['id'], inferred['decision_version'], 'accepted',
                              '人工核实原文', 'reviewer', canonical_record_id=fact['id'])
    event = repo.list_assertion_events(project, inferred['id'])[-1]
    repo.add_record_version_assertion(project, fact['id'], fact['version_id'], inferred['id'], event['id'])
    original_support = repo.current_source_contexts(project, [fact['id']])[fact['id']]
    assert original_support[0]['document_version_id'] == document['version_id']
    assertion('compatible', desired)
    assertion('disjoint', disjoint)

    changes = {'applicability': desired}
    preview = request(client, project, document, 'preview', changes).json()
    assert {row['id']: row['disposition'] for row in preview['impact']['pending_assertions']['items']} == {
        'compatible': 'preserve_pin', 'disjoint': 'needs_review',
    }
    assert preview['impact']['entities']['items'][0]['disposition'] == 'preserve_pin'
    response = apply(client, project, document, changes, preview)
    assert response.status_code == 200, response.text
    assert repo.get_assertion(project, 'inherited')['status'] == 'accepted'
    assert repo.get_assertion(project, 'compatible')['status'] == 'pending'
    assert repo.get_assertion(project, 'disjoint')['status'] == 'contradicting'
    assert repo.current_source_contexts(project, [fact['id']])[fact['id']] == original_support
    assert response.json()['document']['metadata']['source_document_version_id'] == source_version
    assert SourceStore(repo).locate(project, source_version, chunk_version_id=chunk['version_id']) == original_location
    current, = repo.document_chunks(project, document['id'])
    assert all(current['metadata']['applicability'][name] == value for name, value in desired.items())


def test_rechecks_only_the_edited_source_and_preserves_other_and_manual_support(setup):
    app, client, repo = setup
    project, old, _, _ = saved_document(app)
    other_source = repo.put_record(project, {'kind': 'document', 'text': '另一份资料'})
    first = repo.put_record(project, {'kind': 'entity', 'text': '共享实体'})
    second = repo.put_record(project, {'kind': 'entity', 'text': '另一个实体'})
    relation = repo.put_record(project, {'kind': 'relation', 'type': 'relates_to', 'text': '共享关系',
        'subject_id': first['id'], 'object_id': second['id']})
    attr = repo.put_record(project, {'kind': 'attribute', 'type': 'limit', 'text': '属性',
        'subject_id': first['id'], 'value': 3, 'datatype': primitive_datatype(3)})
    with repo.unit_of_work():
        manual = repo._put(project, {'kind': 'entity', 'text': '人工实体'}, manual_actor='审查员')

    def accept(assertion_id, source, fact):
        pending = repo.create_assertion(project, {'id': assertion_id, 'kind': fact['kind'],
            'document_id': source['id'] if source else None,
            'document_version_id': source['version_id'] if source else None,
            'payload': {'metadata': {'applicability': scope('淘宝')}},
            'quote': source['text'] if source else fact['text']})
        repo.transition_assertion(project, pending['id'], pending['decision_version'], 'accepted',
                                  '人工核实原文', 'reviewer', canonical_record_id=fact['id'])
        event = repo.list_assertion_events(project, pending['id'])[-1]
        return repo.add_record_version_assertion(project, fact['id'], fact['version_id'],
                                                  pending['id'], event['id'])

    accept('shared-1', old, first)
    accept('shared-2', other_source, first)
    accept('relation-1', old, relation)
    accept('attribute-1', old, attr)
    accept('manual-document', old, manual)
    known_at = accept('manual-declaration', None, manual)['created_at']
    reads = ScopedReads(repo)
    platform_rules = {'source_material': {'category': 'platform_rule'}}
    visible_kinds = ['entity', 'relation', 'attribute']
    visible = {row['id'] for row in reads.page(project, platform_rules, kinds=visible_kinds)['records']}
    assert visible == {first['id'], second['id'], relation['id'], attr['id'], manual['id']}
    changes = {'applicability': scope('京东')}
    response = request(client, project, old, 'preview', changes)
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview['impact']['entities']['count'] == 2
    assert preview['impact']['relations']['items'][0]['id'] == relation['id']
    assert preview['impact']['attributes']['items'][0]['id'] == attr['id']
    assert preview['impact']['related_documents']['items'][0]['id'] == other_source['id']
    response = apply(client, project, old, changes, preview)
    assert response.status_code == 200, response.text
    new = response.json()['document']
    for assertion_id in ('shared-1', 'relation-1', 'attribute-1', 'manual-document'):
        source = repo.get_assertion(project, assertion_id)
        assert source['status'] == 'contradicting'
        assert source['document_version_id'] == old['version_id']
        assert [event['to_status'] for event in repo.list_assertion_events(project, assertion_id)] == [
            'pending', 'accepted', 'contradicting']
    assert repo.get_assertion(project, 'shared-2')['status'] == 'accepted'
    assert repo.get_assertion(project, 'manual-declaration')['status'] == 'accepted'
    with pytest.raises(ValueError, match='按当前资料重新处理'):
        repo.transition_assertion(project, 'shared-1', 3, 'accepted', '误用旧范围', 'reviewer',
                                  canonical_record_id=first['id'])
    assert repo.get_record(project, first['id'])['version_id'] == first['version_id']
    assert repo.get_record(project, manual['id'])['version_id'] == manual['version_id']
    assert {row['id'] for row in reads.page(project, platform_rules, kinds=visible_kinds)['records']} == {first['id']}
    assert {row['id'] for row in reads.page(project, {**platform_rules, 'known_at': known_at},
                                          kinds=visible_kinds)['records']} == visible
    audit = repo.get_artifact('document_scope_correction', new['metadata']['scope_correction']['id'])
    assert audit['previous_version_id'] == old['version_id']
    assert audit['document_version_id'] == new['version_id']
    assert audit['reviews']['attributes'] == [attr['id']]


def test_explicitly_cleared_business_date_stays_empty_when_reprocessed(setup):
    app, client, repo = setup
    project, old, _, _ = saved_document(app)
    record = {key: value for key, value in old.items()
              if key not in {'project_id', 'version', 'version_id', 'recorded_at', 'superseded_at'}}
    record['valid_from'] = record['metadata']['published_at'] = '2026-01-01'
    old = repo.put_record(project, record, expected_version=old['version'])
    changes = {'valid_from': None}
    preview = request(client, project, old, 'preview', changes).json()
    response = apply(client, project, old, changes, preview)
    assert response.status_code == 200, response.text
    new = response.json()['document']
    queued = submit(client, project, new['id'])
    assert queued.status_code == 202, queued.text
    assert queued.json()['batch']['settings']['valid_from'] is None
    assert queued.json()['batch']['settings']['published_at'] is not None

@pytest.mark.parametrize('changes', [
    {'material_category': 'platform_rule'},
    {'valid_from': '2027-01-01'},
    {'regulatory_issuer': '更正后的发布机关'},
])
def test_source_qualification_uses_current_support_without_losing_the_historical_pin(setup, changes):
    _, client, repo = setup
    project = repo.create_project('来源限定图谱')['id']
    applicability = scope('淘宝')
    old = repo.put_record(project, {'kind': 'document', 'text': '原文',
        'valid_from': '2025-01-01', 'metadata': {'applicability': applicability,
            'material_category': 'regulatory', 'regulatory_issuer': '原发布机关'}})
    fact = repo.put_record(project, {'kind': 'entity', 'type': 'Thing', 'text': '规则实体',
        'valid_from': '2025-01-01', 'metadata': {'applicability': applicability}})
    assertion = repo.create_assertion(project, {'id': 'pinned-fact', 'kind': 'entity',
        'document_id': old['id'], 'document_version_id': old['version_id'],
        'payload': {'valid_from': old['valid_from'], 'metadata': {'applicability': applicability}}})
    repo.transition_assertion(project, assertion['id'], 1, 'accepted', '原确认', 'reviewer',
                              canonical_record_id=fact['id'])
    event = repo.list_assertion_events(project, assertion['id'])[-1]
    mapping = repo.add_record_version_assertion(project, fact['id'], fact['version_id'], assertion['id'], event['id'])

    reads = ScopedReads(repo)
    query = {'source_material': {'category': 'regulatory', 'issuers': ['原发布机关']},
             'applicability': applicability, 'valid_at': '2026-01-01'}
    assert [row['id'] for row in reads.page(project, query, kinds=['entity'])['records']] == [fact['id']]
    preview = request(client, project, old, 'preview', changes).json()
    response = apply(client, project, old, changes, preview)
    assert response.status_code == 200, response.text
    assert reads.page(project, query, kinds=['entity'])['records'] == []
    history = reads.page(project, {**query, 'known_at': mapping['created_at']}, kinds=['entity'])
    assert [row['version_id'] for row in history['records']] == [fact['version_id']]
    assert repo.get_assertion(project, assertion['id'])['document_version_id'] == old['version_id']
