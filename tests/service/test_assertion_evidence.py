import hashlib
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from fastapi.testclient import TestClient

from knowledge_service.api import create_app
from knowledge_service.integrations.embeddings import HashingEncoder
from knowledge_service.repository import Repository
from knowledge_service.repository.source_store import SourceStore
from knowledge_service.services import evidence as evidence_module
from knowledge_service.services.evidence import resolve_assertion_evidence
from knowledge_service.services.service import KnowledgeService


PINNED_AT = '2026-01-02T03:04:05Z'


@pytest.fixture
def evidence_repo(tmp_path):
    repo = Repository(tmp_path / 'assertion-evidence.sqlite')
    project_id = repo.create_project('assertion evidence')['id']
    yield repo, project_id
    repo.close()


def _document_and_chunk(repo, project_id, *, text='prefix Alpha suffix', chunk_id='chunk-1',
                        chunk_start=0, chunk_end=None, chunk_text=None,
                        source_id='document-1', versioned=True, document_metadata=None):
    document = repo.put_record(project_id, {
        'id': 'document-1', 'kind': 'document', 'text': text,
        'metadata': {'title': 'Pinned document', **(document_metadata or {})},
    }, recorded_at=PINNED_AT)
    chunk_end = len(text) if chunk_end is None else chunk_end
    metadata = {'start_char': chunk_start, 'end_char': chunk_end}
    if versioned:
        metadata['source_version_id'] = document['version_id']
    chunk = repo.put_record(project_id, {
        'id': chunk_id, 'kind': 'chunk',
        'text': text[chunk_start:chunk_end] if chunk_text is None else chunk_text,
        'source_id': source_id, 'metadata': metadata,
    }, recorded_at=PINNED_AT)
    return document, chunk


def _assertion(repo, project_id, document, chunk, *, assertion_id='assertion-1',
               kind='entity', start=None, end=None, quote=None, payload=None,
               source_hash='valid'):
    if start is None:
        start = chunk['metadata']['start_char']
    if end is None:
        end = chunk['metadata']['end_char']
    if quote is None:
        quote = document['text'][start:end]
    if source_hash == 'valid':
        source_hash = hashlib.sha256(document['text'].encode('utf-8')).hexdigest()
    return repo.create_assertion(project_id, {
        'id': assertion_id, 'kind': kind,
        'document_id': document['id'],
        'document_version_id': document['version_id'],
        'chunk_id': chunk['id'], 'source_hash': source_hash,
        'start_char': start, 'end_char': end, 'quote': quote,
        'payload': payload or {}, 'actor': 'test',
    })


def _accept_assertion(repo, project_id, assertion, reason='accepted'):
    """按正式写入契约接受断言：状态推进 + 版本支撑映射。

    低层 transition 只推进状态机；读取资格要求 record_version_assertions
    映射存在（正式流程由 FormalFactWriter 建立），映射插入会触发来源支持
    重算，缺了它记录会被资格谓词过滤掉。
    """
    repo.transition_assertion(project_id, assertion['id'], 1, 'accepted',
                              reason, 'test', canonical_record_id='entity-1')
    record = repo.get_record(project_id, 'entity-1')
    event = repo._db.execute(
        "SELECT id FROM assertion_events WHERE project_id=? AND assertion_id=? "
        "AND to_status='accepted' ORDER BY decision_version DESC LIMIT 1",
        (project_id, assertion['id'])).fetchone()
    repo.add_record_version_assertion(project_id, 'entity-1', record['version_id'],
                        assertion['id'], event['id'])


def _warning_codes(result):
    return [warning['code'] for warning in result['integrity']['warnings']]


