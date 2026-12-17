"""Import offline discovery on immutable source versions via the normal pending assertion writer."""
from concurrent.futures import FIRST_COMPLETED, wait
from collections import Counter
import hashlib
import time

from knowledge_service.core.time import utc_now
from knowledge_service.models import RecordWrite
from knowledge_service.repository.core import FormalWriteConflict
from knowledge_service.services.formal_writes import FormalFactWriter
from knowledge_service.utils.ingest_runs import merge_readiness


def rolling(pool, keys, worker, width):
    """Bound outstanding tasks without waiting for the slowest document in each group."""
    if width < 1:
        raise ValueError('width must be positive')
    keys = iter(keys)
    running = {}
    while True:
        while len(running) < width:
            try:
                key = next(keys)
            except StopIteration:
                break
            running[pool.submit(worker, key)] = key
        if not running:
            return
        done, _ = wait(running, return_when=FIRST_COMPLETED)
        for future in done:
            yield running.pop(future), future.result()


def prepare_candidates(data, doc, chunks):
    meta = doc['metadata']
    if (doc['project_id'] != data['project'] or doc['id'] != data['document_id']
            or doc['kind'] != 'document' or doc['version_id'] != data['document_version_id']
            or meta.get('status') != 'ready' or meta.get('extraction_mode') != 'documents'
            or meta.get('discovery_candidates') or meta.get('review_candidates')
            or meta.get('_deleted') or meta.get('_quarantined')
            or hashlib.sha256(doc['text'].encode()).hexdigest() != data['source_hash']):
        raise ValueError('stale_source')
    anchors = {c['id']:c for c in chunks if c['source_id'] == doc['id']}
    now = utc_now()
    candidates = [dict(x, created_at=now) for x in data['candidates']]
    indexed = {x['id']:x for x in candidates}
    if len(indexed) != len(candidates) or not all(indexed):
        raise ValueError('duplicate_id')
    pending = []
    for x in candidates:
        if (x['source_version_id'] != doc['version_id'] or x['source_hash'] != data['source_hash']
                or x['status'] != 'pending' or x['applicability'] != meta['applicability']):
            raise ValueError('origin_changed')
        if x['kind'] == 'exception':
            continue
        if x['kind'] not in ('entity','relation') or not x.get('proposed_type'):
            raise ValueError('unsupported_kind')
        a, b, quote = x['start_char'], x['end_char'], x['evidence']
        chunk = anchors.get(x['chunk_id'])
        if not chunk or not quote or type(a) is not int or type(b) is not int:
            raise ValueError('missing_evidence')
        lo,hi = (chunk['metadata'][key] for key in ('start_char','end_char'))
        if not (0 <= lo <= a < b <= hi <= len(doc['text']) and doc['text'][a:b] == quote
                and quote in chunk['text']):
            raise ValueError('wrong_quote')
        if x['kind']=='entity' and (not x.get('text') or x['text'] not in quote):
            raise ValueError('entity_mismatch')
        if x['kind']=='relation':
            for side in ('subject','object'):
                endpoint = indexed.get(x.get(side+'_id'),{})
                if endpoint.get('kind')!='entity' or endpoint.get('text') != x.get(side):
                    raise ValueError('endpoint_mismatch')
        pending.append(dict(id=x['id'], kind=x['kind'], document_id=doc['id'],
            document_version_id=doc['version_id'], source_hash=data['source_hash'],
            chunk_id=x['chunk_id'], start_char=a, end_char=b, quote=quote, payload=x, actor='extractor'))
    return candidates,pending


def import_with_retry(repo, project, data, digest, *, sleep=time.sleep):
    """Restart the whole transaction after a lock timeout or stale snapshot."""
    for delay in (2, 5, 15, 30, None):
        try:
            return import_result(repo, project, data, digest)
        except FormalWriteConflict:
            if delay is None:
                raise
            sleep(delay)


def import_result(repo, project, data, digest, *, preview=False):
    if data['project'] != project or not digest:
        raise ValueError('wrong_project')
    doc_id = data['document_id']
    doc = repo.get_record(project,doc_id)
    meta = doc['metadata']
    if (meta.get('discovery_import') or {}).get('digest') == digest:
        ids = [x['id'] for x in data['candidates'] if x['kind']!='exception']
        rows = repo.get_assertions(project,ids) if ids else {}
        if set(ids)!=set(rows) or any(x['document_id']!=doc_id or
                x['document_version_id']!=data['document_version_id'] for x in rows.values()):
            raise ValueError('receipt_mismatch')
        return dict(status='existing', count=len(rows), run=meta.get('run_id'))
    chunks = repo.document_chunks(project,doc_id)
    candidates, pending = prepare_candidates(data,doc,chunks)
    if not pending:
        return dict(status='no_facts', count=0)
    version = doc['version']
    source = doc['version_id']
    ready = merge_readiness(meta['readiness'],dict(candidate_ready=True,graph_ready=False))
    document = {k:v for k,v in doc.items() if k in RecordWrite.model_fields}
    document['metadata'] = {**meta,'extraction_mode':'discovery','readiness':ready,
        'discovery_candidates':candidates,'extracted_at':utc_now(),
        'llm':{'model':'dsv4','profile_id':data['profile_id']},
        'discovery_import':dict(digest=digest,ontology_id=data['ontology'],source_version_id=source)}
    with repo._formal_write_transaction(project):
        current = repo.get_record(project,doc_id)
        if current['version_id'] != source:
            raise ValueError('concurrent_document_edit')
        snapshot = repo._document_completion_snapshot(project,document,[],pending)
        if not snapshot or snapshot['assertions']:
            raise ValueError('candidate_conflict')
        if not preview:
            run = repo.create_ingest_run(project,doc_id,source)
            document['metadata']['run_id'] = run['id']
        policy = dict(records=[],completion=(document,version),pending_assertions=pending)
        plan = FormalFactWriter(repo).prepare('extract',project,[],{doc_id:version},policy,snapshot=snapshot)
        if Counter(a['kind'] for a in plan['actions']) != dict(record_put=1,assertion_create=len(pending)):
            raise ValueError('unexpected_write')
        if preview:
            return dict(status='preview',count=len(pending))
        repo.execute_formal_write(plan)
        repo.update_ingest_run(project,run['id'],run['version'],status='completed',active_stage='completed',
            readiness_patch={k:v for k,v in ready.items() if k!='search_ready'},
            counts_patch=dict(chunks_total=len(chunks),chunks_succeeded=len(chunks),assertions_pending=len(pending)))
        saved = repo.get_assertions(project,[x['id'] for x in pending])
        if (len(saved)!=len(pending) or any(x['status']!='pending' or x['document_version_id']!=source
                for x in saved.values()) or repo.get_record(project,doc_id)['metadata']['run_id']!=run['id']):
            raise ValueError('write_verification_failed')
    return dict(status='imported',count=len(pending),run=run['id'])
