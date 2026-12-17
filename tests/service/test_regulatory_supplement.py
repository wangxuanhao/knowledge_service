from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from knowledge_service.services.regulatory_evidence import match_basis
from knowledge_service.services.regulatory_sync import RegulatorySync


def chunk(key, text, law=False):
    return dict(id=key, kind='chunk', version_id=key, source_id=key, text=text,
                metadata={'material_category': 'regulatory' if law else 'platform_rule'})


INVOICE = '电子商务经营者销售商品或者提供服务应当依法出具纸质发票或者电子发票等购货凭证或者服务单据。'
SELLER = '商家应根据实际交易情况开具真实、合法、有效的发票。'


def test_invoice_issuance_excludes_service_fees_and_evidence_uploads():
    law = chunk('law', INVOICE, True)
    assert match_basis(law, chunk('tm', SELLER)) == 1
    assert match_basis(law, chunk('mt', '卖家应在买家发起开票诉求后10个自然日内完成发票开具。')) == 1
    for text in ['商家应上传采购发票。', '商家应就推广服务费给平台开具发票。',
                 '不适用于消费者要求商家开具发票。', '商家不得开具虚假发票。',
                 '商家须向天猫开具所有应开具的积分发票。', '商家如需开具纸质发票，需要提供资质。',
                 '商家需提供无法开具增值税专用发票的证明材料。', '商家逾期未能开具合作费用发票，应承担损失。']:
        assert not match_basis(law, chunk('r', text))


def test_returns_and_scope_of_exceptions():
    law = chunk('law', '网络商品销售者应当依法履行七日无理由退货义务。', True)
    assert match_basis(law, chunk('r', '商家须为消费者提供七天无理由退货服务。'))
    assert not match_basis(law, chunk('r', '定作商品可不支持七天无理由退货。'))
    audit = '网络交易平台提供者应当对其平台上的网络商品销售者履行七日无理由退货义务建立检查监控制度。'
    assert not match_basis(chunk('audit', audit, True), chunk('r', '商家须为消费者提供七天无理由退货服务。'))


def test_advertising_prohibition_can_span_numbered_list():
    law = chunk('law', '广告不得有下列情形：\n\n（一）损害公共利益；\n\n（三）使用“国家级”、“最高级”、“最佳”等用语。', True)
    rule = chunk('r', '广告禁止使用国家级、最高级、最佳等用语。')
    assert match_basis(law, rule)
    assert not match_basis(law, chunk('r', '介绍国家级、最高级、最佳等用语的含义。'))


def test_batch_retains_lexical_hits_during_targeted_semantic_supplement():
    calls = []
    def search(project, request, **kwargs):
        calls.append(request['retrieval_mode'])
        return {'hits': [chunk('first', SELLER)] + (
            [chunk('second', '商家应为消费者开具电子发票。')] if calls[-1] == 'semantic' else [])}
    service = SimpleNamespace(repository=SimpleNamespace(_db=None), search=search,
                              embedding_for=lambda *a, **kw: None)
    sync = RegulatorySync(service)
    with ThreadPoolExecutor(2) as pool:
        pairs, checked, failure = sync._match_batch(
            'p', [{'side': 'regulation'}], [chunk('law', INVOICE, True)], [], 10, pool, Counter())
    assert not failure and checked == 1
    assert calls == ['keyword', 'semantic']
    assert [rule['id'] for _, rule, _ in pairs] == ['first', 'second']


def test_partial_semantic_failure_does_not_advance_over_keyword_hit():
    def search(project, request, **kwargs):
        return {'hits': [chunk('first', SELLER)], 'complete': request['retrieval_mode'] == 'keyword'}
    service = SimpleNamespace(repository=SimpleNamespace(_db=None), search=search,
                              embedding_for=lambda *a, **kw: None)
    with ThreadPoolExecutor(2) as pool:
        pairs, checked, failure = RegulatorySync(service)._match_batch(
            'p', [{'side': 'regulation'}], [chunk('law', INVOICE, True)], [], 10, pool, Counter())
    assert isinstance(failure, RuntimeError)
    assert checked == 0 and pairs == []
