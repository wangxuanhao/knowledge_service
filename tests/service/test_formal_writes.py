from ontology_seed import seed_ontology
from datetime import datetime, timedelta
from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Thread

import pytest
from pydantic import ValidationError

from knowledge_service.integrations.embeddings import HashingEncoder
from knowledge_service.models import RecordWrite
from knowledge_service.repository.connection import IntegrityError
from knowledge_service.services.formal_writes import FormalFactWriter
from knowledge_service.services.ontology import Ontology
from knowledge_service.repository import Repository
from knowledge_service.services.service import KnowledgeService


def _system(tmp_path):
    repo = Repository(tmp_path / 'formal.sqlite')
    service = KnowledgeService(repo, HashingEncoder())
    project_id = repo.create_project('正式图谱')['id']
    ttl = ('@prefix ex: <http://ex/> . '
           '@prefix owl: <http://www.w3.org/2002/07/owl#> . '
           '@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> . '
           '@prefix xsd: <http://www.w3.org/2001/XMLSchema#> . '
           'ex:Person a owl:Class . ex:knows a owl:ObjectProperty . '
           'ex:age a owl:DatatypeProperty; rdfs:domain ex:Person; rdfs:range xsd:integer .')
    seed_ontology(repo, project_id, ttl, Ontology(ttl).summary())
    return repo, service, project_id


def test_formal_write_enqueues_each_new_version_once_after_support_is_attached(tmp_path):
    repo, service, project_id = _system(tmp_path)
    rows = service.write(project_id, [
        {'id': 'z-source', 'kind': 'entity', 'type': 'Person', 'text': 'Source'},
        {'id': 'z-target', 'kind': 'entity', 'type': 'Person', 'text': 'Target'},
        {'id': 'a-edge', 'kind': 'relation', 'type': 'knows', 'text': 'Knows',
         'subject_id': 'z-source', 'object_id': 'z-target'},
    ])
    versions = {row['id']: row['version_id'] for row in rows}
    events = repo._db.execute('''SELECT operation,version_id FROM projection_outbox
        WHERE project_id=? AND version_id=ANY(?::text[]) ORDER BY seq''',
        (project_id, list(versions.values()))).fetchall()

    assert [(row['operation'], row['version_id']) for row in events] == [
        ('upsert', versions[record_id]) for record_id in ('z-source', 'z-target', 'a-edge')]
    assert repo.current_source_contexts(project_id, ['a-edge'])['a-edge']


def test_formal_revision_tombstones_prior_version_and_enqueues_new_version_once(tmp_path):
    repo, service, project_id = _system(tmp_path)
    entry = {'id': 'person', 'kind': 'entity', 'type': 'Person', 'text': 'Original'}
    old, = service.write(project_id, [entry])
    before = repo.projections.project_watermark(project_id)
    new, = service.write(project_id, [{**entry, 'text': 'Revised'}],
                         revision=True, expected_version=old['version'])
    events = repo._db.execute('''SELECT operation,version_id FROM projection_outbox
        WHERE project_id=? AND seq>? ORDER BY seq''', (project_id, before)).fetchall()

    assert [(row['operation'], row['version_id']) for row in events] == [
        ('tombstone', old['version_id']), ('upsert', new['version_id'])]


def test_manual_assertions_are_independent_for_identical_records_in_two_projects(tmp_path):
    repo, service, first = _system(tmp_path)
    second = repo.create_project('第二个正式图谱')['id']
    ontology = repo.get_ontology(first)
    seed_ontology(repo, second, ontology['turtle'], ontology['summary'])
    entry = {'id': 'shared-person', 'kind': 'entity', 'type': 'Person', 'text': 'Original'}
    project_assertions = []

    for project in (first, second):
        initial, = service.write(project, [entry])
        revision = {key: value for key, value in initial.items() if key in RecordWrite.model_fields}
        revision['text'] = 'Revised'
        updated, = service.write(project, [revision], revision=True,
                                 expected_version=initial['version'])
        replay, = service.write(project, [revision], revision=True,
                                expected_version=updated['version'])
        assert replay['version_id'] == updated['version_id']
        assertions = repo.list_assertions(project, status='accepted', canonical_record_id=entry['id'])
        mapping_by_version = {row['record_version_id']: row['assertion_id'] for row in
                              repo.list_record_version_assertions(project)}
        assert set(mapping_by_version) == {initial['version_id'], updated['version_id']}
        assert {row['id'] for row in assertions} == set(mapping_by_version.values())
        project_assertions.append(set(mapping_by_version.values()))

    assert project_assertions[0].isdisjoint(project_assertions[1])


def test_formal_write_plan_rechecks_ontology_snapshot_before_execution(tmp_path):
    repo, _, project_id = _system(tmp_path)
    writer = FormalFactWriter(repo)
    plan = writer.prepare('manual_write', project_id, [], {}, {'records': [{
        'id': 'planned-person', 'kind': 'entity', 'type': 'Person',
        'text': '计划中的人物',
    }]})
    current = repo.get_ontology(project_id)
    seed_ontology(repo, project_id, current['turtle'], current['summary'])

    with pytest.raises(ValueError, match='版本冲突'):
        repo.execute_formal_write(plan)

    with pytest.raises(KeyError):
        repo.get_record(project_id, 'planned-person')


