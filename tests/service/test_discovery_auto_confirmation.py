from collections import Counter
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from knowledge_service.services.discovery_auto_confirmation import select_confirmable


def item(key, kind, name, *, quote=None, **fields):
    return {
        'id': key, 'kind': kind, 'text': name, 'proposed_type': name,
        'assertion_status': 'pending', 'evidence': quote or name, **fields,
    }


class PublishedTerms:
    def match(self, candidate):
        if candidate['proposed_type'] == '待定义':
            return None
        return {'target_iri': 'urn:test:' + candidate['proposed_type']}


def test_archived_platform_rule_can_cite_named_agreements_and_audiences():
    from knowledge_service.services.discovery_auto_confirmation import _source_bound_relation

    title = '【已失效】《商家货款结算日期细则》（20260117版本于20260323失效）'
    subject = {'text': '商家货款结算日期细则'}
    source = {'metadata': {'title': title, 'material_category': 'platform_rule'}}
    rule = {'proposed_type': '适用对象', 'document_title': title}
    assert _source_bound_relation(rule, subject, {'text': '全球购商家'},
                                  '本细则适用于小店商家、即时零售商家及全球购商家。', source) == '适用对象'
    assert _source_bound_relation(rule, {'text': '其他结算细则'}, {'text': '全球购商家'},
                                  '本细则适用于小店商家、即时零售商家及全球购商家。', source) is None
    citation = {'proposed_type': '依据', 'document_title': title}
    assert _source_bound_relation(citation, subject, {'text': '电子商务开放平台店铺服务协议'},
                                  '根据《电子商务开放平台店铺服务协议》之规定 ，特制定《商家货款结算日期细则》。',
                                  source) == '依据'
    assert _source_bound_relation(citation, subject, {'text': '电子商务开放平台店铺服务协议'},
                                  '本细则不依据《电子商务开放平台店铺服务协议》制定。', source) is None


def test_category_path_supports_each_direct_edge_in_order():
    from knowledge_service.services.discovery_auto_confirmation import _source_bound_relation

    candidate = {'proposed_type': '包含子类目'}
    quote = '海鲜水产 >> 海鲜水产卡券/礼盒 >> 大闸蟹卡券'
    source = {'metadata': {'material_category': 'platform_rule'}}
    parent, child = {'text': '海鲜水产卡券/礼盒'}, {'text': '大闸蟹卡券'}
    assert _source_bound_relation(candidate, parent, child, quote, source) == '包含'
    assert _source_bound_relation(candidate, child, parent, quote, source) is None
    assert _source_bound_relation(candidate, {'text': '海鲜水产'}, child, quote, source) is None
    assert _source_bound_relation(candidate, parent, child, '示例：' + quote, source) is None


def test_standard_citations_use_the_section_and_exact_standard_version():
    from knowledge_service.services.discovery_auto_confirmation import _source_bound_relation

    title = '移动终端设备产品品质抽检检验要求'
    quote = 'GB 4943.1-2011 信息技术设备安全要求'
    text = (
        '# 移动终端设备产品品质抽检检验要求\n\n'
        '第一条【适用范围】\n本标准适用于移动终端设备。\n\n'
        '第二条【检验依据】\n凡是标注日期的文件使用列明版本。\n' + quote
        + '\n\n第三条【检验项目】\n' + quote
    )
    doc = {'text': text, 'metadata': {'title': title, 'material_category': 'platform_rule'}}
    row = {'proposed_type': '检验依据', 'document_title': title, 'assertion_start_char': text.index(quote)}
    subject, standard = {'text': '移动终端设备'}, {'text': 'GB 4943.1-2011'}
    assert _source_bound_relation(row, subject, standard, quote, doc) == '依据'
    assert _source_bound_relation(row, subject, {'text': 'GB 4943.1'}, quote, doc) is None
    assert _source_bound_relation(row, subject, {'text': 'GB 4943.1-2012'}, quote, doc) is None
    assert _source_bound_relation(row, {'text': '其他设备'}, standard, quote, doc) is None
    assert _source_bound_relation({**row, 'assertion_start_char': text.rindex(quote)},
                                  subject, standard, quote, doc) is None
    proposal = {**doc, 'metadata': {**doc['metadata'], 'title': '关于修订《' + title + '》的意见征集通知'}}
    assert _source_bound_relation(row, subject, standard, quote, proposal) is None


def test_applicability_uses_a_phrase_or_list_in_the_scope_section():
    from knowledge_service.services.discovery_auto_confirmation import _source_bound_relation

    title = '商家结算细则'
    subject, party = {'text': title}, {'text': '全球购商家', 'proposed_type': '经营者'}
    row = {'proposed_type': '适用于', 'document_title': title}
    doc = {'metadata': {'title': title, 'material_category': 'platform_rule'}}
    assert _source_bound_relation(row, subject, party, '本细则适用于小店商家及全球购商家。', doc) == '适用对象'
    quote = '| 全球购商家 |'
    text = f'# {title}\n\n### 第一章：适用对象\n\n| 店铺经营者 |\n| --- |\n{quote}\n\n## 其他\n{quote}'
    doc['text'] = text
    row = {**row, 'assertion_start_char': text.index(quote)}
    assert _source_bound_relation(row, subject, party, quote, doc) == '适用对象'
    assert _source_bound_relation({**row, 'assertion_start_char': text.rindex(quote)},
                                  subject, party, quote, doc) is None
    assert _source_bound_relation(row, subject, party, '本细则不适用于全球购商家。', doc) is None
    assert _source_bound_relation(row, subject, {'text': '全球购'}, quote, doc) is None
    categories = '本文件适用于一级类目【生鲜】、【速食/干货】及其他符合该分类的商品。'
    assert _source_bound_relation(row, subject, {'text': '速食/干货'}, categories, doc) == '适用类目'
    assert _source_bound_relation(row, subject, {'text': '干货'}, categories, doc) is None
    doc['metadata']['title'] = '关于废止《商家结算细则》的公示通知'
    assert _source_bound_relation(row, subject, party, quote, doc) is None


