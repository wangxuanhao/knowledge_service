"""Recover source-backed relations for the frozen v36 isolated-entity set."""
import collections
import gzip
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing

from scripts import history_isolated as iso
from scripts import run_history_review as review
from scripts.history_review import exclusive, read, save
from scripts.history_semantic import compatible_scope

ROOT = review.folder / 'isolated36'
PROJECT = review.p
WORKERS = 8
MANIFEST = '321ee4590f3a3c374b50848160df971e2a0e553ede8175952508236a5d740d66'


def sources():
    blob=(review.folder/'isolated36-source.json.gz').read_bytes()
    if hashlib.sha256(blob).hexdigest()!=MANIFEST:
        raise ValueError('补抽取来源清单变更')
    data=json.loads(gzip.decompress(blob))
    if data['project']!=PROJECT or data['release'] not in review.lineage:
        raise ValueError('补抽取项目或正式版本变化')
    return data['sources']


def extract(cfg, doc, group):
    start,end,rows,targets=group
    data=dict(title=doc['metadata']['title'],text=doc['text'][start:end],
              targets=[i for i,r in enumerate(rows,1) if r['id'] in targets],
              entities=[[i,r['payload']['text'],r['payload']['proposed_type'],r['start_char']-start]
                        for i,r in enumerate(rows,1)])
    request={**review.h.review['completion_options'](cfg.model), 'model':cfg.model,
             'stream':True,'temperature':0,'max_tokens':min(cfg.max_tokens,4600),
             'response_format':{'type':'json_object'},
             'messages':[dict(role='system',content=iso.PROMPT),dict(role='user',content=json.dumps(data,ensure_ascii=False))]}
    raw,_,_=review.h.review['stream_model'](cfg,json.dumps(request,ensure_ascii=False).encode())
    if not isinstance(raw,dict) or not isinstance(raw.get('edges'),list):
        raise ValueError('回复缺少关系清单')
    return raw['edges']


def prepare(r, source):
    did,version,current,anchors,_=source
    doc=r.get_record_version(PROJECT,version)
    live=r.get_record(PROJECT,did)
    md,now=doc['metadata'],live['metadata']
    if (live['version_id']!=current or doc['id']!=did or live['text']!=doc['text']
            or not md.get('title') or md['title']!=now.get('title') or now.get('_deleted')
            or not now.get('run_id') or not md.get('batch_id')
            or any(doc.get(k)!=live.get(k) for k in ('valid_from','valid_until'))
            or not compatible_scope(md.get('applicability'),now.get('applicability'),
                                    corrected=bool(now.get('scope_correction')))):
        return None
    claims=[z for z in r.list_assertions(PROJECT,document_id=did) if z['document_version_id']==version]
    existing={(z['payload'].get('subject_id'),z['payload'].get('object_id'),z['payload'].get('proposed_type'))
              for z in claims if z['kind']=='relation'}
    sha=hashlib.sha256(doc['text'].encode()).hexdigest()
    rows=[a for a in claims if a['kind']=='entity' and a['status'] in ('accepted','pending')
          and a['source_hash']==sha and a['quote'] and a['payload'].get('text') and a['payload'].get('proposed_type')
          and a['payload']['text'] in a['quote'] and type(a['start_char']) is int and type(a['end_char']) is int
          and 0<=a['start_char']<a['end_char']<=len(doc['text'])
          and doc['text'][a['start_char']:a['end_char']]==a['quote']]
    keys=[e for _,e in anchors]
    connections=r._db.execute("""SELECT read_subject_id AS a,read_object_id AS b FROM record_versions
        WHERE project_id=? AND superseded_at IS NULL AND read_kind='relation' AND read_visible
        AND NOT read_quarantined AND (read_subject_id=ANY(?::text[]) OR read_object_id=ANY(?::text[]))""",
        (PROJECT,keys,keys))
    targets=iso.target_ids(rows,anchors,{e for z in connections for e in (z['a'],z['b'])})
    return doc, list(iso.windows(rows,targets,len(doc['text']))), existing, now['run_id']


