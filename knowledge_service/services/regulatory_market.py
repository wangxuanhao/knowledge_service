"""Identify market conduct by concrete obligations in one source sentence."""
import re


# Each pattern has a mandatory literal. Dispatch by that literal before running
# any of the more expensive context checks on long product catalogues.
_RULES = (
    ('ad_source', ('出处',),
     r'(?:统计资料|引证内容|引用数据|引用的?调查结果|广告使用数据).{0,45}(?:应当|应|须|需|必须).{0,30}(?:标明|表明|注明|标注)出处'),
    ('ad_disparage', ('贬低',),
     r'(?:不得|严禁|禁止).{0,10}贬低(?:其他|其它|其他同类|他人|同行|竞争对手).{0,12}(?:商品|产品|服务)'),
    ('ad_close', ('一键关闭',),
     r'弹(?:出|窗).{0,14}广告.{0,18}(?:应当|须|需|确保).{0,18}一键关闭'),
    ('ad_identification', ('广告',),
     r'广告应当具有可识别性|(?:须|需|应当|应|必须).{0,12}(?:显著|明显).{0,6}(?:标明|标注|标示).{0,3}[“「"《]广告[”」"》]'),
    ('ad_child', ('代言人',),
     r'(?:不得|禁止|严禁).{0,10}(?:不满|未满|小于)(?:十|10)周?岁.{0,14}(?:担任|作为|成为|作)广告代言人'),
    ('ad_untried', ('未使用过', '未接受过'),
     r'(?:不得|禁止|严禁).{0,8}(?:为.{0,4}未(?:使用|接受)过的.{0,24}(?:推荐|证明)|推荐.{0,5}未(?:使用|接受)过的(?:商品|服务))'),
    ('price_extra', ('费用', '标价之外'),
     r'(?:不得|禁止|严禁).{0,5}(?:收取.{0,6}(?:未予标明|未标明|未明示|未公示|未标示)的?费用|在标价之外加价)'),
    ('price_compare', ('最低成交价',),
     r'(?:被比较价格|划线价|原价).{0,14}(?:不得高于|不高于|不得超过).{0,26}前(?:七|7)[天日]内的?最低成交价'),
    ('price_items', ('计价单位',),
     r'(?:应当|应|须|需).{0,12}(?:标示|展示|标明|明示).{0,8}品名.{0,4}价格.{0,4}计价单位'),
    ('price_increase', ('先涨价', '先提价', '先涨后降', '提高标示价格'),
     r'(?:不得|严禁|禁止).{0,32}(?:先(?:涨价|提价)后(?:打折|降价|优惠)|先涨后降|'
     r'(?:折价|减价).{0,16}提高标示价格.{0,22}计算基准)'),
    ('reward_review', ('好评',),
     r'(?:返现|红包|卡券|返利|赠品).{0,17}(?:利诱|诱导|引导).{0,13}好评|'
     r'(?:严禁|不得|禁止).{0,24}好评(?:返现|返利|送礼|有礼|送红包)'),
    ('fake_metrics', ('虚构', '伪造', '捏造', '虚增'),
     r'(?:虚构|伪造|捏造|虚增)(?:商品|视频|直播间|用户|内容|虚假)?(?:收藏|点击|关注|点赞|阅读|订阅|转发|观看|播放|浏览)量'),
    ('prize_cap', ('最高奖',),
     r'(?:抽奖|有奖销售).{0,20}最高奖.{0,10}(?:不得超过|不超过|不得高于)(?:五万|5万|50000)元'),
    ('live_identity', ('主播', '直播发布者', '开播', '直播出镜人员', '直播营销人员', '直播权限'),
     r'直播发布者.{0,20}(?:真实身份信息进行审核|身份.{0,12}认证登记)|'
     r'(?:主播|直播发布者|直播出镜人员|开播前).{0,18}(?:须|需|应当|必须|应).{0,12}(?:实名认证|实名验证|身份认证)|'
     r'直播营销人员进行身份核验|通过实名认证开通.{0,8}直播功能'),
    ('live_false_claim', ('主播', '直播营销人员', '直播间', '直播人员', '直播内容', '直播严禁'),
     r'(?:主播|直播营销人员|直播人员|直播内容|直播间).{0,15}(?:不得|禁止|严禁|不允许).{0,22}(?:商品|功效|产品|服务).{0,45}'
     r'(?:虚假(?:或者引人误解的)?(?:商业)?宣传|虚假夸大宣传)|'
     r'(?:不得|禁止)在直播间(?:做|进行)虚假宣传|直播严禁夸大宣传、虚假宣传'),
    ('live_review', ('直播前', '开播'),
     r'(?:直播前|开播前).{0,22}(?:展示内容|讲解内容|直播内容|直播脚本).{0,32}(?:审核|审查)'),
    ('live_correction', ('口误',),
     r'(?:主播|直播营销人员|直播人员).{0,15}口误.{0,35}(?:应当|应|须|需).{0,15}纠正'),
    ('license_public', ('营业执照',),
     r'(?:应当|应|须|需).{0,16}(?:首页|主页|主页面|店铺页面).{0,18}(?:公示|展示|公开).{0,14}营业执照'),
    ('seller_verification', ('身份',),
     r'平台(?:经营者)?.{0,10}(?:应当|将|会|须).{0,40}(?:商家|商户|经营者).{0,12}身份.{0,36}核验|'
     r'平台(?:经营者)?.{0,8}(?:应当|将|会|须).{0,8}核验.{0,10}(?:商家|商户|经营者).{0,6}身份'),
    ('rule_notice', ('公示',),
     r'(?:修改内容|平台规则|规则变更|交易规则).{0,22}(?:至少在实施前|提前|生效前)(?:七|7)[日天].{0,8}公示|'
     r'(?:本规则|平台规则|规则发布之日).{0,32}公示(?:七|7)[日天]后(?:首次|正式)?生效'),
    ('exit_notice', ('公示',),
     r'(?:终止从事电子商务|终止经营|关闭店铺|退出平台|关店|停止经营).{0,25}提前(?:三十|30)(?:个自然)?[日天].{0,30}公示'),
    ('review_removal', ('删除',),
     r'平台(?:经营者)?.{0,5}不得(?:擅自)?删除(?:消费者|用户|买家).{0,30}评价'),
)
_BY_WORD = {}
for _name, _words, _pattern in _RULES:
    for _word in _words:
        _BY_WORD.setdefault(_word, []).append((_name, re.compile(_pattern)))
_WORDS = re.compile('|'.join(map(re.escape, _BY_WORD)))
_DATED_NOTICE = re.compile(r'\d{4}年\d{1,2}月\d{1,2}日.{0,20}(?:发布|公示)')
_NEGATED = re.compile(r'无需|无须|不需要|不必|不适用|未要求|不应要求|不属于')


def market_evidence(text):
    """Return a source excerpt per duty, without crossing sentence boundaries."""
    if not _WORDS.search(text):
        return {}
    evidence = {}
    for sentence in re.split(r'[。；;！？]|\n\s*\n', text):
        words = {match[0] for match in _WORDS.finditer(sentence)}
        if not words:
            continue
        compact = re.sub(r'\s+', '', sentence)
        for word in words:
            for name, pattern in _BY_WORD[word]:
                if name in evidence:
                    continue
                if name == 'rule_notice' and _DATED_NOTICE.search(compact):
                    continue
                for hit in pattern.finditer(compact):
                    if name == 'live_identity' and '虚拟主播' in compact[max(0, hit.start() - 5):hit.end()]:
                        continue
                    if _NEGATED.search(compact[max(0, hit.start() - 9):hit.end()]):
                        continue
                    evidence[name] = sentence.strip()
                    break
    return evidence
