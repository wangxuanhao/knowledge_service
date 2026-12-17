import pytest

from knowledge_service.services.regulatory_obligations import specific_duties


@pytest.mark.parametrize('topic,law,rule,wrong', [
    ('patent_sale', '未经专利权人许可，不得为生产经营目的制造、销售其专利产品。',
     '未经专利权人授权，商家不得销售专利产品。', '商家须提供专利权证明。'),
    ('food_purchase', '食品经营企业应当建立食品进货查验记录制度。',
     '商户应建立并执行食品进货查验制度。', '应当建立药品进货查验制度。'),
    ('food_expired', '禁止生产经营下列食品：（一）变质的食品；（二）超过保质期的食品。',
     '商户不得销售已过保质期的食品。', '禁止销售超过保质期的化妆品。'),
    ('quality_certificate', '产品或者其包装上的标识必须真实，并符合下列要求：（一）有产品质量检验合格证明；',
     '产品必须有产品质量检验合格证明。', '请上传照片作为证明。'),
    ('sensitive_consent', '处理敏感个人信息应当取得个人的单独同意。',
     '我们会在处理您的敏感个人信息前征得您的单独同意。', '处理个人信息无需取得用户单独同意。'),
    ('data_copy', '个人有权向个人信息处理者查阅、复制其个人信息。',
     '您可以查阅和复制您的个人信息。', '商家不得复制用户个人信息。'),
    ('privacy_correction', '个人发现其个人信息不准确或者不完整的，有权请求个人信息处理者更正、补充。',
     '您可以更正您的个人信息。', '未经同意商户不得更正个人信息。'),
    ('withdraw_consent', '基于个人同意处理个人信息的，个人有权撤回其同意。',
     '您可以随时撤回对我们处理个人信息的授权同意。', '您可以撤回已提交的知识产权投诉。'),
    ('ip_notice', '知识产权权利人认为其知识产权受到侵害的，有权通知电子商务平台经营者采取删除、屏蔽、断开链接等必要措施。',
     '平台在收到知识产权侵权通知后，将及时删除商品或断开链接。', '平台将删除虚假信息并断开链接。'),
    ('ip_counter_notice', '平台内经营者接到转送的通知后，可以向电子商务平台经营者提交不存在侵权行为的声明。',
     '商家可提交不侵权声明。', '商家应提交侵权投诉材料。'),
    ('food_license_display', '食品生产经营者应当在其经营活动主页面显著位置公示其食品生产经营许可证。',
     '商家须在店铺首页展示食品经营许可证。', '商家须在入驻时上传食品经营许可证。'),
    ('food_claim', '食品广告的内容应当真实合法，不得含有虚假内容，不得涉及疾病预防、治疗功能。',
     '普通食品禁止宣传疾病预防或治疗功能。', '医疗机构不得发布未经审查的广告。'),
    ('quality_fraud', '销售者销售产品，不得掺杂、掺假，不得以假充真、以次充好。',
     '商家不得销售以假充真或以次充好的商品。', '用户投诉商品以次充好。'),
    ('return_gifts', '消费者退货时应当将商品本身、配件及赠品一并退回。',
     '退货时须将赠品和配件一同寄回。', '赠品无需一并退回。'),
    ('return_intact', '消费者退回的商品应当完好。',
     '退回商品须保持完好。', '签收时请检查商品是否完好。'),
    ('trade_retention', '商品和服务信息、交易信息保存时间自交易完成之日起不少于三年。',
     '平台至少保存订单信息3年。', '平台保存交易信息不超过三年。'),
])
def test_duties_require_same_action_object_and_polarity(topic, law, rule, wrong):
    assert topic in specific_duties(law)
    assert topic in specific_duties(rule)
    assert topic not in specific_duties(wrong)


def test_distinguishes_food_label_and_advertisement():
    assert 'food_claim' not in specific_duties('食品标签、说明书不得涉及疾病预防、治疗功能。')
    assert 'food_label_claim' in specific_duties('食品标签、说明书不得涉及疾病预防、治疗功能。')
    assert 'food_label_claim' not in specific_duties('食品广告不得涉及疾病预防、治疗功能。')


def test_patent_and_consent_paraphrases():
    assert 'patent_sale' in specific_duties('未经专利权人许可，以生产经营为目的，销售他人的有效专利所保护的技术方案。')
    assert 'patent_sale' not in specific_duties('未经专利权人许可，不得发布专利证书。')
    assert 'sensitive_consent' in specific_duties('处理敏感个人信息，我们会根据您的使用情况单独征求您的同意。')
    assert 'sensitive_consent' in specific_duties('取得用户的单独同意后，合作伙伴才可收集敏感个人信息。')
    assert 'sensitive_consent' not in specific_duties('未经用户单独同意，不得收集非敏感个人信息。')