def test_exact_assertion_returns_complete_chunk_and_exact_highlight(evidence_repo):
    repo, project_id = evidence_repo
    document, chunk = _document_and_chunk(repo, project_id)
    start = document['text'].index('Alpha')
    assertion = _assertion(
        repo, project_id, document, chunk, start=start, end=start + len('Alpha'),
        quote='Alpha', payload={'text': 'Alpha', 'evidence': 'Alpha',
                                'evidence_status': 'exact'})

    result = resolve_assertion_evidence(repo, project_id, assertion['id'])

    assert result['assertion_id'] == assertion['id']
    assert result['assertion_status'] == 'pending'
    assert result['candidate_kind'] == 'entity'
    assert result['document'] == {
        'id': document['id'], 'version': document['version'],
        'version_id': document['version_id'], 'title': 'Pinned document',
        'source_content': 'full_version'}
    assert result['chunk'] == {
        'id': chunk['id'], 'start_char': 0, 'end_char': len(document['text']),
        'text': document['text']}
    assert result['location'] == {
        'mode': 'exact', 'reason': 'stored_quote_verified',
        'start_char': start, 'end_char': start + len('Alpha'),
        'before': 'prefix ', 'highlight': 'Alpha', 'after': ' suffix'}
    assert result['integrity'] == {
        'complete': True, 'source_hash_status': 'matched', 'warnings': []}


def test_verified_modern_whole_chunk_evidence_remains_exact(evidence_repo):
    repo, project_id = evidence_repo
    document, chunk = _document_and_chunk(repo, project_id, text='Alpha')
    assertion = _assertion(
        repo, project_id, document, chunk, quote=chunk['text'],
        payload={'text': 'Alpha', 'metadata': {
            'evidence': 'Alpha', 'evidence_status': 'exact'}})

    result = resolve_assertion_evidence(repo, project_id, assertion['id'])

    assert result['location']['mode'] == 'exact'
    assert result['location']['highlight'] == 'Alpha'


@pytest.mark.parametrize(('kind', 'payload'), [
    ('entity', {'text': 'Alpha'}),
    ('relation', {'subject': 'Alpha', 'object': 'Beta'}),
    ('attribute', {'attribute_evidence': 'Alpha'}),
])
def test_unverified_chunk_anchors_do_not_recover_payload_highlights(
        evidence_repo, kind, payload):
    repo, project_id = evidence_repo
    document, chunk = _document_and_chunk(repo, project_id, text='Alpha then Beta')
    assertion = _assertion(
        repo, project_id, document, chunk, kind=kind, quote=chunk['text'], payload=payload)

    result = resolve_assertion_evidence(repo, project_id, assertion['id'])

    assert result['location']['mode'] == 'chunk'
    assert result['location']['highlight'] == ''
    assert result['location']['start_char'] is None
    assert result['chunk']['text'] == chunk['text']


def test_missing_pinned_version_is_unlocated_without_current_fallback(evidence_repo):
    repo, project_id = evidence_repo
    current, chunk = _document_and_chunk(repo, project_id)
    assertion = _assertion(repo, project_id, current, chunk)
    repo._db.execute(
        'UPDATE assertions SET document_version_id=? WHERE project_id=? AND id=?',
        ('missing-version', project_id, assertion['id']))

    result = resolve_assertion_evidence(repo, project_id, assertion['id'])

    assert result['document']['version_id'] == 'missing-version'
    assert result['location']['mode'] == 'unlocated'
    assert result['integrity']['complete'] is False
    assert _warning_codes(result) == ['document_version_missing']


def test_missing_source_hash_is_unavailable_but_exact_version_chunk_is_complete(evidence_repo):
    repo, project_id = evidence_repo
    document, chunk = _document_and_chunk(
        repo, project_id, text='prefix Alpha suffix')
    assertion = _assertion(
        repo, project_id, document, chunk, quote=chunk['text'],
        payload={'text': 'Alpha'}, source_hash=None)
    repo._db.execute(
        'UPDATE record_versions SET recorded_at=? WHERE project_id=? AND version_id=?',
        ('2026-01-03T03:04:05Z', project_id, chunk['version_id']))

    result = resolve_assertion_evidence(repo, project_id, assertion['id'])

    assert result['integrity']['complete'] is True
    assert result['integrity']['source_hash_status'] == 'unavailable'
    assert _warning_codes(result) == ['source_hash_unavailable']
    assert result['integrity']['warnings'][-1]['message'] == (
        '该历史断言未保存来源文档哈希，无法进行额外的哈希一致性校验；'
        '固定文档版本与历史切片仍可正常溯源。')


