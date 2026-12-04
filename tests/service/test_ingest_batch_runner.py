import time
from hashlib import sha256

import pytest
from knowledge_service.api import create_app
from knowledge_service.services.document_ingest_runner import DocumentIngestRunner
from knowledge_service.services.ingest_batch_runner import IngestBatchRunner
from knowledge_service.models import IngestBatchSettings


class WorkerExited(BaseException):
    pass


@pytest.fixture
def leased_upload(tmp_path):
    from knowledge_service.integrations.embeddings import HashingEncoder
    from knowledge_service.integrations.source_object_store import SourceObjectStore
    from knowledge_service.repository import Repository
    from knowledge_service.services.service import KnowledgeService
    from knowledge_service.services.source_documents import SourceDocumentService

    repo = Repository(tmp_path / 'source-publication.sqlite')
    sources = SourceDocumentService(repo, SourceObjectStore(tmp_path / 'objects'))
    store = repo.ingest_batches
    runner = DocumentIngestRunner(KnowledgeService(repo, HashingEncoder()), store, repo.ingest_checkpoints, sources)
    project_id = repo.create_project('source publication')['id']
    settings = IngestBatchSettings(extraction_mode='documents', chunk_size=100, chunk_overlap=0).model_dump()
    batch = store.create_batch(project_id, settings)
    body = b'The original document remains available.'
    obj = sources.store.register_object(sources.object_store.put(body, 'text/markdown'))
    store.add_item(project_id, batch['id'], 'source.md', None, sha256(body).hexdigest(), 'one',
                   100, 1000, upload_object_id=obj['id'])
    store.transition(project_id, batch['id'], 'start')
    item = store.claim(batch['id'], 'original-worker', 120)
    try:
        yield repo, sources, runner, item, settings, body
    finally:
        repo.close()


def _source_versions(repo, item):
    with repo.independent_read_view() as reader:
        return [row['id'] for row in reader._db.execute('''SELECT id FROM source_document_versions
            WHERE project_id=? AND document_id=? ORDER BY version''', (item['project_id'], item['document_id']))]


def test_original_publication_rolls_back_when_its_item_binding_is_interrupted(leased_upload, monkeypatch):
    repo, sources, runner, item, settings, body = leased_upload
    store = repo.ingest_batches
    original_update = store.update_progress

    def interrupt_binding(item_id, owner, token, **fields):
        original_update(item_id, owner, token, **fields)
        if fields.get('source_version_id'):
            raise WorkerExited

    with monkeypatch.context() as interrupted:
        interrupted.setattr(store, 'update_progress', interrupt_binding)
        with pytest.raises(WorkerExited):
            runner.run(item, settings, 'original-worker')

    assert _source_versions(repo, item) == []
    assert store.list_items(item['project_id'], item['batch_id'])['items'][0]['source_version_id'] is None

    store.interrupt_owner('original-worker')
    resumed = store.claim(item['batch_id'], 'resumed-worker', 120)
    result = runner.run(resumed, settings, 'resumed-worker')
    source_id = result['document']['metadata']['source_document_version_id']
    assert _source_versions(repo, item) == [source_id]
    assert store.list_items(item['project_id'], item['batch_id'])['items'][0]['source_version_id'] == source_id
    assert sources.source(item['project_id'], source_id)['data'] == body


def test_batch_parsing_reuses_the_registered_upload_object(leased_upload, monkeypatch):
    repo, sources, runner, item, settings, body = leased_upload

    def unexpected_write(*args, **kwargs):
        pytest.fail('The batch upload already durably stored these original bytes')

    monkeypatch.setattr(sources.object_store, 'put', unexpected_write)
    result = runner.run(item, settings, 'original-worker')
    source_id = result['document']['metadata']['source_document_version_id']
    assert _source_versions(repo, item) == [source_id]
    assert sources.source(item['project_id'], source_id)['data'] == body