@pytest.mark.parametrize('revision', [False, True])
def test_ledger_write_can_commit_after_unrelated_document_ingest(tmp_path, monkeypatch, revision):
    repo, service, project = _system(tmp_path)
    repo.put_record(project, {'id': 'earlier-document', 'kind': 'document', 'text': 'Unrelated text'})
    person = {'id': 'person', 'kind': 'entity', 'type': 'Person', 'text': 'Person'}
    expected = None
    if revision:
        previous, _ = service.write(project, [
            person,
            {'id': 'age', 'kind': 'attribute', 'type': 'age', 'text': 'Age', 'subject_id': 'person',
             'value': 25, 'datatype': 'http://www.w3.org/2001/XMLSchema#integer'},
        ])
        expected = previous['version']
        person = {**person, 'text': 'Edited person'}
    execute = repo.execute_formal_write

    def ingest_before_commit(plan):
        repo.put_record(project, {'id': 'new-document', 'kind': 'document', 'text': 'Arrived during planning'})
        repo.put_record(project, {'id': 'new-chunk', 'kind': 'chunk', 'source_id': 'new-document',
                                  'text': 'New chunk'})
        result = execute(plan)
        assert 'earlier-document' not in plan['dependencies']['records']
        return result

    monkeypatch.setattr(repo, 'execute_formal_write', ingest_before_commit)
    saved, = service.write(project, [person], revision=revision, expected_version=expected)
    assert saved['text'] == person['text']
    assert saved['version'] == (expected or 0) + 1
    assert repo.get_record(project, 'new-chunk')['source_id'] == 'new-document'


def test_ledger_write_rechecks_record_id_even_if_concurrent_collision_is_a_document(tmp_path, monkeypatch):
    repo, service, project = _system(tmp_path)
    execute = repo.execute_formal_write

    def collide_before_commit(plan):
        repo.put_record(project, {'id': 'shared', 'kind': 'document', 'text': 'Concurrent creation'})
        return execute(plan)

    monkeypatch.setattr(repo, 'execute_formal_write', collide_before_commit)
    with pytest.raises(ValueError, match='版本冲突'):
        service.write(project, [{'id': 'shared', 'kind': 'entity', 'type': 'Person', 'text': 'New person'}])
    assert repo.get_record(project, 'shared')['kind'] == 'document'


@pytest.mark.parametrize('bind_ontology', [False, True])
def test_ledger_write_retains_attached_and_ontology_bound_documents(tmp_path, monkeypatch, bind_ontology):
    repo, service, project = _system(tmp_path)
    document = {'id': 'source', 'kind': 'document', 'text': 'Referenced text'}
    if bind_ontology:
        document['ontology_id'] = repo.get_ontology(project)['id']
    previous = repo.put_record(project, document)
    entity = {'id': 'person', 'kind': 'entity', 'type': 'Person', 'text': 'Person'}
    if not bind_ontology:
        entity['source_id'] = document['id']
    execute = repo.execute_formal_write

    def revise_before_commit(plan):
        repo.put_record(project, {**document, 'text': 'Concurrent source revision'},
                        expected_version=previous['version'])
        return execute(plan)

    monkeypatch.setattr(repo, 'execute_formal_write', revise_before_commit)
    with pytest.raises(ValueError, match='版本冲突'):
        service.write(project, [entity])
    with pytest.raises(KeyError):
        repo.get_record(project, entity['id'])


def test_new_document_plan_allows_ledger_write_before_commit(tmp_path, monkeypatch):
    repo, service, project = _system(tmp_path)
    plan_ready, ledger_saved = Event(), Event()
    prepare = FormalFactWriter.prepare

    def pause_document_plan(writer, operation, *args, **kwargs):
        plan = prepare(writer, operation, *args, **kwargs)
        if operation == 'extract' and plan.get('document_completion'):
            assert not repo._db.in_transaction, 'document planning held a write transaction'
            plan_ready.set()
            assert ledger_saved.wait(5), 'document planning held the service write lock'
        return plan

    monkeypatch.setattr(FormalFactWriter, 'prepare', pause_document_plan)
    with ThreadPoolExecutor(2) as workers:
        ingest = workers.submit(service.ingest, project, {
            'title': 'Document with no extracted facts', 'text': '正文适用条款。' * 100,
            'extraction_mode': 'documents', 'chunk_size': 300, 'chunk_overlap': 0,
        })
        # Surface an early worker failure instead of reporting a barrier timeout.
        if not plan_ready.wait(5):
            ingest.result(timeout=5)
            pytest.fail('document completion did not use the scoped plan')
        ledger = workers.submit(service.write, project, [
            {'id': 'manual-person', 'kind': 'entity', 'type': 'Person', 'text': 'Manual entry'},
        ])
        try:
            entry, = ledger.result(timeout=3)
            assert entry['version'] == 1
        finally:
            ledger_saved.set()
        result = ingest.result(timeout=10)

    document = result['document']
    assert result['status'] == 'completed'
    assert len(result['records']) > 1
    assert all(row['source_id'] == document['id'] for row in result['records'])


def test_document_completion_batches_fresh_chunks_and_preserves_index_order(tmp_path, monkeypatch):
    from knowledge_service.services.projection_runtime import MilvusProjectionAdapter
    from knowledge_service.services.projection_sync import ProjectionSync
    from test_projection_sync import Encoder, MemoryMilvus

    repo, service, project = _system(tmp_path)
    sync = ProjectionSync(repo.projections, {'milvus': MilvusProjectionAdapter(
        MemoryMilvus(), encoder=Encoder())}, schema_version=3)
    generation = sync.rebuild(project, 'milvus')['index_version']
    insert = repo._put_new_formal_records
    batches = []

    def record_batch(project_id, records, operation):
        batches.append([row['id'] for row in records])
        return insert(project_id, records, operation)

    monkeypatch.setattr(repo, '_put_new_formal_records', record_batch)
    result = service.ingest(project, {
        'title': 'Batch chunk publication', 'text': 'searchable test evidence. ' * 50,
        'extraction_mode': 'documents', 'chunk_size': 300, 'chunk_overlap': 0,
    })
    chunks = result['records']
    assert len(chunks) > 1
    assert batches == [[row['id'] for row in chunks]]
    version_ids = [row['version_id'] for row in chunks]
    events = repo._db.execute('''SELECT seq AS projection_sequence,operation,version_id FROM projection_outbox
        WHERE project_id=? AND version_id=ANY(?::text[]) ORDER BY seq''',
        (project, version_ids)).fetchall()
    assert [(row['operation'], row['version_id']) for row in events] == [('upsert', key) for key in version_ids]
    first = events[0]['projection_sequence']
    assert [row['projection_sequence'] for row in events] == list(range(first, first + len(chunks)))
    indexed = repo._db.execute('SELECT record_id,text FROM record_fts WHERE project_id=? AND kind=?',
                               (project, 'chunk')).fetchall()
    assert {row['record_id']: row['text'] for row in indexed} == {row['id']: row['text'] for row in chunks}
    assert repo.keyword_candidates(project, 'searchable', kinds=['chunk'])
    assert int(sync.drain_once(project, 'milvus')) > 0
    receipts = repo.projections.receipts.for_record_ids(project, generation, batches[0])
    assert {key: row['version_id'] for key, row in receipts.items()} == {
        row['id']: row['version_id'] for row in chunks}


