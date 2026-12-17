"""Automatic matching should not confuse a meeting recap with an operative clause."""
import pytest

from knowledge_service.services.regulatory_evidence import match_basis


def report(text, kind='other'):
    return {'metadata': {'title': '市场监管局召开网络交易行政指导会', 'regulatory_type': kind},
            'text': text}


@pytest.mark.parametrize('conduct', ['虚假交易', '价格欺诈'])
def test_shared_topic_alone_does_not_promote_a_meeting_recap(conduct):
    law = report(f'会议要求严禁{conduct}。')
    rule = {'text': f'平台内经营者不得实施{conduct}。'}
    assert match_basis(law, rule) == 0


def test_keep_substantive_controls_and_explicit_references():
    law = report('会议要求严禁虚假交易。平台应核验商家身份。')
    assert match_basis(law, {'text': '平台应核验商家身份。不得虚假交易。'}) == 1
    title = law['metadata']['title']
    assert match_basis(law, {'text': f'根据《{title}》的要求，商家不得虚假交易。'}) == 1
    numbered = report('第三条 商家不得虚假交易。')
    assert match_basis(numbered, {'text': f'依据《{title}》第三条开展整改。'}) == 2


@pytest.mark.parametrize('kind', ['law', 'policy', 'standard', None])
def test_keep_normal_materials_and_untyped_sources(kind):
    law = report('经营者不得实施价格欺诈。', kind)
    assert match_basis(law, {'text': '经营者不得实施价格欺诈。'}) == 1


def test_keep_other_materials_that_are_not_meeting_recaps():
    law = report('经营者不得实施虚假交易。')
    law['metadata']['title'] = '网络交易监管要求'
    assert match_basis(law, {'text': '经营者不得实施虚假交易。'}) == 1
