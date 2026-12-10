from contextlib import contextmanager, nullcontext
import json
from types import SimpleNamespace

import pytest
import httpx
from rdflib import Graph

from knowledge_service.core.llm_config import LLMConfig
from knowledge_service.services import communities, intake_vocabulary, ontology_intake


@pytest.fixture
def postgres_backend():
    pass


class Models:
    def __init__(self):
        self.catalog = self
        self.calls = []
        self.active = []

    def resolve(self, project):
        self.calls.append(project)
        return LLMConfig(profile_id=f'model-{len(self.calls)}', model='fixture',
                         base_url='https://model.example', api_key='fixture-key')

    @contextmanager
    def using(self, config):
        self.active.append(config.profile_id)
        try:
            yield config
        finally:
            self.active.remove(config.profile_id)


def test_community_followup_and_answer_share_one_leased_model(monkeypatch):
    service = object.__new__(communities.Communities)
    service.llm_models = models = Models()

    def followup(question, _context, *, model):
        assert model().profile_id == 'model-1'
        assert models.active == ['model-1']
        return question

    def answer(_project, _scope, _question, *, model, **kwargs):
        assert models.active == ['model-1']
        return {'model': model().profile_id}

    monkeypatch.setattr(communities, 'resolve_question', followup)
    monkeypatch.setattr(service, '_advanced_ask', answer)
    assert service.ask('project', {'kind': 'project'}, [], 'question', generate=True,
                       mode='global', level=0, conversation_context=['first']) == {'model': 'model-1'}
    assert models.calls == ['project']
    assert not models.active


def test_semantic_groups_use_chinese_labels_and_freeze_them_for_confirmation(monkeypatch):
    candidates = [
        {'id': str(index), 'kind': 'entity', 'proposed_type': label}
        for index, label in enumerate(('Platform', '平台', 'ServiceProvider', 'Vendor', 'Seller', 'Merchant',
                                       'Category', '商品类目', '商品类别'))
    ]
    vocabulary = intake_vocabulary.IntakeVocabulary(candidates, Graph())

    def reply(request):
        data = json.loads(json.loads(request.content)['messages'][-1]['content'])
        ids = {term['术语']: term['id'] for term in data['术语']}
        groups = [
            {'primary': ids[primary], 'aliases': [ids[alias]], 'zh_label': label}
            for primary, alias, label in (
                ('Platform', '平台', '平台服务'),
                ('ServiceProvider', 'Vendor', '服务商'),
                ('Seller', 'Merchant', '平台'),
                ('Category', '商品类目', '类目'),
            )
        ]
        groups[-1]['aliases'].append(ids['商品类别'])
        return httpx.Response(200, json={'choices': [
            {'message': {'content': json.dumps({'groups': groups})}}]})

    monkeypatch.setattr(intake_vocabulary, 'external_client', lambda *a, **kw:
                        httpx.Client(transport=httpx.MockTransport(reply)))
    config = Models().resolve('project')
    equivalences, label_suggestions, failed = intake_vocabulary.suggest_type_equivalences(config, vocabulary)
    assert not failed
    labels = vocabulary.localized_labels(equivalences, label_suggestions)
    assert labels == {'class:platform': '平台', 'class:serviceprovider': '服务商', 'class:category': '类目'}
    assert equivalences['class:vendor'] == 'class:serviceprovider'
    assert vocabulary.localized_labels({'class:merchant': 'class:seller'}, label_suggestions) == {}

    key = b'preview-test-key'
    token = ontology_intake._preview_fingerprint('selection', equivalences, key, labels=labels)
    assert ontology_intake._preview_term_decisions(token, key) == (equivalences, labels)
    old_token = ontology_intake._preview_fingerprint('selection', equivalences, key)
    assert ontology_intake._preview_term_decisions(old_token, key) == (equivalences, {})


def test_ontology_intake_holds_model_during_semantic_comparison(monkeypatch):
    intake = object.__new__(ontology_intake.OntologyIntake)
    models = Models()
    intake.service = SimpleNamespace(llm_models=models)
    intake.repository = SimpleNamespace(read_snapshot=nullcontext)
    monkeypatch.setattr(intake, '_selection', lambda *a: SimpleNamespace(candidates=[], overlay=''))
    monkeypatch.setattr(intake, '_plan', lambda *a, **kw: [{'warnings': [], 'can_add': False}])
    monkeypatch.setattr(ontology_intake, 'IntakeVocabulary', lambda *a: object())
    monkeypatch.setattr(ontology_intake, 'Ontology', lambda source: SimpleNamespace(graph=object()))

    def compare(config, _vocabulary):
        assert config.profile_id == 'model-1'
        assert models.active == ['model-1']
        return {}, {}, []

    monkeypatch.setattr(ontology_intake, 'suggest_type_equivalences', compare)
    assert intake.preview('project', {'create_new_draft': True})['warnings'] == []
    assert models.calls == ['project']
    assert not models.active


