"""Bulk reconciliation of frozen model queues. A vote never authorizes a write."""
from collections import Counter, defaultdict
import json

from knowledge_service.core.time import normalize_time
from scripts.history_review import read, save


def collect(queues):
    votes, held = {}, {}
    identity = None
    for q in queues:
        pin = {k: v for k, v in q.pin.items() if k != 'digest'}
        if identity is not None and pin != identity:
            raise ValueError('历史队列的项目、本体或模型不一致')
        identity = pin
        results = q.scan()
        for cid in q.rows:
            if cid in votes or cid in held:
                raise ValueError('不同历史队列包含同一候选')
            item = results.get(cid)
            if not item:
                held[cid] = 'missing'
            elif item['state'] != 'suggested' or item.get('issues') or item.get('endpoint_issues'):
                held[cid] = 'held'
            elif item['action'] == 'new':
                held[cid] = 'new'
            elif item['action'] == 'reuse' and item.get('type_iri'):
                votes[cid] = item['type_iri']
            else:
                held[cid] = 'held'
    return votes, held


def choose(pairs, bound, limit):
    """Already-bound edges first, then the endpoints that unlock the most edges."""
    missing = {cid: set(ends) - bound for cid, ends in pairs.items()}
    freq = Counter(e for ends in missing.values() for e in ends)
    return sorted(pairs, key=lambda i: (len(missing[i]), -sum(freq[e] for e in missing[i]), i))[:limit]


def conflicts(db, project, edges):
    """One query per batch. Keep adjacent periods. Hold any uncertain overlap for review."""
    if not edges:
        return set()
    prior = defaultdict(list)
    subjects = sorted({r['subject_id'] for r in edges.values()})
    for row in db.execute("""
        SELECT read_subject_id s, read_object_id o, read_type t,
               payload::jsonb->>'valid_from' lo, payload::jsonb->>'valid_until' hi
        FROM record_versions WHERE project_id=? AND superseded_at IS NULL
        AND read_kind='relation' AND read_visible AND read_subject_id=ANY(?::text[])
        """, (project, subjects)):
        prior[row['s'], row['o'], row['t']].append((normalize_time(row['lo']), normalize_time(row['hi'])))
    blocked = set()
    checked = {}
    for cid, edge in edges.items():
        rid = edge.get("id")
        if rid and rid in checked:
            if checked[rid] != edge:
                raise ValueError("同一条正式连线的内容不一致")
            continue
        if rid:
            checked[rid] = edge
        key = edge['subject_id'], edge['object_id'], edge['type']
        lo, hi = normalize_time(edge.get('valid_from')), normalize_time(edge.get('valid_until'))
        if (lo and hi and lo >= hi) or any(
                not ((lo and end and end <= lo) or (hi and start and hi <= start))
                for start, end in prior[key]):
            blocked.add(cid)
        else:
            prior[key].append((lo, hi))
    blocked_ids = {edges[i]["id"] for i in blocked if edges[i].get("id")}
    return blocked | {i for i, edge in edges.items() if edge.get("id") in blocked_ids}


def reconcile(path, pin, ids, load, submit, *, paused=lambda: False):
    """Call under the history writer lock. load must verify the targets of accepted claims."""
    if not ids or len(ids) != len(set(ids)):
        raise ValueError('历史写入清单为空或有重复')
    if path.exists():
        previous = json.loads(read(path))
        if previous['pin'] != pin or previous['ids'] != ids:
            raise ValueError('历史写入清单或本体版本已改变')

    def check():
        status = load(ids)
        if set(status) != set(ids) or set(status.values()) - {'pending', 'accepted'}:
            raise RuntimeError('候选缺失或状态已更改')
        return [i for i in ids if status[i] == 'accepted']

    accepted = check()
    if path.exists() and not set(previous['accepted']) <= set(accepted):
        raise RuntimeError('历史写入回执与数据库不一致')

    def persist(state):
        save(path, dict(pin=pin, ids=ids, state=state, accepted=accepted))

    if len(accepted) < len(ids):
        if paused():
            persist('paused')
            return
        done = set(accepted)
        persist('submitting')
        submit([i for i in ids if i not in done])
        accepted = check()
        if len(accepted) != len(ids):
            persist('unconfirmed')
            raise RuntimeError('仍有候选未完成写入')
    persist('verified')

def decisions(keys, items):
    if not isinstance(items, list) or any(not isinstance(x, dict) for x in items):
        raise ValueError('复核响应格式错误')
    counts = Counter(x.get('id') for x in items)
    if not counts.keys() <= set(keys):
        raise ValueError('复核响应超出当前批次')
    return {x['id']: x for x in items if counts[x['id']] == 1}