def test_document_only_ingest_uses_scoped_write_checks_and_fences_replaced_chunks(tmp_path, monkeypatch):
    repo, service, project_id = _system(tmp_path)
    service.write(project_id, [{'id': 'unrelated', 'kind': 'entity', 'type': 'Person', 'text': 'Unrelated'}])

    def full_snapshot(project):
        pytest.fail(f'document completion scanned the whole project: {project}')

    monkeypatch.setattr(repo, '_formal_write_snapshot_data', full_snapshot)
    result = service.ingest(project_id, {
        'title': '平台规则', 'text': '正文适用条款。' * 100, 'extraction_mode': 'documents',
        'chunk_size': 300, 'chunk_overlap': 0,
    })
    document = result['document']
    assert result['status'] == 'completed' and len(result['records']) > 1
    assert all(chunk['source_id'] == document['id'] for chunk in result['records'])
    assert repo.get_record(project_id, 'unrelated')['text'] == 'Unrelated'
    chunk = repo.get_record(project_id, result['records'][0]['id'])
    document = repo.get_record(project_id, document['id'])
    completion = {key: value for key, value in document.items() if key in RecordWrite.model_fields}
    changed_chunk = {key: value for key, value in chunk.items() if key in RecordWrite.model_fields}
    changed_chunk['text'] = '并发提交的切片'
    repo.put_record(project_id, changed_chunk, expected_version=chunk['version'])

    with pytest.raises(ValueError, match='版本冲突'):
        service.write(project_id, [{**changed_chunk, 'text': '过期任务的切片'}],
                      operation='extract', completion=(completion, document['version']),
                      expected_versions={chunk['id']: chunk['version']})

    assert repo.get_record(project_id, chunk['id'])['text'] == '并发提交的切片'
    assert repo.get_record(project_id, document['id'])['version_id'] == document['version_id']


def test_new_facts_reject_deprecated_terms_but_old_version_records_remain_valid(tmp_path):
    repo, service, project_id = _system(tmp_path)
    old = repo.get_ontology(project_id)
    historical = service.write(project_id, [{
        'id': 'historical-person', 'kind': 'entity', 'type': 'Person',
        'text': '历史人物', 'ontology_id': old['id'],
    }])
    deprecated_ttl = old['turtle'] + ' ex:Person owl:deprecated true .'
    current = seed_ontology(repo, project_id, deprecated_ttl, Ontology(deprecated_ttl).summary())

    with pytest.raises(ValueError, match='停用'):
        service.write(project_id, [{
            'id': 'new-person', 'kind': 'entity', 'type': 'Person', 'text': '新人物',
            'ontology_id': current['id'],
        }])

    stored = repo.get_record(project_id, historical[0]['id'])
    assert stored['ontology_id'] == old['id']
    assert Ontology(old['turtle']).validate([stored], shacl=False)['conforms'] is True


@pytest.mark.parametrize(('kind', 'record', 'deprecated_term'), [
    ('entity', {
        'id': 'fact', 'kind': 'entity', 'type': 'Person', 'text': 'v1'}, 'Person'),
    ('relation', {
        'id': 'fact', 'kind': 'relation', 'type': 'knows', 'text': 'v1',
        'subject_id': 'a', 'object_id': 'b'}, 'knows'),
    ('attribute', {
        'id': 'fact', 'kind': 'attribute', 'type': 'age', 'text': 'v1',
        'subject_id': 'a', 'value': 20,
        'datatype': 'http://www.w3.org/2001/XMLSchema#integer'}, 'age'),
])
def test_revision_rejects_term_deprecated_after_v1(
        tmp_path, kind, record, deprecated_term):
    repo, service, project_id = _system(tmp_path)
    prerequisites = []
    if kind in {'relation', 'attribute'}:
        prerequisites.append({
            'id': 'a', 'kind': 'entity', 'type': 'Person', 'text': 'A'})
    if kind == 'relation':
        prerequisites.append({
            'id': 'b', 'kind': 'entity', 'type': 'Person', 'text': 'B'})
    service.write(project_id, [*prerequisites, record])
    current = repo.get_ontology(project_id)
    deprecated = current['turtle'] + (
        f' ex:{deprecated_term} owl:deprecated true .')
    seed_ontology(repo,
        project_id, deprecated, Ontology(deprecated).summary())

    revision = {**record, 'text': 'v2'}
    with pytest.raises(ValueError, match='停用'):
        service.write(
            project_id, [revision], expected_versions={'fact': 1})
    assert repo.get_record(project_id, 'fact')['version'] == 1


