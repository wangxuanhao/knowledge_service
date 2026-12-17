"""Identify cited clauses and shared operational requirements in source text."""
from functools import lru_cache
import re
import unicodedata

from .regulatory_obligations import specific_duties


_NUMBER = r'[〇零一二两三四五六七八九十百千万\d]{1,12}'
_ARTICLE = rf'第\s*({_NUMBER})\s*条(?:\s*之\s*({_NUMBER}))?'
_ARTICLE_AT_START = re.compile(rf'^[#* \t]*(?:[-–]\s*)?{_ARTICLE}')
_CITATION = re.compile(rf'《([^《》\r\n]{{3,120}})》\s*(?:的\s*)?{_ARTICLE}')
_DIGITS = dict(zip('〇零一二两三四五六七八九', (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
_UNITS = {'十': 10, '百': 100, '千': 1000, '万': 10000}


def _number(text):
    if text is None:
        return None
    if text.isdecimal():
        return int(text)
    value = digit = 0
    for char in text:
        if char in _UNITS:
            value += (digit or 1) * _UNITS[char]
            digit = 0
        else:
            digit = _DIGITS.get(char, int(char) if char.isdecimal() else 0)
    return value + digit


def _title_key(title):
    title = unicodedata.normalize('NFKC', title)
    embedded = re.search(r'《([^《》]+)》', title)
    if embedded:
        title = embedded[1]
    title = re.sub(r'\([^)]*(?:修订|修正|主席令|国务院令|第.*?号|现行|施行|实施)[^)]*\)', '', title)
    title = re.sub(r'^(?:中华人民共和国)?(?:国务院令|国家市场监督管理总局令|国家食品药品监督管理总局令)\s*', '', title)
    return re.sub(r'[\W_]+', '', title).removeprefix('中华人民共和国')


@lru_cache(maxsize=8192)
def citations(text):
    """Return exact-title, numbered-article references with a search phrase."""
    text = unicodedata.normalize('NFKC', text)
    return tuple(dict.fromkeys(
        ((_title_key(match[1]), _number(match[2]), _number(match[3])), match[0])
        for match in _CITATION.finditer(text)
        # Inspection specifications list statutes immediately before their own section.
        if not re.match(r'\s*【检验项目】', text[match.end():match.end() + 32])
    ))


def article_key(law):
    meta = law.get('metadata', {})
    title = meta.get('title') or ''
    text = unicodedata.normalize('NFKC', law['text'].lstrip())
    heading = _ARTICLE_AT_START.match(text)
    number = _ARTICLE_AT_START.match(meta.get('article_number') or '') or heading
    if number and title and re.search(r'[\u4e00-\u9fff]{4}', text[heading.end() if heading else 0:]):
        return _title_key(title), _number(number[1]), _number(number[2])
    return None


def citation_queries(anchor, is_regulation):
    if not is_regulation:
        return tuple(query for _, query in citations(anchor['text'])[:6])
    key = article_key(anchor)
    if key is None:
        return ()
    article = f'第{key[1]}条' + (f'之{key[2]}' if key[2] is not None else '')
    printed = anchor.get('metadata', {}).get('article_number')
    return (f'《{key[0]}》{printed or article}',)


# Each entry requires a concrete action and the corresponding object or condition
# in the same source passage. Common words such as 合规, 审核 and 处罚 carry no weight on their own.
_CONTROLS = tuple((name, re.compile(action), re.compile(context), prohibited) for name, action, context, prohibited in (
    ('expired_privacy_deletion', r'删除|匿名化|销毁', r'(?:个人信息|个人资料|个人数据).{0,50}(?:保存|存储|留存|保留|必要).{0,10}(?:期[限间]|届满)|(?:保存|存储|留存|保留|必要|超出|超过).{0,10}(?:期[限间]|届满).{0,72}(?:个人信息|个人资料|个人数据)', False),
    ('privacy_incident_notice', r'通知|告知|通报', r'个人(?:信息|数据).{0,16}(?:泄露|安全事件)|(?:泄露|安全事件).{0,24}个人(?:信息|数据)', False),
    ('privacy_sharing_consent', r'(?:(?:取得|征得|经由|经过|经).{0,12}同意|授权同意)', r'个人(?:信息|资料|数据).{0,55}(?:第三方|接收方)|(?:第三方|接收方).{0,55}个人(?:信息|资料|数据)', False),
    ('privacy_guardian_consent', r'(?:(?:取得|征得|经由|经过|经).{0,12}同意|授权同意)', r'(?:监护人.{0,65}(?:个人信息|个人资料)|(?:个人信息|个人资料).{0,65}监护人)', False),
    ('data_security_program', r'建立|制定|落实|采取', r'数据安全管理(?:制度|规范).{0,100}(?:技术措施|访问控制|权限管理|安全审计)|(?:技术措施|访问控制|权限管理|安全审计).{0,100}数据安全管理(?:制度|规范)', False),
    ('brand_authorization', r'提交|提供|取得|出具|持有', r'(?:品牌|商标|权利人|品牌方).{0,28}授权|授权.{0,28}(?:品牌|商标|权利人|品牌方)', False),
    ('business_license_verify', r'核验|核查|审查|查验|审核|复核', r'营业执照|工商登记信息|主体资质', False),
    ('food_license_verify', r'核验|核查|审查|查验|审核|复核', r'食品(?:生产|经营|生产经营)(?:许可|备案)', False),
    ('food_license_provide', r'提交|提供|上传|出示', r'食品(?:生产|经营|生产经营)(?:许可证|备案凭证)', False),
    ('food_license_obtain', r'取得|办理|持有', r'食品(?:生产|经营|生产经营)(?:许可|备案)', False),
    ('medical_license_verify', r'核验|核查|审查|查验|审核|复核', r'医疗器械(?:生产|经营|网络销售)(?:许可|备案|资质)', False),
    ('license_publication', r'公示|展示|公开|披露|亮证|亮照', r'营业执照|行政许可信息|经营证照', False),
    ('seller_identity_check', r'核验|核查|审查|查验|审核|复核|实名认证', r'(?:商家|商户|卖家|入网经营者|平台内经营者).{0,15}(?:身份|实名)|(?:身份|实名).{0,15}(?:商家|商户|卖家|入网经营者|平台内经营者)', False),
    ('streamer_identity_check', r'核验|核查|审查|查验|审核|复核|实名认证', r'(?:主播|直播营销人员|直播人员).{0,12}(?:身份|实名)|(?:身份|实名).{0,12}(?:主播|直播营销人员|直播人员)', False),
    ('fraudulent_reviews', r'刷(?:单炒信|好评|差评)|炒作虚假好评|编造(?:用户)?评价|虚构(?:用户)?评价|制造虚假(?:用户)?评价|组织虚假评价|写不真实好评', r'.', True),
    ('fraudulent_traffic', r'虚构|伪造|篡改|虚标|制造虚假|干预或制造虚假|刷量', r'收藏量|点击量|关注量|点赞量|阅读量|订阅量|转发量|浏览量|虚假流量|虚假的社交数据', True),
    ('fake_orders', r'刷单|炒作|虚构|虚假', r'虚假交易|虚构交易|虚假订单|虚构订单|虚假销量|刷单炒信', True),
    ('cross_border_bulk_orders', r'反复|多次|批量|高频|大量', r'跨境|海关|个人自用|合理自用|同一购买人', True),
    ('preapproval_for_ads', r'审查|审批|批准', r'(?:广告|宣传).{0,70}(?:发布前|未经审查.{0,12}(?:不得|严禁).{0,8}发布)|(?:发布前|未经审查).{0,40}(?:广告|发布)', False),
    ('fake_pricing', r'虚构原价|先提价后打折|虚假折扣|价格欺诈|虚假降价', r'.', True),
    ('seven_day_return', r'提供|支持|办理|拒绝|退货申请|可发起', r'七[天日]无理由退货|7[天日]无理由退货', False),
    ('return_freight', r'承担|扣除|支付', r'退(?:回|货).{0,12}运费|运费.{0,14}退(?:回|货)', False),
    ('complaint_channel', r'畅通|建立|开通|设置|公布', r'(?:投诉|举报).{0,12}(?:渠道|通道|入口|机制)', False),
    ('dangerous_product_recall', r'召回', r'(?:风险|缺陷|危及|不合格).{0,32}(?:商品|产品|药品|医疗器械|食品)|(?:商品|产品|药品|医疗器械|食品).{0,32}(?:风险|缺陷|危及|不合格)', False),
    ('food_safety_inspection', r'抽样检验|抽检|抽查', r'(?:食品|餐饮|食安).{0,20}(?:安全|风险|检验|抽查|抽检)|(?:安全|风险|检验|抽查|抽检).{0,20}(?:食品|餐饮|食安)', False),
    ('kitchen_visibility', r'明厨亮灶|阳光厨房', r'接入|推动|推进|展示|覆盖|提供技术支持', False),
    ('food_label_display_area', r'标示|标明|计算', r'最大表面面积.{0,32}(?:包装|标签|计算)|(?:包装|标签|计算).{0,32}最大表面面积', False),
    ('prohibited_content', r'发布|传播|展示|制作|发布含有', r'(?:英雄烈士|邪教|淫秽|色情|赌博).{0,28}(?:国家|煽动|暴力|英烈|宣扬|内容)|(?:国家|煽动|暴力|英烈|宣扬|内容).{0,28}(?:英雄烈士|邪教|淫秽|色情|赌博)', True),
))
_CONTROL_TERMS = re.compile('必须|不得|严禁|禁止|抵制|应|须|需要|可发起|予以|纳入|违规|要求|将对|将按|已建立|持续推动|提供技术支持|计算方法')
_PROHIBITION = re.compile(r'不得|不应|严禁|禁止|不能|不(?:予|得|可)')
_ROLES = re.compile(
    r'(?P<authority>(?:主管|监管|管理|公安)部门|行政机关|人民政府|海关|市场监管局)'
    r'|(?P<seller>商家|商户|销售者|卖家|平台内经营者|经营者)'
    r'|(?P<platform>平台(?:经营者|企业|服务提供者)?|服务提供者)'
    r'|(?P<creator>主播|达人|创作者|直播营销人员)'
    r'|(?P<consumer>消费者|买家|寄件人)'
)
_LITERAL_ACTION = re.compile(
    r'(?:建立健全|建立|制定|签订|设置|保存|留存|记录|提交|提供|取得|退还|返还|'
    r'核验|核查|审查|公示|披露|出示|标明|标示|采取|禁止|禁止发布|删除|停止)'
    r'(?P<object>[\u4e00-\u9fff]{9,})'
)
_GENERIC_OBJECT = re.compile(r'^(?:有关|相关|相应|本办法|本规定|必要|各项|以下|其|一定|法律|监管要求)')
_COMPLAINT_CONTEXTS = tuple((name, re.compile(pattern)) for name, pattern in (
    ('food', r'食品|餐饮|食安'),
    ('content', r'公众账号|直播内容|有害信息|评论|网络内容'),
    ('transaction', r'商品交易|订单|履约|退货|消费争议'),
))


@lru_cache(maxsize=8192)
def controls(text):
    matched = {(name, False, None) for name in specific_duties(text)}
    for clause in re.split(r'(?:[。；;！？]|\n\s*\n)+', text):
        clause = re.sub(r'\s+', '', clause)
        if not _CONTROL_TERMS.search(clause):
            continue
        for literal in _LITERAL_ACTION.finditer(clause):
            target = literal['object']
            prefix = clause[max(0, literal.start() - 70):literal.start()]
            roles = list(_ROLES.finditer(prefix))
            if roles and not _GENERIC_OBJECT.search(target):
                # An exact action and a long object span can cover requirements
                # outside the named patterns when the same responsible role is stated.
                action = clause[literal.start():literal.start('object')]
                local_prefix = re.split(r'[，、：:]', prefix)[-1]
                matched.add(('literal:' + action + target[:9], bool(_PROHIBITION.search(local_prefix)),
                             roles[-1].lastgroup))
        for name, action, context, prohibited in _CONTROLS:
            for verb in action.finditer(clause):
                before = clause[max(0, verb.start() - 90):verb.start()]
                after = clause[verb.end():verb.end() + 95]
                passage = before + verb[0] + after
                if not context.search(passage):
                    continue
                if name == 'food_safety_inspection' and re.search(r'考核|培训', passage):
                    continue
                if name == 'food_license_provide' and re.search(r'申请(?:食品.{0,8})?许可|许可申请书', passage):
                    continue
                local_prefix = re.split(r'[，、：:]', before)[-1]
                is_negative = prohibited or bool(_PROHIBITION.search(local_prefix))
                roles = list(_ROLES.finditer(before))
                role = roles[-1].lastgroup if roles else None
                # Refusing a qualifying return is the inverse phrasing of providing it.
                if name == 'seven_day_return' and verb[0] == '拒绝':
                    is_negative = not is_negative
                if name == 'complaint_channel':
                    topics = [topic for topic, pattern in _COMPLAINT_CONTEXTS if pattern.search(passage)]
                    for topic in topics or ['general']:
                        matched.add((name + ':' + topic, is_negative, role))
                else:
                    matched.add((name, is_negative, role))
    return frozenset(matched)


def match_basis(law, rule):
    """Return 2 for a verified numbered citation, 1 for a shared control, and 0 otherwise."""
    key = article_key(law)
    if key is not None and any(reference == key for reference, _ in citations(rule['text'])):
        return 2
    left, right = (controls(row['text']) for row in (law, rule))
    # Campaign recaps list common abuses across unrelated industries. Keep
    # explicit references and any other shared, concrete control.
    meta = law.get('metadata', {})
    title = (meta.get('title') or '').strip()
    if (meta.get('regulatory_type') == 'other' and '召开' in title
            and title.endswith('行政指导会') and title not in rule['text']):
        left = {control for control in left if control[0] not in ('fake_orders', 'fake_pricing')}
    return int(any(name == other and negative == other_negative
                   and (role is None or other_role is None or role == other_role)
                   for name, negative, role in left for other, other_negative, other_role in right))
