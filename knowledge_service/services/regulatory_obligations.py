"""Specific duties that warrant a second retrieval pass even after a partial hit."""
from functools import lru_cache
import re

from .regulatory_market import market_evidence


_INVOICE = re.compile(
    r'(?:商家|商户|卖家|销售者|经营者).{0,34}(?:应当|应|须|需|有义务|必须).{0,45}'
    r'(?:(?:开具|出具).{0,16}发票|完成发票开具|完成开票)')
_INVOICE_EXCEPTION = re.compile(
    r'推广费|佣金|推广服务|服务费|技术服务|平台费|营销费用|合作费用|结算款|应付费用|积分发票|'
    r'(?:给|向)(?:平台|京东|美团|天猫|甲方|乙方)|向(?:对应)?商[户家]开具|举证|'
    r'不适用|不得|无需|不应|拒绝|虚开发票|采购发票|如需|如有需要|无法开具|未能开具|未开具|您需要')
_RETURN = re.compile(r'(?:七|7)[天日]无理由退货')
_RETURN_ACTION = re.compile(
    r'(?:应当|应|须|必须|承诺|需).{0,18}(?:履行|提供|支持|执行|遵守).{0,16}(?:七|7)[天日]无理由退货'
    r'|(?:七|7)[天日]无理由退货.{0,15}(?:是指|指).{0,40}(?:收到|签收|收货).{0,14}(?:7|七)[天日]内')
_RETURN_EXCEPTION = re.compile(r'不支持|不适用|不提供|不履行|除外|无须|无需|不得|拒绝|处罚|查处|监督检查|检查监控|督促')
_AD_LIST = re.compile(r'广告不得有下列情形[^。]{0,240}使用.{0,4}国家级.{0,12}最高级.{0,12}最佳')
_TOPICS = tuple((name, re.compile(pattern)) for name, pattern in (
    ('recommendation_opt_out', r'(?:可|应当|可以|提供).{0,35}关闭(?:个性化|算法)推荐'),
    ('synthetic_label', r'(?:生成合成内容|生成合成信息|AI生成|人工智能生成|深度合成).{0,55}(?:应当|应|需|必须).{0,35}(?:显式标识|显著标识|显著标注|明确标识|主动声明)'),
    ('bundle_default', r'(?:搭售|捆绑销售).{0,38}(?:不得|禁止).{0,24}默认(?:同意|勾选|选择)'),
    ('ad_superlative', r'(?:不得|禁止|不得含有).{0,85}国家级.{0,12}最高级.{0,12}最佳'),
    ('tax_reporting', r'(?:平台企业|平台经营者|平台)(?:应当|应|需|须|将).{0,48}向.{0,12}税务机关.{0,8}报送.{0,45}(?:收入信息|身份信息|涉税信息)'),
    ('renewal_notice', r'(?:自动续费|自动续订|自动展期).{0,60}(?:应当|应|将|会).{0,50}(?:提醒|提示|提请).{0,12}(?:消费者|用户|您)'),
))
_TRIGGER = re.compile(
    r'发票|开票|无理由退货|关闭个性化推荐|关闭算法推荐|生成合成|AI生成|人工智能生成|深度合成|搭售|捆绑销售|最高级|涉税信息|税务机关|自动续'
    r'|单独同意|单独征求|撤回|复制|更正|侵权|知识产权|专利权人|进货查验|食品经营许可|食品生产经营许可|保质期|疾病|以次充好|以假充真'
    r'|质量检验合格证明|赠品|完好|交易信息|订单信息')