def test_unchanged_batch_text_uses_one_processing_revision(leased_upload, monkeypatch):
    from knowledge_service.services import source_ingest

    repo, sources, runner, item, settings, body = leased_upload
    original_prepare = source_ingest.prepare_source_ingest

    def check_readable_while_processing(*args, **kwargs):
        document = repo.get_record(item['project_id'], item['document_id'])
        assert document['metadata']['status'] == 'processing'
        assert sources.source(item['project_id'], document['metadata']['source_document_version_id'])['data'] == body
        return original_prepare(*args, **kwargs)

    monkeypatch.setattr(source_ingest, 'prepare_source_ingest', check_readable_while_processing)
    result = runner.run(item, settings, 'original-worker')
    history = repo.history(item['project_id'], item['document_id'])
    assert [revision['metadata']['status'] for revision in history] == ['processing', 'ready']
    processing, ready = history
    assert processing['text'] == ready['text'] == body.decode()
    assert ready['recorded_at'] == result['records'][0]['recorded_at']
    assert repo.get_record_version(item['project_id'], result['records'][0]['metadata']['source_version_id']) == processing


def test_batch_recovers_formal_publication_after_worker_exits_before_task_completion(leased_upload, monkeypatch):
    repo, sources, runner, item, settings, _ = leased_upload
    store = repo.ingest_batches

    def exit_after_publication(project_id):
        raise WorkerExited

    with monkeypatch.context() as interrupted:
        interrupted.setattr(runner.service, '_drain_projections', exit_after_publication)
        with pytest.raises(WorkerExited):
            runner.run(item, settings, 'original-worker')

    project_id, document_id = item['project_id'], item['document_id']
    document = repo.get_record(project_id, document_id)
    assert document['metadata']['status'] == 'ready'
    chunk = repo.get_record(project_id, f'{document_id}:chunk:0')
    history = repo.history(project_id, document_id)
    assert store.list_items(project_id, item['batch_id'])['items'][0]['status'] == 'running'

    with repo.unit_of_work():
        repo._db.execute("UPDATE ingest_batch_items SET lease_until=clock_timestamp()-interval '1 second' WHERE id=?",
                         (item['id'],))
    assert store.recover_expired() == 1
    resumed = store.claim(item['batch_id'], 'resumed-worker', 120)

    def unavailable_original(*args, **kwargs):
        raise FileNotFoundError('original storage is currently unavailable')

    monkeypatch.setattr(sources, 'get', unavailable_original)
    with pytest.raises(ValueError, match='stale ingest lease'):
        runner.run(item, settings, 'original-worker')
    replay = runner.run(resumed, settings, 'resumed-worker')
    assert replay['replayed']
    assert replay['document']['version_id'] == document['version_id']
    assert [record['version_id'] for record in replay['records']] == [chunk['version_id']]
    assert replay['run_id'] == document['metadata']['run_id']
    assert store.finish(resumed['id'], 'resumed-worker', resumed['lease_token'], 'succeeded', result=replay)
    assert repo.history(project_id, document_id) == history
    assert len(repo.history(project_id, chunk['id'])) == 1
    assert _source_versions(repo, item) == [document['metadata']['source_document_version_id']]


def test_publication_receipt_rolls_back_with_its_formal_outputs(leased_upload, monkeypatch):
    repo, _, runner, item, settings, _ = leased_upload
    store_output = repo.store_ingest_stage_output

    def exit_inside_commit(*args, **kwargs):
        store_output(*args, **kwargs)
        raise WorkerExited

    with monkeypatch.context() as interrupted:
        interrupted.setattr(repo, 'store_ingest_stage_output', exit_inside_commit)
        with pytest.raises(WorkerExited):
            runner.run(item, settings, 'original-worker')

    project_id, document_id = item['project_id'], item['document_id']
    history = repo.history(project_id, document_id)
    assert [revision['metadata']['status'] for revision in history] == ['processing']
    assert repo.history(project_id, f'{document_id}:chunk:0') == []
    with repo.independent_read_view() as reader:
        output = reader._db.execute('SELECT 1 FROM ingest_stage_outputs WHERE project_id=?', (project_id,)).fetchone()
    assert output is None


