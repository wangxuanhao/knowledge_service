"""Snapshot read models describe the full eligible scope before pagination."""
from contextlib import nullcontext
from types import SimpleNamespace

from knowledge_service.services.ontology_intake import OntologyIntake
from knowledge_service.services.ontology_discovery_workflow import OntologyDiscoveryWorkflow


def test_intake_fact_preparation_loads_only_selected_source_records(monkeypatch):
    from knowledge_service.services.formal_writes import FormalFactWriter
    from knowledge_service.services.ontology_intake import prepare_intake_facts

    calls = []
    source = {'id': 'assertion', 'kind': 'entity', 'status': 'pending', 'document_id': 'doc', 'chunk_id': 'chunk'}
    snapshot = {'records': [], 'assertions': [source]}

    def scoped(project, ids):
        calls.append((project, ids))
        return snapshot

    repo = SimpleNamespace(discovery_write_snapshot=scoped)
    monkeypatch.setattr(FormalFactWriter, 'prepare', lambda self, *args, **kwargs: (args, kwargs))
    record = {'id': 'formal', 'kind': 'entity', 'source_id': 'doc',
              'metadata': {'discovery_candidate_id': 'candidate'}}
    candidate = {'id': 'candidate', 'assertion_id': 'assertion', 'document_id': 'doc',
                 'assertion_document_id': 'doc', 'assertion_chunk_id': 'chunk'}
    args, kwargs = prepare_intake_facts(repo, 'project', [record], [candidate])
    assert calls == [('project', ['chunk', 'doc', 'formal'])]
    assert args[0] == 'adopt_discovery' and args[2][0]['canonical_record_id'] == 'formal'
    assert kwargs['snapshot'] is snapshot


def test_term_groups_bind_published_aliases_without_merging_source_facts(monkeypatch):
    import knowledge_service.services.ontology_discovery_workflow as module

    turtle = '''
        @prefix : <https://example.test/> .
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
        @prefix skos: <http://www.w3.org/2004/02/skos/core#> .
        :Platform a owl:Class ; rdfs:label "平台"@zh ; skos:altLabel "服务平台"@zh .
        :Other a owl:Class ; skos:altLabel "主体"@zh .
        :Another a owl:Class ; skos:altLabel "主体"@zh .
    '''
    candidates = [
        {'id': ident, 'kind': kind, 'proposed_type': label, 'document_id': doc, 'text': '小红书',
         'assertion_id': ident, 'assertion_status': status, 'assertion_document_id': doc}
        for ident, kind, label, doc, status in [
            ('a', 'entity', '平台', 'one', 'pending'),
            ('b', 'entity', '服务平台', 'two', 'pending'),
            ('c', 'relation', '平台', 'one', 'pending'),
            ('d', 'relation', '　平台', 'two', 'pending'),
            ('e', 'entity', '主体', 'one', 'pending'),
            ('f', 'entity', '平台', 'two', 'rejected'),
            ('g', 'entity', '平台', 'two', 'pending'),
            ('h', 'exception', '平台', 'two', 'pending'),
        ]
    ]
    inputs = {'documents': [], 'assertions': [], 'materialized': []}
    monkeypatch.setattr(module, '_candidates', lambda *_: candidates)
    monkeypatch.setattr(module, 'PageReads', lambda _: SimpleNamespace(
        discovery_inputs=lambda _, **kw: inputs, discovery_directory=lambda _: (candidates, [])))
    repo = SimpleNamespace(independent_read_view=lambda: nullcontext(repo),
        list_ontologies=lambda _: [{'id': 'published', 'turtle': turtle}],
        get_artifact=lambda *_: {'project_id': 'project', 'ontology_id': 'published', 'bindings': {}},
        list_intake_runs=lambda _: [{'id': 'draft', 'status': 'draft_created', 'accepted_candidate_ids': ['g']}])
    workflow = OntologyDiscoveryWorkflow(SimpleNamespace(repository=repo))
    overview = workflow.overview('project')
    assert overview['term_group_counts'] == {'total': 3, 'published': 1, 'review': 2,
        'candidate_count': 5, 'published_candidate_count': 2}
    grouped = workflow.term_groups('project', state='published', query='服务平台')
    assert grouped['total'] == 1
    group, = grouped['items']
    assert (group['label'], group['target_iri'], group['candidate_count'], group['document_count']) == (
        '平台', 'https://example.test/Platform', 2, 2)
    sources = workflow.term_groups('project', group_id=group['id'], offset=1, limit=1)
    assert sources['total'] == 2
    assert [row['assertion_id'] for row in sources['items']] == ['b']
    assert [(row['candidate_kind'], row['candidate_label']) for row in sources['items']] == [('entity', '小红书')]
    assert {row['label'] for row in workflow.term_groups('project', state='review')['items']} == {'平台', '主体'}