def test_source_version_metadata_selects_exact_version_despite_recorded_at_difference(evidence_repo):
    repo, project_id = evidence_repo
    document, chunk = _document_and_chunk(repo, project_id)
    assertion = _assertion(
        repo, project_id, document, chunk, start=7, end=12, quote='Alpha',
        payload={'text': 'Alpha'})
    repo._db.execute(
        'UPDATE record_versions SET recorded_at=? WHERE project_id=? AND version_id=?',
        ('2026-01-03T03:04:05Z', project_id, chunk['version_id']))

    result = resolve_assertion_evidence(repo, project_id, assertion['id'])

    assert result['location']['mode'] == 'exact'
    assert result['location']['highlight'] == 'Alpha'
    assert _warning_codes(result) == []


def test_source_hash_mismatch_makes_integrity_incomplete(evidence_repo):
    repo, project_id = evidence_repo
    document, chunk = _document_and_chunk(repo, project_id)
    assertion = _assertion(
        repo, project_id, document, chunk, start=7, end=12, quote='Alpha',
        payload={'text': 'Alpha'}, source_hash='0' * 64)

    result = resolve_assertion_evidence(repo, project_id, assertion['id'])

    assert result['location']['mode'] == 'unlocated'
    assert result['location']['start_char'] is None
    assert result['location']['highlight'] == ''
    assert result['integrity']['complete'] is False
    assert result['integrity']['source_hash_status'] == 'mismatched'
    assert _warning_codes(result) == ['source_hash_mismatch']


@pytest.mark.parametrize(('damage', 'expected_codes'), [
    ('ambiguous', ['chunk_history_ambiguous']),
    ('mismatched', ['chunk_history_mismatch']),
    ('invalid_bounds', ['chunk_bounds_invalid']),
    ('text_mismatch', ['chunk_text_mismatch']),
])
def test_bad_chunk_history_or_contents_returns_stable_unlocated_warning(
        evidence_repo, damage, expected_codes):
    repo, project_id = evidence_repo
    document, chunk = _document_and_chunk(repo, project_id)
    if damage == 'ambiguous':
        second = repo.put_record(project_id, {
            'id': chunk['id'], 'kind': 'chunk', 'text': chunk['text'],
            'source_id': document['id'],
            'metadata': {**chunk['metadata']}}, expected_version=chunk['version'])
        repo._db.execute(
            'UPDATE record_versions SET recorded_at=? WHERE project_id=? AND version_id=?',
            (document['recorded_at'], project_id, second['version_id']))
    elif damage == 'mismatched':
        other = repo.put_record(project_id, {
            'id': 'document-2', 'kind': 'document', 'text': document['text'],
            'metadata': {}})
        repo.put_record(project_id, {
            'id': chunk['id'], 'kind': 'chunk', 'text': chunk['text'],
            'source_id': other['id'], 'metadata': {**chunk['metadata']}},
            expected_version=chunk['version'])
        repo._db.execute(
            'DELETE FROM record_versions WHERE project_id=? AND id=? AND version=1',
            (project_id, chunk['id']))
    elif damage == 'invalid_bounds':
        second = repo.put_record(project_id, {
            'id': chunk['id'], 'kind': 'chunk', 'text': chunk['text'],
            'source_id': document['id'],
            'metadata': {**chunk['metadata'], 'end_char': len(document['text']) + 1}},
            expected_version=chunk['version'])
        repo._db.execute(
            'DELETE FROM record_versions WHERE project_id=? AND id=? AND version=1',
            (project_id, chunk['id']))
        repo._db.execute(
            'UPDATE record_versions SET recorded_at=? WHERE project_id=? AND version_id=?',
            (document['recorded_at'], project_id, second['version_id']))
    else:
        second = repo.put_record(project_id, {
            'id': chunk['id'], 'kind': 'chunk', 'text': 'not the document slice',
            'source_id': document['id'], 'metadata': {**chunk['metadata']}},
            expected_version=chunk['version'])
        repo._db.execute(
            'DELETE FROM record_versions WHERE project_id=? AND id=? AND version=1',
            (project_id, chunk['id']))
        repo._db.execute(
            'UPDATE record_versions SET recorded_at=? WHERE project_id=? AND version_id=?',
            (document['recorded_at'], project_id, second['version_id']))
    assertion = _assertion(
        repo, project_id, document, chunk, start=7, end=12, quote='Alpha',
        payload={'text': 'Alpha'})

    result = resolve_assertion_evidence(repo, project_id, assertion['id'])

    assert result['location']['mode'] == 'unlocated'
    assert result['integrity']['complete'] is False
    assert result['integrity']['source_hash_status'] == 'matched'
    assert _warning_codes(result) == expected_codes
    assert all(set(warning) == {'code', 'message'} for warning in result['integrity']['warnings'])