def test_batch_replays_legacy_ready_receipt_for_the_same_generation(leased_upload):
    repo, _, runner, item, settings, _ = leased_upload
    source = runner._parse_source(item)
    project_id, document_id = item['project_id'], item['document_id']
    ready = repo.put_record(project_id, {'id': document_id, 'kind': 'document', 'text': source['source_text'],
        'metadata': {'status': 'ready', 'source_document_version_id': source['id']}})
    repo.ingest_batches.interrupt_owner('original-worker')
    resumed = repo.ingest_batches.claim(item['batch_id'], 'resumed-worker', 120)

    replay = runner.run(resumed, settings, 'resumed-worker')

    assert replay == {'document': ready, 'records': [], 'replayed': True}
    assert repo.history(project_id, document_id) == [ready]
    assert _source_versions(repo, item) == [source['id']]


def test_real_documents_batch_provenance_and_lifecycle(tmp_path,monkeypatch):
    from knowledge_service.integrations.source_object_store import SourceObjectStore
    from knowledge_service.services.source_documents import SourceDocumentService
    from knowledge_service.repository.ingest_batch_store import IngestBatchStore
    from knowledge_service.repository.checkpoint_store import CheckpointStore
    from knowledge_service.integrations.embeddings import HashingEncoder
    app=create_app(tmp_path/'runner.sqlite',encoder=HashingEncoder())
    service=app.state.service
    sources=SourceDocumentService(service.repository,SourceObjectStore(tmp_path/'objects'))
    store=IngestBatchStore(service.repository)
    project=service.data.create_project('documents',{'ontology_mode':'documents'})['id']
    batch=store.create_batch(project,IngestBatchSettings(extraction_mode='documents',chunk_size=100,chunk_overlap=20).model_dump())
    original_text='a'*70+'\n\n'+'b'*70
    item=store.add_item(project,batch['id'],'a.md',original_text.encode(),'hash','key',1000,1000)
    store.transition(project,batch['id'],'start')
    runner=IngestBatchRunner(service,store,CheckpointStore(service.repository),sources,document_limit=2,llm_limit=1)
    errors=[]
    original_run=runner.document_runner.run
    def observed(*args,**kwargs):
        try:return original_run(*args,**kwargs)
        except Exception:
            import traceback
            errors.append(traceback.format_exc())
            raise
    runner.document_runner.run=observed
    runner.run_once()
    for _ in range(100):
        row=store.list_items(project,batch['id'])['items'][0]
        if row['status'] in ('succeeded','failed'):break
        time.sleep(.05)
    runner.close()
    assert row['status']=='succeeded','\n'.join(errors)
    doc=row['result']['document']
    assert doc['metadata']['source_document_version_id']
    chunks=[r for r in row['result']['records'] if r['kind']=='chunk']
    assert doc['text']==original_text
    assert [chunk['metadata']['start_char'] for chunk in chunks]==[0,80]
    assert chunks[0]['text'][-20:]==chunks[1]['text'][:20]
    assert sources.locate(project,doc['metadata']['source_document_version_id'],chunks[0]['version_id'])['status']=='available'