def test_context_review_can_confirm_a_paraphrased_relationship_in_its_frozen_source():
    from knowledge_service.services.discovery_term_groups import PublishedTermIndex

    terms = PublishedTermIndex('''
        @prefix : <urn:test:> .
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
        :rule a owl:Class ; rdfs:label "规则文档" .
        :party a owl:Class ; rdfs:label "经营者" .
        :applies a owl:ObjectProperty ; rdfs:label "适用对象" .
    ''')
    rows = [
        item('rule', 'entity', '结算细则', proposed_type='规则文档'),
        item('party', 'entity', '全球购商家', proposed_type='经营者'),
        item('edge', 'relation', '涉及商家', quote='全球购商家须遵守本细则。',
             subject_id='rule', object_id='party', assertion_document_version_id='frozen'),
    ]
    verified = {r['id']: r['evidence'] for r in rows}
    decision = {'document_version_id': 'frozen', 'subject_id': 'rule',
                'object_id': 'party', 'relation_iri': 'urn:test:applies'}
    assert 'edge' not in select_confirmable(rows, verified, terms)[0]
    assert select_confirmable(rows, verified, terms, reviewed_relations={'edge': decision})[0]['edge'] == 'urn:test:applies'
    for changed in ({'document_version_id': 'other'}, {'object_id': 'rule'}, {'relation_iri': 'urn:test:party'}):
        selected, held = select_confirmable(rows, verified, terms, reviewed_relations={'edge': {**decision, **changed}})
        assert 'edge' not in selected and held['edge'] == 'stale_relation_review'
    selected, held = select_confirmable(rows, {k: v for k, v in verified.items() if k != 'edge'}, terms,
                                        reviewed_relations={'edge': decision})
    assert 'edge' not in selected and held['edge'] == 'unverified_source'


def test_reviewed_direction_maps_an_inverse_label_without_editing_the_source_candidate():
    from knowledge_service.services.discovery_auto_confirmation import _reviewed_direction

    original = {'id': 'edge', 'kind': 'relation', 'subject_id': 'party', 'object_id': 'rule',
                'subject': '全球购商家', 'object': '售后预留金实施细则', 'evidence': '本规则适用于全球购平台商家。'}
    projected = _reviewed_direction(original, {'reverse': True})
    assert (projected['subject_id'], projected['object_id']) == ('rule', 'party')
    assert (projected['subject'], projected['object']) == ('售后预留金实施细则', '全球购商家')
    assert projected['evidence'] == original['evidence']
    assert original['subject_id'] == 'party'


def test_reviewed_historical_edges_reuse_existing_nodes_without_rebinding_the_mention():
    from knowledge_service.services.discovery_auto_confirmation import _merge_records
    from knowledge_service.services.ontology import Ontology

    ontology = Ontology('''
        @prefix : <urn:test:> .
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        :rule a owl:Class .
        :party a owl:Class .
        :applies a owl:ObjectProperty .
    ''')
    archive = {'id': 'archived', 'kind': 'entity', 'text': '结算细则', 'type': 'urn:test:rule',
               'valid_until': '2026-03-23T00:00:00Z',
               'metadata': {'discovery_candidate_ids': ['rule-candidate']}}
    current = {**archive, 'id': 'current', 'valid_until': None, 'metadata': {}}
    entity = {'id': 'party', 'kind': 'entity', 'text': '全球购商家', 'type': 'urn:test:party',
              'metadata': {'discovery_candidate_ids': ['accepted-mention']}}
    mention = {**entity, 'id': 'proposed', 'valid_until': archive['valid_until'],
               'metadata': {'discovery_candidate_ids': ['pending-mention']}}
    edge = {'id': 'edge', 'kind': 'relation', 'type': 'urn:test:applies',
            'subject_id': 'archived', 'object_id': 'proposed'}
    decisions = {'pending-mention': 'party'}
    records = [archive, mention, edge]
    assert not _merge_records(records, [current, entity], ontology)
    obtained = {r['id']: r for r in _merge_records(
        records, [current, entity], ontology, reviewed_endpoints=decisions, archived_entities={'rule-candidate'})}
    assert obtained['edge']['subject_id'] == 'archived'
    assert obtained['edge']['object_id'] == 'party'
    assert obtained['party']['metadata']['discovery_candidate_ids'] == ['accepted-mention']
    incompatible = {**entity, 'valid_from': '2026-04-01T00:00:00Z'}
    assert 'edge' not in {r['id'] for r in _merge_records(
        records, [current, incompatible], ontology, reviewed_endpoints=decisions, archived_entities={'rule-candidate'})}


