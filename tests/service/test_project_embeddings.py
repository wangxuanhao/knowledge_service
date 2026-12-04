from types import SimpleNamespace

import pytest

from knowledge_service.integrations.embeddings import HashingEncoder


def test_project_embedding_selection_keeps_current_and_pending_separate(monkeypatch, tmp_path):
    from knowledge_service.services.project_embeddings import ProjectEmbeddingModels

    model = SimpleNamespace(id='external-1', backend='api', kind='embedding',
                            base_url='https://example.test/v1', model='remote-model',
                            api_key='sample-key', dimension=256, settings={})
    local = SimpleNamespace(id='local-embedding', backend='local', kind='embedding')
    seen = []

    class Profiles:
        def resolve(self, project, kind, *, pending=False):
            seen.append((project, kind, pending))
            return model if project == 'external-project' and pending else local

    monkeypatch.setenv('KG_EMBEDDING_API_KEY', 'wrong-key')
    monkeypatch.setenv('KG_EMBEDDING_LOCAL_FALLBACK', '1')
    models = ProjectEmbeddingModels(Profiles(), HashingEncoder(), tmp_path, dimension=256)
    current = models.encoder('external-project')
    other = models.encoder('other-project', pending=True)
    candidate = models.encoder('external-project', pending=True, document=True)

    assert current is other
    assert candidate.encoder.key == 'sample-key'
    assert 'example.test' not in candidate.identity
    assert candidate.identity != current.identity
    assert candidate.dimension == 256
    assert candidate.encoder._local_fallback is None
    model.settings = {'local_fallback': True}
    assert models.for_profile(model)._local_fallback is current
    assert models.for_profile(model, allow_fallback=False)._local_fallback is None
    assert seen == [('external-project', 'embedding', False),
                    ('other-project', 'embedding', True),
                    ('external-project', 'embedding', True)]


@pytest.mark.parametrize('candidate_model', ['remote-model', 'local-model'])
def test_failed_project_embedding_switch_preserves_serving_generation(tmp_path, candidate_model):
    from contextlib import nullcontext
    import json

    from knowledge_service.domain.search_filter_catalog import default_catalog
    from knowledge_service.repository.core import Repository

    repository = Repository(tmp_path / 'db')
    project = repository.create_project('project')['id']
    store = repository.projections
    schema = 5
    state = {'phase': 'ready', 'index_version': 1, 'embedding_model': 'local-model',
             'dim': 256, 'catalog': default_catalog().to_dict()}
    with repository._transaction():
        store._ensure_cursor(project, 'milvus', schema)
        repository._db.execute(
            """UPDATE projection_cursors SET status='ready',active_destination='knowledge_vectors',
               rebuild_state=? WHERE project_id=? AND target='milvus'""", (json.dumps(state), project))

    def begin():
        return store.begin_rebuild(project, 'milvus', schema, 'worker',
            lease_guard=lambda claim: nullcontext(lambda: True),
            embedding_model=candidate_model, dim=256, keep_serving=True)

    rebuild = begin()
    assert rebuild['state']['index_version'] == 2
    assert store.search_index(project, schema)['embedding_model'] == 'local-model'

    store.mark_failed(rebuild['claim'], RuntimeError('candidate failed'), schema)

    assert store.search_index(project, schema)['index_version'] == 1
    assert store.search_index(project, schema)['embedding_model'] == 'local-model'
    assert begin()['state']['index_version'] == 3


def test_remote_embedding_cannot_call_provider_after_profile_is_deleted(monkeypatch, tmp_path):
    from contextlib import contextmanager

    from knowledge_service.services.project_embeddings import ProjectEmbeddingModels, use_encoder

    profile = SimpleNamespace(id='shared-remote', backend='api', kind='embedding',
                              base_url='https://example.test/v1', model='remote-model',
                              api_key='sample-key', dimension=256, settings={})

    class Profiles:
        deleted = False
        in_use = 0

        @contextmanager
        def using(self, selected):
            assert selected is profile
            if self.deleted:
                raise KeyError(selected.id)
            self.in_use += 1
            try:
                yield
            finally:
                self.in_use -= 1

    profiles = Profiles()
    encoder = ProjectEmbeddingModels(profiles, HashingEncoder(), tmp_path).for_profile(profile)
    seen = []
    monkeypatch.setattr(encoder, '_encode_with_fallback',
                        lambda texts: seen.append((profiles.in_use, texts)) or [[1.0]])

    with use_encoder(encoder):
        assert profiles.in_use == 1
        assert encoder.encode(['original operation']) == [[1.0]]
        assert profiles.in_use == 1
    assert profiles.in_use == 0

    profiles.deleted = True
    with pytest.raises(KeyError):
        encoder.encode(['no outbound request'])
    assert seen == [(2, ['original operation'])]
