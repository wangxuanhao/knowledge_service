from types import SimpleNamespace
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from knowledge_service.services.chunking import split_document
from knowledge_service.utils.filters import matches_filter


def test_regulatory_windows_keep_article_identity_across_continuations():
    text = '监管办法\n\n## **第十八条**\n' + '提醒消费者。' * 23 + '\n\n第二章　告知义务\n\n第十九条　告知内容。'
    chunks = split_document(text, {'chunk_strategy': 'regulatory', 'chunk_size': 100, 'chunk_overlap': 10})
    assert [item.get('metadata', {}).get('article_number') for item in chunks] == [
        None, '第十八条', '第十八条', None, '第十九条',
    ]
    assert all(text[item['start_char']:item['end_char']] == item['text'] for item in chunks)


def test_platform_material_filter_includes_legacy_and_platform_rules_only():
    from knowledge_service.services.regulatory_comparison import PLATFORM_MATERIALS

    assert matches_filter({'metadata': {}}, PLATFORM_MATERIALS)
    assert matches_filter({'metadata': {'material_category': 'platform_rule'}}, PLATFORM_MATERIALS)
    assert not matches_filter({'metadata': {'material_category': 'regulatory'}}, PLATFORM_MATERIALS)


def test_review_queue_filters_exact_match_scope(tmp_path):
    from knowledge_service.api.regulatory_comparison import install
    from knowledge_service.repository.core import Repository
    from knowledge_service.repository.regulatory_comparison import RegulatoryComparisonStore

    repo = Repository(tmp_path / 'comparison-review-scope')
    project = repo.create_project('法规对照测试')['id']
    rule = repo.put_record(project, {'id': 'rule', 'kind': 'chunk', 'source_id': 'rule-doc', 'text': '商家应当告知。'})
    first = repo.put_record(project, {'id': 'first', 'kind': 'chunk', 'source_id': 'regulation', 'text': '第十条'})
    second = repo.put_record(project, {'id': 'second', 'kind': 'chunk', 'source_id': 'regulation', 'text': '第十一条'})
    store = RegulatoryComparisonStore(repo)
    original = store.add(project, first, '', '', [rule], True)
    store.add(project, first, '', '', [rule], True)
    store.add(project, first, '淘宝', '', [rule], True)
    store.add(project, first, '', '发出通知', [rule], True)
    store.add(project, second, '', '', [rule], True)

    app = FastAPI()
    install(app, SimpleNamespace(repository=repo))
    url = f'/api/projects/{project}/regulatory-comparison/reviews'
    with TestClient(app) as client:
        response = client.get(url, params={
            'status': 'pending', 'document_id': 'regulation', 'regulation_chunk_version': first['version_id'],
            'platform': '', 'requirement': '',
        })
        assert response.status_code == 200, response.text
        assert [item['match_id'] for item in response.json()['items']] == [original]
        assert len(client.get(url).json()['items']) == 4