def test_real_thirty_chunk_checkpoint_resume_only_remaining(tmp_path,monkeypatch):
    from collections import Counter
    from knowledge_service.repository import Repository
    from knowledge_service.services.service import KnowledgeService
    from knowledge_service.integrations.embeddings import HashingEncoder
    from knowledge_service.integrations.source_object_store import SourceObjectStore
    from knowledge_service.services.source_documents import SourceDocumentService
    from knowledge_service.services.ontology import Ontology
    from knowledge_service.integrations.semantica_adapter import SemanticaExtractor
    from pathlib import Path
    repo=Repository(tmp_path/'resume.sqlite')
    project=repo.create_project('resume')['id']
    ttl=Path('knowledge_service/resources/default_ontology.ttl').read_text(encoding='utf-8')
    repo.bootstrap_ontology(project,ttl,Ontology(ttl).summary(),{'actor':'test'})
    service=KnowledgeService(repo,HashingEncoder())
    sources=SourceDocumentService(repo,SourceObjectStore(tmp_path/'objects'))
    calls=Counter()
    def extract(self,text,ontology):
        index=int(text.split()[0][1:-1]);calls[index]+=1
        if index==27 and calls[index]==1:raise RuntimeError('model_not_found')
        return []
    monkeypatch.setattr(SemanticaExtractor,'extract',extract)
    settings=IngestBatchSettings(extraction_mode='ontology',chunk_size=200,chunk_overlap=0,chunk_strategy='structural',resolve_entities=False).model_dump()
    batch=repo.ingest_batches.create_batch(project,settings)
    text='\n\n'.join(f'第{i}条 '+'rule '*24 for i in range(30))
    item=repo.ingest_batches.add_item(project,batch['id'],'rules.md',text.encode(),'hash','key',1000,100000)
    repo.ingest_batches.transition(project,batch['id'],'start')
    runner=IngestBatchRunner(service,repo.ingest_batches,repo.ingest_checkpoints,sources)
    runner.run_once()
    for _ in range(200):
        row=repo.ingest_batches.list_items(project,batch['id'])['items'][0]
        if row['status']=='failed':break
        time.sleep(.05)
    assert row['status']=='failed',row
    assert len(repo.ingest_checkpoints.list_for_document(item['document_id'],None))==27
    repo.ingest_batches.retry(project,batch['id'],item['id'])
    runner.run_once()
    for _ in range(200):
        row=repo.ingest_batches.list_items(project,batch['id'])['items'][0]
        if row['status']=='succeeded':break
        time.sleep(.05)
    runner.close()
    assert row['status']=='succeeded',row
    assert all(calls[i]==1 for i in range(27)) and calls[27]==2 and calls[28]==calls[29]==1
    assert len(repo.current_records(project,kinds=['document']))==1
    assert len(repo.current_records(project,kinds=['chunk']))==30


def test_paused_inflight_output_is_saved_and_reused(tmp_path):
    from knowledge_service.repository import Repository
    from knowledge_service.services.document_ingest_runner import DocumentCheckpointContext
    repo=Repository(tmp_path/'pause.sqlite');store=repo.ingest_batches
    project=repo.create_project('pause')['id'];batch=store.create_batch(project,{})
    row=store.add_item(project,batch['id'],'a.md',b'text','hash','key',1000,10000)
    store.transition(project,batch['id'],'start');item=store.claim(batch['id'],'worker',60)
    context=DocumentCheckpointContext(store,repo.ingest_checkpoints,item,'worker',None,[{'text':'text'}])
    calls=[]
    def extract():
        calls.append('call');store.transition(project,batch['id'],'pause')
        return {'records':[],'review_candidates':[],'diagnostics':{}}
    context.execute(0,'fingerprint',extract)
    assert repo.ingest_checkpoints.get(row['document_id'],0,'fingerprint')
    store.transition(project,batch['id'],'resume')
    assert store.claim(batch['id'],'next',60) is None
    store.release_paused(item['id'],'worker',item['lease_token'])
    new=store.claim(batch['id'],'next',60)
    resumed=DocumentCheckpointContext(store,repo.ingest_checkpoints,new,'next',None,[{'text':'text'}])
    resumed.execute(0,'fingerprint',extract)
    assert calls==['call']