def execute(source, cfg):
    did,version,current,anchors,_=source
    path=ROOT/'done'/(version+'.json')
    if path.exists():
        return json.loads(read(path))
    with closing(review.h.repo()) as repo:
        prepared=prepare(repo,source)
        stats=dict(version=version,mentions=len(anchors),requests=0,candidates=0,linked_targets=0)
        if prepared is None:
            stats['hold']='source_changed'
        else:
            doc,groups,existing,run=prepared
            if not groups:
                stats['hold']='no_current_target'
            for group in groups:
                if (ROOT/'pause').exists():
                    raise InterruptedError()
                start,end,rows,targets=group
                ids=[z['id'] for z in rows]
                key=review.digest([iso.PROMPT,version,current,start,end,ids,sorted(targets),cfg.profile_id])
                receipt=ROOT/'windows'/(key+'.json')
                if receipt.exists():
                    saved=json.loads(read(receipt))
                else:
                    edges=extract(cfg,doc,group) if len(rows)>1 else []
                    items=iso.candidates(doc,rows,targets,start,end,edges,existing)
                    linked=set()
                    if items:
                        with repo._project_write_transaction(PROJECT):
                            latest=repo.get_record(PROJECT,did)
                            if latest['version_id']!=current or latest['metadata'].get('run_id')!=run:
                                raise ValueError('source_changed')
                            claims=repo.get_assertions(PROJECT,ids)
                            for item in items:
                                payload=item['payload']
                                payload['metadata'].update(review_current=current,run_id=run,profile_id=cfg.profile_id)
                                ends=[payload[k] for k in ('subject_id','object_id')]
                                if any(claims[e]['status'] not in ('accepted','pending') or
                                       claims[e]['document_version_id']!=version for e in ends):
                                    raise ValueError('endpoint_changed')
                                if not any(e in targets and claims[e]['status']=='accepted'
                                           and claims[e]['canonical_record_id']==dict(anchors)[e] for e in ends):
                                    raise ValueError('target_changed')
                                repo._create_assertion(PROJECT,item)
                                linked.update(targets.intersection(ends))
                    saved=dict(requests=int(len(rows)>1),candidates=len(items),linked_targets=len(linked))
                    save(receipt,saved)
                for k in saved:
                    stats[k]+=saved[k]
            if len(groups)==1 and len(groups[0][2])<2:
                stats['hold']='no_peer'
        save(path,stats)
        return stats


def run():
    work=sources()
    with (exclusive(ROOT/'worker'), exclusive(review.folder/'shared-extra-eight'),
          closing(review.h.repo()) as repo, ThreadPoolExecutor(max_workers=WORKERS) as pool):
        totals=collections.Counter()
        profiles=review.h.review['ModelProfiles'](repo)
        waiting=[]
        for source in work:
            path=ROOT/'done'/(source[1]+'.json')
            if path.exists():
                update(totals,json.loads(read(path)))
            else:
                waiting.append(source)
        print('source documents',len(work),'remaining',len(waiting),'workers',WORKERS,flush=True)
        failures=0
        while waiting and not (ROOT/'pause').exists():
            cfg=review.config(profiles)
            if cfg.extraction_concurrency<16:
                raise RuntimeError('内网模型总额度已调低')
            retry=[]
            for i in range(0,len(waiting),WORKERS*2):
                if (ROOT/'pause').exists():
                    return
                cfg=review.config(profiles)
                if cfg.extraction_concurrency<16:
                    raise RuntimeError('内网模型总额度已调低')
                tasks={pool.submit(execute,source,cfg):source for source in waiting[i:i+WORKERS*2]}
                for future in as_completed(tasks):
                    try:
                        result=future.result()
                    except Exception as exc:
                        retry.append(tasks[future])
                        print('retry',tasks[future][1],type(exc).__name__,str(exc)[:90] if isinstance(exc,(KeyError,ValueError,TypeError,AttributeError)) else '',flush=True)
                    else:
                        update(totals,result)
                        save(ROOT/'progress.json',dict(totals,total=len(work),updated=time.time(),workers=WORKERS))
                        print('progress',dict(totals),flush=True)
                if len(retry)>=WORKERS*2 and len(retry)==i+len(tasks):
                    retry.extend(waiting[i+len(tasks):])
                    break
            failures=failures+1 if len(retry)==len(waiting) else 0
            waiting=retry
            if waiting and not (ROOT/'pause').exists():
                time.sleep(min(300,15*2**min(failures,5)))
        print('remaining',len(waiting),flush=True)


def update(totals,result):
    totals['documents']+=1
    for k in ('requests','mentions','candidates','linked_targets'):
        totals[k]+=result[k]
    if result.get('hold'):
        totals[result['hold']]+=1


if __name__=='__main__':
    run()