def test_matches_are_reviewed_once_and_readable_from_both_documents(tmp_path):
    from knowledge_service.repository.core import Repository
    from knowledge_service.services.regulatory_comparison import ComparisonConflict, RegulatoryComparison

    repo = Repository(tmp_path / 'comparison')
    project = repo.create_project('法规对照测试')['id']
    regulatory = {'status': 'ready', 'material_category': 'regulatory', 'title': '监管办法',
                  'source_document_version_id': 'reg-source'}
    platform = {'status': 'ready', 'title': '会员续费协议', 'source_document_version_id': 'rule-source'}
    for identifier, metadata in [('regulation', regulatory), ('rule', platform)]:
        repo.put_record(project, {'id': identifier, 'kind': 'document', 'text': metadata['title'],
                                  'metadata': metadata})
    regulation = repo.put_record(project, {'id': 'reg-chunk', 'kind': 'chunk', 'source_id': 'regulation',
                                'text': '第十八条 自动续费日期前五日提醒。', 'metadata': {**regulatory, 'article_number': '第十八条'}})
    rule = repo.put_record(project, {'id': 'rule-chunk', 'kind': 'chunk', 'source_id': 'rule',
                          'text': '会员到期前5日发送续费通知。', 'metadata': platform})
    calls = []

    def search(p, scope):
        assert p == project
        calls.append(scope)
        return {'hits': [regulation, rule, rule], 'complete': True}

    comparison = RegulatoryComparison(SimpleNamespace(repository=repo, search=search))
    regulation_version = regulation['version_id']
    assert comparison.articles(project, 'regulation')[0]['article_number'] == '第十八条'
    requirement = '续费前提醒'
    first = comparison.match(project, regulation_version, '淘宝', requirement)
    comparison.match(project, regulation_version, '淘宝', requirement)
    assert first['candidate_count'] == 1
    assert calls[0]['kinds'] == ['chunk']
    assert calls[0]['applicability']['platforms']['values'] == ['淘宝']
    queue = comparison.listing(project, status='pending')['items']
    assert len(queue) == 1
    assert comparison.listing(project, document='rule')['items'] == []
    with pytest.raises(ComparisonConflict):
        comparison.mark_not_found(project, regulation_version, '淘宝', requirement,
                                  first['match_id'], '已检查协议', 'reviewer')
    comparison.decide(project, queue[0]['id'], 'confirmed', '均描述提前提醒', 'reviewer')
    with pytest.raises(ComparisonConflict):
        comparison.decide(project, queue[0]['id'], 'rejected', '重复提交', 'reviewer')
    for document in ('regulation', 'rule'):
        results = comparison.listing(project, document=document)['items']
        assert results[0]['status'] == 'confirmed'
        assert results[0]['regulation']['chunk_version_id'] == regulation_version
        assert results[0]['rule']['chunk_version_id'] == rule['version_id']
    assert not comparison.listing(project, document='rule', source_version='another-source')['items']
    assert comparison.listing(project, document='rule', source_version='rule-source')['items']

    empty_requirement = '未见的核查事项'
    other = comparison.match(project, regulation_version, '淘宝', empty_requirement)
    pending = comparison.listing(project, status='pending')['items'][0]
    repo.put_record(project, {'id': rule['id'], 'kind': 'chunk', 'source_id': 'rule',
                              'text': '新版平台规则。', 'metadata': platform},
                    expected_version=rule['version'])
    with pytest.raises(ComparisonConflict):
        comparison.decide(project, pending['id'], 'confirmed', '版本已经变更', 'reviewer')
    comparison.decide(project, pending['id'], 'rejected', '已失效', 'reviewer')
    with pytest.raises(ComparisonConflict):
        comparison.mark_not_found(project, regulation_version, '淘宝', empty_requirement,
                                  first['match_id'], '适用且已核查', 'reviewer')
    comparison.mark_not_found(project, regulation_version, '淘宝', empty_requirement,
                              other['match_id'], '适用且已核查', 'reviewer')
    assert comparison.listing(project, document='rule')['items'][0]['rule']['stale']
    assert {row['status'] for row in comparison.listing(project, document='regulation')['items']} == {
        'confirmed', 'not_found',
    }


def test_reverse_candidates_and_manual_confirmation_use_both_current_versions(tmp_path):
    from knowledge_service.api.regulatory_comparison import install
    from knowledge_service.repository.core import Repository

    repo = Repository(tmp_path / 'manual-regulatory-link')
    project = repo.create_project('双向对照')['id']
    evidence = {}
    for side, category in [('law', 'regulatory'), ('rule', 'platform_rule')]:
        metadata = {'status': 'ready', 'material_category': category, 'title': side}
        repo.put_record(project, {'id': side, 'kind': 'document', 'text': side, 'metadata': metadata})
        evidence[side] = repo.put_record(project, {
            'id': side + '-chunk', 'kind': 'chunk', 'source_id': side, 'text': side, 'metadata': metadata,
        })

    def search(p, request):
        assert p == project
        assert request['query'] == 'rule'
        assert request['filters']['value'] == 'regulatory'
        return {'hits': [evidence['rule'], evidence['law']], 'complete': True}

    app = FastAPI()
    install(app, SimpleNamespace(repository=repo, search=search))
    app.state.auth_disabled = True
    law, rule = (evidence[side]['version_id'] for side in ('law', 'rule'))
    root = f'/api/projects/{project}/regulatory-comparison'
    with TestClient(app) as client:
        assert client.get(root + '/rule-chunks/rule').json()['items'][0]['chunk_version_id'] == rule
        assert client.post(root + '/match', json={'side': 'rule', 'chunk_version_id': rule}).json()['candidate_count'] == 1
        pending = client.get(root + '/reviews', params={'rule_chunk_version': rule}).json()['items']
        assert [(row['regulation_chunk_version'], row['rule_chunk_version']) for row in pending] == [(law, rule)]
        assert client.post(root + '/reviews/' + pending[0]['id'], json={'status': 'rejected'}).status_code == 422
        manual = {'regulation_chunk_version': law, 'rule_chunk_version': rule}
        assert client.post(root + '/manual', json=manual).json()['status'] == 'confirmed'
        assert client.post(root + '/manual', json=manual).json()['status'] == 'confirmed'
        assert not client.get(root + '/reviews').json()['items']
        for side in ('law', 'rule'):
            linked = client.get(root + '/documents/' + side).json()['items']
            assert [(row['id'], row['status'], row['reason']) for row in linked] == [
                (pending[0]['id'], 'confirmed', ''),
            ]
        direct = {**manual, 'platform': '另一平台'}
        assert client.post(root + '/manual', json=direct).json()['status'] == 'confirmed'
        assert client.post(root + '/manual', json={**direct, 'reason': '重试不得改写原审核依据'}).status_code == 200
        details = client.get(root + '/documents/law').json()['items']
        assert {row['platform']: row['reason'] for row in details} == {'': '', '另一平台': ''}
        assert client.post(root + '/match', json={
            'side': 'rule', 'chunk_version_id': rule, 'platform': '候选确认测试',
        }).status_code == 200
        candidate = client.get(root + '/reviews', params={'platform': '候选确认测试'}).json()['items'][0]
        assert client.post(root + '/reviews/' + candidate['id'], json={'status': 'confirmed'}).json() == {
            'status': 'confirmed',
        }
        confirmed = client.get(root + '/reviews', params={'status': 'confirmed', 'platform': '候选确认测试'}).json()['items'][0]
        assert confirmed['reviewed_by'] and confirmed['reviewed_at'] and confirmed['reason'] == ''
        assert client.post(root + '/manual', json={**manual, 'rule_chunk_version': law}).status_code == 404
        repo.put_record(project, {'id': 'rule-chunk', 'kind': 'chunk', 'source_id': 'rule',
                                  'text': '新版平台规则', 'metadata': evidence['rule']['metadata']},
                        expected_version=evidence['rule']['version'])
        assert client.post(root + '/manual', json=manual).status_code == 409