def test_changed_configuration_requires_explicit_restart(tmp_path):
    import pytest
    from knowledge_service.repository import Repository
    from knowledge_service.services.document_ingest_runner import DocumentCheckpointContext
    repo=Repository(tmp_path/'incompatible.sqlite');store=repo.ingest_batches
    project=repo.create_project('config')['id'];batch=store.create_batch(project,{})
    row=store.add_item(project,batch['id'],'a.md',b'text','hash','key',1000,10000)
    store.transition(project,batch['id'],'start');item=store.claim(batch['id'],'worker',60)
    context=DocumentCheckpointContext(store,repo.ingest_checkpoints,item,'worker',None,[{'text':'text'}])
    output={'records':[],'review_candidates':[],'diagnostics':{}}
    context.execute(0,'old',lambda:output)
    with pytest.raises(ValueError) as error:context.execute(0,'new',lambda:(_ for _ in ()).throw(AssertionError('LLM must not run')))
    assert error.value.code=='checkpoint_incompatible'
    store.finish(item['id'],'worker',item['lease_token'],'failed')
    store.retry(project,batch['id'],item['id'],'restart_document')
    restarted=store.claim(batch['id'],'worker2',60)
    assert restarted['document_generation']==1
    assert repo.ingest_checkpoints.get(row['document_id'],0,'old')
    context=DocumentCheckpointContext(store,repo.ingest_checkpoints,restarted,'worker2',None,[{'text':'text'}])
    context.execute(0,'new',lambda:output)


def test_failed_only_never_executes_unstarted_chunks(tmp_path):
    import pytest
    from knowledge_service.repository import Repository
    from knowledge_service.services.document_ingest_runner import DocumentCheckpointContext
    repo=Repository(tmp_path/'failed-only.sqlite');store=repo.ingest_batches
    project=repo.create_project('failed-only')['id'];batch=store.create_batch(project,{})
    row=store.add_item(project,batch['id'],'a.md',b'text','hash','key',1000,10000)
    store.transition(project,batch['id'],'start');item=store.claim(batch['id'],'worker',60)
    store.finish(item['id'],'worker',item['lease_token'],'failed',failed_chunk_ordinal=1)
    store.retry(project,batch['id'],item['id'],'retry_failed_chunks');item=store.claim(batch['id'],'worker',60)
    context=DocumentCheckpointContext(store,repo.ingest_checkpoints,item,'worker',None,[{'text':'a'},{'text':'b'},{'text':'c'}])
    output={'records':[],'review_candidates':[],'diagnostics':{}}
    repo.ingest_checkpoints.put(row['document_id'],0,'fp',output)
    calls=[]
    context.execute(0,'fp',lambda:calls.append(0))
    context.execute(1,'fp',lambda:(calls.append(1) or output))
    with pytest.raises(ValueError) as error:context.execute(2,'fp',lambda:calls.append(2))
    assert error.value.code=='checkpoint_pending' and calls==[1]


def test_shutdown_fences_provider_return_without_waiting_forever(tmp_path,monkeypatch):
    import threading
    from concurrent.futures import wait
    from knowledge_service.repository import Repository
    from knowledge_service.services.service import KnowledgeService
    from knowledge_service.integrations.embeddings import HashingEncoder
    from knowledge_service.services.document_ingest_runner import DocumentCheckpointContext
    repo=Repository(tmp_path/'shutdown.sqlite');store=repo.ingest_batches
    project=repo.create_project('shutdown')['id'];batch=store.create_batch(project,{})
    item=store.add_item(project,batch['id'],'a.md',b'text','hash','key',1000,10000)
    store.transition(project,batch['id'],'start')
    service=KnowledgeService(repo,HashingEncoder())
    runner=IngestBatchRunner(service,store,repo.ingest_checkpoints,None)
    started=threading.Event();release=threading.Event()
    def process(row,settings,owner):
        context=DocumentCheckpointContext(store,repo.ingest_checkpoints,row,owner,None,[{'text':'text'}],runner.stop)
        def provider():
            started.set();release.wait(3)
            return {'records':[],'review_candidates':[],'diagnostics':{}}
        context.execute(0,'fp',provider)
        return {}
    runner.document_runner.run=process
    monkeypatch.setenv('KNOWLEDGE_INGEST_SHUTDOWN_SECONDS','.1')
    runner.run_once();assert started.wait(3)
    started_at=time.monotonic();runner.close()
    assert time.monotonic()-started_at<1
    assert store.list_items(project,batch['id'])['items'][0]['status']=='interrupted'
    assert repo.ingest_checkpoints.get(item['document_id'],0,'fp') is None
    repo.close();release.set()
    assert not wait([future for future,row in runner.active.values()],timeout=3).not_done


