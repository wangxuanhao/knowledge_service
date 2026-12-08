"""Answer provenance: capture source decisions once, then read frozen projections.

Only exact version mappings establish support. Mutable assertion/run display fields
are captured with the graph; trace reads never consult their current state.
"""
from __future__ import annotations

import math
import re
from decimal import Decimal
from uuid import uuid4

from ..core.time import normalize_time
from ..domain.search_match import sanitize_retrieval_match
from .qa_policy import DOCUMENT, original_quote_allowed


_CITATION = re.compile(r'[EURF][1-9][0-9]*\Z')
_ANSWER_CITATION = re.compile(r'\[([EURF][1-9][0-9]*)\]')
_QUALIFIED_TITLE = '文档表述（有效性待核对，不作为已确认有效规则依据）'
_TEMPORAL_FIELDS = ('validity_status', 'validity_basis', 'answer_eligible', 'usage',
                    'exclusion_reasons', 'source_eligibility', 'document_quote_allowed')
_NODE_ORDER = {kind: index for index, kind in enumerate((
    'answer', 'retrieval', 'record_version', 'assertion', 'review_event',
    'chunk_version', 'source_occurrence', 'document_version', 'ingest_run'))}
_PRIVATE_KEYS = frozenset({
    'authorization', 'headers', 'api_key', 'apikey', 'provider_response',
    'full_response', 'chain_of_thought', 'reasoning', 'reasoning_content',
    'request_headers', 'response_headers', 'messages', 'access_token', 'secret',
})


def _text(value, limit=240):
    return value[:limit] if isinstance(value, str) else None


def _public_json(value):
    """Scope is business JSON, with provider-only keys removed recursively."""
    if isinstance(value, dict):
        return {key: _public_json(item) for key, item in value.items()
                if isinstance(key, str) and key.lower() not in _PRIVATE_KEYS}
    if isinstance(value, (list, tuple)):
        return [_public_json(item) for item in value]
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, Decimal) and value.is_finite():
        if value == value.to_integral_value():
            return int(value)
        from ..domain.search_filter_catalog import checked_double
        return checked_double(value)
    if isinstance(value, float) and math.isfinite(value):
        return value
    return None


def _node(node_type, ref, label, status=None, occurred_at=None, **details):
    return {'type': node_type, 'ref': ref, 'label': label, 'status': status,
            'occurred_at': occurred_at, 'details': details}


def _source_details(document):
    metadata = document.get('metadata') or {}
    return {'valid_from': document.get('valid_from'), 'valid_until': document.get('valid_until'),
            **{key: _public_json(metadata.get(key)) for key in (
                'applicability', 'published_at', 'effective_time_source')}}


def _source_eligibility(raw):
    """Freeze only the exact source and business-governance version decision."""
    keys = ('document_version_id', 'governance_version_id', 'validity_status')
    result = []
    for item in raw if isinstance(raw, list) else ():
        if not (isinstance(item, dict)
                and all(isinstance(item.get(key), str) and item[key] for key in keys)
                and item['validity_status'] in {
                    'effective', 'expired', 'not_yet_effective', 'unknown', 'conflict'}):
            continue
        entry = {key: item[key] for key in keys}
        for key in ('valid_from', 'valid_until'):
            if key in item:
                try:
                    entry[key] = normalize_time(item[key])
                except ValueError:
                    continue
        if isinstance(item.get('effective_time_source'), str):
            entry['effective_time_source'] = _text(item['effective_time_source'])
        result.append(entry)
    return result


def _warning(code, ref, message):
    return {'code': code, 'node_ref': ref, 'message': message}


def _retrieval_error_summaries(errors):
    """Keep public failure categories, never provider messages or response bodies."""
    if not isinstance(errors, dict):
        return {}
    categories = (
        (('timeout', 'timed out', '超时'), '检索后端请求超时。'),
        (('语义索引尚未就绪',), '语义索引尚未就绪。'),
        (('嵌入模型与已存向量不一致',), '嵌入模型与已存向量不一致。'),
        (('嵌入维度不匹配',), '嵌入向量维度不匹配。'),
        (('connectionerror', 'connection refused', '连接失败'), '检索后端连接失败。'),
    )
    summaries = {}
    for backend in ('keyword', 'semantic'):
        if backend not in errors or errors[backend] is None:
            continue
        reason = _text(errors[backend], 2000) or ''
        reason = reason.casefold()
        summaries[backend] = next((summary for markers, summary in categories
                                   if any(marker in reason for marker in markers)), '检索后端不可用。')[:240]
    return summaries


