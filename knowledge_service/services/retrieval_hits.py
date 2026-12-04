"""Hydrate ranked windows only after exact authority/support qualification."""
# 排序返回窗口标识，补齐正文前需要核对权威版本及满足范围的来源支撑。
from math import isfinite

from ..domain.applicability import build_scope_predicate, dimension_mode
from ..domain.entity_identity import source_qualified
from ..repository.material_contexts import context_key


def qualified_hits(repository, project, scope, rows, hits, *, material_proofs=None):
    by_version = {row['version_id']: row for row in rows}
    candidates = []
    context_ids = set()
    for hit in hits:
        row = by_version.get(hit.get('version_id'))
        if row is None or row['id'] != hit.get('record_id'):
            continue
        candidates.append((hit, row))
        if (material_proofs is None or row['kind'] == 'chunk') and hit.get('support_context_id'):
            context_ids.add(row['id'])

    # Only a candidate carrying an exact source-context key can use support.
    # Context-free candidates are still subject to the source requirement below.
    supports = {}
    if context_ids and hasattr(repository, '_db'):
        from ..repository.projection_contexts import ProjectionContexts
        relevant_rows = [row for row in rows if row['id'] in context_ids]
        supports = ProjectionContexts(repository).collect(project, relevant_rows, known_at=scope.get('known_at'))
    elif context_ids and hasattr(repository, 'current_source_contexts'):
        ids = list(dict.fromkeys(row['id'] for row in rows if row['id'] in context_ids))
        supports = repository.current_source_contexts(project, ids, known_at=scope.get('known_at'))
    predicate=build_scope_predicate(scope.get('applicability'),scope.get('valid_at'),scope.get('include_unknown',True))
    platform_modes={'all_only':'all','unknown_only':'unknown','specific_only':'specific'}
    result=[];seen=set()
    for hit, row in candidates:
        if row['id'] in seen:continue
        context_id=hit.get('support_context_id')
        support=None
        if material_proofs is not None and row['kind'] != 'chunk':
            support = material_proofs.get(context_key(hit))
            if support is None:
                continue
        elif context_id:
            support=next((value for value in supports.get(row['id'],[]) if value['id']==context_id
                and value['version']==hit.get('support_context_version')),None)
            if support is None:continue
            if source_qualified(row) and not predicate.matches(support):continue
            expected_mode=platform_modes.get(scope.get('_platform_match'))
            if source_qualified(row) and expected_mode and dimension_mode((support.get('metadata') or {}).get('applicability'),'platforms')!=expected_mode:continue
        elif source_qualified(row):continue
        score=float(hit.get('score') or 0)
        if not isfinite(score):raise RuntimeError('Milvus 返回无效的排名分数')
        value={key:val for key,val in row.items() if key!='embedding'}
        value.update({key:hit[key] for key in ('rrf_score','backend_ranks','match_channels','matched_source_contexts')
                      if key in hit},score=score)
        if support is not None:
            value['matched_source_context']={key:support.get(key) for key in
                ('id','version','assertion_id','document_id','document_version_id','record_version_id',
                 'support_fact_id','support_fact_version_id','valid_from','valid_until','metadata')}
        if row.get('kind')=='attribute':
            actual=row.get('value');start=hit.get('window_start',0);end=hit.get('window_end')
            if isinstance(actual,str):
                if type(start) is not int or start<0 or start>len(actual):continue
                end=min(len(actual),start+6000) if type(end) is not int else min(end,start+6000,len(actual))
                if end<start:continue
                matched=actual[start:end]
                value.update(value=matched,matched_value=matched,value_truncated=start>0 or end<len(actual),
                    value_length=len(actual),window_start=start,window_end=end)
            else:value.update(matched_value=actual,value_truncated=False)
            value.update(owner_id=row.get('subject_id'),property_id=row.get('type'))
            value['text']=str(value['matched_value'])[:6000]
        seen.add(row['id']);result.append(value)
    return result