def test_relation_replay_reuses_a_unique_endpoint_covering_the_source_period():
    from knowledge_service.services.discovery_auto_confirmation import _merge_records
    from knowledge_service.services.ontology import Ontology

    ontology = Ontology('''
        @prefix : <urn:test:> .
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        :rule a owl:Class . :standard a owl:Class . :basis a owl:ObjectProperty .
    ''')
    rule = {'id': 'rule', 'kind': 'entity', 'text': '抽检规范', 'type': 'urn:test:rule',
            'metadata': {'discovery_candidate_ids': ['rule-candidate']}}
    formal = {'id': 'standard', 'kind': 'entity', 'text': 'GB 1234-2020', 'type': 'urn:test:standard',
              'metadata': {'discovery_candidate_ids': ['formal-source']}}
    mention = {**formal, 'id': 'mention', 'valid_from': '2024-01-01T00:00:00Z',
               'valid_until': '2025-01-01T00:00:00Z', 'metadata': {'discovery_candidate_ids': ['local-source']}}
    edge = {'id': 'edge', 'kind': 'relation', 'type': 'urn:test:basis',
            'subject_id': 'rule', 'object_id': 'mention'}
    records = [rule, mention, edge]
    merged = {r['id']: r for r in _merge_records(records, [formal], ontology, allow_covering_reference=True)}
    assert merged['edge']['object_id'] == 'standard'
    assert merged['standard']['metadata']['discovery_candidate_ids'] == ['formal-source']
    for records_with_conflict in ([formal, {**formal, 'id': 'second'}],
                                  [{**formal, 'valid_from': '2024-07-01T00:00:00Z'}]):
        assert 'edge' not in {r['id'] for r in _merge_records(
            records, records_with_conflict, ontology, allow_covering_reference=True)}


def test_batch_can_review_with_a_published_addition_without_changing_its_snapshot(monkeypatch):
    from knowledge_service.services import discovery_auto_confirmation as confirmation

    original = '''@prefix : <urn:test:> .
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
        :platform a owl:Class . :rule a owl:Class .'''
    added = ''' :obligation a owl:ObjectProperty ;
        rdfs:domain :platform ; rdfs:range :rule ; rdfs:label "应当遵守规则"@zh .'''
    header = {'status': 'running', 'settings': {'extraction_mode': 'discovery', 'ontology_id': 'original'},
              'counts': {'succeeded': 1}}
    releases = {'original': original, 'new': original + added}
    repo = SimpleNamespace(
        ingest_batches=SimpleNamespace(get_batch=lambda *_: header,
            discovery_confirmation_sources=lambda *_: [{'run_id': 'source'}]),
        get_ontology=lambda _project, id='new': {'id': id, 'turtle': releases[id]},
        current_ontology_id=lambda *_: 'new', read_snapshot=nullcontext)
    monkeypatch.setattr(confirmation, 'read_term_bindings', lambda *_: {})
    plans = []

    def plan(_repo, _project, source, ontology, terms, release, **_kwargs):
        term = terms.match({'id': 'edge', 'kind': 'relation', 'proposed_type': '应当遵守规则'})
        plans.append((source['run_id'], release, str(ontology.resolve(term['target_iri'], ontology.relations))))
        return Counter(), Counter(), None

    monkeypatch.setattr(confirmation, '_plan_source', plan)
    options = {'apply': False, 'allow_running': True}
    assert confirmation.confirm_batch_discovery(repo, 'project', 'batch', **options)['reason'] == 'ontology_changed'
    with_upgrade = {**options, 'allow_additive_upgrade': True}
    result = confirmation.confirm_batch_discovery(repo, 'project', 'batch', **with_upgrade)
    assert result['reviewed_run_ids'] == ['source']
    assert plans == [('source', 'new', 'urn:test:obligation')]
    assert header['settings']['ontology_id'] == 'original'

    releases['new'] += ' :platform rdfs:subClassOf :rule .'
    assert confirmation.confirm_batch_discovery(repo, 'project', 'batch', **with_upgrade)['reason'] == 'ontology_changed'


def test_review_defers_one_conflicting_source_and_confirms_the_next(monkeypatch):
    from knowledge_service.repository.core import FormalWriteConflict
    from knowledge_service.services import discovery_auto_confirmation as confirmation

    sources = [{'run_id': 'conflict'}, {'run_id': 'available'}]
    store = SimpleNamespace(get_batch=lambda *a: {
        'status': 'running', 'settings': {'extraction_mode': 'discovery'},
        'counts': {'succeeded': 2}},
        discovery_confirmation_sources=lambda *a: sources)

    def reject_locked_planning(*_):
        raise AssertionError('candidate planning must use a read snapshot on every retry')

    repo = SimpleNamespace(ingest_batches=store,
                           get_ontology=lambda *_: {'id': 'release', 'turtle': ''},
                           current_ontology_id=lambda *_: 'release',
                           read_snapshot=nullcontext, _formal_write_transaction=reject_locked_planning)
    monkeypatch.setattr(confirmation, 'read_term_bindings', lambda *_: {})
    monkeypatch.setattr(confirmation, 'sleep', lambda *_: None)
    monkeypatch.setattr(confirmation, '_plan_source',
                        lambda _r, _p, src, *_args, **_kwargs:
                        (Counter(confirmed=1, confirmed_relations=1), Counter(), src['run_id']),
                        raising=False)

    def write(plan):
        if plan == 'conflict':
            raise FormalWriteConflict('stale_snapshot', 'contention')

    repo.execute_formal_write = write
    result = confirmation.confirm_batch_discovery(repo, 'project', 'batch', allow_running=True)
    assert result['status'] == 'needs_review'
    assert result['deferred_run_ids'] == ['conflict']
    assert result['confirmed_relations'] == 1