def test_revising_current_document_does_not_replace_assertion_pinned_source(evidence_repo):
    repo, project_id = evidence_repo
    document, chunk = _document_and_chunk(repo, project_id)
    assertion = _assertion(
        repo, project_id, document, chunk, start=7, end=12, quote='Alpha',
        payload={'text': 'Alpha'})
    repo.put_record(project_id, {
        'id': document['id'], 'kind': 'document', 'text': 'new current content',
        'metadata': {'title': 'Changed title'}}, expected_version=document['version'])

    result = resolve_assertion_evidence(repo, project_id, assertion['id'])

    assert result['document']['version_id'] == document['version_id']
    assert result['document']['title'] == 'Pinned document'
    assert result['chunk']['text'] == 'prefix Alpha suffix'


def test_assertion_evidence_route_returns_stable_404_for_missing_or_cross_project(tmp_path):
    app = create_app(tmp_path / 'route.sqlite', encoder=HashingEncoder())
    repo = app.state.service.repository
    first = repo.create_project('first')['id']
    second = repo.create_project('second')['id']
    document, chunk = _document_and_chunk(repo, first)
    assertion = _assertion(repo, first, document, chunk)

    with TestClient(app) as client:
        cross_project = client.get(
            f'/api/projects/{second}/assertions/{assertion["id"]}/evidence')
        missing = client.get(f'/api/projects/{first}/assertions/missing/evidence')

    assert cross_project.status_code == missing.status_code == 404
    assert cross_project.json() == {'detail': f'未找到：{assertion["id"]}'}
    assert missing.json() == {'detail': '未找到：missing'}


def test_assertion_evidence_route_200_contract_for_exact_chunk_and_hash_mismatch(tmp_path):
    app = create_app(tmp_path / 'route-contract.sqlite', encoder=HashingEncoder())
    repo = app.state.service.repository
    project_id = repo.create_project('contract')['id']
    document, chunk = _document_and_chunk(
        repo, project_id, text='Alpha then Alpha')
    exact = _assertion(
        repo, project_id, document, chunk, assertion_id='exact',
        start=6, end=10, quote='then', payload={
            'text': 'then', 'evidence': 'then', 'evidence_status': 'exact'})
    chunk_only = _assertion(
        repo, project_id, document, chunk, assertion_id='chunk',
        quote=chunk['text'], payload={'text': 'Alpha'})
    mismatch = _assertion(
        repo, project_id, document, chunk, assertion_id='mismatch',
        start=6, end=10, quote='then', payload={'text': 'then'},
        source_hash='0' * 64)

    with TestClient(app) as client:
        responses = {
            assertion_id: client.get(
                f'/api/projects/{project_id}/assertions/{assertion_id}/evidence')
            for assertion_id in (exact['id'], chunk_only['id'], mismatch['id'])}

    assert all(response.status_code == 200 for response in responses.values())
    exact_body = responses['exact'].json()
    assert exact_body['assertion_status'] == 'pending'
    assert exact_body['candidate_kind'] == 'entity'
    assert exact_body['document']['source_content'] == 'full_version'
    assert exact_body['location']['reason'] == 'stored_quote_verified'
    chunk_body = responses['chunk'].json()
    assert chunk_body['location'] == {
        'mode': 'chunk', 'reason': 'highlight_not_unique',
        'start_char': None, 'end_char': None,
        'before': '', 'highlight': '', 'after': ''}
    assert chunk_body['chunk']['text'] == 'Alpha then Alpha'
    mismatch_body = responses['mismatch'].json()
    assert mismatch_body['location']['mode'] == 'unlocated'
    assert mismatch_body['location']['reason'] == 'source_hash_mismatch'
    assert mismatch_body['integrity']['complete'] is False


