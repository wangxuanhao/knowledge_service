from knowledge_service.services.discovery_auto_confirmation import select_confirmable


def item(key, kind, name, *, quote=None, **fields):
    return {
        'id': key, 'kind': kind, 'text': name, 'proposed_type': name,
        'assertion_status': 'pending', 'evidence': quote or name, **fields,
    }


class PublishedTerms:
    def match(self, candidate):
        if candidate['proposed_type'] == '待定义':
            return None
        return {'target_iri': 'urn:test:' + candidate['proposed_type']}


def test_automatically_confirms_only_locatable_named_entities_and_explicit_edges():
    records = [
        item('platform', 'entity', '京东', proposed_type='平台'),
        item('generic', 'entity', '平台'),
        item('rule', 'entity', '规则A', proposed_type='规则文档'),
        item('unlocated', 'entity', '规则B', proposed_type='规则文档'),
        item('new', 'entity', '待定义'),
        item('edge', 'relation', '发布', quote='京东发布规则A',
             subject_id='platform', object_id='rule'),
        item('reverse', 'relation', '发布', quote='规则A由京东发布',
             subject_id='rule', object_id='platform'),
        item('negated', 'relation', '发布', quote='京东不得发布规则A',
             subject_id='platform', object_id='rule'),
        item('wrong-endpoint', 'relation', '发布', quote='其他平台发布规则A',
             subject_id='platform', object_id='rule'),
    ]
    verified = {row['id']: row['evidence'] for row in records if row['id'] != 'unlocated'}
    chosen, held = select_confirmable(records, verified, PublishedTerms())
    assert set(chosen) == {'platform', 'rule', 'edge'}
    assert held == {
        'generic': 'ambiguous_entity', 'unlocated': 'unverified_source',
        'new': 'unmapped_term', 'reverse': 'unclear_relation_evidence',
        'negated': 'unclear_relation_evidence',
        'wrong-endpoint': 'unclear_relation_evidence',
    }


def test_last_discovery_file_creates_one_durable_confirmation_job(tmp_path):
    from knowledge_service.repository import Repository

    repo = Repository(tmp_path / 'confirmation.sqlite')
    project = repo.create_project('batch')['id']
    store = repo.ingest_batches
    batch = store.create_batch(project, {'extraction_mode': 'discovery', 'ontology_id': 'release'})
    bid = batch['id']
    store.add_item(project, bid, 'a.txt', b'a', 'a', 'a', 10, 10)
    store.add_item(project, bid, 'b.txt', b'b', 'b', 'b', 10, 10)
    store.transition(project, bid, 'start')
    first = store.claim(bid, 'worker', 60)
    assert store.finish(first['id'], 'worker', first['lease_token'], 'succeeded')
    assert 'discovery_confirmation' not in store.get_batch(project, bid)
    second = store.claim(bid, 'worker', 60)
    assert store.finish(second['id'], 'worker', second['lease_token'], 'succeeded')
    assert store.get_batch(project, bid)['discovery_confirmation']['status'] == 'queued'
    job_id = store.queue_discovery_confirmation(project, bid)
    assert repo.get_artifact('job', job_id)['payload'] == {'batch_id': bid}
    assert [job['id'] for job in repo.list_artifacts('job', project)] == [job_id]


def test_completed_source_confirms_edges_and_reuses_names_without_republishing(tmp_path):
    from knowledge_service.repository import Repository
    from knowledge_service.repository.page_reads import PageReads
    from knowledge_service.services.discovery_auto_confirmation import confirm_batch_discovery
    from ontology_seed import seed_ontology

    with_repo = Repository(tmp_path / 'auto-confirm.sqlite')
    try:
        project = with_repo.create_project('自动确认')['id']
        release = seed_ontology(with_repo, project, '''
            @prefix : <urn:test:> .
            @prefix owl: <http://www.w3.org/2002/07/owl#> .
            @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
            :platform a owl:Class ; rdfs:label "平台"@zh .
            :rule a owl:Class ; rdfs:label "规则文档"@zh .
            :issues a owl:ObjectProperty ; rdfs:label "发布"@zh ;
                rdfs:domain :platform ; rdfs:range :rule .
        ''', {})['id']
        store = with_repo.ingest_batches
        batch = store.create_batch(project, {'extraction_mode': 'discovery', 'ontology_id': release})
        batch_id = batch['id']
        body = '京东发布规则A。京东'
        store.add_item(project, batch_id, 'a.md', body.encode(), 'source', 'a', 10, 100)
        store.transition(project, batch_id, 'start')
        claimed = store.claim(batch_id, 'worker', 60)
        did = claimed['document_id']
        source_metadata = {'batch_id': batch_id, 'batch_item_id': claimed['id']}
        document = {'id': did, 'kind': 'document', 'type': 'text', 'text': body,
                    'metadata': source_metadata}
        frozen = with_repo.put_record(project, document)
        run = with_repo.create_ingest_run(project, did, frozen['version_id'])
        with_repo.put_record(project, {'id': 'chunk', 'kind': 'chunk', 'source_id': did,
            'type': 'text', 'text': body, 'metadata': {'source_version_id': frozen['version_id'],
                'run_id': run['id'], 'start_char': 0, 'end_char': len(body)}})
        candidates = [
            item('platform', 'entity', '京东', proposed_type='平台', start_char=0),
            item('mention', 'entity', '京东', proposed_type='平台', start_char=8),
            item('rule', 'entity', '规则A', proposed_type='规则文档', start_char=4),
            item('edge', 'relation', '发布', quote='京东发布规则A', start_char=0,
                 subject_id='platform', object_id='rule'),
            item('wrong-edge', 'relation', '发布', quote='京东发布规则A', start_char=0,
                 subject_id='rule', object_id='platform'),
        ]
        for row in candidates:
            start = row['start_char']
            row.update(chunk_id='chunk', end_char=start + len(row['evidence']))
            with_repo.create_assertion(project, {'id': row['id'], 'kind': row['kind'],
                'document_id': did, 'document_version_id': frozen['version_id'], 'chunk_id': 'chunk',
                'start_char': start, 'end_char': row['end_char'], 'quote': row['evidence'],
                'payload': row, 'actor': 'extractor'})
        with_repo.put_record(project, {**document, 'metadata': {**source_metadata,
            'run_id': run['id'], 'discovery_candidates': candidates}}, expected_version=frozen['version'])
        assert store.finish(claimed['id'], 'worker', claimed['lease_token'], 'succeeded',
                            result={'document': {'id':did}, 'run_id': run['id']})
        assert 'edge' in PageReads(with_repo).discovery_candidate_ids(project, ['edge'], batch_id=batch_id)
        report = confirm_batch_discovery(with_repo, project, batch_id)
        assert report['confirmed'] == 4
        assert report['review_reasons'] == {'unclear_relation_evidence': 1}
        nodes = with_repo.current_records(project, kinds=['entity'])
        edges = with_repo.current_records(project, kinds=['relation'])
        assert len(nodes) == 2 and len(edges) == 1
        assert with_repo.get_assertion(project, 'wrong-edge')['status'] == 'pending'
        assert confirm_batch_discovery(with_repo, project, batch_id)['already_confirmed'] == 4
        assert with_repo.current_ontology_id(project) == release
    finally:
        with_repo.close()