def test_grouped_reviewer_commits_once_and_retries_sources_on_conflict(monkeypatch):
    from knowledge_service.repository.core import FormalWriteConflict
    from knowledge_service.services import discovery_auto_confirmation as confirmation

    sources = [{'run_id': 'one'}, {'run_id': 'two'}]
    store = SimpleNamespace(get_batch=lambda *_: {
        'status': 'completed', 'settings': {'extraction_mode': 'discovery'},
        'counts': {'succeeded': 2}}, discovery_confirmation_sources=lambda *_: sources)
    writes = []
    repo = SimpleNamespace(ingest_batches=store, get_ontology=lambda *_: {'id': 'release', 'turtle': ''},
                           current_ontology_id=lambda *_: 'release', read_snapshot=nullcontext,
                           execute_formal_write=writes.append)
    grouped = Counter(confirmed=2, confirmed_relations=2)
    single = Counter(confirmed=1, confirmed_relations=1)
    monkeypatch.setattr(confirmation, 'read_term_bindings', lambda *_: {})
    monkeypatch.setattr(confirmation, '_plan_group', lambda *_args, **_kwargs: (grouped, Counter(), 'group'),
                        raising=False)
    monkeypatch.setattr(confirmation, '_plan_source',
                        lambda _repo, _project, source, *_args, **_kwargs:
                        (single, Counter(), source['run_id']))
    options = {'group_sources': True, 'source_run_ids': {'one', 'two'}}
    report = confirmation.confirm_batch_discovery(repo, 'project', 'batch', **options)
    assert writes == ['group']
    assert report['reviewed_run_ids'] == ['one', 'two']
    assert report['confirmed_relations'] == 2

    def conflict_once(plan):
        writes.append(plan)
        if plan == 'group':
            raise FormalWriteConflict('stale_snapshot', 'contention')

    writes.clear()
    repo.execute_formal_write = conflict_once
    report = confirmation.confirm_batch_discovery(repo, 'project', 'batch', **options)
    assert writes == ['group', 'one', 'two']
    assert report['reviewed_run_ids'] == ['one', 'two']
    assert report['confirmed_relations'] == 2


def test_automatically_confirms_only_locatable_named_entities_and_explicit_edges():
    records = [
        item('platform', 'entity', '京东', proposed_type='平台'),
        item('generic', 'entity', '平台'),
        item('rule', 'entity', '规则A', proposed_type='规则文档'),
        item('unlocated', 'entity', '规则B', proposed_type='规则文档'),
        item('new', 'entity', '待定义'),
        item('edge', 'relation', '发布', quote='京东发布规则A',
             subject_id='platform', object_id='rule'),
        item('reverse', 'relation', '发布', quote='规则A由京东发布',
             subject_id='rule', object_id='platform'),
        item('negated', 'relation', '发布', quote='京东不得发布规则A',
             subject_id='platform', object_id='rule'),
        item('wrong-endpoint', 'relation', '发布', quote='其他平台发布规则A',
             subject_id='platform', object_id='rule'),
    ]
    verified = {row['id']: row['evidence'] for row in records if row['id'] != 'unlocated'}
    chosen, held = select_confirmable(records, verified, PublishedTerms())
    assert set(chosen) == {'platform', 'rule', 'edge'}
    assert held == {
        'generic': 'ambiguous_entity', 'unlocated': 'unverified_source',
        'new': 'unmapped_term', 'reverse': 'unclear_relation_evidence',
        'negated': 'unclear_relation_evidence',
        'wrong-endpoint': 'unclear_relation_evidence',
    }


