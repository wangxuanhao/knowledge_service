"""A decision to publish a source does not make it current."""
import pytest
from knowledge_service.repository.scoped_reads import ScopedReads
from knowledge_service.services.formal_writes import FormalFactWriter
from test_identity_source_contexts import system, entity


@pytest.mark.parametrize('title,until,current,past', [
    ('【已失效2021年6月】规则', None, False, False),
    ('某平台协议（历史版本）', None, False, False),
    ('【已失效】规则', '2021-05-20', False, True),
    ('关于修订规则的意见征集通知', None, False, False),
    ('关于修订规则的意见征求通知', None, False, False),
    ('商品已失效怎么办', None, True, True),
    ('平台普通规则', None, True, True),
])
def test_business_time_uses_frozen_source_status(tmp_path, title, until, current, past):
    repo, _, project = system(tmp_path)
    doc = repo.put_record(project, dict(kind='document', id='doc', text='Same',
                          metadata={'title': title}, valid_until=until))
    item = entity('one', kind='Event', end=until)
    repo.put_record(project, item)
    def attach(d, key):
        FormalFactWriter(repo).apply('manual_write', project, [{
            'id': key, 'kind': 'entity', 'canonical_record_id': 'one',
            'document_id': d['id'], 'document_version_id': d['version_id'], 'payload': item,
            'quote': 'Same', 'actor': 'reviewer'}], {}, {'records': []})
    attach(doc, 'initial')
    reads = ScopedReads(repo)
    for at, expected in [(None, True), ('2021-05-19', past), ('2021-05-20', current)]:
        assert bool(reads.by_ids(project, {'valid_at': at}, ['one'])) == expected
        assert bool(repo.query(project, kinds=['entity'], valid_at=at)) == expected
        assert bool(reads.by_ids(project, {'valid_at': at}, ['doc'])) == expected
    assert reads.by_ids(project, {'valid_at': '2026-01-01', '_reference_mode': True}, ['one'])
    if not until:
        live = repo.put_record(project, dict(kind='document', id='live', text='Same',
                               metadata={'title': '现行文件'}))
        attach(live, 'extra')
        assert reads.by_ids(project, {'valid_at': '2026-01-01'}, ['one'])
        assert repo.query(project, kinds=['entity'], valid_at='2026-01-01')


def test_dated_relation_only_recovers_its_own_historical_endpoints(tmp_path):
    repo, _, project = system(tmp_path)
    doc = repo.put_record(project, dict(kind='document', id='old', text='Same knows Same',
                          metadata={'title': '【已失效】旧版规范'}))
    facts = [entity(k, kind='Event') for k in ('a', 'b', 'unrelated')]
    facts.append(dict(kind='relation', id='edge', type='knows', subject_id='a', object_id='b',
                      text='knows', valid_from='2020-04-30', valid_until='2021-05-20'))
    for item in facts:
        repo.put_record(project, item)
        FormalFactWriter(repo).apply('manual_write', project, [{
            'id': 'proof-' + item['id'], 'kind': item['kind'], 'canonical_record_id': item['id'],
            'document_id': doc['id'], 'document_version_id': doc['version_id'], 'payload': item,
            'quote': item['text'], 'actor': 'reviewer'}], {}, {'records': []})
    reads = ScopedReads(repo)
    def ids(when):
        return {r['id'] for r in reads.by_ids(project, {'valid_at': when}, [f['id'] for f in facts])}
    assert ids(None) == {'a', 'b', 'unrelated', 'edge'}
    assert ids('2020-04-29') == set()
    assert ids('2021-05-19') == {'a', 'b', 'edge'}
    assert ids('2021-05-20') == set()