@pytest.mark.parametrize(('value', 'datatype'), [
    (b'20', 'http://www.w3.org/2001/XMLSchema#string'),
    (Decimal('20.5'), 'http://www.w3.org/2001/XMLSchema#double'),
])
def test_attribute_value_rejects_non_native_scalars_before_coercion(value, datatype):
    with pytest.raises(ValidationError):
        RecordWrite.model_validate({
            'kind': 'attribute', 'type': 'age', 'text': '年龄', 'subject_id': 'person',
            'value': value, 'datatype': datatype,
        })


def test_attribute_value_preserves_bool_int_and_finite_float_types():
    base = {'kind': 'attribute', 'type': 'age', 'text': '年龄', 'subject_id': 'person'}
    cases = [
        (True, 'http://www.w3.org/2001/XMLSchema#boolean', bool),
        (20, 'http://www.w3.org/2001/XMLSchema#integer', int),
        (20.5, 'http://www.w3.org/2001/XMLSchema#double', float),
    ]
    for value, datatype, expected_type in cases:
        record = RecordWrite.model_validate({**base, 'value': value, 'datatype': datatype})
        assert type(record.value) is expected_type


def test_entity_property_becomes_supported_attribute_and_same_fact_reuses_it(tmp_path):
    repo, service, project_id = _system(tmp_path)
    first_source = repo.put_record(
        project_id, {'id': 'doc-1', 'kind': 'document', 'text': '张三今年 20 岁'})
    second_source = repo.put_record(
        project_id, {'id': 'doc-2', 'kind': 'document', 'text': '年龄资料也记载为 20'})

    created = service.write(project_id, [{
        'id': 'person', 'kind': 'entity', 'type': 'Person', 'text': '张三',
        'properties': {'age': 20}, 'source_id': 'doc-1',
        'metadata': {'chunk_id': 'chunk-1'},
    }])
    attribute = next(row for row in created if row['kind'] == 'attribute')
    assert next(row for row in created if row['kind'] == 'entity')['properties'] == {}
    assert attribute['value'] == 20
    assert attribute['datatype'] == 'http://www.w3.org/2001/XMLSchema#integer'
    assert attribute['subject_id'] == 'person'
    assert 'source_id' not in attribute
    assert 'chunk_id' not in attribute['metadata']

    replay = service.write(project_id, [{
        'id': 'duplicate-age', 'kind': 'attribute', 'type': 'age',
        'text': '年龄资料也记载为 20', 'subject_id': 'person', 'value': 20,
        'datatype': 'http://www.w3.org/2001/XMLSchema#integer', 'source_id': 'doc-2',
        'metadata': {'chunk_id': 'chunk-2'},
    }])

    assert replay[0]['id'] == attribute['id']
    current = [row for row in repo.current_records(project_id) if row['kind'] == 'attribute']
    assert [row['id'] for row in current] == [attribute['id']]
    support = repo.list_assertions(
        project_id, status='accepted', canonical_record_id=attribute['id'])
    assert len(support) == 2
    assert {row['document_version_id'] for row in support} == {
        first_source['version_id'], second_source['version_id']}
    assert repo.list_fact_keys(project_id)[0]['canonical_record_id'] == attribute['id']


def test_attribute_retraction_counts_support_for_current_version_only(tmp_path):
    repo, service, project_id = _system(tmp_path)
    service.write(project_id, [
        {'id': 'person', 'kind': 'entity', 'type': 'Person', 'text': '张三'}])
    source_20 = repo.put_record(
        project_id, {'id': 'doc-20', 'kind': 'document', 'text': '年龄 20'})
    source_21 = repo.put_record(
        project_id, {'id': 'doc-21', 'kind': 'document', 'text': '年龄 21'})
    datatype = 'http://www.w3.org/2001/XMLSchema#integer'
    first = service.write(project_id, [{
        'id': 'age-fact', 'kind': 'attribute', 'type': 'age', 'text': '年龄',
        'subject_id': 'person', 'value': 20, 'datatype': datatype,
        'source_id': 'doc-20', 'metadata': {'chunk_id': 'age'},
    }])[0]
    service.write(project_id, [{
        'id': 'age-fact', 'kind': 'attribute', 'type': 'age', 'text': '年龄',
        'subject_id': 'person', 'value': 21, 'datatype': datatype,
        'source_id': 'doc-21', 'metadata': {'chunk_id': 'age'},
    }], expected_versions={'age-fact': first['version']})

    service.write(project_id, [{
        'id': 'doc-21', 'kind': 'document', 'text': source_21['text'],
        'metadata': {'_deleted': True},
    }], expected_versions={'doc-21': source_21['version']}, operation='retract_source')

    current = repo.get_record(project_id, 'age-fact')
    assert current['value'] == 21
    assert current['metadata']['_deleted'] is True
    old_support = repo.list_assertions(
        project_id, status='accepted', canonical_record_id='age-fact')
    assert [row['document_version_id'] for row in old_support] == [source_20['version_id']]


def test_attribute_retraction_keeps_multi_supported_fact_until_last_source(tmp_path):
    repo, service, project_id = _system(tmp_path)
    service.write(project_id, [
        {'id': 'person', 'kind': 'entity', 'type': 'Person', 'text': '张三'}])
    documents = [repo.put_record(project_id, {
        'id': f'doc-{index}', 'kind': 'document', 'text': '年龄 20'})
        for index in (1, 2)]
    datatype = 'http://www.w3.org/2001/XMLSchema#integer'
    for index, document in enumerate(documents, 1):
        service.write(project_id, [{
            'id': f'age-{index}', 'kind': 'attribute', 'type': 'age', 'text': '年龄 20',
            'subject_id': 'person', 'value': 20, 'datatype': datatype,
            'source_id': document['id'], 'metadata': {'chunk_id': f'age-{index}'},
        }])
    fact = next(row for row in repo.current_records(project_id)
                if row['kind'] == 'attribute')

    for index, document in enumerate(documents, 1):
        service.write(project_id, [{
            'id': document['id'], 'kind': 'document', 'text': document['text'],
            'metadata': {'_deleted': True},
        }], expected_versions={document['id']: document['version']},
            operation='retract_source')
        current = repo.get_record(project_id, fact['id'])
        assert bool(current.get('metadata', {}).get('_deleted')) is (index == 2)