def test_relation_review_accepts_exact_named_citations_lists_and_mandatory_measures():
    entities = [
        item('guide', 'entity', '医疗美容广告执法指南', proposed_type='监管依据文档'),
        item('law', 'entity', '医疗广告管理办法', proposed_type='法律法规'),
        item('budget', 'entity', '会员权益', proposed_type='权益范围'),
        item('coupon', 'entity', '优惠券', proposed_type='会员优惠'),
        item('violation', 'entity', '擅自从事互联网视听节目服务', proposed_type='违规行为'),
        item('order', 'entity', '责令改正', proposed_type='监管措施'),
        item('fine', 'entity', '罚款', proposed_type='监管措施'),
    ]
    citation = '依据《中华人民共和国广告法》《医疗广告管理办法》等法律、法规和规章的规定，市场监管总局制定了《医疗美容广告执法指南》（附后），现予以发布。'
    statutory_action = '擅自从事互联网视听节目服务的，由县级以上广播电影电视主管部门予以警告、责令改正，可并处罚款。'
    edges = [
        item('basis', 'relation', '依据', subject_id='guide', object_id='law', quote=citation),
        item('reverse', 'relation', '依据', subject_id='law', object_id='guide', quote=citation),
        item('draft', 'relation', '依据', subject_id='guide', object_id='law',
             quote=citation.replace('制定了', '拟制定')),
        item('list', 'relation', '包含', subject_id='budget', object_id='coupon',
             quote='会员权益包括但不限于优惠券、积分。'),
        item('incidental', 'relation', '包含', subject_id='budget', object_id='coupon',
             quote='会员权益见页面说明，另有优惠券可领取。'),
        item('mandatory', 'relation', '触发', subject_id='violation', object_id='order', quote=statutory_action),
        item('optional', 'relation', '触发', subject_id='violation', object_id='fine', quote=statutory_action),
        item('qualified', 'relation', '触发', subject_id='violation', object_id='order',
             quote=statutory_action.replace('可并处罚款', '但不予执行责令改正')),
        item('unlocated', 'relation', '触发', subject_id='violation', object_id='order', quote=statutory_action),
    ]
    rows = entities + edges
    verified = {row['id']: row['evidence'] for row in rows if row['id'] != 'unlocated'}
    chosen, held = select_confirmable(rows, verified, PublishedTerms(), source_document={
        'metadata': {'title': '市场监管总局关于发布《医疗美容广告执法指南》的公告',
                     'material_category': 'regulatory', 'regulatory_type': 'policy'}})
    assert {edge['id'] for edge in edges} & chosen.keys() == {'basis', 'list', 'mandatory'}
    assert set(held) == {'reverse', 'draft', 'incidental', 'optional', 'qualified', 'unlocated'}


def test_standard_drafter_requires_a_named_organization_on_the_standard_source_line():
    title = 'GB/T 32703-2016 预包装类电子商务交易产品质量信息发布通则'
    header = '本标准起草单位：中国物品编码中心、北京京东世纪贸易有限公司。'
    source = {'metadata': {'material_category': 'regulatory', 'regulatory_type': 'standard', 'title': title},
              'text': f'{title}\n{header}\n正文'}
    rows = [
        item('standard', 'entity', '预包装类电子商务交易产品质量信息发布通则', proposed_type='规则文档'),
        item('organization', 'entity', '中国物品编码中心', proposed_type='机构'),
        item('other', 'entity', '发布机构', proposed_type='监管机构'),
        item('drafter', 'relation', '标准起草单位', subject_id='standard', object_id='organization',
             quote=header, document_title=title, assertion_start_char=len(title) + 1),
        item('wrong', 'relation', '标准起草单位', subject_id='standard', object_id='other',
             quote=header, document_title=title, assertion_start_char=len(title) + 1),
    ]
    verified = {row['id']: row['evidence'] for row in rows}
    chosen, held = select_confirmable(rows, verified, PublishedTerms(), source_document=source)
    assert chosen['drafter'] == 'urn:test:标准起草单位'
    assert held['wrong'] == 'unclear_relation_evidence'
    source['metadata']['regulatory_type'] = 'policy'
    chosen, _ = select_confirmable(rows, verified, PublishedTerms(), source_document=source)
    assert 'drafter' not in chosen