class ProvenanceService:
    """Five-operation lifecycle boundary over the repository audit ledger."""

    def __init__(self, repository):
        self.repository = repository

    def begin_retrieval(self, project_id, request):
        query = request.get('query', '')
        if not isinstance(query, str) or not query.strip():
            raise ValueError('检索 query 必须是非空字符串')
        mode = request.get('retrieval_mode', 'hybrid')
        if mode not in {'hybrid', 'semantic', 'keyword'}:
            raise ValueError('不支持的检索模式')
        scope = {key: _public_json(request.get(key)) for key in (
            'filters', 'valid_at', 'known_at', 'kinds')}
        scope['include_unknown'] = request.get('include_unknown', True) is not False
        scope['explicit_valid_at'] = request.get('_explicit_valid_at', request.get('valid_at') is not None)
        run_id = 'rr_' + uuid4().hex
        self.repository.begin_provenance_activity(project_id, run_id, 'retrieval', {
            'query': query.strip()[:10000], 'scope': scope, 'requested_mode': mode})
        return run_id

    # 检索运行先登记使用的业务和时间范围，完成后生成答案活动及可引用证据图。这样答案生成期间和生成结束后都能解释 E1 等编号指向什么。
    def complete_retrieval(self, project_id, run_id, context, evidence):
        answer_id = 'ans_' + uuid4().hex
        self.repository.complete_retrieval_and_begin_answer(
            project_id, retrieval_id=run_id, answer_id=answer_id,
            snapshot_factory=lambda: self._capture_retrieval(
                project_id, run_id, answer_id, context, evidence))
        return answer_id

    # 记录本次实际给出的证据与来源关系，之后打开引用沿账本恢复当时的读取决策。
    def _capture_retrieval(self, project_id, run_id, answer_id, context, evidence):
        """Read every branch while the repository owns the completion transaction."""
        repo = self.repository
        retrieval = repo.get_provenance_activity(project_id, run_id)
        if retrieval['kind'] != 'retrieval':
            raise ValueError('指定活动不是 retrieval')
        retrieval_payload = dict(retrieval['payload'])
        retrieval_payload.update({
            'active_modes': sorted({mode for mode in context.get('active_modes', [])
                                    if mode in {'keyword', 'semantic', 'hybrid'}}),
            'backend': _text(context.get('_backend')),
            'degraded': context.get('degraded') is True,
            'retrieval_errors': _retrieval_error_summaries(context.get('retrieval_errors')),
            'candidate_count': context.get('candidate_count') if type(context.get('candidate_count')) is int else None,
            'embedding_model': _text(context.get('embedding_model')),
            'semantic': context.get('semantic') is True,
            'channels': {key: value for key, value in context.get('channels', {}).items()
                         if key in {'entity', 'attribute', 'chunk', 'graph_evidence'} and type(value) is int},
            'attribute_conflicts':_public_json(context.get('attribute_conflicts',[])[:50]),
        })
        used = {'activity_id': answer_id, 'source_ref': f'answer:{answer_id}',
                'relation': 'used', 'target_ref': f'retrieval-run:{run_id}', 'ordinal': 0, 'payload': {}}
        reader = _CaptureReadCache(repo, project_id)
        reader.load_versions([row['version_id'] for row in evidence if row.get('version_id')])
        reader.load_versions([version for row in evidence for version in
            ((row.get('matched_source_context') or {}).get('record_version_id'),
             (row.get('matched_source_context') or {}).get('support_fact_version_id')) if version])
        source_versions = set()
        for row in reader.versions.values():
            metadata = row.get('metadata')
            version = metadata.get('source_version_id') if isinstance(metadata, dict) else None
            if isinstance(version, str) and version:
                source_versions.add(version)
        for row in evidence:
            allowed = row.get('_allowed_source_version_ids')
            if isinstance(allowed, list):
                source_versions.update(version for version in allowed if isinstance(version, str) and version)
        reader.load_versions(sorted(source_versions))
        citations, edges = [], [used]
        for rank, item in enumerate(evidence, 1):
            citation = item.get('citation')
            if not isinstance(citation, str) or not _CITATION.fullmatch(citation) or citation in citations:
                raise ValueError('证据引用必须是唯一的大写 E/U/R/F 编号')
            graph = _SourceCapture(
                reader, project_id, f'{answer_id}#{citation}').capture(item)
            score = item.get('score')
            audit = {'rank': rank, 'score': score if type(score) in (int, float) and math.isfinite(score) else None,
                     'channel': _text(item.get('channel') or item.get('kind')), 'selected': True}
            if match := sanitize_retrieval_match(item.get('retrieval_match')):
                audit['retrieval_match'] = match
            audit.update({key: _public_json(item[key]) for key in _TEMPORAL_FIELDS
                          if key in item and key != 'source_eligibility'})
            if item.get('kind')=='attribute':
                stored=reader.versions.get(item['version_id']) or {}
                actual=stored.get('value');start=item.get('window_start',0);end=item.get('window_end')
                if isinstance(actual,str):
                    if type(start) is not int or start<0 or start>len(actual):raise ValueError('属性证据窗口起点无效')
                    end=min(len(actual),start+6000) if type(end) is not int else end
                    if not start<=end<=min(len(actual),start+6000):raise ValueError('属性证据窗口超出预算')
                    matched=actual[start:end]
                else:matched=actual
                audit['attribute_fact']={'owner_id':stored.get('subject_id'),'property_id':stored.get('type'),
                    'datatype':stored.get('datatype'),'value':_public_json(matched),'window_start':start,
                    'window_end':end,'truncated':bool(item.get('value_truncated'))}
            if 'source_eligibility' in item:
                audit['source_eligibility'] = _source_eligibility(item['source_eligibility'])
            record_ref = graph['record_ref']
            citation_ref = f'answer:{answer_id}#{citation}'
            captured_original = any(node['type'] == 'record_version'
                                    and node['ref'] == record_ref
                                    and node.get('details', {}).get('kind') == 'chunk'
                                    for node in graph['nodes'])
            captured_source = any(edge['relation'] == 'sourced-from' for edge in graph['edges'])
            frozen = {**audit, 'answer_id': answer_id, 'citation': citation,
                      'document_quote_allowed': (context.get('answer_purpose') == DOCUMENT
                                                 and original_quote_allowed(item)
                                                 and captured_original and captured_source),
                      'warnings': graph['warnings']}
            initial = [
                {'activity_id': run_id, 'source_ref': f'retrieval-run:{run_id}',
                 'relation': 'considered', 'target_ref': record_ref, 'payload': frozen},
                {'activity_id': answer_id, 'source_ref': citation_ref,
                 'relation': 'offered', 'target_ref': record_ref, 'payload': frozen},
            ]
            graph_edges = initial + [dict(
                edge, activity_id=answer_id,
                payload={**edge.get('payload', {}), 'citation': citation})
                for edge in graph['edges']]
            for edge in graph_edges:
                edge['ordinal'] = len(edges)
                edges.append(edge)
            citations.append(citation)
        return retrieval_payload, {
            'run_id': run_id, 'offered': citations, 'cited': [],
            'answer_purpose': context.get('answer_purpose', 'rule_judgment'),
            'answer_label': context.get('answer_label', ''),
            'as_of': context.get('as_of'), 'known_at': context.get('known_at'),
            'warnings': [], 'answer': '', 'mode': None, 'graph_schema': 'edge-v1'}, edges

    def complete_answer(self, project_id, answer_id, run_id, answer, mode, evidence, *, eligibility_audit=None, generation=None):
        activity = self.repository.get_provenance_activity(project_id, answer_id)
        activity = self._require_edge_v1(activity)
        payload = activity['payload']
        if activity['kind'] != 'answer' or payload.get('run_id') != run_id:
            raise ValueError('答案和检索运行不匹配')
        if not isinstance(answer, str) or mode not in {'llm', 'evidence_only'}:
            raise ValueError('答案文本或模式无效')
        # Evidence is deliberately not trusted here: the committed offered graph
        # is the authoritative allowlist, even if the caller's list has changed.
        # 只认检索阶段已供给答案的编号。模型生成的文本可能提到别的编号，这些会被记录为异常，不会生成一条凭空的正式引用。
        offered = set(payload['offered'])
        mentioned = set(_ANSWER_CITATION.findall(answer))
        warnings = [_warning('unknown_citation', f'answer:{answer_id}',
                             f'答案引用了未提供的证据 [{citation[:100]}]。')
                    for citation in sorted(mentioned - offered, key=lambda value: (len(value), value))]
        edges = [edge for edge in self.repository.list_provenance_edges(project_id, activity_id=answer_id)
                 if edge['relation'] != 'cites']
        qualified = set()
        if _QUALIFIED_TITLE in answer:
            section = answer.split(_QUALIFIED_TITLE, 1)[1]
            for prefix in re.findall(r'^(\[U[1-9][0-9]*\](?: \[U[1-9][0-9]*\])*) 文档写明：', section, re.MULTILINE):
                qualified.update(_ANSWER_CITATION.findall(prefix))
        cited = []
        for citation in sorted(offered & mentioned, key=lambda value: (len(value), value)):
            audit = self._offered_edge(answer_id, citation, edges)['payload']
            eligible = (citation.startswith('E') and audit.get('answer_eligible', True) is True
                        and audit.get('usage', 'effective_basis') == 'effective_basis'
                        and audit.get('validity_status', 'effective') == 'effective')
            if payload.get('answer_purpose') == DOCUMENT and citation.startswith(('U', 'R', 'F')):
                eligible = audit.get('document_quote_allowed') is True
            elif citation.startswith('U'):
                eligible = (citation in qualified and audit.get('usage') == 'qualified_quote'
                            and audit.get('validity_status') == 'unknown'
                            and len(re.findall(r'\[' + re.escape(citation) + r'\]', answer)) == 1)
            if eligible:
                cited.append(citation)
            else:
                warnings.append(_warning('ineligible_citation', f'answer:{answer_id}#{citation}',
                                         f'引用 [{citation}] 不符合本次答案的证据用途。'))
        next_ordinal = max((edge['ordinal'] for edge in edges), default=-1) + 1
        for citation in cited:
            offered_edge = self._offered_edge(answer_id, citation, edges)
            edges.append({'activity_id': answer_id, 'source_ref': f'answer:{answer_id}#{citation}',
                          'relation': 'cites', 'target_ref': offered_edge['target_ref'],
                          'ordinal': next_ordinal, 'payload': {}})
            next_ordinal += 1
        completed = {**payload, 'answer': answer, 'mode': mode, 'cited': cited, 'warnings': warnings}
        if isinstance(generation, dict):
            completed['generation'] = {key: generation.get(key) for key in (
                'requested', 'called', 'skip_reason', 'material_status')}
        if isinstance(eligibility_audit, dict):
            invalid = eligibility_audit.get('invalid_citations')
            completed['eligibility_audit'] = {
                'passed': eligibility_audit.get('passed') is True,
                'invalid_citations': [value for value in invalid[:100]
                                      if isinstance(value, str) and len(value) <= 100
                                      and re.fullmatch(r'[A-Z][0-9]+', value)]
                if isinstance(invalid, list) else [],
            }
            corrections = eligibility_audit.get('scope_corrections')
            if isinstance(corrections, list):
                completed['eligibility_audit']['scope_corrections'] = [
                    value for value in corrections[:100]
                    if isinstance(value, str) and value in offered]
        self.repository.complete_provenance_activity(project_id, answer_id, completed, edges=edges)

    def fail_activity(self, project_id, activity_id, status, public_error):
        if status not in {'failed', 'cancelled'}:
            raise ValueError('失败活动状态必须是 failed 或 cancelled')
        activity = self.repository.get_provenance_activity(project_id, activity_id)
        if activity['kind'] == 'answer':
            activity = self._require_edge_v1(activity)
        if isinstance(public_error, dict):
            error = {'type': _text(public_error.get('type'), 100),
                     'message': _text(public_error.get('message'), 500)}
        else:
            error = {'type': 'Cancelled' if status == 'cancelled' else 'Error',
                     'message': _text(public_error, 500)}
        transition = (self.repository.cancel_provenance_activity if status == 'cancelled'
                      else self.repository.fail_provenance_activity)
        return transition(project_id, activity_id, {**activity['payload'], 'error': error},
                          edges=self.repository.list_provenance_edges(project_id, activity_id=activity_id))

    def trace_answer_evidence(self, project_id, answer_id, citation):
        return self.trace_answer_evidences(project_id, answer_id, [citation])[citation]

    # 一次读取多个编号时复用同一答案的溯源账本与版本缓存。每个分支沿生成时固定的事实、断言和来源定位，保留证据不足时的提示。
    def trace_answer_evidences(self, project_id, answer_id, citations):
        """Project multiple frozen branches with one set of shared reads.

        All caches belong to this call. Never cache mutable answer status across
        requests, and never fall back to a current record for a missing version.
        """
        citations = list(dict.fromkeys(citations))
        if not citations:
            return {}
        activity = self.repository.get_provenance_activity(project_id, answer_id)
        activity = self._require_edge_v1(activity)
        payload = activity['payload']
        for citation in citations:
            if activity['kind'] != 'answer' or citation not in payload.get('offered', ()):
                raise KeyError(citation)
        run_id = payload['run_id']
        retrieval = self.repository.get_provenance_activity(project_id, run_id)
        answer_edges = self.repository.list_provenance_edges(project_id, activity_id=answer_id)
        retrieval_edges = self.repository.list_provenance_edges(project_id, activity_id=run_id)
        branches = {citation: [] for citation in citations}
        used = []
        for edge in answer_edges:
            if edge['relation'] == 'used':
                used.append(edge)
                continue
            citation = edge['payload'].get('citation')
            if citation in branches:
                branches[citation].append(edge)
            elif edge['relation'] == 'cites':
                citation = edge['source_ref'].removeprefix(f'answer:{answer_id}#')
                if citation in branches:
                    branches[citation].append(edge)
        considered = {citation: [] for citation in citations}
        for edge in retrieval_edges:
            citation = edge['payload'].get('citation')
            if edge['relation'] == 'considered' and citation in considered:
                considered[citation].append(edge)
        reader = _TraceReadCache(self.repository, project_id)
        reader.prefetch_versions([edge for edges in branches.values() for edge in edges])
        return {citation: self._trace_branch(
                    project_id, answer_id, citation, activity, retrieval,
                    [*used, *branches[citation]], considered[citation], reader)
                for citation in citations}

    def _trace_branch(self, project_id, answer_id, citation, activity, retrieval,
                      answer_edges, considered, reader):
        payload = activity['payload']
        run_id = payload['run_id']
        request = retrieval['payload']
        offered = self._offered_edge(answer_id, citation, answer_edges)
        graph_edges = [edge for edge in answer_edges
                       if edge['relation'] == 'used' or
                       edge['payload'].get('citation') == citation or
                       (edge['relation'] == 'cites' and
                        edge['source_ref'] == f'answer:{answer_id}#{citation}')]
        considered = [edge for edge in considered
            if edge['relation'] == 'considered'
            and edge['target_ref'] == offered['target_ref']
            and edge['payload'].get('citation') == citation]
        owned = [edge for edge in considered if edge['payload'].get('answer_id') == answer_id]
        graph_edges += owned[:1]
        retrieval_edge_missing = not owned
        citation_status = ('cited' if citation in payload['cited'] else
                           'uncited' if activity['status'] == 'completed' else 'offered')
        projection = _TraceProjection(reader, project_id, graph_edges)
        nodes = projection.nodes() + [
            _node('answer', f'answer:{answer_id}', '答案', activity['status'], activity['started_at'],
                  answer_id=answer_id, mode=payload['mode']),
            _node('answer', f'answer:{answer_id}#{citation}', citation, citation_status,
                  activity['started_at'], answer_id=answer_id, citation=citation),
            _node('retrieval', f'retrieval-run:{run_id}', '检索', retrieval['status'],
                  retrieval['started_at'], run_id=run_id),
        ]
        warnings = [dict(warning) for warning in offered['payload'].get('warnings', ())]
        warnings += [dict(warning) for warning in payload['warnings']]
        warnings += projection.warnings
        if retrieval_edge_missing:
            warnings.append(_warning(
                'retrieval_edge_missing', f'retrieval-run:{run_id}',
                '检索运行缺少该答案证据对应的 considered 关联。'))
        warnings.sort(key=lambda item: (item['node_ref'], item['code'], item['message']))
        return {
            'schema_version': '1.0',
            'subject': {'type': 'answer_evidence', 'ref': f'answer:{answer_id}#{citation}',
                        'answer_id': answer_id, 'citation': citation},
            'answer': {'status': activity['status'], 'citation_status': citation_status},
            'retrieval': {'run_ref': f'retrieval-run:{run_id}', 'query': request['query'],
                          'attribute_conflicts':request.get('attribute_conflicts',[]),
                          'requested_mode': request['requested_mode'], 'active_modes': request['active_modes'],
                          **{key: offered['payload'][key] for key in _TEMPORAL_FIELDS if key in offered['payload']},
                          **{key: offered['payload'][key] for key in ('rank', 'score', 'selected')},
                          **({'retrieval_match': offered['payload']['retrieval_match']}
                             if 'retrieval_match' in offered['payload'] else {})},
            'nodes': sorted(nodes, key=lambda node: (_NODE_ORDER[node['type']], node['ref'])),
            'edges': [{key: edge[key] for key in ('source_ref', 'relation', 'target_ref', 'ordinal', 'payload')}
                      for edge in sorted(graph_edges, key=lambda edge: (edge['ordinal'], edge['source_ref'], edge['target_ref']))],
            'integrity': {'complete': not warnings, 'warnings': warnings},
        }

    # 先确认答案本身曾提供这个引用，再读取它关联的证据链。
    @staticmethod
    def _offered_edge(answer_id, citation, edges):
        matches = [edge for edge in edges
                   if edge['source_ref'] == f'answer:{answer_id}#{citation}'
                   and edge['relation'] == 'offered']
        if len(matches) != 1:
            raise KeyError(citation)
        return matches[0]

    @staticmethod
    def _require_edge_v1(activity):
        """Validate the stored current contract without writing or upgrading it."""
        if activity.get('kind') != 'answer':
            raise KeyError(activity.get('id'))
        payload = activity.get('payload')
        if not isinstance(payload, dict) or payload.get('graph_schema') != 'edge-v1':
            raise ValueError('不支持的答案溯源图格式：必须使用 edge-v1')
        if 'graphs' in payload:
            raise ValueError('答案溯源图 payload 格式无效：不能保存内嵌 graphs')
        run_id = payload.get('run_id')
        offered, cited = payload.get('offered'), payload.get('cited')

        def valid_citations(values):
            return (isinstance(values, list)
                    and all(isinstance(value, str) and _CITATION.fullmatch(value) for value in values)
                    and len(set(values)) == len(values))

        warnings = payload.get('warnings')
        if not (isinstance(run_id, str) and run_id.strip()
                and valid_citations(offered) and valid_citations(cited)
                and set(cited) <= set(offered)
                and isinstance(warnings, list)
                and all(isinstance(warning, dict)
                        and all(isinstance(warning.get(key), str) and warning[key]
                                for key in ('code', 'node_ref', 'message'))
                        for warning in warnings)
                and isinstance(payload.get('answer'), str)
                and 'mode' in payload
                and payload.get('mode') in (None, 'llm', 'evidence_only')):
            raise ValueError('答案溯源图 payload 格式无效')
        return activity