def test_same_relation_key_reuses_immutable_fact_and_adds_support(tmp_path):
    repo, service, project_id = _system(tmp_path)
    service.write(project_id, [
        {'id': 'a', 'kind': 'entity', 'type': 'Person', 'text': '张三'},
        {'id': 'b', 'kind': 'entity', 'type': 'Person', 'text': '李四'},
        {'id': 'fact-z', 'kind': 'relation', 'type': 'knows', 'text': '张三认识李四',
         'subject_id': 'a', 'object_id': 'b'},
    ])
    replay = service.write(project_id, [
        {'id': 'fact-a', 'kind': 'relation', 'type': 'knows', 'text': '另一个来源也说他们认识',
         'subject_id': 'a', 'object_id': 'b'},
    ])

    assert replay[0]['id'] == 'fact-z'
    relations = [row for row in repo.current_records(project_id) if row['kind'] == 'relation']
    assert [row['id'] for row in relations] == ['fact-z']
    support = repo.list_assertions(project_id, status='accepted', canonical_record_id='fact-z')
    assert len(support) == 2
    assert repo.list_fact_keys(project_id)[0]['canonical_record_id'] == 'fact-z'


def test_replay_of_preexisting_manual_support_preserves_assertion_and_event(tmp_path, monkeypatch):
    from knowledge_service.services import formal_writes

    repo, service, project = _system(tmp_path)
    original = {'id': 'relation', 'kind': 'relation', 'type': 'knows', 'text': 'Original',
                'subject_id': 'a', 'object_id': 'b'}
    service.write(project, [_entity('a'), _entity('b'), original])
    additional_support = {**original, 'id': 'support', 'text': 'Same knowledge, separate support'}
    candidates = formal_writes.manual_assertion_candidates
    with monkeypatch.context() as legacy:
        def legacy_candidates(*args, **kwargs):
            _, legacy_id = candidates(*args, **kwargs)
            return legacy_id, legacy_id

        legacy.setattr(formal_writes, 'manual_assertion_candidates', legacy_candidates)
        accepted, = service.write(project, [additional_support])
    before = _mapping_ids(repo, project)
    assert len(repo.list_assertions(project, canonical_record_id=original['id'])) == 2

    replayed, = service.write(project, [additional_support])

    assert replayed['version_id'] == accepted['version_id']
    assert _mapping_ids(repo, project) == before
    assert len(repo.list_assertions(project, canonical_record_id=original['id'])) == 2


def test_source_anchor_is_stored_on_assertion_not_canonical_relation(tmp_path):
    repo, service, project_id = _system(tmp_path)
    document = repo.put_record(project_id, {'id': 'doc', 'kind': 'document', 'text': '张三认识李四'})
    service.write(project_id, [
        {'id': 'a', 'kind': 'entity', 'type': 'Person', 'text': '张三'},
        {'id': 'b', 'kind': 'entity', 'type': 'Person', 'text': '李四'},
        {'id': 'r', 'kind': 'relation', 'type': 'knows', 'text': '张三认识李四',
         'subject_id': 'a', 'object_id': 'b', 'source_id': 'doc',
         'metadata': {'source_version_id': document['version_id'], 'chunk_id': 'chunk-1',
                      'start_char': 0, 'end_char': 8}},
    ])

    relation = repo.get_record(project_id, 'r')
    assert 'source_id' not in relation
    assert 'chunk_id' not in relation['metadata']
    assertion = repo.list_assertions(project_id, canonical_record_id='r')[0]
    assert assertion['document_id'] == 'doc'
    assert assertion['document_version_id'] == document['version_id']
    assert assertion['chunk_id'] == 'chunk-1'
    assert assertion['start_char'] == 0
    assert assertion['end_char'] == 8


def test_stale_formal_write_rolls_back_record_and_assertion(tmp_path):
    repo, service, project_id = _system(tmp_path)
    first = service.write(project_id, [
        {'id': 'a', 'kind': 'entity', 'type': 'Person', 'text': '张三'}])[0]

    try:
        service.write(project_id, [
            {'id': 'a', 'kind': 'entity', 'type': 'Person', 'text': '新张三'}],
            expected_versions={'a': first['version'] - 1})
    except ValueError as exc:
        assert '冲突' in str(exc)
    else:
        raise AssertionError('stale write should fail')

    assert repo.get_record(project_id, 'a')['text'] == '张三'
    assert len(repo.list_assertions(project_id, canonical_record_id='a')) == 1


def _entity(record_id, text=None):
    return {'id': record_id, 'kind': 'entity', 'type': 'Person', 'text': text or record_id}


def _assertion(assertion_id, target):
    return {'id': assertion_id, 'kind': 'entity', 'payload': {},
            'canonical_record_id': target}


def _write(repo, project_id, records=(), assertions=(), expected=None, **policy):
    return FormalFactWriter(repo).apply(
        'manual_write', project_id, assertions, expected or {},
        {'records': list(records), **policy})


def _mapping_ids(repo, project_id):
    return {(row['record_id'], row['record_version_id'], row['assertion_id'],
             row['assertion_event_id'])
            for row in repo.list_record_version_assertions(project_id)}


