from types import SimpleNamespace

from knowledge_service.services.regulatory_comparison import RegulatoryComparison
from knowledge_service.services.regulatory_evidence import match_basis


def chunk(identifier, text, *, title='', article=None, regulatory=False):
    return {'id': identifier, 'kind': 'chunk', 'version_id': identifier, 'source_id': identifier,
            'metadata': {'title': title, 'article_number': article,
                         'material_category': 'regulatory' if regulatory else 'platform_rule'},
            'text': text}


def test_exact_reference_can_match_without_shared_wording():
    law = chunk('law', '第九条 经营者不得虚构用户评价。', title='网络反不正当竞争暂行规定',
                article='第九条', regulatory=True)
    exact = chunk('exact', '根据《网络反不正当竞争暂行规定》第9条，违规门店纳入治理。')
    wrong = chunk('wrong', '根据《网络反不正当竞争暂行规定》第十条，违规门店纳入治理。')
    assert match_basis(law, exact) == 2
    assert match_basis(law, wrong) == 0


def test_only_shared_concrete_action_qualifies_without_a_citation():
    law = chunk('law', '平台经营者应对超过保存期限的个人信息删除或匿名化处理。', regulatory=True)
    paraphrase = chunk('good', '平台对达到保留期限的用户个人资料予以匿名化。')
    incident = chunk('incident', '发生个人信息安全事件后，平台将通知受影响用户。')
    conflicting = chunk('contrast', '平台在保留期限届满后不得删除用户个人资料。')
    agency = chunk('agency', '市场监管部门超过保存期限后应删除个人信息。')
    assert match_basis(law, paraphrase) == 1
    assert match_basis(law, incident) == 0
    assert match_basis(law, conflicting) == 0
    assert match_basis(law, agency) == 0


def test_keyword_evidence_is_retained_and_vector_can_fill_a_gap():
    law = chunk('law', '平台经营者应对超出保存期限的个人信息删除或匿名化处理。', regulatory=True)
    good = chunk('good', '平台在保留期限届满后，应删除个人信息。')
    wrong = chunk('wrong', '个人信息泄露后，平台须通知用户。')
    calls = []

    def search(_, request, **options):
        calls.append(request['retrieval_mode'])
        return {'hits': [wrong] if request['retrieval_mode'] == 'keyword' else [wrong, good]}

    comparison = RegulatoryComparison(SimpleNamespace(repository=SimpleNamespace(_db=None), search=search))
    assert [rule['id'] for _, rule, _ in comparison.synchronized_pairs('p', law, 'regulation', None, {})] == ['good']
    assert calls == ['keyword', 'semantic']

    def keyword_first(_, request, **options):
        calls.append(request['retrieval_mode'])
        return {'hits': [good, wrong]}

    calls.clear()
    comparison.service.search = keyword_first
    assert [rule['id'] for _, rule, _ in comparison.synchronized_pairs('p', law, 'regulation', None, {})] == ['good']
    assert calls == ['keyword']


def test_automatic_queue_limits_the_matches_and_deduplicates_the_same_source():
    text = '平台应在保存期限届满后删除个人信息。'
    law = chunk('law', text, regulatory=True)
    rows = [chunk(f'rule-{i}', text) for i in range(6)]
    rows[1]['source_id'] = rows[0]['source_id']
    service = SimpleNamespace(repository=SimpleNamespace(_db=None), search=lambda *args, **kwargs: {'hits': rows})
    comparison = RegulatoryComparison(service)
    matches = comparison.synchronized_pairs('p', law, 'regulation', None, {})
    assert [rule['id'] for _, rule, _ in matches] == ['rule-0', 'rule-2', 'rule-3']


def test_same_keywords_do_not_match_when_triggers_or_objects_differ():
    ad_penalty = chunk('ad-law', '广告主申请广告审查时提交虚假材料，广告审查机关应当撤销批准。', regulatory=True)
    ad_review = chunk('ad-rule', '医疗广告未经广告审查机关审查批准，不得发布。')
    consent_law = chunk('minor-law', '广告主使用未成年人名义或者形象，应事先取得其监护人同意。', regulatory=True)
    consent_rule = chunk('minor-rule', '未成年人使用本平台服务前，请事先取得法定监护人同意。')
    assert match_basis(ad_penalty, ad_review) == 0
    assert match_basis(consent_law, consent_rule) == 0
