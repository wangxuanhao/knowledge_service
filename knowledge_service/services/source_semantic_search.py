"""Bounded semantic source recall using qualified chunks and PG parent summaries."""
# 先用符合资格的资料切片进行有限召回，再从 PostgreSQL 补齐父资料摘要。
import base64
import hashlib
import json
from math import isfinite

from ..domain.search_match import explain_match
from ..repository.page_reads import PageReads
from ..repository.scoped_reads import _snapshot_read
from ..utils.filters import encode_filter_json
from .directory_ranking import DirectoryRanking
from .project_embeddings import encoder_for
from .retrieval import RetrievalEngine


class SourceSemanticSearch:
    def __init__(self, service):
        self.repo=service.repository
        self.service=service
        self.milvus=getattr(service,'milvus_store',None)

    @_snapshot_read
    def search(self, project, scope, query, *, limit=50, cursor=None, state='all', _identity=None, retrieval_mode='semantic'):
        if retrieval_mode not in {'semantic','hybrid'}:
            raise ValueError('资料召回模式必须是 semantic 或 hybrid')
        if type(limit) is not int or not 1<=limit<=200:
            raise ValueError('资料目录分页上限必须在 1 到 200 之间')
        scope=dict(scope or {})
        PageReads._state_scope(scope,state)
        self.repo.get_project(project)
        if scope.get('known_at') is not None:
            raise ValueError('历史时间视图不支持语义检索')
        counts={'all':0,'ready':0,'processing':0,'failed':0}
        if scope.get('kinds') is not None and 'document' not in scope['kinds']:
            if cursor is not None:
                raise ValueError('资料检索游标已失效，请重新搜索')
            return {'documents':[],'total':0,'counts':counts,'next_cursor':None,
                'search_mode':retrieval_mode,'result_limit':100,'matched_chunk_count':0,
                'total_is_exact':False,'complete':True}
        engine=RetrievalEngine(self.repo,encoder_for(self.service,project),self.milvus)
        # 先确定原始资料资格，再在其切片内检索。切片命中后回到父资料汇总，最终列表展示资料以及最相关的命中位置。
        chunk_scope={key:scope[key] for key in ('valid_at','known_at','applicability','include_unknown') if key in scope}
        chunk_scope.update(filters=None,_source_document_scope=scope)
        from ..domain.retrieval_policy import retrieval_policy
        chunk_scope.update(retrieval_policy(scope))
        token_version, offset, cursor_fingerprint = _cursor(cursor)
        ranking = None
        if (retrieval_mode == 'hybrid' and chunk_scope['hybrid_strategy'] == 'keyword_rerank'
                and token_version == 2 and _identity is None):
            ranking = DirectoryRanking(cursor_fingerprint)
            engine.directory_ranking = ranking
        # Even an empty recalled set must surface unavailable index/model errors.
        result=engine.search(project,query,retrieval_mode=retrieval_mode,scope=chunk_scope,
            content_channels=['chunk'],k=100)
        chunks=result['hits']
        best={}
        for chunk in chunks:
            source=chunk.get('source_id')
            score=float(chunk.get('score') or 0)
            if not isfinite(score):
                raise RuntimeError('Milvus 返回无效的排名分数')
            previous=best.get(source)
            if source and (previous is None or (-score,chunk['id'],chunk['version_id'])<
                    (-float(previous['score']),previous['id'],previous['version_id'])):
                best[source]=chunk
        reads=PageReads(self.repo)
        docs=reads.source_summaries(project,scope,list(best),headers_only=True)
        complete=result.get('complete',False) and len(docs)==len(best)
        docs.sort(key=lambda doc:(-float(best[doc['id']]['score']),doc['id']))
        for doc in docs:
            counts[doc['state']]+=1
            counts['all']+=1
        selected=[doc for doc in docs if state=='all' or doc['state']==state]
        if cursor is not None and offset >= len(selected):
            raise ValueError('资料检索游标已失效，请重新搜索')
        strategy=(result.get('retrieval_policy') or {}).get('hybrid_strategy')
        identity=[project,scope,query,retrieval_mode,engine._index,state]
        chunk_ranks=[(c['id'],c['version_id'],c['score']) for c in chunks]
        # Authoritative versions and match inputs reconstruct the same snippet.
        fingerprint=_fingerprint([*identity, strategy, [
            (doc['id'],doc['version_id'],doc['state'],best[doc['id']]['version_id'],
             _channels(best[doc['id']],retrieval_mode)) for doc in docs], chunk_ranks])
        page_headers=selected[offset:offset+limit]
        hydrated=None
        legacy=None
        if token_version==1 or _identity is not None:
            # Preserve in-flight cursors, including keyword cursors whose
            # identity contains an earlier semantic step's legacy fingerprint.
            hydrated, present=self._hydrate(reads,project,scope,docs,best,query,retrieval_mode,strategy)
            legacy=_fingerprint([*identity,
                [(d['id'],d['version_id'],d['match']) for d in hydrated],chunk_ranks])
            if _identity is not None:
                _identity.append(legacy)
        if cursor is not None:
            expected=legacy if token_version==1 else fingerprint
            if cursor_fingerprint!=expected:
                raise ValueError('资料检索游标已失效，请重新搜索')
        if hydrated is None:
            page, present=self._hydrate(reads,project,scope,page_headers,best,query,retrieval_mode,strategy)
        else:
            by_version={doc['version_id']:doc for doc in hydrated}
            page=[by_version[d['version_id']] for d in page_headers if d['version_id'] in by_version]
        complete=complete and present
        following=offset+len(page_headers)
        next_cursor=(base64.urlsafe_b64encode(json.dumps({'version':2,'fingerprint':fingerprint,'offset':following}).encode()).decode()
                     if following<len(selected) else None)
        if ranking is not None and complete and next_cursor:
            ranking.remember(fingerprint, chunks)
        return {'documents':page,'total':len(selected),'counts':counts,'next_cursor':next_cursor,
            'search_mode':retrieval_mode,'result_limit':100,'matched_chunk_count':len(chunks),
            'total_is_exact':False,'complete':complete,
            **({'incomplete_reason':result.get('incomplete_reason') or 'source_authority_changed'} if not complete else {})}

    @staticmethod
    def _hydrate(reads, project, scope, headers, best, query, mode, strategy):
        summaries=reads.source_summaries(project,scope,[doc['id'] for doc in headers],
            qualified_versions=[doc['version_id'] for doc in headers])
        by_version={doc['version_id']:doc for doc in summaries}
        texts=reads.chunk_texts(project,[best[doc['id']]['version_id'] for doc in headers
            if doc['version_id'] in by_version and 'text' not in best[doc['id']]])
        documents=[]
        for header in headers:
            doc=by_version.get(header['version_id'])
            chunk=best[header['id']]
            text=chunk.get('text',texts.get(chunk['version_id']))
            if doc is None or (text is None and 'text' not in chunk):
                continue
            doc['match']={**explain_match(doc,query,text=str(text or ''),mode=mode,
                channels=_channels(chunk,mode),strategy=strategy),
                'score':float(chunk['score']),'chunk_id':chunk['id'],'chunk_version_id':chunk['version_id']}
            documents.append(doc)
        return documents,len(documents)==len(headers)


def _cursor(cursor):
    if cursor is None:
        return 2, 0, None
    try:
        token = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
        version = token.get('version', 1)
        offset = token['offset']
        fingerprint = token['fingerprint']
        if (version not in (1, 2) or type(offset) is not int or offset <= 0
                or not isinstance(fingerprint, str)):
            raise ValueError()
        return version, offset, fingerprint
    except (ValueError, KeyError, TypeError, AttributeError, UnicodeError):
        raise ValueError('资料检索游标已失效，请重新搜索') from None


def _channels(chunk, mode):
    return chunk.get('match_channels') or (['semantic'] if mode=='semantic' else [])


def _fingerprint(identity):
    return hashlib.sha256(encode_filter_json(identity).encode()).hexdigest()