def test_attribute_revision_collision_reuses_target_and_tombstones_source(tmp_path):
    repo, _, project_id = _system(tmp_path)
    datatype = 'http://www.w3.org/2001/XMLSchema#integer'
    attribute = {
        'kind': 'attribute', 'type': 'age', 'text': '年龄',
        'subject_id': 'person', 'datatype': datatype,
    }
    _write(repo, project_id, [
        _entity('person'),
        {**attribute, 'id': 'a20', 'value': 20},
        {**attribute, 'id': 'a21', 'value': 21},
    ])

    result = _write(
        repo, project_id, [{**attribute, 'id': 'a20', 'value': 21}],
        expected={'a20': 1})

    source = repo.get_record(project_id, 'a20')
    target = repo.get_record(project_id, 'a21')
    assert source['version'] == 2
    assert source['value'] == 20
    assert source['metadata']['_deleted'] is True
    assert source['metadata']['merged_into_fact'] == 'a21'
    assert target['value'] == 21
    assert not target.get('metadata', {}).get('_deleted')
    assert [row['canonical_record_id'] for row in repo.list_fact_keys(project_id)] == ['a21']
    retired = repo.list_fact_keys(project_id, include_retired=True)
    assert next(row for row in retired if row['canonical_record_id'] == 'a20')['retired_at']
    assert any(row['canonical_record_id'] == 'a21' and row['payload']['id'] == 'a20'
               and row['payload']['value'] == 21 for row in result['assertion_updates'])


def test_merge_collision_source_winner_keeps_retargeted_key_active(tmp_path):
    repo, _, project_id = _system(tmp_path)
    datatype = 'http://www.w3.org/2001/XMLSchema#integer'
    attribute = {
        'kind': 'attribute', 'type': 'age', 'text': '年龄 20',
        'value': 20, 'datatype': datatype,
    }
    _write(repo, project_id, [
        _entity('keep'), _entity('drop'),
        {**attribute, 'id': 'z-fact', 'subject_id': 'keep'},
        {**attribute, 'id': 'a-fact', 'subject_id': 'drop'},
    ])

    FormalFactWriter(repo).apply('merge_rewrite', project_id, [], {'a-fact': 1}, {
        'records': [{**attribute, 'id': 'a-fact', 'subject_id': 'keep'}],
        'ledger': {'id': 'merge-asymmetric', 'redirects': {}},
    })

    assert [row['canonical_record_id'] for row in repo.list_fact_keys(project_id)] == [
        'a-fact']
    replay = _write(repo, project_id, [
        {**attribute, 'id': 'later-copy', 'subject_id': 'keep'},
    ])
    assert replay['accepted_records'][0]['id'] == 'a-fact'


def test_new_entity_and_relation_freeze_exact_saved_versions_and_acceptance_events(tmp_path):
    repo, _, project_id = _system(tmp_path)
    result = _write(repo, project_id, [
        _entity('a'), _entity('b'),
        {'id': 'r', 'kind': 'relation', 'type': 'knows', 'text': 'a knows b',
         'subject_id': 'a', 'object_id': 'b'}])
    versions = {row['id']: row['version_id'] for row in result['accepted_records']}
    expected = set()
    for assertion in result['assertion_updates']:
        event = repo.list_assertion_events(project_id, assertion['id'])[-1]
        assert event['decision_version'] == assertion['decision_version']
        assert event['to_status'] == 'accepted'
        target = assertion['canonical_record_id']
        expected.add((target, versions[target], assertion['id'], event['id']))
    assert len(expected) == 3
    assert _mapping_ids(repo, project_id) == expected


def test_record_revision_keeps_old_and_new_support_on_their_exact_versions(tmp_path):
    repo, _, project_id = _system(tmp_path)
    first = _write(repo, project_id, [_entity('a', 'old')])
    old_mappings = _mapping_ids(repo, project_id)
    second = _write(repo, project_id, [_entity('a', 'new')], expected={'a': 1})

    assert len(old_mappings) == 1
    assert old_mappings < _mapping_ids(repo, project_id)
    for result in (first, second):
        record = result['accepted_records'][0]
        assertion = result['assertion_updates'][0]
        mappings = repo.list_record_version_assertions(
            project_id, record_version_id=record['version_id'])
        assert [row['assertion_id'] for row in mappings] == [assertion['id']]


def test_duplicate_relation_support_uses_selected_existing_version(tmp_path):
    repo, _, project_id = _system(tmp_path)
    relation = {'id': 'r', 'kind': 'relation', 'type': 'knows', 'text': 'a knows b',
                'subject_id': 'a', 'object_id': 'b'}
    first = _write(repo, project_id, [relation])['accepted_records'][0]
    second = _write(repo, project_id, [{**relation, 'id': 'duplicate'}])
    assertion = second['assertion_updates'][0]
    mappings = repo.list_record_version_assertions(project_id, assertion_id=assertion['id'])

    assert len(mappings) == 1
    assert mappings[0]['record_id'] == 'r'
    assert mappings[0]['record_version_id'] == first['version_id']
    assert mappings[0]['assertion_event_id'] == repo.list_assertion_events(
        project_id, assertion['id'])[-1]['id']


def test_assertion_only_approval_selects_version_before_transition(tmp_path, monkeypatch):
    repo, _, project_id = _system(tmp_path)
    target = repo.put_record(project_id, _entity('a', 'approved version'))
    pending = repo.create_assertion(project_id, {
        'id': 'pending', 'kind': 'entity', 'payload': {}})
    transition = repo._transition_assertion

    def transition_then_revise(*args, **kwargs):
        accepted = transition(*args, **kwargs)
        repo._put(project_id, _entity('a', 'later version'), 1)
        return accepted

    monkeypatch.setattr(repo, '_transition_assertion', transition_then_revise)
    result = FormalFactWriter(repo).apply('approve_review', project_id, [], {}, {
        'records': [], 'assertion_decisions': [{
            'id': pending['id'], 'expected_version': 1, 'status': 'accepted',
            'canonical_record_id': 'a', 'reason': 'review accepted', 'actor': 'reviewer'}]})

    assert result['accepted_records'] == []
    mappings = repo.list_record_version_assertions(project_id, assertion_id='pending')
    assert len(mappings) == 1
    assert mappings[0]['record_version_id'] == target['version_id']
    assert repo.get_record(project_id, 'a')['version_id'] != target['version_id']
    assert [(event['from_status'], event['to_status'])
            for event in repo.list_assertion_events(project_id, 'pending')] == [
                (None, 'pending'), ('pending', 'accepted')]