class _SourceCapture:
    """Resolve one offered version without any canonical/current-state fallback."""

    def __init__(self, repository, project_id, occurrence_scope):
        self.repo, self.project = repository, project_id
        self.occurrence_scope = occurrence_scope
        self.occurrence_index = 0
        self.nodes, self.edges, self.warnings = {}, [], []

    def add_node(self, node):
        self.nodes.setdefault(node['ref'], node)
        return node['ref']

    def edge(self, source, relation, target, payload=None):
        self.edges.append({'source_ref': source, 'relation': relation,
                           'target_ref': target, 'payload': payload or {}})

    def warn(self, code, ref, message):
        warning = _warning(code, ref, message)
        if warning not in self.warnings:
            self.warnings.append(warning)

    def capture(self, evidence):
        self.allowed_sources = None
        self.allowed_assertions = None
        if '_allowed_source_version_ids' in evidence:
            allowed = evidence['_allowed_source_version_ids']
            self.allowed_sources = {value for value in allowed if isinstance(value, str)} if isinstance(allowed, list) else set()
        if '_allowed_assertion_ids' in evidence:
            allowed = evidence['_allowed_assertion_ids']
            self.allowed_assertions = {value for value in allowed if isinstance(value, str)} if isinstance(allowed, list) else set()
        version_id = evidence.get('version_id')
        if not isinstance(version_id, str) or not version_id:
            raise ValueError('检索证据缺少不可变 version_id')
        record = self.repo.get_record_version(self.project, version_id)
        if record['id'] != evidence.get('id'):
            raise ValueError('检索证据记录与版本不匹配')
        ref = self.add_node(_node(
            'record_version', f'record-version:{version_id}', _text(record['text']) or record['id'],
            'captured', record['recorded_at'], record_id=record['id'], version=record['version'],
            kind=record['kind'], text_preview=_text(record['text']), valid_from=record.get('valid_from'),
            valid_until=record.get('valid_until'), recorded_at=record['recorded_at'], terminal_reason=None))
        if record['kind'] == 'chunk':
            if self.source_allowed((record.get('metadata') or {}).get('source_version_id')):
                chunk_ref = self.chunk(record)
                self.edge(ref, 'supported-by', chunk_ref)
        elif record['kind'] in {'entity', 'relation', 'attribute'}:
            source_ref=ref
            from ..domain.entity_identity import source_qualified
            proof = (evidence.get('matched_source_context')
                     if source_qualified(record) or evidence.get('matched_source_contexts') else None)
            if proof and proof.get('record_version_id'):
                mapped=self.repo.get_record_version(self.project,proof['record_version_id'])
                target=proof.get('support_fact_id') or record['id']
                events=self.repo.list_assertion_events(self.project,proof['assertion_id'])
                event=next((item for item in events if item['id']==proof['id']),None)
                if (mapped['id']!=target or event is None or event.get('canonical_record_id')!=target
                        or event['to_status']!='accepted' or event.get('decision_version')!=proof['version']):
                    raise ValueError('实体证据来源上下文与精确接受决定不一致')
                mappings=[item for item in self.repo.list_record_version_assertions(self.project,record_version_id=proof['record_version_id'])
                    if item['assertion_id']==proof['assertion_id'] and item['assertion_event_id']==proof['id']]
                if proof.get('support_fact_id'):
                    fact=self.repo.get_record_version(self.project,proof['support_fact_version_id'])
                    if fact['id']!=target or record['id'] not in (fact.get('subject_id'),fact.get('object_id')):
                        raise ValueError('实体参与事实的证据端点不一致')
                    source_ref=self.add_node(_node('record_version','record-version:'+fact['version_id'],_text(fact.get('text')) or fact['id'],
                        'captured',fact['recorded_at'],record_id=fact['id'],version=fact['version'],kind=fact['kind'],
                        text_preview=_text(fact.get('text')),valid_from=fact.get('valid_from'),valid_until=fact.get('valid_until'),
                        recorded_at=fact['recorded_at'],terminal_reason=None))
                    self.edge(ref,'supported-by',source_ref,{'support_kind':'incident_fact','context_id':proof['id'],'context_version':proof['version']})
            else:mappings = self.repo.list_record_version_assertions(self.project, record_version_id=version_id)
            if not mappings:
                self.warn('record_version_support_ambiguous', ref, '历史记录版本缺少可唯一确定的断言支撑映射。')
            else:
                manual = True
                for mapping in mappings:
                    if not self.assertion(source_ref, mapping):
                        manual = False
                if manual:
                    self.nodes[ref]['details']['terminal_reason'] = 'manual_record'
        elif record['kind'] == 'document':
            if self.source_allowed(record['version_id']):
                self.document(record, ref, {'start_char': 0, 'end_char': len(record['text'])}, {})
        if self.allowed_sources is not None and not any(
                edge['relation'] == 'sourced-from' for edge in self.edges):
            self.warn('source_not_eligible', ref, '没有符合本次证据用途的精确文档来源。')
        return {'record_ref': ref, 'nodes': list(self.nodes.values()),
                'edges': self.edges, 'warnings': self.warnings}

    # 问答检索可能只允许访问一部分资料版本。只有来源出现在本次固定的资格范围内，才能沿该证据读到原文。
    def source_allowed(self, version_id):
        return self.allowed_sources is None or version_id in self.allowed_sources

    def assertion(self, record_ref, mapping):
        if self.allowed_assertions is not None and mapping['assertion_id'] not in self.allowed_assertions:
            return False
        assertion_ref = 'assertion:' + mapping['assertion_id']
        try:
            assertion = self.repo.get_assertion(self.project, mapping['assertion_id'])
        except KeyError:
            self.warn('assertion_missing', record_ref, '已映射断言不存在。')
            return False
        if not self.source_allowed(assertion.get('document_version_id')):
            return False
        self.add_node(_node('assertion', assertion_ref, _text(assertion.get('quote')) or '断言',
            assertion['status'], assertion['created_at'], assertion_id=assertion['id'],
            kind=assertion['kind'], status_at_capture=assertion['status'],
            quote=_text(assertion.get('quote'), 1000), start_char=assertion.get('start_char'),
            end_char=assertion.get('end_char')))
        has_source = any(assertion.get(key) for key in (
            'document_id', 'document_version_id', 'chunk_id'))
        self.edge(record_ref, 'supported-by', assertion_ref, {
            'support_origin': 'source' if has_source else 'manual'})
        events = self.repo.list_assertion_events(self.project, assertion['id'])
        event = next((event for event in events if event['id'] == mapping['assertion_event_id']), None)
        if event is None:
            self.warn('assertion_event_missing', assertion_ref, '映射的精确审核事件不存在。')
        else:
            event_ref = self.add_node(_node('review_event', 'review-event:' + event['id'], '审核决定',
                event['to_status'], event['created_at'], event_id=event['id'],
                from_status=event['from_status'], to_status=event['to_status'],
                actor=_text(event['actor']), reason=_text(event['reason'], 1000), created_at=event['created_at']))
            self.edge(assertion_ref, 'decided-by', event_ref)
        if not has_source:
            return True
        if not assertion.get('document_version_id'):
            self.warn('source_version_missing', assertion_ref, '断言来源没有精确文档版本。')
            return False
        matches = [chunk for chunk in self.repo.history(self.project, assertion['chunk_id'])
                   if chunk.get('kind') == 'chunk' and
                   chunk.get('metadata', {}).get('source_version_id') == assertion['document_version_id']
                   ] if assertion.get('chunk_id') else []
        if len(matches) != 1:
            self.warn('chunk_version_missing' if not matches else 'chunk_version_ambiguous',
                      assertion_ref, '无法唯一定位断言所用的片段版本。')
            return False
        chunk = matches[0]
        if chunk.get('source_id') != assertion.get('document_id'):
            self.warn('document_version_mismatch', assertion_ref, '断言与片段的文档身份不匹配。')
            return False
        chunk_ref = self.chunk(chunk, assertion)
        self.edge(assertion_ref, 'extracted-from', chunk_ref)
        return False

    def chunk(self, chunk, anchor=None):
        ref = 'chunk-version:' + chunk['version_id']
        metadata = self._chunk_metadata(chunk.get('metadata'), ref)
        self.add_node(_node('chunk_version', ref, '原文片段',
            'captured', chunk['recorded_at'], record_id=chunk['id'], version_id=chunk['version_id'],
            text_preview=_text(chunk['text']), start_char=metadata.get('start_char'), end_char=metadata.get('end_char')))
        version_id = metadata['source_version_id']
        if version_id is None:
            return ref
        try:
            document = self.repo.get_record_version(self.project, version_id)
        except KeyError:
            self.warn('document_version_missing', ref, '片段所引用的历史文档版本不存在。')
            return ref
        if document['kind'] != 'document' or document['id'] != chunk.get('source_id'):
            self.warn('document_version_mismatch', ref, '片段与历史文档版本身份不匹配。')
            return ref
        if metadata['end_char'] is not None and metadata['end_char'] > len(document['text']):
            metadata['start_char'] = metadata['end_char'] = None
            self.nodes[ref]['details'].update(start_char=None, end_char=None)
            self.warn('source_span_invalid', ref, '片段定位区间超出历史文档范围。')
        self.document(document, ref, anchor or metadata, metadata)
        return ref

    def _chunk_metadata(self, raw, ref):
        """Allow only typed source anchors; metadata itself is untrusted JSON."""
        raw = raw if isinstance(raw, dict) else {}
        start, end = raw.get('start_char'), raw.get('end_char')
        if not (type(start) is int and type(end) is int and 0 <= start < end):
            start = end = None
            self.warn('source_span_invalid', ref, '片段定位区间缺失或无效。')
        metadata = {'start_char': start, 'end_char': end}
        for key, code, message in (
                ('source_version_id', 'source_version_invalid', '片段来源版本标识必须是非空字符串。'),
                ('run_id', 'ingest_run_invalid', '片段摄取运行标识必须是非空字符串。')):
            value = raw.get(key)
            metadata[key] = value if isinstance(value, str) and value.strip() else None
            if key in raw and metadata[key] is None:
                self.warn(code, ref, message)
        if 'source_version_id' not in raw:
            self.warn('source_version_missing', ref, '片段来源没有精确文档版本。')
        return metadata

    def document(self, document, source_ref, anchor, metadata):
        text = document['text']
        start, end = anchor.get('start_char'), anchor.get('end_char')
        valid_span = type(start) is int and type(end) is int and 0 <= start < end <= len(text)
        if not valid_span:
            self.warn('source_span_invalid', source_ref, '来源的定位区间缺失或无效，未提供推测定位。')
            return
        details = {'document_id': document['id'], 'version_id': document['version_id'],
                   'version': document['version'],
                   'title': _text(document.get('metadata', {}).get('title')) or document['id'],
                   **_source_details(document)}
        ref = self.add_node(_node('document_version', 'document-version:' + document['version_id'],
            details['title'], 'captured', document['recorded_at'], **details))
        self.occurrence_index += 1
        occurrence_ref = f'source-occurrence:{self.occurrence_scope}:{self.occurrence_index}'
        self.edge(source_ref, 'sourced-from', occurrence_ref, {
            'start_char': start, 'end_char': end})
        self.edge(occurrence_ref, 'sourced-from', ref)
        run_id = metadata.get('run_id')
        if not run_id:
            return
        try:
            run = self.repo.get_ingest_run(self.project, run_id)
        except KeyError:
            self.warn('ingest_run_missing', ref, '片段所引用的摄取运行不存在。')
            return
        if run['document_id'] != document['id'] or run['document_version_id'] != document['version_id']:
            self.warn('ingest_run_mismatch', ref, '摄取运行与冻结的文档版本不匹配。')
            return
        snapshot = {'run_id': run['id'], 'attempt': run['attempt'], 'status_at_capture': run['status'],
                    'created_at': run['created_at'], 'updated_at_at_capture': run['updated_at']}
        run_ref = self.add_node(_node('ingest_run', 'ingest-run:' + run['id'], '摄取运行',
            run['status'], run['created_at'], **snapshot))
        self.edge(ref, 'processed-by', run_ref, snapshot)


