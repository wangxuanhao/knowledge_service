from knowledge_service.services import answers
from knowledge_service.services.qa_policy import DOCUMENT
from test_rule_document_oag import qa, source, request  # noqa: F401
import json
import pytest


def test_answer_prompt_explicitly_labels_scope_without_inferring_from_null_platform():
    rows = [
        {'citation': 'E1', 'text': '镜头遮挡', 'source_scope': 'all', 'query_platform': None},
        {'citation': 'E2', 'text': '平台细则', 'source_scope': 'specific', 'query_platform': '美团'},
        {'citation': 'U1', 'text': '旧版说明', 'source_scope': 'unknown', 'query_platform': None,
         'document_quote_allowed': True},
    ]
    system, material = answers.answer_messages('报警含义是什么？', rows, answer_purpose=DOCUMENT)
    groups = json.loads(material['content'])['platform_evidence']
    assert [(g['source_scope'], g['source_scope_label']) for g in groups] == [
        ('all', '通用规则'), ('specific', '指定平台：美团'), ('unknown', '适用平台待确认')]
    assert 'platform 为 null' in system['content']


def test_scope_validation_preserves_supported_explanation_and_corrects_the_observed_contradiction():
    evidence = [{'citation': 'E1', 'text': '报警表示镜头遮挡，清洁后复扫。',
                 'validity_status': 'effective', 'source_scope': 'all', 'query_platform': None}]
    explanation = '报警表示镜头遮挡 [E1]。清洁镜头后复扫 [E1]。'
    generated = (explanation + '\n\n由于证据未指定适用平台，该结论仅作为未指定平台的文档说明，'
                 '不得视为通用规则或归给任一平台。')
    text, mode, audit = answers.final_answer(generated, 'llm', evidence, {})
    assert explanation in text
    assert '通用规则' in text and '[E1]' in text
    assert '未指定' not in text
    assert mode == 'llm'
    assert audit['scope_corrections'] == ['E1']


@pytest.mark.parametrize(('scope', 'wrong', 'label'), [
    ('specific', '此规则适用于所有平台 [E1]。', '指定平台：美团'),
    ('unknown', '此规则适用于所有平台 [E1]。', '适用平台待确认'),
])
def test_scope_validation_does_not_upgrade_narrow_or_unconfirmed_scope(scope, wrong, label):
    evidence = [{'citation': 'E1', 'text': '退款说明', 'source_scope': scope,
                 'query_platform': '美团' if scope == 'specific' else None}]
    text, _, audit = answers.final_answer(wrong, 'llm', evidence, {})
    assert label in text
    assert '适用于所有平台' not in text
    assert audit['scope_corrections'] == ['E1']


def test_scope_validation_preserves_separately_cited_general_and_unknown_explanations():
    evidence = [{'citation': 'E1', 'text': '通用处置', 'source_scope': 'all'}]
    context = {'answer_purpose': DOCUMENT, '_document_quote_citations': ['U1'],
               'uncertain_references': [{'citation': 'U1', 'text': '旧版说明', 'source_scope': 'unknown',
                                         'validity_status': 'unknown'}]}
    text, mode, audit = answers.final_answer(
        '通用规则适用于所有平台 [E1]。未指定适用平台的旧版文档另有说明 [U1]。', 'llm', evidence, context)
    assert '通用规则适用于所有平台 [E1]' in text
    assert '未指定适用平台的旧版文档另有说明 [U1]' in text
    assert mode == 'llm'
    assert 'scope_corrections' not in audit


def test_scope_validation_leaves_the_question_scope_and_audience_conditions_intact():
    evidence = [{'citation': 'E1', 'text': '通用处置', 'source_scope': 'all'}]
    explanation = '问题未指定适用平台。此步骤仅适用于已登记的操作员 [E1]。'
    text, mode, audit = answers.final_answer(explanation, 'llm', evidence, {})
    assert text == explanation
    assert mode == 'llm'
    assert 'scope_corrections' not in audit


def test_unknown_material_is_found_but_not_eligible():
    context = {'structure_pending': {'count': 0}, 'uncertain_references': [
        {'citation': 'U1', 'text': '价格说明', 'usage': 'qualified_quote'}]}
    text, mode, audit = answers.final_answer('', 'evidence_only', [], context)
    assert '已找到相关材料' in text
    assert '生效时间' in text
    assert '[U1]' in text
    assert mode == 'evidence_only'
    state = answers.generation_state({'generate': True}, [], context)
    assert state == {'requested': True, 'called': False, 'skip_reason': 'no_eligible_evidence', 'material_status': 'unverified'}


def test_disabled_and_empty_generation_have_distinct_reasons():
    assert answers.generation_state({'generate': False}, [{'citation': 'E1'}], {})['skip_reason'] == 'disabled'
    assert answers.generation_state({'generate': True}, [], {})['skip_reason'] == 'no_evidence'
    state = answers.generation_state({'generate': True}, [{'citation': 'E1'}], {})
    assert not state['called'] and state['skip_reason'] is None
    assert answers.generation_state({'generate': True}, [{'citation': 'E1'}], {}, called=True)['called']


def test_identical_document_quotes_are_read_once_with_all_citations_retained():
    from knowledge_service.services.answer_validity import qualified_text
    text = qualified_text({'uncertain_references': [
        {'citation': citation, 'text': '# 价格说明\n**团购价：**销售价',
         'query_platform': '美团', 'usage': 'qualified_quote'}
        for citation in ['U1', 'U2']]})
    assert text.count('团购价') == 1
    assert '[U1]' in text and '[U2]' in text
    assert '\n# 价格说明' in text


def test_json_and_stream_explain_skip_without_calling_provider(qa, monkeypatch):
    service, repo, project = qa
    source(repo, project, 'undated')
    def forbidden(*args, **kwargs):
        raise AssertionError('Unverified sources cannot trigger a rule-answer model')
    monkeypatch.setattr(answers, 'external_client', forbidden)
    from knowledge_service.services import service as service_module
    monkeypatch.setattr(service_module, 'external_client', forbidden)
    body = request(generate=True)
    result = service.answer(project, body)
    done = [json.loads(block.split('\ndata: ', 1)[1])
            for block in answers.stream_events(service, project, body)
            if block.startswith('event: done')][0]
    for item in [result, done]:
        assert item['generation']['skip_reason'] == 'no_eligible_evidence'
        assert not item['generation']['called']
        assert item['mode'] == 'evidence_only'
        assert '已找到相关材料' in item['answer']


def test_json_and_stream_retrieve_the_contextualized_query(qa, monkeypatch):
    service, repo, project = qa
    source(repo, project, 'undated')
    queries = []
    original = answers.prepare_answer

    def record_query(owner, project_id, body, *args):
        queries.append(body['query'])
        assert 'conversation_context' not in body
        return original(owner, project_id, body, *args)

    monkeypatch.setattr(answers, 'prepare_answer', record_query)
    body = {**request(generate=False), 'query': '那第二次呢？',
            'conversation_context': [{'question': '团购价首次违规有哪些处置措施？'}]}
    service.answer(project, body)
    assert any(block.startswith('event: done') for block in answers.stream_events(service, project, body))
    assert len(queries) == 2 and queries[0] == queries[1]
    assert '团购价' in queries[0] and '第二次' in queries[0] and '首次' not in queries[0]