def test_ontology_intake_preview_survives_unavailable_semantic_service(monkeypatch):
    intake = object.__new__(ontology_intake.OntologyIntake)
    models = Models()
    intake.service = SimpleNamespace(llm_models=models)
    intake.repository = SimpleNamespace(read_snapshot=nullcontext)
    candidates = [{'id': 'candidate'}]
    monkeypatch.setattr(intake, '_selection',
                        lambda *a: SimpleNamespace(candidates=candidates, overlay=''))
    monkeypatch.setattr(ontology_intake, 'IntakeVocabulary', lambda *a: object())
    monkeypatch.setattr(ontology_intake, 'Ontology', lambda source: SimpleNamespace(graph=object()))

    def unavailable(*_):
        response = httpx.Response(502, request=httpx.Request('POST', 'https://model.example/'))
        response.raise_for_status()

    def deterministic_plan(project, request, *, compared_candidates):
        assert project == 'project'
        assert request.get('type_equivalences') == {}
        assert compared_candidates == ontology_intake._fingerprint(candidates)
        return [{'warnings': [], 'can_add': True, 'suggestions': [{'label': '平台'}]}]

    monkeypatch.setattr(ontology_intake, 'suggest_type_equivalences', unavailable)
    monkeypatch.setattr(intake, '_plan', deterministic_plan)
    report = intake.preview('project', {'create_new_draft': True})

    assert report['can_add']
    assert report['suggestions'] == [{'label': '平台'}]
    assert [warning['code'] for warning in report['warnings']] == ['semantic_normalization_unavailable']
    assert '人工核对近义术语' in report['warnings'][0]['message']
    assert not models.active


@pytest.mark.parametrize('relation_statuses', [(502, 200), (502, 502), (400,)])
def test_ontology_intake_retries_only_transient_failures_and_preserves_successes(monkeypatch, relation_statuses):
    intake = object.__new__(ontology_intake.OntologyIntake)
    models = Models()
    intake.service = SimpleNamespace(llm_models=models)
    intake.repository = SimpleNamespace(read_snapshot=nullcontext)
    candidates = [
        {'id': 'a', 'kind': 'entity', 'proposed_type': '商品类目'},
        {'id': 'b', 'kind': 'entity', 'proposed_type': '商品类别'},
        {'id': 'c', 'kind': 'relation', 'proposed_type': '归入类别'},
        {'id': 'd', 'kind': 'relation', 'proposed_type': '属于类目'},
    ]
    monkeypatch.setattr(intake, '_selection',
                        lambda *a: SimpleNamespace(candidates=candidates, overlay=''))
    received = {'class': 0, 'relation': 0}

    def reply(request):
        data = json.loads(json.loads(request.content)['messages'][-1]['content'])
        kind = data['种类']
        received[kind] += 1
        status = relation_statuses[received[kind] - 1] if kind == 'relation' else 200
        if status != 200:
            return httpx.Response(status)
        content = json.dumps({'groups': [{'primary': 0, 'aliases': [1]}]})
        return httpx.Response(200, json={'choices': [{'message': {'content': content}}]})

    def plan(_project, request, *, compared_candidates):
        assert compared_candidates == ontology_intake._fingerprint(candidates)
        return [{'warnings': [], 'can_add': True,
                 'mappings': request.get('type_equivalences', {})}]

    monkeypatch.setattr(intake_vocabulary, 'external_client', lambda *a, **kw:
                        httpx.Client(transport=httpx.MockTransport(reply)))
    monkeypatch.setattr(intake, '_plan', plan)
    report = intake.preview('project', {'create_new_draft': True})

    assert received == {'class': 1, 'relation': len(relation_statuses)}
    assert report['can_add']
    assert any(key.startswith('class:') for key in report['mappings'])
    assert any(key.startswith('relation:') for key in report['mappings']) == (relation_statuses[-1] == 200)
    if relation_statuses[-1] == 200:
        assert not report['warnings']
    else:
        assert [item['code'] for item in report['warnings']] == ['semantic_normalization_unavailable']
        assert '关系类型' in report['warnings'][0]['message']
    assert not models.active