def test_identical_assertion_replay_is_idempotent_but_new_version_conflicts(tmp_path):
    from knowledge_service.repository.qa_evidence_reads import QaEvidenceReads

    repo, _, project_id = _system(tmp_path)
    assertion = _assertion('support', 'a')
    _write(repo, project_id, [_entity('a')], [assertion], suppress_auto_assertions=True)
    before = _mapping_ids(repo, project_id)
    events = repo.list_assertion_events(project_id)
    assert [(event['from_status'], event['to_status'], event['decision_version'])
            for event in events] == [(None, 'accepted', 2)]
    event = events[0]
    mapping = repo.list_record_version_assertions(project_id, assertion_id='support')[0]
    assert mapping['assertion_event_id'] == event['id']
    earlier = datetime.fromisoformat(str(event['created_at'])) - timedelta(microseconds=1)
    reads = QaEvidenceReads(repo)
    assert list(reads.assertions_at(project_id, ['support'], earlier))[0]['event_id'] is None
    current = list(reads.assertions_at(project_id, ['support'], event['created_at']))[0]
    assert current['event_id'] == event['id']
    assert current['to_status'] == 'accepted'
    _write(repo, project_id, assertions=[assertion])

    assert len(before) == 1
    assert _mapping_ids(repo, project_id) == before
    assert repo.list_assertion_events(project_id) == events
    with pytest.raises(ValueError, match='冲突'):
        _write(repo, project_id, [_entity('a', 'revision')], [assertion],
               expected={'a': 1}, suppress_auto_assertions=True)
    assert repo.get_record(project_id, 'a')['version'] == 1
    assert _mapping_ids(repo, project_id) == before
    assert repo.list_assertion_events(project_id) == events


def test_previously_accepted_unmapped_assertion_cannot_guess_a_historical_version(tmp_path):
    repo, _, project_id = _system(tmp_path)
    repo.put_record(project_id, _entity('a', 'original'))
    assertion = _assertion('legacy-support', 'a')
    repo.create_assertion(project_id, {key: value for key, value in assertion.items()
                                      if key != 'canonical_record_id'})
    repo.transition_assertion(project_id, 'legacy-support', 1, 'accepted',
                              'legacy acceptance', 'reviewer', 'a')
    repo.put_record(project_id, _entity('a', 'later revision'), expected_version=1)

    with pytest.raises(ValueError, match='冲突'):
        _write(repo, project_id, assertions=[assertion])
    assert repo.list_record_version_assertions(project_id) == []
    assert len(repo.list_assertion_events(project_id, 'legacy-support')) == 2


@pytest.mark.parametrize('write_target', [False, True])
def test_merge_rebind_freezes_new_event_without_redirecting_old_mapping(tmp_path, write_target):
    repo, _, project_id = _system(tmp_path)
    _write(repo, project_id, [_entity('source'), _entity('target')])
    before = _mapping_ids(repo, project_id)
    source_assertion = repo.list_assertions(project_id, canonical_record_id='source')[0]
    result = FormalFactWriter(repo).apply('merge_rewrite', project_id, [], {}, {
        'records': [_entity('target', 'merged')] if write_target else [],
        'ledger': {'id': 'merge', 'redirects': {'source': 'target'}}})
    target = (result['accepted_records'][0] if write_target
              else repo.get_record(project_id, 'target'))
    event = repo.list_assertion_events(project_id, source_assertion['id'])[-1]

    assert event['decision_version'] == source_assertion['decision_version'] + 1
    assert event['canonical_record_id'] == 'target'
    assert _mapping_ids(repo, project_id) == before | {(
        'target', target['version_id'], source_assertion['id'], event['id'])}


def test_two_projects_can_commit_formal_writes_from_overlapping_snapshots(tmp_path, monkeypatch):
    repo, _, project_id = _system(tmp_path)
    other = repo.create_project('另一个正式图谱')['id']
    ontology = repo.get_ontology(project_id)
    seed_ontology(repo, other, ontology['turtle'], ontology['summary'])
    concurrent = Repository(tmp_path / 'formal.sqlite', bootstrap=False)
    projects = [(repo, project_id, 'first-entity'), (concurrent, other, 'second-entity')]
    plans = [
        FormalFactWriter(writer).prepare(
            'manual_write', project, [], {}, {'records': [_entity(record_id)]})
        for writer, project, record_id in projects
    ]
    snapshots = Barrier(2)

    def overlap(original):
        def read(*args, **kwargs):
            snapshot = original(*args, **kwargs)
            snapshots.wait(timeout=10)
            return snapshot
        return read

    for writer, _, _ in projects:
        monkeypatch.setattr(writer, '_formal_write_snapshot_data', overlap(writer._formal_write_snapshot_data))
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = [workers.submit(writer.execute_formal_write, plan)
                   for (writer, _, _), plan in zip(projects, plans)]
        for result in results:
            result.result(timeout=15)

    for _, project, record_id in projects:
        assert repo.get_record(project, record_id)['id'] == record_id


