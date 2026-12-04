from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import pytest

from knowledge_service.core.llm_config import LLMConfig
from knowledge_service.services import communities, ontology_intake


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
        return {}

    monkeypatch.setattr(ontology_intake, 'suggest_type_equivalences', compare)
    assert intake.preview('project', {'create_new_draft': True})['warnings'] == []
    assert models.calls == ['project']
    assert not models.active