# Include the responsible party or limiting condition. A shared noun by itself
# (e.g. "食品经营许可证" in an upload request) does not evidence a duty.
_DUTIES = tuple((name, re.compile(pattern), re.compile(exclusion) if exclusion else None)
                for name, pattern, exclusion in (
    ('sensitive_consent', r'敏感个人信息.{0,40}(?:(?:取得|征得|获取|获得).{0,12}单独同意|单独征求.{0,8}同意)'
     r'|取得.{0,10}单独同意.{0,25}(?:收集|处理)敏感个人信息', r'无需|不必|不需要|未取得|未经|除外|非敏感个人信息'),
    ('withdraw_consent', r'(?:有权|可以|您可).{0,15}撤回.{0,28}(?:同意|授权)', r'不同意|不可撤回|不得撤回'),
    ('data_copy', r'(?:有权|可以|您可).{0,20}(?:查阅|访问|查询).{0,6}复制.{0,10}个人信息', r'无权|不得|不能'),
    ('privacy_correction', r'(?:有权|可以|您可).{0,20}(?:更正.{0,12}个人信息|个人信息.{0,10}更正)', r'不得|不能|无法'),
    ('ip_notice', r'(?:知识产权|权利人).{0,35}(?:通知|投诉).{0,45}(?:删除|屏蔽|断开链接|下架)', r'无需|不予处理'),
    ('ip_counter_notice', r'(?:可|有权).{0,25}提交.{0,10}(?:不存在侵权行为的|不侵权的?|未侵权的?)声明', r'不可|不得|无法'),
    ('patent_sale', r'未经专利权人(?:的)?(?:许可|授权).{0,60}(?:销售|制造).{0,20}(?:专利产品|有效专利.{0,25}(?:技术方案|设计))', None),
    ('food_license_display', r'(?:应当|应|须|需).{0,32}(?:公示|展示|亮明).{0,22}食品(?:生产)?经营许可证',
     r'未按|无需|未公示|未展示|不得|无需公示'),
    ('food_purchase', r'(?:应当|应|须|需).{0,18}(?:建立|执行|落实).{0,12}食品进货查验(?:记录)?制度', r'未建立|未执行|无需'),
    ('food_claim', r'食品.{0,45}(?:不得|禁止|严禁).{0,20}疾病(?:预防|治疗)', r'药品广告|医疗器械广告|标签|说明书'),
    ('food_label_claim', r'食品.{0,20}(?:标签|说明书).{0,30}不得涉及疾病预防、?治疗', None),
    ('food_expired', r'(?:禁止|不得|严禁).{0,10}(?:销售|经营|出售).{0,14}(?:过期|超过保质期|已过保质期)的?食品', None),
    ('quality_fraud', r'(?:禁止|不得|严禁).{0,32}(?:以假充真|以次充好)', r'虚拟货币|投票'),
    ('quality_certificate', r'(?:应当|应|须|必须).{0,20}(?:附有|具有|具备|有)产品质量检验合格证明', None),
    ('return_gifts', r'(?:应当|应|须|需|请).{0,30}赠品.{0,15}(?:一并|一同|同时)(?:寄回|退回|返还)', r'无需|无须|不必|不能|无法|不需要'),
    ('return_intact', r'退回的?商品.{0,12}(?:应当|应|须|需).{0,8}完好', r'无需|无须|不完好|无法|无需保持'),
    ('trade_retention', r'(?:(?:交易|订单)信息.{0,12}保存.{0,24}(?:不少于|至少)|至少保存.{0,6}(?:交易|订单)信息.{0,4})(?:三|3)年', None),
))
_EXPIRED_LIST = re.compile(r'禁止生产经营下列食品[^。]{0,900}超过保质期的食品')
_CERTIFICATE_LIST = re.compile(r'包装上的标识必须真实[^。]{0,60}有产品质量检验合格证明')


@lru_cache(maxsize=4096)
def specific_duties(text):
    """Match whole obligations locally, keeping exclusions within the same sentence."""
    names = set(market_evidence(text))
    if not _TRIGGER.search(text):
        return frozenset(names)
    if '最高级' in text and _AD_LIST.search(text):
        names.add('ad_superlative')
    if '保质期' in text and _EXPIRED_LIST.search(text):
        names.add('food_expired')
    if '质量检验合格证明' in text and _CERTIFICATE_LIST.search(text):
        names.add('quality_certificate')
    for sentence in re.split(r'[。；;！？]|\n\s*\n', text):
        clause = re.sub(r'\s+', '', sentence)
        if not _TRIGGER.search(clause):
            continue
        for name, pattern, exclusion in _DUTIES:
            if name == 'withdraw_consent' and '个人信息' not in clause:
                continue
            if pattern.search(clause) and not (exclusion and exclusion.search(clause)):
                names.add(name)
        if _INVOICE.search(clause) and not _INVOICE_EXCEPTION.search(clause):
            names.add('sales_invoice')
        if _RETURN.search(clause) and _RETURN_ACTION.search(clause) and not _RETURN_EXCEPTION.search(clause):
            names.add('return_service')
        for name, pattern in _TOPICS:
            if pattern.search(clause):
                names.add(name)
    return frozenset(names)