def test_uploaded_regulation_keeps_article_numbers_and_source_locations(tmp_path):
    from knowledge_service.api import create_app
    from knowledge_service.integrations.embeddings import HashingEncoder
    from test_file_preparations import ready, upload

    with TestClient(create_app(tmp_path / 'regulatory-upload', encoder=HashingEncoder(),
                               upload_temp=tmp_path / 'uploads')) as client:
        project = client.post('/api/projects', json={'name': '监管资料', 'ontology_mode': 'documents'}).json()['id']
        root = f'/api/projects/{project}'
        prepared = client.post(root + '/preparations', json={'defaults': {
            'extraction_mode': 'documents',
            'metadata': {'material_category': 'regulatory', 'regulatory_type': 'law'},
        }})
        assert prepared.status_code == 201, prepared.text
        preparation = root + '/preparations/' + prepared.json()['id']
        item = ready(client, preparation, upload(client, preparation, '监管办法.md',
                     '# 示例\n\n## 第十八条\n\n自动续费前五日提醒用户。\n\n**第十九条** 另一要求。'.encode()))
        preview = client.get(preparation + '/items/' + item['id'] + '/result').json()
        assert [chunk.get('metadata', {}).get('article_number') for chunk in preview['chunks']] == [
            None, '第十八条', '第十九条',
        ]
        publication = client.post(preparation + '/publish', json={
            'item_ids': [item['id']], 'versions': {item['id']: item['metadata_version']},
            'result_versions': {item['id']: item['chunk_version']},
            'settings': {'extraction_mode': 'documents'}, 'idempotency_key': 'publish-regulation',
        })
        assert publication.status_code == 202, publication.text
        batch_id = publication.json()['batch_id']
        batch = root + '/ingest-batches/' + batch_id
        for _ in range(150):
            response = client.get(batch).json()
            if response['status'].startswith('completed'):
                break
            time.sleep(.03)
        assert response['status'] == 'completed', response
        published = client.app.state.preparations.batches.store.list_items(project, batch_id)['items'][0]
        document_id = published['document_id']
        articles = client.get(root + '/regulatory-comparison/articles/' + document_id).json()['items']
        article = next(row for row in articles if row['article_number'] == '第十八条')
        assert '续费前五日' in article['text']
        filtered = client.post(root + '/sources?summary_only=true', json={
            'filters': {'field': 'metadata.material_category', 'op': 'eq', 'value': 'regulatory'},
        }).json()
        assert filtered['documents'][0]['metadata']['regulatory_type'] == 'law'
        original = client.get(root + '/source-documents/' + article['source_version_id'] +
                              '/locate', params={'chunk_version_id': article['chunk_version_id']})
        assert original.status_code == 200, original.text