def test_cancel_during_publication_rolls_back_chunks_mappings_and_review(tmp_path,monkeypatch):
    from knowledge_service.repository import Repository
    from knowledge_service.services.service import KnowledgeService
    from knowledge_service.integrations.embeddings import HashingEncoder
    from knowledge_service.integrations.source_object_store import SourceObjectStore
    from knowledge_service.services.source_documents import SourceDocumentService
    repo=Repository(tmp_path/'shacl-fence.sqlite');store=repo.ingest_batches
    project=repo.create_project('fence')['id']
    settings=IngestBatchSettings(extraction_mode='documents').model_dump()
    batch=store.create_batch(project,settings)
    item=store.add_item(project,batch['id'],'a.md',b'Fixed evidence','hash','key',1000,10000)
    store.transition(project,batch['id'],'start')
    service=KnowledgeService(repo,HashingEncoder());sources=SourceDocumentService(repo,SourceObjectStore(tmp_path/'objects'))
    runner=IngestBatchRunner(service,store,repo.ingest_checkpoints,sources)
    original=service.write;attempted=[]
    def write(*args,**kwargs):
        result=original(*args,**kwargs)
        if kwargs.get('completion'):
            attempted.append(repo.get_record(project,item['document_id'])['version'])
            kwargs['shacl_review_out'].append({'record_id':'synthetic','constraint':'test','message':'test'})
            store.transition(project,batch['id'],'cancel')
        return result
    monkeypatch.setattr(service,'write',write)
    runner.run_once()
    future=next(iter(runner.active.values()))[0];future.result(timeout=10)
    assert attempted
    document=repo.get_record(project,item['document_id'])
    assert document['metadata']['status']!='ready'
    assert not document['metadata'].get('review_candidates')
    assert repo.document_chunks(project,item['document_id'])==[]
    spans=repo._db.execute('SELECT count(*) AS n FROM chunk_source_spans WHERE project_id=?',(project,)).fetchone()
    assert spans['n']==0
    runner.close()


def test_closed_repository_stops_dispatcher_and_fences_late_worker(tmp_path,monkeypatch,caplog):
    import threading
    from concurrent.futures import wait
    from knowledge_service.repository import Repository
    from knowledge_service.services.service import KnowledgeService
    from knowledge_service.integrations.embeddings import HashingEncoder
    repo=Repository(tmp_path/'closed-runner.sqlite');store=repo.ingest_batches
    project=repo.create_project('closed')['id']
    batch=store.create_batch(project,IngestBatchSettings(extraction_mode='documents').model_dump())
    store.add_item(project,batch['id'],'a.md',b'text','hash','key',1000,10000)
    store.transition(project,batch['id'],'start')
    runner=IngestBatchRunner(KnowledgeService(repo,HashingEncoder()),store,repo.ingest_checkpoints,None)
    entered=threading.Event();release=threading.Event()
    def provider(*args):entered.set();release.wait(5);return {}
    runner.document_runner.run=provider
    runner.start();assert entered.wait(3)
    repo.close()
    def forbidden(*args,**kwargs):raise AssertionError('database operation after close')
    for name in ('heartbeat','recover_expired','running_batches','finish','interrupt_owner','release_paused','lease_valid'):
        monkeypatch.setattr(store,name,forbidden)
    runner.thread.join(timeout=3)
    assert not runner.thread.is_alive()
    assert runner.stop.is_set()
    runner.run_once()
    release.set()
    pending=[future for future,item in runner.active.values()]
    assert not wait(pending,timeout=3).not_done
    assert all(future.exception() is None for future in pending)
    runner.close()
    assert 'Batch dispatcher failed' not in caplog.text
    import pytest
    with pytest.raises(RuntimeError):runner.pool.submit(lambda:None)
