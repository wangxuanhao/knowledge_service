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


def test_automatic_pairs_accept_a_verified_citation_across_businesses_and_roles():
    from knowledge_service.domain.applicability import matches_applicability
    from knowledge_service.services.regulatory_comparison import synchronized_scope_key
    from knowledge_service.utils.filters import matches_filter

    def applicability(platform, business, audience):
        return {key: {'mode': 'specific', 'values': [value]}
                for key, value in [('platforms', platform), ('businesses', business), ('audiences', audience)]
                if value}

    def scope(record, platform, business, audience, start=None, end=None):
        record['metadata']['applicability'] = applicability(platform, business, audience)
        record.update(valid_from=start, valid_until=end)
        return record

    law = scope(chunk('law', '第九条 平台经营者应核验商户身份。', title='网络交易监督管理办法',
                      article='第九条', regulatory=True),
                '京东', '网络交易管理', '网络交易平台经营者', '2025-01-01', '2026-01-01')
    citation = '根据《网络交易监督管理办法》第九条，入驻商户应提交材料。'
    good = scope(chunk('different-role', citation),
                 '京东', '商户入驻', '入驻商户', '2025-06-01', '2026-07-01')
    unknown = chunk('unknown-date-and-platform', citation)
    wrong_platform = scope(chunk('other-platform', citation), '淘宝', None, None)
    expired = scope(chunk('expired', citation), '京东', None, None, end='2025-01-01')
    unrelated = scope(chunk('no-evidence', '经营者应依法提供优质服务。'),
                      '京东', '网络交易管理', '网络交易平台经营者')
    calls = []

    def search(_, request, **options):
        calls.append(request)
        candidates = [good, unknown, wrong_platform, expired, unrelated, law]
        return {'hits': [row for row in candidates
                         if matches_filter(row, request['filters'])
                         and matches_applicability(row, request['applicability'])]}

    comparison = RegulatoryComparison(SimpleNamespace(repository=SimpleNamespace(_db=None), search=search))
    assert [rule['id'] for _, rule, _ in comparison.synchronized_pairs('p', law, 'regulation', None, {})] == [
        'different-role', 'unknown-date-and-platform',
    ]
    assert calls[0]['applicability'] == {'platforms': {'mode': 'specific_or_unknown', 'values': ['京东']}}
    assert [regulation['id'] for regulation, _, _ in
            comparison.synchronized_pairs('p', good, 'rule', None, {})] == ['law']
    # The final evidence gate independently checks rows from the direct citation lookup.
    comparison.service.search = lambda *args, **options: {'hits': [unrelated]}
    other_law = chunk('other-law', citation, regulatory=True)
    assert comparison.synchronized_pairs('p', law, 'regulation', None, {},
                                         cited_rows=[wrong_platform, expired, unrelated, other_law]) == []
    different_tags = scope(chunk('law-variant', law['text'], regulatory=True),
                           '京东', '另一项业务', '另一种受众', law['valid_from'], law['valid_until'])
    assert synchronized_scope_key(law, 'regulation') == synchronized_scope_key(different_tags, 'regulation')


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


def test_flattened_regulation_recovers_only_standalone_article_starts():
    from knowledge_service.services.chunking import split_document

    text = ('　　第三十三条　参照本法第三十四条执行。 第三十四条 禁止生产经营。'
            ' 第三节 标签、说明书和广告 第六十七条 预包装食品的包装上应当有标签。'
            ' 第九章 法律责任 第一百二十二条 违反本法规定的，依法处罚。'
            ' 第一百二十三条第一款所称违法行为。')
    chunks = split_document(text, {'chunk_strategy': 'regulatory'})
    assert [c['metadata']['article_number'] for c in chunks if c.get('metadata')] == [
        '第三十三条', '第三十四条', '第六十七条', '第一百二十二条']
    assert ''.join(c['text'] for c in chunks) == text
    assert '第三节' not in chunks[1]['text']
    assert all(c['text'] == text[c['start_char']:c['end_char']] for c in chunks)
    assert all(not c.get('metadata') for c in split_document(text, {'chunk_strategy': 'structural'}))


def test_heading_after_law_title_is_not_an_external_citation():
    from knowledge_service.services.regulatory_evidence import citations

    assert not citations('适用标准：《中华人民共和国产品质量法》\n\n第二条【检验项目】')
    assert not citations('适用标准：《产品质量法》第二条【检验项目】')
    assert citations('依据《产品质量法》\n第二十七条规定')[0][0] == ('产品质量法', 27, None)
    assert citations('《民法典》第四百九十六条【格式条款】')[0][0] == ('民法典', 496, None)