def test_formal_and_assertion_evidence_share_pinned_version_and_location_mode(evidence_repo):
    repo, project_id = evidence_repo
    service = KnowledgeService(repo, HashingEncoder())
    document, chunk = _document_and_chunk(repo, project_id)
    assertion = _assertion(
        repo, project_id, document, chunk, start=7, end=12, quote='Alpha',
        payload={'text': 'Alpha', 'evidence': 'Alpha', 'evidence_status': 'exact'})
    repo.put_record(project_id, {
        'id': 'entity-1', 'kind': 'entity', 'text': 'Alpha', 'metadata': {}})
    _accept_assertion(repo, project_id, assertion, 'accepted for parity')

    direct = resolve_assertion_evidence(repo, project_id, assertion['id'])
    formal = evidence_module.evidence(service, project_id, 'entity-1', {})['documents'][0]

    assert formal['version_id'] == direct['document']['version_id']
    assert formal['mode'] == direct['location']['mode']
    assert formal['highlight'] == direct['location']['highlight']


def test_formal_chunk_mode_does_not_present_whole_chunk_as_highlight(evidence_repo):
    repo, project_id = evidence_repo
    service = KnowledgeService(repo, HashingEncoder())
    document, chunk = _document_and_chunk(repo, project_id, text='Alpha then Alpha')
    assertion = _assertion(
        repo, project_id, document, chunk, quote=chunk['text'],
        payload={'text': 'Alpha'})
    repo.put_record(project_id, {
        'id': 'entity-1', 'kind': 'entity', 'text': 'Alpha', 'metadata': {}})
    _accept_assertion(repo, project_id, assertion, 'accepted chunk evidence')

    formal = evidence_module.evidence(service, project_id, 'entity-1', {})['documents'][0]

    assert formal['mode'] == 'chunk'
    assert formal['start_char'] is None and formal['end_char'] is None
    assert formal['highlight'] == ''
    assert formal['chunk']['text'] == 'Alpha then Alpha'


def test_formal_serializer_reuses_trusted_pinned_document(
        evidence_repo, monkeypatch):
    repo, project_id = evidence_repo
    service = KnowledgeService(repo, HashingEncoder())
    document, chunk = _document_and_chunk(repo, project_id)
    assertion = _assertion(
        repo, project_id, document, chunk, start=7, end=12, quote='Alpha',
        payload={'text': 'Alpha'})
    repo.put_record(project_id, {
        'id': 'entity-1', 'kind': 'entity', 'text': 'Alpha', 'metadata': {}})
    _accept_assertion(repo, project_id, assertion, 'accepted trusted source')
    original = repo.get_record_version
    calls = []

    def tracked(project, version_id):
        calls.append((project, version_id))
        return original(project, version_id)

    monkeypatch.setattr(repo, 'get_record_version', tracked)

    evidence_module.evidence(service, project_id, 'entity-1', {})

    assert calls == [(project_id, document['version_id'])]


