from knowledge_service.repository import Repository


def test_staged_discovery_reuses_original_chunks_only_for_current_run(tmp_path):
    from knowledge_service.repository.page_reads import PageReads
    repo = Repository(tmp_path / 'staged-scope.sqlite')
    p = repo.create_project('scoped')['id']
    other = repo.put_record(p, dict(id='other', kind='document', text='other',
        metadata={'discovery_candidates': [{'id':'other-item','kind':'entity'}]}))
    source = repo.put_record(p, dict(id='doc', kind='document', text='example', metadata={}))
    original = repo.create_ingest_run(p, 'doc', source['version_id'])
    receipt = repo.put_record(p, dict(id='doc', kind='document', text='example',
        metadata={'run_id':original['id']}), expected_version=source['version'])
    repo.put_record(p, dict(id='chunk', kind='chunk', source_id='doc', text='example',
        metadata={'source_version_id':receipt['version_id'], 'run_id':original['id']}))
    run = repo.create_ingest_run(p,'doc',receipt['version_id'])
    repo.update_ingest_run(p,run['id'],run['version'],status='completed',active_stage='completed')
    item = dict(id='item',kind='entity',text='example',proposed_type='type')
    meta = dict(run_id=run['id'], discovery_candidates=[item],
        discovery_import=dict(source_version_id=receipt['version_id'],digest='abc'))
    doc = repo.put_record(p,dict(id='doc',kind='document',text='example',metadata=meta),
                          expected_version=receipt['version'])
    repo.create_assertion(p,dict(id='item',kind='entity', document_id='doc',
        document_version_id=receipt['version_id'],chunk_id='chunk',start_char=0,end_char=7,
        quote='example',payload=item))
    reads=PageReads(repo)
    assert [d['id'] for d in reads.discovery_inputs(p,document_id='doc')['documents']]==['doc']
    assert reads.discovery_candidate_ids(p,['item'],run_id=run['id'])=={'item'}
    assert not reads.discovery_candidate_ids(p,['item'],run_id=original['id'])
    assert not reads.discovery_candidate_ids(p,['item'],batch_id='unrelated')
    meta['discovery_import']['source_version_id']=other['version_id']
    repo.put_record(p,dict(id='doc',kind='document',text='example',metadata=meta),
                    expected_version=doc['version'])
    assert not reads.discovery_candidate_ids(p,['item'],run_id=run['id'])