def proof(case, item):
    """Require an independent verdict for the same directed fact and exact cited text."""
    span = item.get('source')
    condition = item.get('conditions')
    return (item.get('verdict') == 'same' and item.get('endpoint_ok') is True
            and all(item.get(k) == case[k] for k in ('subject', 'object'))
            and isinstance(span, str) and bool(span.strip()) and span in case['context']
            and (case['quote'] in span or (span in case['quote'] and len(span.strip()) >= 8))
            and isinstance(condition, str) and condition in case['context']
            and isinstance(item.get('reason'), str) and bool(item['reason'].strip())
            and not any(marker in case['context'] for marker in ('~~', '<del>', '<s>')))

def supported(case):
    """Conservative independent patterns, evaluated only after checking cited spans."""
    import re
    s, o = case['subject'], case['object']
    q, label, raw = case['quote'], case['relation'], case['original']
    if (not s or not o or s == o or s in ('本规则', '本平台', '该平台', '本规范', '平台')
            or re.search(r'~~|征求意见|示例|例如|不包括|不包含|除外|不得|无需|并非|拟修订', q)):
        return False
    if label == '类目限定推广主体':
        return (raw == '创作者可推广类目商品' and case.get('subject_type') == '行业类目'
                and case.get('object_type') == o == '电商创作者'
                and '限制推广商品创作者准入规则' in case['title']
                and q == '创作者可推广' + s + '类目的商品')
    if label == '类目向指定店铺类型开放' and raw == '只允许开设店铺类型':
        return (s in q and o in q and '类目只允许开设' in q and q.index(s) < q.index('只允许开设') < q.index(o))
    if label == '提交申诉材料' and raw.startswith('申诉材料须包括'):
        return s == '商家' and s in case['context'] and '申诉材料需至少包括' in q and o in q
    if label == '参照执行' and raw == '参考':
        return s in q and '参考' + o in q and q.index(s) < q.index('参考')
    if label == '包含' and raw in ('包括', '包含', '包含服务', '含有', '包括但不限于'):
        return bool(re.search(re.escape(s) + r'[（(：:\s]*(?:包含|包括)(?:但不限于)?[^。；\n]{0,100}'
                              + re.escape(o), q))
    if label == '公示方式' and raw == label and s == '公示警告':
        return o in ('规则中心', '消息中心') and o in q and s in case['context'] and '公示' in q
    if label == '属于类目' and raw == label:
        return (case.get('subject_type') in ('商品', '行业类目') and case.get('object_type') == '行业类目'
                and q.split()[:1] == [o] and s in q.split()[1:3] and '类目' in case['context'])
    if label == '依据' and raw in ('依据', '制定依据', '违规判定处理依据'):
        return (o in q and ('根据' in q or '依据' in q) and
                ((s in case['context'] and case.get('subject_type') in ('规则文档', '监管依据文档')
                  and '制定' in q and '《'+o.strip('《》')+'》' in q)
                 or (s+'依据'+o in q and '判定' in q and raw == '违规判定处理依据')))
    if label == '适用类目' and raw == label:
        return (s in case['context'] and '适用于'+o+'类目' in q and case.get('subject_type') == '规则文档')
    if label == '缴纳保证金' and raw == label:
        return s in q and o == '保证金' and '保证金' in q and s+'缴纳' in q
    if label == '公示方式' or label == '实施违规行为':
        return False
    return (raw == label and q.strip('。； ') == s + label + o
            and not re.search(r'如果|可|拟|假设|禁止|除非', q))


def existing_targets(actions, relation_ids):
    """A match to an existing formal fact needs no new edge in a create-only plan."""
    puts = {a['record']['id'] for a in actions
            if a['kind'] == 'record_put' and a['record']['kind'] == 'relation'}
    return {a['assertion']['id'] for a in actions if a['kind'] == 'assertion_accept'
            and a['assertion']['id'] in relation_ids and a['canonical_record_id'] not in puts}