def test_formal_evidence_reuses_pinned_reads_within_each_request(evidence_repo, monkeypatch):
    repo, project_id = evidence_repo
    service = KnowledgeService(repo, HashingEncoder())
    source_version = 'pinned-source-version'
    document, chunk = _document_and_chunk(
        repo, project_id, document_metadata={'source_document_version_id': source_version})
    other_chunk = repo.put_record(project_id, {
        'id': 'chunk-2', 'kind': 'chunk', 'text': document['text'][:12],
        'source_id': document['id'], 'metadata': {
            'source_version_id': document['version_id'], 'start_char': 0, 'end_char': 12,
        },
    }, recorded_at=PINNED_AT)
    assertions = [
        _assertion(repo, project_id, document, chunk, assertion_id='a-chunk'),
        _assertion(repo, project_id, document, chunk, assertion_id='b-mismatched-hash',
                   start=7, end=12, source_hash='0' * 64),
        _assertion(repo, project_id, document, chunk, assertion_id='c-exact',
                   start=13, end=19),
        _assertion(repo, project_id, document, other_chunk, assertion_id='d-other-chunk'),
    ]
    repo.put_record(project_id, {
        'id': 'entity-1', 'kind': 'entity', 'text': 'Alpha', 'metadata': {}})
    for assertion in assertions:
        _accept_assertion(repo, project_id, assertion)

    document_read = Mock(wraps=repo.get_record_version)
    chunk_read = Mock(wraps=repo.history)
    hash_document = Mock(wraps=hashlib.sha256)
    spans = [{'block_id': 'block-1', 'chunk_start_char': 0, 'chunk_end_char': 19,
              'block_start_char': 0, 'block_end_char': 19}]
    locate = Mock(return_value={'status': 'available', 'spans': spans})
    monkeypatch.setattr(repo, 'get_record_version', document_read)
    monkeypatch.setattr(repo, 'history', chunk_read)
    monkeypatch.setattr(evidence_module, 'hashlib', SimpleNamespace(sha256=hash_document))
    monkeypatch.setattr(SourceStore, 'locate', locate)

    for request_count in (1, 2):
        documents = evidence_module.evidence(service, project_id, 'entity-1', {})['documents']

        assert document_read.call_args_list == [call(project_id, document['version_id'])] * request_count
        assert chunk_read.call_args_list == [
            call(project_id, chunk['id']), call(project_id, other_chunk['id']),
        ] * request_count
        assert locate.call_args_list == [call(
            project_id, source_version, chunk_version_id=chunk['version_id'])] * request_count
        assert hash_document.call_args_list == [call(document['text'].encode('utf-8'))] * request_count
        assert len(documents) == 1
        selected = documents[0]
        assert selected['assertion_id'] == 'c-exact'
        assert selected['highlight'] == 'suffix'
        assert selected['integrity']['complete'] is True
        assert selected['source_location']['spans'] == [
            {**spans[0], 'chunk_start_char': 13, 'block_start_char': 13},
        ]


def test_formal_evidence_does_not_expose_text_from_mismatched_document_version(
        evidence_repo):
    repo, project_id = evidence_repo
    service = KnowledgeService(repo, HashingEncoder())
    first, chunk = _document_and_chunk(repo, project_id)
    second = repo.put_record(project_id, {
        'id': 'document-2', 'kind': 'document', 'text': 'private other document',
        'metadata': {'title': 'Other'}})
    assertion = _assertion(repo, project_id, first, chunk)
    repo._db.execute(
        'UPDATE assertions SET document_version_id=? WHERE project_id=? AND id=?',
        (second['version_id'], project_id, assertion['id']))
    repo.put_record(project_id, {
        'id': 'entity-1', 'kind': 'entity', 'text': 'Alpha', 'metadata': {}})
    _accept_assertion(repo, project_id, assertion, 'accepted for mismatch test')

    formal = evidence_module.evidence(service, project_id, 'entity-1', {})['documents'][0]

    assert formal['mode'] == 'unlocated'
    assert formal['before'] == formal['highlight'] == formal['after'] == ''
    assert 'private other document' not in formal['preview']


def test_mismatched_assertion_does_not_hide_valid_assertion_for_same_version(
        evidence_repo):
    repo, project_id = evidence_repo
    service = KnowledgeService(repo, HashingEncoder())
    first, first_chunk = _document_and_chunk(repo, project_id)
    second = repo.put_record(project_id, {
        'id': 'document-2', 'kind': 'document', 'text': 'Beta',
        'metadata': {'title': 'Second'}}, recorded_at='2026-01-04T03:04:05Z')
    second_chunk = repo.put_record(project_id, {
        'id': 'chunk-2', 'kind': 'chunk', 'text': 'Beta',
        'source_id': second['id'], 'metadata': {
            'start_char': 0, 'end_char': 4,
            'source_version_id': second['version_id']}},
        recorded_at=second['recorded_at'])
    bad = _assertion(
        repo, project_id, first, first_chunk, assertion_id='a-bad')
    repo._db.execute(
        'UPDATE assertions SET document_version_id=? WHERE project_id=? AND id=?',
        (second['version_id'], project_id, bad['id']))
    good = _assertion(
        repo, project_id, second, second_chunk, assertion_id='b-good',
        start=0, end=4, quote='Beta', payload={
            'text': 'Beta', 'evidence': 'Beta', 'evidence_status': 'exact'})
    repo.put_record(project_id, {
        'id': 'entity-1', 'kind': 'entity', 'text': 'Beta', 'metadata': {}})
    for assertion in (bad, good):
        _accept_assertion(repo, project_id, assertion, 'accepted for dedup test')

    documents = evidence_module.evidence(
        service, project_id, 'entity-1', {})['documents']

    valid = next(item for item in documents if item['assertion_id'] == good['id'])
    assert valid['mode'] == 'exact'
    assert valid['highlight'] == 'Beta'