def test_source_bound_relations_accept_explicit_chinese_document_statements():
    from knowledge_service.services.discovery_term_groups import PublishedTermIndex

    terms = PublishedTermIndex('''
        @prefix : <urn:test:> .
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
        :rule a owl:Class ; rdfs:label "规则文档"@zh .
        :regulation a owl:Class ; rdfs:label "监管依据文档"@zh ; rdfs:subClassOf :rule .
        :authority a owl:Class ; rdfs:label "监管机构"@zh .
        :seller a owl:Class ; rdfs:label "商户主体"@zh .
        :platform a owl:Class ; rdfs:label "平台"@zh .
        :publisher a owl:ObjectProperty ; rdfs:label "监管发布单位"@zh .
        :platformPublisher a owl:ObjectProperty ; rdfs:label "平台发布规则"@zh .
        :audience a owl:ObjectProperty ; rdfs:label "适用对象"@zh .
        :basis a owl:ObjectProperty ; rdfs:label "依据"@zh .
        :contains a owl:ObjectProperty ; rdfs:label "包含"@zh .
    ''')
    entities = [
        item('doc', 'entity', '管理规范', proposed_type='规则文档'),
        item('agency', 'entity', '国务院', proposed_type='监管机构'),
        item('seller', 'entity', '平台商家', proposed_type='商户主体'),
        item('law', 'entity', '管理条例', proposed_type='规则文档'),
        item('platform', 'entity', '京东开放平台', proposed_type='平台'),
        item('authority-set', 'entity', '反垄断执法机构', proposed_type='监管机构'),
        item('local-agency', 'entity', '省级市场监管部门', proposed_type='监管机构'),
        item('former', 'entity', '中华人民共和国卫生部', proposed_type='监管机构'),
        item('successor', 'entity', '国家卫生健康委员会', proposed_type='监管机构'),
    ]

    def edge(key, label, subject, obj, quote, title='《管理规范》', offset=20):
        return item(key, 'relation', label, subject_id=subject, object_id=obj, quote=quote,
                    document_title=title, assertion_start_char=offset)

    edges = [
        edge('publisher', '发布单位', 'doc', 'agency', '发布单位：国务院、国家市场监督管理总局'),
        edge('bad-officer', '监管发布单位', 'doc', 'agency', '主管部门：国务院'),
        edge('wrong-name', '发布单位', 'doc', 'agency', '发布单位：国务院办公厅'),
        edge('former-agency', '发布机关', 'doc', 'former', '发布单位：中华人民共和国卫生部（现国家卫生健康委员会）'),
        edge('successor-agency', '发布机关', 'doc', 'successor', '发布单位：中华人民共和国卫生部（现国家卫生健康委员会）'),
        edge('body-quote', '监管发布单位', 'doc', 'agency', '发布单位：国务院', offset=1500),
        edge('audience', '适用对象', 'doc', 'seller', '本规范适用于平台商家。'),
        edge('wrong-doc', '适用对象', 'doc', 'seller', '本规范适用于平台商家。', title='另一份规范'),
        edge('excluded', '适用对象', 'doc', 'seller', '本规范适用于平台商家以外的经营者。'),
        edge('basis', '依据', 'doc', 'law', '根据《管理条例》，制定本规范。'),
        edge('basis-order', '制定依据', 'doc', 'law', '根据《管理条例》，制定本规范。',
             title='国务院令（第783号） 管理规范'),
        edge('basis-notice', '依据', 'doc', 'law', '根据《管理条例》等法律，制定本规范。',
             title='国务院关于印发《管理规范》的通知'),
        edge('basis-draft', '制定依据', 'doc', 'law', '根据《管理条例》，制定本规范。',
             title='关于《管理规范（征求意见稿）》公开征求意见的通知'),
        edge('basis-unrelated-title', '依据', 'doc', 'law', '根据《管理条例》，制定本规范。',
             title='国务院关于印发《行业管理规范》的通知'),
        edge('basis-article', '依据', 'doc', 'law',
             '第一条 为规范业务，根据《其他条例》以及相关法律，依据《管理条例》第二十五条，制定本规范。'),
        edge('incidental', '依据', 'doc', 'law', '如需了解更多，请参阅《管理条例》。'),
        edge('platform-publisher', '发布规则', 'platform', 'doc', '京东开放平台正式发布《管理规范》。'),
        edge('draft', '发布规则', 'platform', 'doc', '京东开放平台拟发布《管理规范》。'),
        edge('member', '包括', 'authority-set', 'local-agency',
             '本规定所称反垄断执法机构包括市场监管总局、省级市场监管部门。'),
        edge('unrelated-member', '包括', 'authority-set', 'agency',
             '本规定所称反垄断执法机构包括市场监管总局、省级市场监管部门。'),
    ]
    records = entities + edges
    verified = {row['id']: row['evidence'] for row in records}
    source = {'metadata': {'material_category': 'regulatory', 'regulatory_type': 'law',
                           'title': '《管理规范》'}}
    selected, held = select_confirmable(records, verified, terms, source_document=source)
    assert selected['doc'] == 'urn:test:regulation'
    assert selected['law'] == 'urn:test:rule'
    assert selected['publisher'] == 'urn:test:publisher'
    assert selected['former-agency'] == 'urn:test:publisher'
    assert selected['audience'] == 'urn:test:audience'
    assert selected['basis'] == 'urn:test:basis'
    assert selected['basis-order'] == 'urn:test:basis'
    assert selected['basis-notice'] == 'urn:test:basis'
    assert selected['basis-article'] == 'urn:test:basis'
    assert selected['platform-publisher'] == 'urn:test:platformPublisher'
    assert selected['member'] == 'urn:test:contains'
    assert set(held) == {row['id'] for row in edges} - {
        'publisher', 'former-agency', 'audience', 'basis', 'basis-order', 'basis-notice',
        'basis-article', 'platform-publisher', 'member',
    }
    platform_source = {'metadata': {'material_category': 'platform_rule', 'title': '管理规范'}}
    platform_selected, _ = select_confirmable(records, verified, terms, source_document=platform_source)
    assert platform_selected['doc'] == 'urn:test:rule'
    assert 'publisher' not in platform_selected

    agency = {**entities[1], 'assertion_status': 'accepted', 'proposed_type': '曾用的机构类型'}
    reviewed, _ = select_confirmable([entities[0], agency, edges[0]], verified, terms, source_document=source,
                                     accepted_types={'agency': 'urn:test:authority'})
    assert reviewed['agency'] == 'urn:test:authority'
    assert reviewed['publisher'] == 'urn:test:publisher'


def test_incompatible_relation_leaves_other_relations_and_entities_available():
    from knowledge_service.services.discovery_auto_confirmation import _merge_records
    from knowledge_service.services.ontology import Ontology

    ontology = Ontology('''
        @prefix : <urn:test:> .
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
        :rule a owl:Class .
        :regulation a owl:Class ; rdfs:subClassOf :rule .
        :agency a owl:Class .
        :publishing a owl:ObjectProperty ; rdfs:domain :regulation ; rdfs:range :agency .
    ''')
    records = [
        {'id': ident, 'kind': 'entity', 'text': ident, 'type': 'urn:test:' + type_name,
         'metadata': {}}
        for ident, type_name in [('规则甲', 'rule'), ('法规乙', 'regulation'), ('机构丙', 'agency')]
    ]
    records.extend([
        {'id': 'bad', 'kind': 'relation', 'type': 'urn:test:publishing',
         'subject_id': '规则甲', 'object_id': '机构丙'},
        {'id': 'good', 'kind': 'relation', 'type': 'urn:test:publishing',
         'subject_id': '法规乙', 'object_id': '机构丙'},
    ])
    assert {row['id'] for row in _merge_records(records, [], ontology)} == {
        '规则甲', '法规乙', '机构丙', 'good',
    }