def test_formal_plan_does_not_block_deleting_another_project(tmp_path, monkeypatch):
    repo, _, project_id = _system(tmp_path)
    other = repo.create_project('旧项目')['id']
    repo.put_record(other, {'id': 'old-doc', 'kind': 'document', 'text': '旧资料'})
    concurrent = Repository(tmp_path / 'formal.sqlite', bootstrap=False)
    plan = FormalFactWriter(repo).prepare(
        'manual_write', project_id, [], {}, {'records': []})
    entered = Event()
    release = Event()
    original_snapshot = repo._formal_write_snapshot_data

    def hold_lock(*args, **kwargs):
        snapshot = original_snapshot(*args, **kwargs)
        entered.set()
        assert release.wait(10)
        return snapshot

    monkeypatch.setattr(repo, '_formal_write_snapshot_data', hold_lock)
    with ThreadPoolExecutor(max_workers=2) as workers:
        formal = workers.submit(repo.execute_formal_write, plan)
        try:
            assert entered.wait(5)
            deleting = workers.submit(concurrent.delete_project, other)
            assert deleting.result(timeout=3)['records'] == 1
        finally:
            release.set()
        formal.result(timeout=5)

    assert repo.get_project(project_id)['id'] == project_id
    with pytest.raises(KeyError):
        repo.get_project(other)


def test_project_delete_does_not_wait_for_the_shared_application_connection(tmp_path):
    repo, service, project_id = _system(tmp_path)
    other = repo.create_project('旧项目')['id']
    repo.put_record(other, {'id': 'old-doc', 'kind': 'document', 'text': '旧资料'})

    with ThreadPoolExecutor(max_workers=1) as workers:
        with repo.unit_of_work():
            repo.rename_project(project_id, '还在写入')
            deleting = workers.submit(service.data.delete_project, other)
            assert deleting.result(timeout=3)['records'] == 1

    assert repo.get_project(project_id)['name'] == '还在写入'
    with pytest.raises(KeyError):
        repo.get_project(other)


def test_formal_plan_dependency_lock_serializes_post_cas_assertion_insert(
        tmp_path, monkeypatch):
    repo, _, project_id = _system(tmp_path)
    _write(repo, project_id, [_entity('source'), _entity('target')])
    source_assertion = repo.list_assertions(
        project_id, canonical_record_id='source')[0]
    plan = FormalFactWriter(repo).prepare(
        'merge_rewrite', project_id, [], {}, {
            'records': [],
            'ledger': {'id': 'locked-merge', 'redirects': {
                'source': 'target'}},
        })
    concurrent = Repository(tmp_path / 'formal.sqlite')
    cas_reached = Event()
    release_executor = Event()
    writer_started = Event()
    writer_finished = Event()
    original_snapshot = repo._formal_write_snapshot_data

    def pause_after_locked_snapshot(current_project_id):
        snapshot = original_snapshot(current_project_id)
        cas_reached.set()
        assert release_executor.wait(10)
        return snapshot

    monkeypatch.setattr(
        repo, '_formal_write_snapshot_data', pause_after_locked_snapshot)
    execution = []
    concurrent_result = []

    def execute_plan():
        try:
            execution.append(repo.execute_formal_write(plan))
        except Exception as exc:  # asserted after joining the worker
            execution.append(exc)

    def insert_assertion():
        writer_started.set()
        try:
            pending = concurrent.create_assertion(project_id, {
                'id': 'late-support', 'kind': 'entity', 'payload': {}})
            concurrent_result.append(concurrent.transition_assertion(
                project_id, pending['id'], pending['decision_version'],
                'accepted', 'arrived after plan CAS', 'concurrent-writer',
                'source'))
        except Exception as exc:  # asserted after joining the worker
            concurrent_result.append(exc)
        finally:
            writer_finished.set()

    executor = Thread(target=execute_plan)
    executor.start()
    assert cas_reached.wait(10)
    writer = Thread(target=insert_assertion)
    writer.start()
    assert writer_started.wait(10)
    assert not writer_finished.wait(0.2)
    release_executor.set()
    executor.join(timeout=15)
    writer.join(timeout=15)

    assert not executor.is_alive()
    assert not writer.is_alive()
    assert len(execution) == 1 and isinstance(execution[0], dict)
    assert len(concurrent_result) == 1 and isinstance(concurrent_result[0], dict)
    assert repo.get_assertion(
        project_id, source_assertion['id'])['canonical_record_id'] == 'target'
    # The blocked writer is serialized after the merge, rather than mutating
    # the dependency set between plan validation and action execution.
    assert repo.get_assertion(
        project_id, 'late-support')['canonical_record_id'] == 'source'


def test_mapping_failure_rolls_back_records_assertions_events_and_prior_mappings(tmp_path, monkeypatch):
    repo, _, project_id = _system(tmp_path)
    insert_mapping = repo._provenance._insert_mapping
    inserted = []

    def insert_then_fail(*args, **kwargs):
        result = insert_mapping(*args, **kwargs)
        inserted.append(result)
        if len(inserted) == 2:
            raise RuntimeError('mapping failed after insert')
        return result

    monkeypatch.setattr(repo._provenance, '_insert_mapping', insert_then_fail)
    with pytest.raises(RuntimeError, match='mapping failed after insert'):
        _write(repo, project_id, [_entity('a'), _entity('b')])
    assert len(inserted) == 2
    assert repo.current_records(project_id) == []
    assert repo.list_assertions(project_id) == []
    assert repo.list_assertion_events(project_id) == []
    assert repo.list_record_version_assertions(project_id) == []


def test_wrong_assertion_event_fk_rolls_back_formal_write(tmp_path, monkeypatch):
    repo, _, project_id = _system(tmp_path)
    insert_mapping = repo._provenance._insert_mapping

    def use_wrong_event(project_id, record_id, version_id, assertion_id, event_id, created_at=None):
        return insert_mapping(project_id, record_id, version_id, assertion_id,
                              'nonexistent-event', created_at)

    monkeypatch.setattr(repo._provenance, '_insert_mapping', use_wrong_event)
    with pytest.raises(IntegrityError):
        _write(repo, project_id, [_entity('a')])
    assert repo.current_records(project_id) == []
    assert repo.list_assertions(project_id) == []
    assert repo.list_assertion_events(project_id) == []
    assert repo.list_record_version_assertions(project_id) == []