class _TraceReadCache:
    """A project-bound, call-local reader for immutable trace projections."""

    def __init__(self, repository, project):
        self.repo, self.project = repository, project
        self.versions, self.assertions, self.events = {}, {}, {}

    def prefetch_versions(self, edges):
        prefixes = ('record-version:', 'chunk-version:', 'document-version:')
        ids = list(dict.fromkeys(ref.split(':', 1)[1]
            for edge in edges for ref in (edge['source_ref'], edge['target_ref'])
            if ref.startswith(prefixes)))
        self.load_versions(ids)

    def load_versions(self, ids):
        ids = [version for version in dict.fromkeys(ids) if version not in self.versions]
        if ids:
            self.versions.update((row['version_id'], row)
                                 for row in self.repo.records_by_version_ids(self.project, ids))

    def get_record_version(self, project, version):
        if project != self.project or version not in self.versions:
            raise KeyError(version)
        return self.versions[version]

    def get_assertion(self, project, assertion):
        if project != self.project:
            raise KeyError(assertion)
        if assertion not in self.assertions:
            self.assertions[assertion] = self.repo.get_assertion(project, assertion)
        return self.assertions[assertion]

    def list_assertion_events(self, project, assertion):
        if project != self.project:
            raise KeyError(assertion)
        if assertion not in self.events:
            self.events[assertion] = self.repo.list_assertion_events(project, assertion)
        return self.events[assertion]