def test_regulatory_obligations_require_an_explicit_subject_and_named_rule():
    from knowledge_service.services.discovery_term_groups import PublishedTermIndex

    terms = PublishedTermIndex('''
        @prefix : <urn:test:> .
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
        :operator a owl:Class ; rdfs:label "网络交易平台经营者"@zh .
        :law a owl:Class ; rdfs:label "法律法规"@zh .
        :obligation a owl:ObjectProperty ; rdfs:label "平台经营者应遵守监管规范"@zh .
    ''')
    rows = [
        item('subject', 'entity', '平台经营者', proposed_type='网络交易平台经营者'),
        item('object', 'entity', '禁止垄断协议规定', proposed_type='法律法规'),
    ]
    quotes = {
        'explicit': '平台经营者要遵守《反垄断法》《禁止垄断协议规定》，避免达成垄断协议。',
        'conditional': '在适用情形下，平台经营者要遵守《禁止垄断协议规定》。',
        'exception': '平台经营者要遵守《禁止垄断协议规定》，但境外业务除外。',
        'wrong-rule': '平台经营者要遵守《反垄断法》。',
        'wrong-subject': '平台内商户要遵守《禁止垄断协议规定》。',
    }
    rows.extend(item(key, 'relation', '须遵守', quote=quote, subject_id='subject', object_id='object')
                for key, quote in quotes.items())
    verified = {row['id']: row['evidence'] for row in rows}
    source = {'metadata': {'material_category': 'regulatory', 'title': '合规指引'}}
    selected, _ = select_confirmable(rows, verified, terms, source_document=source)
    assert selected == {'subject': 'urn:test:operator', 'object': 'urn:test:law',
                        'explicit': 'urn:test:obligation'}
    selected, _ = select_confirmable(rows, verified, terms)
    assert 'explicit' not in selected


def test_page_discovery_completion_does_not_queue_confirmation(tmp_path):
    from knowledge_service.repository import Repository

    repo = Repository(tmp_path / 'confirmation.sqlite')
    project = repo.create_project('batch')['id']
    store = repo.ingest_batches
    batch = store.create_batch(project, {'extraction_mode': 'discovery', 'ontology_id': 'release'})
    bid = batch['id']
    store.add_item(project, bid, 'a.txt', b'a', 'a', 'a', 10, 10)
    store.add_item(project, bid, 'b.txt', b'b', 'b', 'b', 10, 10)
    store.transition(project, bid, 'start')
    first = store.claim(bid, 'worker', 60)
    assert store.finish(first['id'], 'worker', first['lease_token'], 'succeeded')
    assert 'discovery_confirmation' not in store.get_batch(project, bid)
    second = store.claim(bid, 'worker', 60)
    assert store.finish(second['id'], 'worker', second['lease_token'], 'succeeded')
    assert store.get_batch(project, bid)['status'] == 'completed'
    assert 'discovery_confirmation' not in store.get_batch(project, bid)
    assert repo.list_artifacts('job', project) == []


