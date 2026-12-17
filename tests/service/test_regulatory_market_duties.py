from types import SimpleNamespace

import pytest

from knowledge_service.services.regulatory_comparison import RegulatoryComparison
from knowledge_service.services.regulatory_obligations import specific_duties


@pytest.mark.parametrize('key,law,example,negative', [
    ('ad_source', '广告使用统计资料等引证内容的，应当真实、准确，并表明出处。', '引用数据应当标明出处。', '店铺名称应当真实、准确。'),
    ('ad_disparage', '广告不得贬低其他生产经营者的商品或者服务。', '不得贬低其他商家的商品。', '用户可以投诉其他商家。'),
    ('ad_close', '在互联网页面以弹出等形式发布的广告，应当显著标明关闭标志，确保一键关闭。', '弹窗广告应当能一键关闭。', '用户可一键关闭个性化推荐。'),
    ('live_review', '在直播前依照有关规定对展示内容、讲解内容、服装等进行审核。', '商家应在开播前对直播内容进行审核。', '平台在直播结束后审核投诉。'),
    ('live_correction', '发现直播营销人员出现口误、表述不完整等情形时，应当现场进行纠正。', '主播出现口误需及时纠正。', '商家应当纠正错误价格。'),
    ('live_false_claim', '直播营销人员不得对商品作虚假宣传。', '不得在直播间做虚假宣传。', '直播间应提供虚假宣传举报入口。'),
    ('live_identity', '直播发布者的真实身份信息进行审核。', '直播出镜人员应按照要求完成实名认证。', '使用虚拟主播的，需进行实名认证。'),
    ('rule_notice', '平台规则应当至少在实施前七日予以公示。', '本规则公示7天后生效。', '本规则规定商家违规信息公示7天。'),
    ('price_increase', '不得在折价、减价前临时显著提高标示价格并作为折价、减价计算基准。', '禁止先提价后打折。', '促销结束后恢复原价。'),
    ('ad_identification', '广告应当具有可识别性，能够使消费者辨明其为广告。', '商业推广应显著标明“广告”字样。', '广告应当标明广告主名称。'),
    ('ad_child', '不得利用不满十周岁的未成年人作为广告代言人。', '禁止使用未满10周岁的儿童担任广告代言人。', '不得向未成年人推送广告。'),
    ('ad_untried', '不得为其未使用过的商品或者未接受过的服务作推荐、证明。', '代言人不得推荐本人未使用过的商品。', '用户未使用过该商品。'),
    ('price_extra', '不得收取任何未予标明的费用。', '商户禁止收取未明示的费用。', '商家须列明配送费用。'),
    ('price_compare', '被比较价格应当不高于该经营者在同一经营场所进行价格比较前七日内的最低成交价格。', '划线价不得高于促销前7天内的最低成交价。', '平台展示近30天最低价。'),
    ('price_items', '经营者销售商品应当标示商品的品名、价格和计价单位。', '商品须标明品名、价格、计价单位。', '商品价格可以修改。'),
    ('reward_review', '以返现、红包、卡券等方式利诱用户作出指定好评。', '不得以返现方式诱导消费者给予好评。', '好评用户申请退款，原路返现。'),
    ('fake_metrics', '虚构收藏量、点击量、关注量、点赞量等流量数据。', '禁止伪造点赞量或播放量。', '展示点赞量和播放量。'),
    ('prize_cap', '抽奖式有奖销售最高奖的金额不得超过五万元。', '抽奖活动最高奖品价值不得超过50000元。', '商家保证金不超过五万元。'),
    ('live_identity', '互联网直播服务提供者应当对互联网直播发布者的真实身份信息进行审核。', '主播需完成实名认证后方可开播。', '对直播用户进行基于移动电话号码的真实身份信息认证。'),
    ('live_false_claim', '直播间运营者、直播营销人员不得对商品或者服务的性能、功能、质量等作虚假或者引人误解的商业宣传。', '主播不得对商品功效进行虚假宣传。', '平台处理虚假宣传投诉。'),
    ('license_public', '电子商务经营者应当在其首页显著位置，持续公示营业执照信息。', '商家须在店铺首页展示营业执照。', '开店需上传营业执照。'),
    ('seller_verification', '平台经营者应当要求申请进入平台销售商品的经营者提交其身份、地址、联系方式等真实信息，进行核验、登记。', '平台将核验入驻商家的身份信息。', '商家应提交身份证明。'),
    ('rule_notice', '修改内容应当至少在实施前七日予以公示。', '平台规则变更应提前7天公示。', '商家在公示后七日内可以申诉。'),
    ('exit_notice', '电子商务经营者自行终止从事电子商务的，应当提前三十日在首页显著位置持续公示有关信息。', '商家关闭店铺应提前30天在店铺首页进行公示。', '店铺因违规被关闭30天。'),
    ('review_removal', '电子商务平台经营者不得删除消费者对其平台内销售的商品或者提供的服务的评价。', '平台不得擅自删除用户评价。', '平台可删除违规评价。'),
])
def test_market_duties(key, law, example, negative):
    assert key in specific_duties(law)
    assert key in specific_duties(example)
    assert key not in specific_duties(negative)


def test_specific_event_is_not_a_standing_notice_requirement():
    assert 'rule_notice' not in specific_duties('本规则于2021年3月16日首次发布，公示7日后生效。')
    assert 'rule_notice' in specific_duties('平台规则变更应提前7日在网站公示。')


def test_repeated_article_does_not_hide_a_direct_reference():
    def chunk(key, text, side='platform_rule'):
        return dict(kind='chunk', version_id=key, source_id=key, text=text, metadata={'material_category': side})
    text = '商家应在店铺首页展示营业执照。'
    law = chunk('law', '第十五条 ' + text, 'regulatory')
    law['metadata'].update(title='中华人民共和国电子商务法', article_number='第十五条')
    duplicate = chunk('same', text)
    direct = chunk('direct', '依照《电子商务法》第十五条执行。')
    direct['source_id'] = duplicate['source_id']
    service = SimpleNamespace(repository=SimpleNamespace(_db=None),
                              search=lambda *a, **kw: {'hits': [duplicate, direct]})
    result = RegulatoryComparison(service).synchronized_pairs('p', law, 'regulation', [], {})
    assert [row['version_id'] for _, row, _ in result] == ['direct']


def test_targeted_slots_prioritize_shared_duties_and_do_not_expand_generic_hits():
    broad = '平台应在保存期限届满后删除个人信息。'
    duty = '商家应根据实际交易情况开具真实、合法、有效的发票。'
    def chunk(key, text, side='platform_rule'):
        return dict(kind='chunk', version_id=key, source_id=key, text=text, metadata={'material_category': side})
    law = chunk('law', broad + duty, 'regulatory')
    hits = [chunk(str(i), broad) for i in range(7)]
    service = SimpleNamespace(repository=SimpleNamespace(_db=None),
                              search=lambda p, req, **opts: {'hits': hits if req['retrieval_mode'] == 'keyword'
                                                             else [chunk('specific', duty)]})
    rows = RegulatoryComparison(service).synchronized_pairs('p', law, 'regulation', [], {})
    assert [b['source_id'] for _, b, _ in rows] == ['specific', '0', '1', '2']
