from types import SimpleNamespace

from knowledge_service.domain.search_filter_catalog import default_catalog
from knowledge_service.domain.search_projection import MATERIAL_CONTEXT_CAPABILITY, build_generation_projections
from knowledge_service.repository import Repository
from knowledge_service.repository.projection_inputs import ProjectionInputs
from knowledge_service.services.projection_audit import reconcile_milvus_index
from knowledge_service.services.projection_runtime import MilvusProjectionAdapter
from knowledge_service.services.projection_sync import ProjectionSync
from knowledge_service.services.retrieval import PROJECTION_SCHEMA_VERSIONS
from knowledge_service.services.scoped_ranking import rank_qualified
from test_projection_sync import Encoder, MemoryMilvus


def test_material_ranking_qualifies_source_pairs_before_milvus_and_keeps_both_channel_proofs(tmp_path):
    repo = Repository(tmp_path / 'material-ranking')
    project = repo.create_project('法规排序')['id']
    facts = repo.put_batch(project, [
        {'id': 'a', 'kind': 'entity', 'text': '公共实体'},
        {'id': 'b', 'kind': 'entity', 'text': '关联实体'},
        {'id': 'edge', 'kind': 'relation', 'type': 'appliesTo', 'text': '甲适用乙',
         'subject_id': 'a', 'object_id': 'b'},
    ])
    edge = next(fact for fact in facts if fact['id'] == 'edge')
    contexts = {}
    for name, category, kind, issuer in [
        ('platform', 'platform_rule', '', ''), ('other-law', 'regulatory', 'law', '机关甲'),
        ('standard-a', 'regulatory', 'standard', '机关乙'), ('standard-b', 'regulatory', 'standard', '机关乙'),
    ]:
        doc = repo.put_record(project, {'id': name, 'kind': 'document', 'text': '原文', 'metadata': {
            'material_category': category, 'regulatory_type': kind, 'regulatory_issuer': issuer}})
        repo.create_assertion(project, {'id': name, 'kind': 'relation', 'document_id': name,
            'document_version_id': doc['version_id'], 'payload': {}, 'actor': 'test'})
        repo.transition_assertion(project, name, 1, 'accepted', 'approved', 'test', canonical_record_id=edge['id'])
        event = repo.list_assertion_events(project, name)[-1]
        repo.add_record_version_assertion(project, edge['id'], edge['version_id'], name, event['id'])
        contexts[name] = event
    repo.put_record(project, {'id': 'standard-a', 'kind': 'document', 'text': '新版本',
        'metadata': {'material_category': 'platform_rule'}}, expected_version=1)

    inputs = ProjectionInputs(repo).collect(project, ['a', 'edge'])
    catalog = default_catalog()
    (legacy_entity,) = build_generation_projections(inputs[0], catalog, {'index_version': 1})
    assert legacy_entity['record_id'] == 'a' and legacy_entity['support_context_id'] is None

    class MultiContextMilvus(MemoryMilvus):
        def upsert_rows(self, rows, *, project_id, index_version, catalog):
            for row in rows:
                self.rows[project_id, index_version, row['vector_id']] = dict(row)

    native = MultiContextMilvus()
    schema = PROJECTION_SCHEMA_VERSIONS['milvus']
    sync = ProjectionSync(repo.projections, {'milvus': MilvusProjectionAdapter(native, encoder=Encoder())},
                          schema_version=schema)
    assert sync.rebuild(project, 'milvus')['ready']
    published = repo.projections.search_index(project, schema)
    assert MATERIAL_CONTEXT_CAPABILITY in published['search_capabilities']
    report = reconcile_milvus_index(repo, sync, project, {'scope':'full'}, lambda *_: None)
    assert report['difference_count'] == 0
    indexed = list(native.rows.values())
    calls = []
    withdraw = False

    def milvus_search(_project, _query, *, retrieval_mode, eligible_source_contexts=None, **_):
        nonlocal withdraw
        selected = set(eligible_source_contexts or ())
        calls.append(selected)
        selected_context = contexts['standard-a' if retrieval_mode == 'semantic' else 'standard-b']['id']
        if retrieval_mode == 'keyword' and withdraw:
            withdraw = False
            repo.transition_assertion(project, 'standard-a', 2, 'superseded', 'withdrawn', 'test')
        return [{**row, 'score': 1.0} for row in indexed if row['support_context_id'] == selected_context
                and (row['version_id'], row['support_context_id'], row['support_context_version']) in selected]

    engine = SimpleNamespace(repository=repo, milvus=SimpleNamespace(search=milvus_search))
    material = {'category': 'regulatory', 'types': ['standard'], 'issuers': ['机关乙']}

    def rank(scope):
        return rank_qualified(engine, project, '适用', 'hybrid', ['entity', 'relation'], 10, {},
                              {'source_material': scope}, None, published, default_catalog(), [1.0])

    hits, _, complete = rank(material)
    assert complete and {row['id'] for row in hits} == {'a', 'b', 'edge'}
    assert all({context[1] for context in call} == {contexts[key]['id'] for key in ('standard-a', 'standard-b')}
               for call in calls)
    entity = next(row for row in hits if row['id'] == 'a')
    assert entity['matched_source_context']['support_fact_id'] == edge['id']
    assert {channel: proof['document_id'] for channel, proof in entity['matched_source_contexts'].items()} == {
        'semantic': 'standard-a', 'keyword': 'standard-b'}
    from knowledge_service.services.evidence import evidence
    details = evidence(SimpleNamespace(repository=repo), project, 'a', {'source_material': material})
    (related,) = details['assertions']
    assert related['canonical_record_id'] == 'edge'
    assert details['documents'][0]['regulatory_issuer'] == '机关乙'
    calls.clear()
    assert rank({**material, 'issuers': ['机关甲']})[0] == []
    assert calls == []

    withdraw = True
    hits, _, complete = rank(material)
    assert not complete
    assert {row['id'] for row in hits} == {'a', 'b', 'edge'}
    assert all(row['matched_source_context']['document_id'] == 'standard-b' for row in hits)
    assert all(set(row['matched_source_contexts']) == {'keyword'} for row in hits)