@pytest.mark.parametrize('group_sources', [False, True])
def test_completed_source_confirms_edges_and_reuses_names_without_republishing(tmp_path, group_sources):
    from knowledge_service.repository import Repository
    from knowledge_service.repository.core import FormalWriteConflict
    from knowledge_service.repository.page_reads import PageReads
    from knowledge_service.services.discovery_auto_confirmation import confirm_batch_discovery
    from knowledge_service.services.formal_writes import FormalFactWriter
    from ontology_seed import seed_ontology

    with_repo = Repository(tmp_path / 'auto-confirm.sqlite')
    try:
        project = with_repo.create_project('自动确认')['id']
        release = seed_ontology(with_repo, project, '''
            @prefix : <urn:test:> .
            @prefix owl: <http://www.w3.org/2002/07/owl#> .
            @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
            :platform a owl:Class ; rdfs:label "平台"@zh .
            :rule a owl:Class ; rdfs:label "规则文档"@zh .
            :issues a owl:ObjectProperty ; rdfs:label "发布"@zh ;
                rdfs:domain :platform ; rdfs:range :rule .
        ''', {})['id']
        store = with_repo.ingest_batches
        batch = store.create_batch(project, {'extraction_mode': 'discovery', 'ontology_id': release})
        batch_id = batch['id']
        body = '京东发布规则A。京东'
        store.add_item(project, batch_id, 'a.md', body.encode(), 'source', 'a', 10, 100)
        store.transition(project, batch_id, 'start')
        claimed = store.claim(batch_id, 'worker', 60)
        did = claimed['document_id']
        source_metadata = {'batch_id': batch_id, 'batch_item_id': claimed['id']}
        document = {'id': did, 'kind': 'document', 'type': 'text', 'text': body,
                    'metadata': source_metadata}
        frozen = with_repo.put_record(project, document)
        run = with_repo.create_ingest_run(project, did, frozen['version_id'])
        with_repo.put_record(project, {'id': 'chunk', 'kind': 'chunk', 'source_id': did,
            'type': 'text', 'text': body, 'metadata': {'source_version_id': frozen['version_id'],
                'run_id': run['id'], 'start_char': 0, 'end_char': len(body)}})
        candidates = [
            item('platform', 'entity', '京东', proposed_type='平台', start_char=0),
            item('mention', 'entity', '京东', proposed_type='平台', start_char=8),
            item('rule', 'entity', '规则A', proposed_type='规则文档', start_char=4),
            item('edge', 'relation', '发布', quote='京东发布规则A', start_char=0,
                 subject_id='platform', object_id='rule'),
            item('wrong-edge', 'relation', '发布', quote='京东发布规则A', start_char=0,
                 subject_id='rule', object_id='platform'),
        ]
        for row in candidates:
            start = row['start_char']
            row.update(chunk_id='chunk', end_char=start + len(row['evidence']))
            with_repo.create_assertion(project, {'id': row['id'], 'kind': row['kind'],
                'document_id': did, 'document_version_id': frozen['version_id'], 'chunk_id': 'chunk',
                'start_char': start, 'end_char': row['end_char'], 'quote': row['evidence'],
                'payload': row, 'actor': 'extractor'})
        with_repo.put_record(project, {**document, 'metadata': {**source_metadata,
            'run_id': run['id'], 'discovery_candidates': candidates}}, expected_version=frozen['version'])
        assert store.finish(claimed['id'], 'worker', claimed['lease_token'], 'succeeded',
                            result={'document': {'id':did}, 'run_id': run['id']})
        assert 'edge' in PageReads(with_repo).discovery_candidate_ids(project, ['edge'], batch_id=batch_id)
        assert store.discovery_bound_relation_replays(project, [run['id']], [batch_id]) == []
        execute = with_repo.execute_formal_write

        def write_with_unrelated_candidate(plan):
            assert set(plan['discovery_assertion_ids']) == {'platform', 'mention', 'rule', 'edge'}
            assert set(plan['dependencies']['assertion_fingerprints']) == {
                'assertions', 'events', 'version_mappings'}
            with_repo.create_assertion(project, {'id': 'unrelated', 'kind': 'entity',
                'document_id': did, 'document_version_id': frozen['version_id'], 'chunk_id': 'chunk',
                'start_char': 0, 'end_char': 2, 'quote': '京东', 'payload': {}, 'actor': 'extractor'})
            with patch.object(with_repo._assertions, 'export',
                              side_effect=AssertionError('commit must not reload assertion payloads')):
                for table, column, ident in (('assertions', 'quote', 'id'),
                                               ('assertion_events', 'reason', 'assertion_id')):
                    where = f"project_id=? AND {ident}='platform'"
                    original = with_repo._db.execute(f'SELECT {column} FROM {table} WHERE {where}',
                                                     (project,)).fetchone()[column]
                    update = f'UPDATE {table} SET {column}=? WHERE {where}'
                    with_repo._db.execute(update, ('并发更正', project))
                    try:
                        with pytest.raises(FormalWriteConflict, match='正式写入依赖已变更'):
                            execute(plan)
                    finally:
                        with_repo._db.execute(update, (original, project))
                return execute(plan)

        with_repo.execute_formal_write = write_with_unrelated_candidate
        report = confirm_batch_discovery(with_repo, project, batch_id, group_sources=group_sources)
        assert report['confirmed'] == 4
        assert report['review_reasons'] == {'unclear_relation_evidence': 1}
        nodes = with_repo.current_records(project, kinds=['entity'])
        edges = with_repo.current_records(project, kinds=['relation'])
        assert len(nodes) == 2 and len(edges) == 1
        assert with_repo.get_assertion(project, 'wrong-edge')['status'] == 'pending'
        snapshot = with_repo.discovery_write_snapshot(project, [did, 'chunk'], assertion_ids=['edge'])
        unchanged = FormalFactWriter(with_repo).prepare(
            'adopt_discovery', project, [], {}, {}, snapshot=snapshot)
        assert snapshot['record_version_assertions']
        with_repo._db.execute("""UPDATE record_version_assertions SET created_at=created_at + interval '1 second'
                                   WHERE project_id=? AND assertion_id='edge'""", (project,))
        with pytest.raises(FormalWriteConflict, match='正式写入依赖已变更'):
            execute(unchanged)
        with with_repo.read_snapshot():
            _, history = with_repo._assertions.export(project)
            _, relevant = with_repo._assertions.export(project, adoption_ids=['wrong-edge'])
        accepted = [row for row in history if row['to_status'] == 'accepted']
        assert len(accepted) == 4
        assert [row for row in relevant if row['to_status'] == 'accepted'] == accepted
        assert {row['assertion_id'] for row in relevant if row['to_status'] == 'pending'} == {'wrong-edge'}
        eligible = store.discovery_bound_relation_replays(project, [run['id']], [batch_id])
        assert [(row['run_id'], row['batch_id']) for row in eligible] == [(run['id'], batch_id)]
        assert store.discovery_bound_relation_replays(project, [run['id']], ['other-batch']) == []
        assert confirm_batch_discovery(with_repo, project, batch_id)['already_confirmed'] == 4
        assert with_repo.current_ontology_id(project) == release
    finally:
        with_repo.close()
