"""Finite applicability contexts for ontology checks; unknown is conservative."""
# 将适用性转换为有限的本体验证上下文。未知范围保留保守判断，以免跳过可能受影响的记录。
from collections import Counter, defaultdict
from itertools import product
from math import prod

from .applicability import DIMENSIONS,normalize_applicability


MAX_SCOPE_CONTEXTS=256


def check_context_count(count):
    if count > MAX_SCOPE_CONTEXTS:
        raise ValueError(f'适用范围校验需要{count}个上下文，超过有界上限{MAX_SCOPE_CONTEXTS}；请缩小本体/实体融合批次')


def check_timeline_budget(rows, scopes, reference_ids, instants):
    """Count concurrent scope values without materializing any contexts.

    Only called after the shape-free row/endpoint proof. Reference entities
    contribute during both their own lifetime and every incident fact's life.
    """
    events = defaultdict(list)
    active = {d: Counter() for d in DIMENSIONS}

    def change(scope, delta):
        for dimension, counter in active.items():
            for value in scope[dimension]['values']:
                counter[value] += delta
                if not counter[value]:
                    del counter[value]

    for row in rows:
        start, end = row['valid_from'], row['valid_until']
        if start and end and start >= end:
            continue
        members = [row['id']]
        if row['kind'] != 'entity':
            for field in ('subject_id', 'object_id') if row['kind'] == 'relation' else ('subject_id',):
                if row.get(field) in reference_ids:
                    members.append(row[field])
        for identifier in members:
            scope = scopes[identifier]
            if start:
                events[start].append((scope, 1))
            else:
                change(scope, 1)
            if end:
                events[end].append((scope, -1))
    for instant in sorted(instants):
        for scope, delta in events.get(instant, ()):
            change(scope, delta)
        check_context_count(prod(max(1, len(values)) for values in active.values()))


def validation_contexts(records):
    """Yield actual compatible fact sets, never a union of disjoint platforms.

    An unknown applicability cannot prove disjointness, so it participates in
    every explicit bucket. Entities with scoped incident facts follow the facts
    in that bucket; an entity without any facts still receives required checks.
    """
    normalized={row['id']:normalize_applicability((row.get('metadata') or {}).get('applicability')) for row in records}
    choices=[];count=1
    for dimension in DIMENSIONS:
        values=sorted({value for scope in normalized.values() for value in scope[dimension]['values']})
        choices.append(values or [None]);count*=len(values) or 1
    check_context_count(count)
    incident=set()
    for row in records:
        if row['kind'] in {'attribute','relation'}:
            incident.add(row.get('subject_id'))
            if row['kind']=='relation':incident.add(row.get('object_id'))
    seen=set()
    for values in product(*choices):
        def matches(row):
            scope=normalized[row['id']]
            return all(scope[d]['mode']!='specific' or value in scope[d]['values'] for d,value in zip(DIMENSIONS,values))
        facts=[row for row in records if row['kind']!='entity' and matches(row)]
        endpoints={row.get(field) for row in facts if row['kind'] in {'attribute','relation'}
                   for field in (('subject_id','object_id') if row['kind']=='relation' else ('subject_id',))}
        selected=facts+[row for row in records if row['kind']=='entity' and
            (row['id'] in endpoints or row['id'] not in incident and matches(row))]
        identity=frozenset(row['id'] for row in selected)
        if identity not in seen:
            seen.add(identity)
            yield selected,dict(zip(DIMENSIONS,values))