def test_material_scope_reports_when_published_generation_still_uses_legacy_rows(tmp_path, monkeypatch):
    from knowledge_service.integrations.embeddings import HashingEncoder
    from knowledge_service.services.retrieval import RetrievalEngine

    repo = Repository(tmp_path / 'legacy-material-index')
    project = repo.create_project('旧索引')['id']
    engine = RetrievalEngine(repo, HashingEncoder(), SimpleNamespace(available=True))
    index = {'index_version': 1, 'search_capabilities': []}
    monkeypatch.setattr(engine, '_current_index', lambda *_: (index, default_catalog()))
    monkeypatch.setattr(engine, '_fence_search_hits', lambda _, __, hits, ___, ____: hits)
    scope = {'source_material': {'category': 'regulatory'}}
    result = engine.search(project, '适用', scope=scope, content_channels=['relation'], retrieval_mode='keyword')
    assert result['incomplete_reason'] == 'material_source_index_refresh'
    assert result['complete'] is False
    index['search_capabilities'].append(MATERIAL_CONTEXT_CAPABILITY)
    assert engine.search(project, '适用', scope=scope, content_channels=['relation'],
                         retrieval_mode='keyword')['complete'] is True


def test_material_scoped_chunk_ranks_only_versions_from_matching_documents(tmp_path):
    from knowledge_service.repository.scoped_reads import ScopedReads
    from knowledge_service.services.scoped_ranking import attach_material_representatives

    repo = Repository(tmp_path / 'material-chunks')
    project = repo.create_project('法规切片')['id']
    repo.put_record(project, {'id': 'law', 'kind': 'document', 'text': '条例', 'metadata': {
        'material_category': 'regulatory', 'regulatory_type': 'law', 'regulatory_issuer': '机关甲'}})
    repo.put_record(project, {'id': 'platform', 'kind': 'document', 'text': '规则', 'metadata': {
        'material_category': 'platform_rule'}})
    matching, other = repo.put_batch(project, [
        {'id': 'a', 'kind': 'chunk', 'text': '适用范围', 'source_id': 'law'},
        {'id': 'b', 'kind': 'chunk', 'text': '适用范围', 'source_id': 'platform'},
    ])
    scope = {'source_material': {'category': 'regulatory', 'types': ['law'], 'issuers': ['机关甲']}}
    seen = []

    def search(_project, _query, *, kinds, eligible_version_ids, **_):
        seen.append((kinds, eligible_version_ids))
        return [{**row, 'record_id': row['id'], 'score': 1.0} for row in (matching, other)
                if row['version_id'] in eligible_version_ids]

    engine = SimpleNamespace(repository=repo, milvus=SimpleNamespace(search=search))
    hits, count, complete = rank_qualified(engine, project, '适用', 'keyword', ['entity', 'chunk'], 10,
                                            {}, scope, None, {'index_version': 1}, default_catalog(), None)
    assert complete and count == 1 and [row['id'] for row in hits] == ['a']
    assert seen == [(['chunk'], [matching['version_id']])]
    reads = ScopedReads(repo)
    page = reads.page(project, scope, kinds=['document', 'chunk'], limit=5)
    assert {row['id'] for row in page['records']} == {'a', 'law'}

    repo.put_record(project, {'id': 'law', 'kind': 'document', 'text': '新条例', 'metadata': {
        'material_category': 'regulatory', 'regulatory_type': 'law', 'regulatory_issuer': '机关乙'}},
        expected_version=1)
    assert reads.ranked_keyword(project, scope, '适用范围', kinds=['chunk'], limit=5) == []
    historical = {**scope, 'known_at': matching['recorded_at']}
    ranked = reads.ranked_keyword(project, historical, '适用范围', kinds=['entity', 'chunk'], limit=5)
    proved = attach_material_representatives(repo, project, historical, ['entity', 'chunk'], ranked, 'keyword')
    assert [row['id'] for row in proved] == ['a']