def test_replayed_term_bindings_are_scoped_to_the_reviewed_source_and_formal_kind():
    from knowledge_service.services.discovery_term_groups import group_candidate_terms, term_group_counts

    turtle = '''
        @prefix : <https://example.test/> .
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
        :Category a owl:Class ; rdfs:label "行业类目"@zh .
        :Link a owl:ObjectProperty .
    '''
    candidates = [{'id': key, 'kind': 'entity', 'proposed_type': '商品类目', 'document_id': key,
                   'assertion_id': key, 'assertion_status': 'pending',
                   'assertion_document_id': key, 'assertion_document_version_id': version}
                  for key, version in [('a', 'v1'), ('b', 'v2'), ('c', 'v1'), ('d', 'v1')]]
    bindings = {'a': ['v1', 'https://example.test/Category'],
                'b': ['v1', 'https://example.test/Category'],
                'c': ['v1', 'https://example.test/Link']}
    groups = group_candidate_terms(candidates, {x['id']: 'pending' for x in candidates}, turtle, bindings=bindings)
    assert term_group_counts(groups) == {'total': 2, 'published': 1, 'review': 1,
                                        'candidate_count': 4, 'published_candidate_count': 1}
    matched = next(row for row in groups if row['state'] == 'published')
    assert [x['assertion_id'] for x in matched['candidates']] == ['a']


def test_inventory_directory_counts_full_eligible_scope_before_pagination(monkeypatch):
    import knowledge_service.services.ontology_intake as module
    candidates = [
        {'id': 'a', 'kind': 'entity', 'document_id': 'one', 'document_title': '资料一'},
        {'id': 'b', 'kind': 'entity', 'document_id': 'two', 'document_title': '资料二'},
        {'id': 'c', 'kind': 'attribute', 'document_id': 'two', 'document_title': '资料二', 'entity_id': 'b'},
        {'id': 'draft', 'kind': 'entity', 'document_id': 'two', 'document_title': '资料二'},
        {'id': 'exception', 'kind': 'exception', 'document_id': 'exception-only'},
        {'id': 'done', 'kind': 'entity', 'document_id': 'done-only'},
    ]
    inputs = {'documents': [], 'assertions': [], 'materialized': [{'metadata': {'discovery_candidate_ids': ['b', 'done']}}]}
    monkeypatch.setattr(module, '_candidates', lambda *_: candidates)
    pages = []
    def details(_, **kw):
        pages.append(kw)
        return inputs
    monkeypatch.setattr(module, 'PageReads', lambda _: SimpleNamespace(discovery_inputs=details,
        discovery_directory=lambda _, **kw: (candidates, inputs['materialized'])))
    repo = SimpleNamespace(independent_read_view=lambda: nullcontext(repo), list_ontologies=lambda _: [], list_intake_runs=lambda _: [
        {'id': 'run', 'status': 'draft_created', 'unified_draft_id': 'draft-id', 'candidate_snapshot': [{'id': 'draft'}, {'id': 'b'}]},
    ])
    intake = object.__new__(OntologyIntake)
    intake.repository = repo
    result = intake.inventory('project', offset=1, limit=1)
    assert pages == [{'document_ids': {'two'}}]
    assert result['items'][0]['id'] == 'b' and result['items'][0]['required_by'] == ['c']
    assert len(result['items']) == 1 and result['total'] == 4
    assert result['documents'] == [
        {'document_id': 'one', 'document_title': '资料一', 'total': 1, 'pending_count': 1, 'draft_count': 0, 'dependency_count': 0},
        {'document_id': 'two', 'document_title': '资料二', 'total': 3, 'pending_count': 2, 'draft_count': 1, 'dependency_count': 1},
    ]
    assert result['summary'] == {'document_count': 2, 'total': 4, 'pending_count': 3, 'draft_count': 1, 'dependency_count': 1}
    scoped = intake.inventory('project', document_id='two', offset=2, limit=1)
    assert scoped['documents'] == result['documents'][1:]
    assert scoped['summary']['total'] == 3


def test_overview_document_count_uses_pending_lifecycle_only(monkeypatch):
    import knowledge_service.services.ontology_discovery_workflow as module
    candidates = [{'id': identity, 'kind': kind, 'proposed_type': '类型', 'document_id': document}
        for identity, kind, document in [
            ('a', 'entity', 'one'), ('b', 'attribute', 'one'), ('c', 'relation', 'two'),
            ('draft', 'entity', 'draft-only'), ('approved', 'entity', 'approved-only'),
            ('done', 'entity', 'done-only'), ('exception', 'exception', 'exception-only')]]
    monkeypatch.setattr(module, '_candidates', lambda *_: candidates)
    monkeypatch.setattr(module, 'PageReads', lambda _: SimpleNamespace(discovery_inputs=lambda _: {
        'documents': [], 'assertions': [], 'materialized': [{'metadata': {'discovery_candidate_id': 'done'}}]}))
    repo = SimpleNamespace(list_ontologies=lambda _: [], list_intake_runs=lambda _: [
        {'id': 'draft-run', 'status': 'draft_created', 'accepted_candidate_ids': ['draft']},
        {'id': 'approved-run', 'status': 'published', 'accepted_candidate_ids': ['approved']},
    ])
    result = OntologyDiscoveryWorkflow(None)._overview_from(repo, 'project')
    assert result['candidate_status_counts'] == {'pending': 3, 'included_in_draft': 1, 'approved': 1, 'materialized': 1}
    assert result['pending_document_count'] == 2
