"""Replay source conditions against one authoritative snapshot."""
# 逐步追加的资料筛选条件在同一个权威快照上重放，便于检查每一步筛选后的结果。
from types import SimpleNamespace

from ..repository.page_reads import PageReads
from ..repository.scoped_reads import _snapshot_read
from .project_embeddings import encoder_for
from .source_semantic_search import SourceSemanticSearch


class SourceProgressiveSearch:
    def __init__(self, service):
        self.repo = service.repository
        self.service = service
        self.milvus = getattr(service, 'milvus_store', None)

    @_snapshot_read
    def search(self, project, scope, query, *, retrieval_mode='keyword', search_steps,
               limit=50, cursor=None, summary_only=False, state='all'):
        if not isinstance(search_steps, list) or len(search_steps)>7:
            raise ValueError('此前检索条件最多 7 个')
        steps=[]
        from ..domain.retrieval_policy import retrieval_policy
        for step in [*search_steps, {'query':query,'retrieval_mode':retrieval_mode,**retrieval_policy(scope)}]:
            if (not isinstance(step,dict) or not {'query','retrieval_mode'} <= set(step)
                    or set(step)-{'query','retrieval_mode','hybrid_strategy','min_semantic_score'}):
                raise ValueError('无效的递进检索条件')
            term=step['query'];mode=step['retrieval_mode']
            if not isinstance(term,str) or not term.strip() or len(term)>2000:
                raise ValueError('递进搜索词必须为 1 到 2000 字符')
            if mode not in {'keyword','semantic','hybrid'}:
                raise ValueError('资料检索模式必须是 keyword、semantic 或 hybrid')
            steps.append({'query':term.strip(),'retrieval_mode':mode,**retrieval_policy(step)})
        scoped=dict(scope or {})
        # The service and all nested reads share this decorator's repository.
        semantic=SourceSemanticSearch(SimpleNamespace(repository=self.repo,
            encoder=encoder_for(self.service,project),milvus_store=self.milvus))
        identities=[]
        complete=True
        incomplete_reason=None
        for step in steps[:-1]:
            # 逐步筛选用前一步合格资料限制下一步。每个步骤使用自己的检索方式，权威范围在同一读取快照中保持一致。
            if step['retrieval_mode']=='keyword':
                scoped['_source_keyword_queries']=[*scoped.get('_source_keyword_queries',[]),step['query']]
            else:
                result=semantic.search(project,{**scoped,**retrieval_policy(step)},step['query'],limit=100,
                    state='all',_identity=identities,retrieval_mode=step['retrieval_mode'])
                complete=complete and result['complete']
                # 语义候选读取受查询预算限制，缺额或不完整状态要向后传播。后续加条件后得到的数量仍只能代表已经检查过的结果。
                if not result['complete']:
                    incomplete_reason=result.get('incomplete_reason')
                # These are bounded semantic parents, never all keyword IDs.
                # An empty list remains an explicit FALSE gate in SQL.
                scoped['_source_document_ids']=[d['id'] for d in result['documents']]
        scoped['_source_progressive_identity']=[steps,identities]
        final=steps[-1]
        if final['retrieval_mode'] in {'semantic','hybrid'}:
            result=semantic.search(project,{**scoped,**retrieval_policy(scope)},final['query'],limit=limit,cursor=cursor,state=state,retrieval_mode=final['retrieval_mode'])
        else:
            result=PageReads(self.repo).sources(project,scoped,query=final['query'],
                limit=limit,cursor=cursor,state=state,summary_only=summary_only)
        bounded=any(step['retrieval_mode'] in {'semantic','hybrid'} for step in steps)
        result['bounded_by_semantic']=bounded
        result['complete']=complete and result.get('complete',True)
        if bounded:
            result['total_is_exact']=False
        if not result['complete'] and incomplete_reason:
            result.setdefault('incomplete_reason',incomplete_reason)
        return result