class _CaptureReadCache(_TraceReadCache):
    """Shared reads only inside the source-capture transaction."""

    def __init__(self, repository, project):
        super().__init__(repository, project)
        self.histories, self.runs, self.mappings = {}, {}, {}

    def get_record_version(self, project, version):
        if project != self.project:
            raise KeyError(version)
        if version not in self.versions:
            self.versions[version] = self.repo.get_record_version(project, version)
        return self.versions[version]

    def history(self, project, record):
        if project != self.project:
            raise KeyError(record)
        if record not in self.histories:
            self.histories[record] = self.repo.history(project, record)
        return self.histories[record]

    def get_ingest_run(self, project, run):
        if project != self.project:
            raise KeyError(run)
        if run not in self.runs:
            self.runs[run] = self.repo.get_ingest_run(project, run)
        return self.runs[run]

    def list_record_version_assertions(self, project, record_version_id):
        if project != self.project:
            raise KeyError(record_version_id)
        if record_version_id not in self.mappings:
            self.mappings[record_version_id] = self.repo.list_record_version_assertions(
                project, record_version_id=record_version_id)
        return self.mappings[record_version_id]


class _TraceProjection:
    """Resolve a frozen edge branch from immutable records and exact event refs."""

    def __init__(self, repository, project_id, edges):
        self.repo, self.project, self.edges = repository, project_id, edges
        self.refs = {ref for edge in edges for ref in (edge['source_ref'], edge['target_ref'])}
        self.warnings = []

    def nodes(self):
        nodes = []
        assertion_events = self._assertion_events()
        for ref in sorted(self.refs):
            try:
                node = self._node(ref, assertion_events)
            except KeyError:
                self.warnings.append(_warning(
                    'frozen_source_missing', ref, '冻结溯源所引用的来源不存在，未使用当前记录替代。'))
                continue
            if node is not None:
                nodes.append(node)
        self._mark_manual_records(nodes)
        return nodes

    def _node(self, ref, assertion_events):
        if ref.startswith('record-version:'):
            record = self.repo.get_record_version(self.project, ref.removeprefix('record-version:'))
            return _node('record_version', ref, _text(record['text']) or record['id'], 'captured',
                record['recorded_at'], record_id=record['id'], version=record['version'],
                kind=record['kind'], text_preview=_text(record['text']),
                valid_from=record.get('valid_from'), valid_until=record.get('valid_until'),
                recorded_at=record['recorded_at'], terminal_reason=None)
        if ref.startswith('chunk-version:'):
            chunk = self.repo.get_record_version(self.project, ref.removeprefix('chunk-version:'))
            metadata = chunk.get('metadata') if isinstance(chunk.get('metadata'), dict) else {}
            start, end = metadata.get('start_char'), metadata.get('end_char')
            if not (type(start) is int and type(end) is int and 0 <= start < end):
                start = end = None
            if end is not None:
                occurrence = next((edge['target_ref'] for edge in self.edges
                                   if edge['source_ref'] == ref
                                   and edge['relation'] == 'sourced-from'
                                   and edge['target_ref'].startswith('source-occurrence:')), None)
                document_ref = next((edge['target_ref'] for edge in self.edges
                                     if edge['source_ref'] == occurrence
                                     and edge['relation'] == 'sourced-from'
                                     and edge['target_ref'].startswith('document-version:')), None)
                if document_ref is None:
                    # Raw metadata cannot restore a span rejected at capture.
                    start = end = None
                else:
                    document = self.repo.get_record_version(
                        self.project, document_ref.removeprefix('document-version:'))
                    if end > len(document['text']):
                        start = end = None
            return _node('chunk_version', ref, '原文片段', 'captured', chunk['recorded_at'],
                record_id=chunk['id'], version_id=chunk['version_id'],
                text_preview=_text(chunk['text']), start_char=start, end_char=end)
        if ref.startswith('document-version:'):
            document = self.repo.get_record_version(self.project, ref.removeprefix('document-version:'))
            title = _text(document.get('metadata', {}).get('title')) or document['id']
            return _node('document_version', ref, title, 'captured', document['recorded_at'],
                document_id=document['id'], version_id=document['version_id'],
                version=document['version'], title=title, source_content='full_version', **_source_details(document))
        if ref.startswith('source-occurrence:'):
            return self._occurrence(ref)
        if ref.startswith('assertion:'):
            assertion = self.repo.get_assertion(self.project, ref.removeprefix('assertion:'))
            event = assertion_events.get(ref)
            status = event['to_status'] if event else None
            current = {}
            if event is None:
                current['current_status'] = assertion['status']
                if not any(warning['code'] == 'assertion_event_missing'
                           and warning['node_ref'] == ref for warning in self.warnings):
                    self.warnings.append(_warning(
                        'assertion_event_missing', ref, '冻结断言缺少精确审核事件，捕获时状态未知。'))
            return _node('assertion', ref, _text(assertion.get('quote')) or '断言', status,
                assertion['created_at'], assertion_id=assertion['id'], kind=assertion['kind'],
                status_at_capture=status, quote=_text(assertion.get('quote'), 1000),
                start_char=assertion.get('start_char'), end_char=assertion.get('end_char'), **current)
        if ref.startswith('review-event:'):
            event = next((item for item in assertion_events.values()
                          if 'review-event:' + item['id'] == ref), None)
            if event is None:
                self.warnings.append(_warning(
                    'frozen_source_missing', ref, '冻结溯源所引用的精确审核事件不存在。'))
                return None
            return _node('review_event', ref, '审核决定', event['to_status'], event['created_at'],
                event_id=event['id'], from_status=event['from_status'], to_status=event['to_status'],
                actor=_text(event['actor']), reason=_text(event['reason'], 1000), created_at=event['created_at'])
        if ref.startswith('ingest-run:'):
            edge = next((edge for edge in self.edges
                         if edge['relation'] == 'processed-by' and edge['target_ref'] == ref), None)
            if edge is None:
                return None
            snapshot = {key: edge['payload'].get(key) for key in (
                'run_id', 'attempt', 'status_at_capture', 'created_at', 'updated_at_at_capture')}
            return _node('ingest_run', ref, '摄取运行', snapshot['status_at_capture'],
                         snapshot['created_at'], **snapshot)
        return None

    def _assertion_events(self):
        result = {}
        for edge in self.edges:
            if edge['relation'] != 'decided-by' or not edge['source_ref'].startswith('assertion:'):
                continue
            assertion_id = edge['source_ref'].removeprefix('assertion:')
            event_id = edge['target_ref'].removeprefix('review-event:')
            try:
                events = self.repo.list_assertion_events(self.project, assertion_id)
            except KeyError:
                events = []
            event = next((item for item in events if item['id'] == event_id), None)
            if event is not None:
                result[edge['source_ref']] = event
            else:
                self.warnings.append(_warning(
                    'assertion_event_missing', edge['source_ref'],
                    '冻结断言所引用的精确审核事件不存在，捕获时状态未知。'))
        return result

    def _occurrence(self, ref):
        incoming = next((edge for edge in self.edges
                         if edge['relation'] == 'sourced-from' and edge['target_ref'] == ref), None)
        outgoing = next((edge for edge in self.edges
                         if edge['relation'] == 'sourced-from' and edge['source_ref'] == ref
                         and edge['target_ref'].startswith('document-version:')), None)
        if incoming is None or outgoing is None:
            return None
        document = self.repo.get_record_version(
            self.project, outgoing['target_ref'].removeprefix('document-version:'))
        text = document['text']
        start, end = incoming['payload'].get('start_char'), incoming['payload'].get('end_char')
        valid_span = type(start) is int and type(end) is int and 0 <= start < end <= len(text)
        if not valid_span:
            start = end = None
            self.warnings.append(_warning(
                'source_span_invalid', ref, '冻结来源的定位区间缺失或无效，未提供推测定位。'))
        title = _text(document.get('metadata', {}).get('title')) or document['id']
        return _node('source_occurrence', ref, '原文定位', 'captured' if valid_span else 'unresolved', document['recorded_at'],
            document_id=document['id'], version_id=document['version_id'], version=document['version'],
            title=title, source_content='full_version', start_char=start, end_char=end, **_source_details(document),
            excerpt_before=text[max(0, start - 240):start] if valid_span else '',
            highlight=text[start:min(end, start + 1000)] if valid_span else '',
            excerpt_after=text[end:end + 240] if valid_span else '')

    def _mark_manual_records(self, nodes):
        outgoing = {}
        for edge in self.edges:
            outgoing.setdefault(edge['source_ref'], []).append(edge)
        assertion_refs = {node['ref'] for node in nodes if node['type'] == 'assertion'}
        for node in nodes:
            if node['type'] != 'record_version':
                continue
            support_edges = [edge for edge in outgoing.get(node['ref'], ())
                             if edge['relation'] == 'supported-by'
                             and edge['target_ref'] in assertion_refs]
            if support_edges and all(edge['payload'].get('support_origin') == 'manual'
                                     for edge in support_edges):
                node['details']['terminal_reason'] = 'manual_record'