def validate_actions(actions, selected, decisions):
    """Check that a business plan cannot adopt extra claims or reverse approved edges."""
    accepted = {a['assertion']['id']: a['canonical_record_id'] for a in actions if a['kind'] == 'assertion_accept'}
    puts = [a['record'] for a in actions if a['kind'] == 'record_put']
    edges = {z['id']: z for z in puts if z['kind'] == 'relation'}
    relations, entities = selected['relations'], selected['entity_assertions']
    involved = {decisions[i][side] for i in relations for side in ('subject_id', 'object_id')}
    allowed = {e for ends in relations.values() for e in ends}
    if (accepted.keys() != relations.keys() | entities.keys() or not entities.keys() <= involved
            or any(accepted[i] != rid for i, rid in entities.items())
            or any(z['kind'] not in ('entity', 'relation') or (z['kind'] == 'entity' and z['id'] not in allowed)
                   for z in puts)
            or len(edges) != sum(z['kind'] == 'relation' for z in puts)
            or set(edges) != {accepted[i] for i in relations}):
        raise ValueError('写入计划超出本次审核范围')
    result = {}
    for cid, ends in relations.items():
        z = edges[accepted[cid]]
        md, d = z['metadata'], decisions[cid]
        source = d['source_proof']
        primary = md['discovery_candidate_id']
        if primary not in relations or accepted[primary] != z['id']:
            raise ValueError('正式连线没有对应的审核来源')
        if cid != primary:
            base = decisions[primary]
            if (not source.get('rule_span')
                    or any(base[k] != d[k] for k in ('subject_id','object_id','relation_iri','document_version_id'))
                    or any(base['source_proof'].get(k) != source.get(k)
                           for k in ('rule_span','validity','adjudicated_applicability'))):
                raise ValueError('shared_edge_evidence')
        if ([z['subject_id'], z['object_id']] != ends or ends[0] == ends[1]
                or z['type'] != d['relation_iri']
                or md['reviewed_source_context']['document_version_id'] != d['document_version_id']
                or md['applicability'] != source['adjudicated_applicability']
                or any(z.get(k) != v for k, v in source['validity'].items())):
            raise ValueError('关系方向、来源、时间或范围发生改变')
        result[cid] = z
    return result

def source_decision(group, x, iri, current, reason):
    frozen = group['doc']
    md = (current or {}).get('metadata') or {}
    start, end = x['start_char'], x['end_char']
    if (not current or not reason or md.get('_deleted') or current['id'] != frozen['id']
            or x['document_id'] != frozen['id'] or x['document_version_id'] != frozen['version_id']
            or current['version_id'] != group['current'] or current['text'] != frozen['text']
            or md.get('title') != frozen['metadata']['title'] or md.get('run_id') != x['run_id']
            or md.get('applicability') != group['scope']
            or any(current.get(k) != frozen.get(k) for k in ('valid_from', 'valid_until'))
            or deleted_span(current['text'], start, end) or current['text'][start:end] != x['quote']):
        return None
    validity = {k: frozen.get(k) for k in ('valid_from', 'valid_until')}
    evidence = dict(validity=validity, validity_basis='原文版本标注时间，缺失日期保持未知',
                    scope_basis=x['quote'], adjudicated_applicability=group['scope'],
                    reviewed_against_document_version_id=current['version_id'], review_basis=reason,
                    rule_span=[start, end], original_relation=x['proposed_type'])
    return dict(document_version_id=frozen['version_id'], relation_iri=iri,
                reviewed_raw=x['proposed_type'], subject_id=x['subject_id'], object_id=x['object_id'],
                source_proof=evidence)

def deleted_span(text, start, end):
    """A table may be enclosed by markup hundreds of lines outside the cited row."""
    import re
    if not 0 <= start < end <= len(text):
        return True
    depth = Counter()
    for marker in re.finditer(r'~~|<(/?)(del|s|strike)\b[^>]*>', text, re.I):
        if marker.start() >= end:
            break
        if marker.end() > start:
            return True
        if marker[0] == '~~':
            depth['md'] ^= 1
        else:
            tag = marker[2].lower()
            depth[tag] = max(0, depth[tag] + (-1 if marker[1] else 1))
    return any(depth.values())

def drain(ids, returned, review, flush, *, batch_size=96, request_size=8, pause=lambda: False, backoff=lambda _: None):
    """Process bounded batches. Persist each result in review and recover via returned."""
    if batch_size < 1 or request_size < 1 or len(set(ids)) != len(ids):
        raise ValueError('批量大小或队列记录不合法')
    if pause():
        return [i for i in ids if not returned(i)]
    todo = [i for i in ids if not returned(i)]
    if not todo:
        flush()
        return []
    for offset in range(0, len(todo), batch_size):
        chunk = todo[offset:offset+batch_size]
        for attempt, size in enumerate((request_size, min(4, request_size), 1)):
            missing = [i for i in chunk if not returned(i)]
            if not missing or pause():
                break
            if attempt:
                backoff(attempt)
            for j in range(0, len(missing), size):
                if pause():
                    break
                review(missing[j:j+size])
        if pause():
            break
        flush()
    return [i for i in ids if not returned(i)]

def review_groups(held, claims, votes, proposed):
    """Cluster for review only. Preserve every ID and never infer approval within a group."""
    groups = defaultdict(list)
    for cid, reason in held.items():
        if reason not in ('semantic_review', 'new'):
            continue
        row = claims[cid]['payload']
        target = proposed.get(cid) if reason == 'new' else votes.get(cid)
        groups[reason, row.get('subject_type'), row.get('proposed_type'), row.get('object_type'), target].append(cid)
    return [dict(reason=reason, subject_type=s, original=raw, object_type=o, target=target, ids=sorted(ids))
            for (reason, s, raw, o, target), ids in sorted(groups.items(), key=lambda kv: -len(kv[1]))]