def test_hash_mismatched_assertion_does_not_hide_valid_same_version_evidence(
        evidence_repo):
    repo, project_id = evidence_repo
    service = KnowledgeService(repo, HashingEncoder())
    document, chunk = _document_and_chunk(repo, project_id)
    bad = _assertion(
        repo, project_id, document, chunk, assertion_id='a-bad',
        start=7, end=12, quote='Alpha', payload={'text': 'Alpha'},
        source_hash='0' * 64)
    good = _assertion(
        repo, project_id, document, chunk, assertion_id='b-good',
        start=7, end=12, quote='Alpha', payload={
            'text': 'Alpha', 'evidence': 'Alpha', 'evidence_status': 'exact'})
    repo.put_record(project_id, {
        'id': 'entity-1', 'kind': 'entity', 'text': 'Alpha', 'metadata': {}})
    for assertion in (bad, good):
        _accept_assertion(repo, project_id, assertion, 'accepted ranking test')

    documents = evidence_module.evidence(
        service, project_id, 'entity-1', {})['documents']

    assert len(documents) == 1
    assert documents[0]['assertion_id'] == good['id']
    assert documents[0]['mode'] == 'exact'


def test_formal_evidence_caps_documents_after_ranking_all_assertions(
        evidence_repo):
    repo, project_id = evidence_repo
    service = KnowledgeService(repo, HashingEncoder())
    document, chunk = _document_and_chunk(repo, project_id)
    assertions = [
        _assertion(
            repo, project_id, document, chunk,
            assertion_id=f'a-bad-{index:02d}', start=7, end=12,
            quote='Alpha', payload={'text': 'Alpha'},
            source_hash='0' * 64)
        for index in range(20)
    ]
    good = _assertion(
        repo, project_id, document, chunk, assertion_id='z-good',
        start=7, end=12, quote='Alpha', payload={
            'text': 'Alpha', 'evidence': 'Alpha', 'evidence_status': 'exact'})
    repo.put_record(project_id, {
        'id': 'entity-1', 'kind': 'entity', 'text': 'Alpha', 'metadata': {}})
    for assertion in [*assertions, good]:
        _accept_assertion(repo, project_id, assertion, 'accepted cap test')

    documents = evidence_module.evidence(
        service, project_id, 'entity-1', {})['documents']

    assert len(documents) == 1
    assert documents[0]['assertion_id'] == good['id']
    assert documents[0]['mode'] == 'exact'


def test_formal_evidence_ranks_resolutions_before_document_cap(evidence_repo):
    repo, project_id = evidence_repo
    service = KnowledgeService(repo, HashingEncoder())
    document, chunk = _document_and_chunk(repo, project_id)
    unresolved = [
        _assertion(
            repo, project_id, document, chunk,
            assertion_id=f'a-missing-{index:02d}')
        for index in range(20)
    ]
    for assertion in unresolved:
        repo._db.execute(
            'UPDATE assertions SET document_version_id=? '
            'WHERE project_id=? AND id=?',
            (f'missing-{assertion["id"]}', project_id, assertion['id']))
    good = _assertion(
        repo, project_id, document, chunk, assertion_id='z-good',
        start=7, end=12, quote='Alpha', payload={
            'text': 'Alpha', 'evidence': 'Alpha', 'evidence_status': 'exact'})
    repo.put_record(project_id, {
        'id': 'entity-1', 'kind': 'entity', 'text': 'Alpha', 'metadata': {}})
    for assertion in [*unresolved, good]:
        _accept_assertion(repo, project_id, assertion, 'accepted rank test')

    documents = evidence_module.evidence(
        service, project_id, 'entity-1', {})['documents']

    assert [item['assertion_id'] for item in documents] == [
        good['id'], *[item['id'] for item in unresolved[:19]]]
    assert documents[0]['mode'] == 'exact'
