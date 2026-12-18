"""Explicit, selected knowledge intake into published terms or a working draft.

Previews are pure reads. A confirmed selection and its receipt share the draft
CAS transaction; immutable discovery runs provide the request identity ledger.
"""
from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
from threading import Lock
from time import monotonic
import os
import secrets

from httpx import HTTPError, HTTPStatusError
from rdflib import Literal, RDF, RDFS, URIRef
from rdflib.namespace import OWL, SKOS

from .discovery_term_groups import PublishedTermIndex, read_term_bindings
from .intake_vocabulary import IntakeVocabulary, has_chinese_label, suggest_type_equivalences
from .ontology import Ontology
from .ontology_discovery import (
    _candidates, _iri, _materialize_candidates, _materialized_candidate_ids,
    _reuse_materialized_records,
)
from .ontology_drafts_core import (
    EDITABLE_STATES, RevisionConflict, StaleBase, StaleSource, ValidationChanged,
    ValidationFailed, _fingerprint, _status_guard,
)
from .ontology_operations import canonical_graph_diff
from ..core.logging import log_operation
from ..domain.ontology_names import canonical_name
from ..repository.discovery_run_store import DiscoveryRunConflict
from ..repository.page_reads import PageReads
from ..utils.attributes import primitive_datatype


LOG = logging.getLogger(__name__)
_PROCESS_PREVIEW_KEY = secrets.token_bytes(32)


def _sign_preview(token, key):
    return hmac.new(key, b'ontology-intake-preview\0' + token.encode(), hashlib.sha256).hexdigest()


def _preview_fingerprint(digest, equivalences, key, *, labels=None):
    decisions = {'equivalences': equivalences, 'labels': labels} if labels else equivalences
    encoded = json.dumps(decisions, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    token = digest + '.' + urlsafe_b64encode(encoded.encode('utf-8')).decode('ascii')
    return token + '.' + _sign_preview(token, key)


def _preview_term_decisions(fingerprint, key):
    """Replay the preview's model decisions without another external call."""
    if '.' not in fingerprint:
        return {}, {}
    try:
        token, _, signature = fingerprint.rpartition('.')
        if len(token) > 1_000_000 or not hmac.compare_digest(_sign_preview(token, key), signature):
            raise ValueError
        _, _, encoded = token.partition('.')
        decisions = json.loads(urlsafe_b64decode(encoded))
        labels = {}
        if isinstance(decisions, dict) and 'labels' in decisions:
            decisions, labels = decisions.get('equivalences'), decisions['labels']
        for mapping in (decisions, labels):
            if (not isinstance(mapping, dict) or len(mapping) > 10_000
                    or not all(isinstance(value, str) for value in mapping.values())):
                raise ValueError
        return decisions, labels
    except (ValueError, TypeError) as exc:
        raise ValidationChanged('类型归并预览已变化，请重新预览') from exc


def materialized_records(repository, project_id, *, snapshot=None):
    """Attach current candidate identities from canonical assertion decisions."""
    kinds = ['entity', 'relation', 'attribute']
    if snapshot is None:
        records = repository.current_records(project_id, kinds=kinds)
        assertions = repository.list_assertions(project_id, status='accepted')
    else:
        records = (row for row in snapshot['records'] if row['kind'] in kinds)
        assertions = (row for row in snapshot['assertions'] if row['status'] == 'accepted')
    by_record = {}
    for assertion in assertions:
        if assertion.get('canonical_record_id'):
            by_record.setdefault(assertion['canonical_record_id'], []).append(assertion['id'])
    return [{**record, 'metadata': {**{k: v for k, v in record.get('metadata', {}).items()
                if k not in {'discovery_candidate_id', 'discovery_candidate_ids'}},
            'discovery_candidate_ids': by_record.get(record['id'], [])}}
            for record in records if not record.get('metadata', {}).get('_deleted')]


def prepare_intake_facts(repository, project_id, records, candidates, *, publication_ontology=None,
                         snapshot=None):
    """Prepare canonical facts and original source assertion acceptances once."""
    from .formal_writes import FormalFactWriter
    if snapshot is None:
        record_ids = {record[key] for record in records for key in ('id', 'source_id') if record.get(key)}
        record_ids.update(candidate[key] for candidate in candidates
                          for key in ('document_id', 'assertion_document_id', 'assertion_chunk_id')
                          if candidate.get(key))
        snapshot = repository.discovery_write_snapshot(project_id, sorted(record_ids))
    existing = {x['id']: x for x in snapshot['records']}
    assertions = {x['id']: x for x in snapshot['assertions']}
    candidates = {x['id']: x for x in candidates}
    unique, targets = {}, {}
    explicit = []
    fields = ('id', 'kind', 'document_id', 'document_version_id', 'chunk_id',
              'source_hash', 'start_char', 'end_char', 'quote', 'payload', 'actor')
    for record in records:
        if record['id'] in existing and existing[record['id']].get('metadata', {}).get('_deleted'):
            raise StaleSource('关联正式事实已删除，请先通过知识治理恢复或重新解析来源')
        unique[record['id']] = record
        for candidate_id in _materialized_candidate_ids([record]) & candidates.keys():
            candidate = candidates.get(candidate_id)
            assertion_id = candidate.get('assertion_id') if candidate else None
            assertion = assertions.get(assertion_id)
            if assertion is None:
                raise StaleSource('候选缺少当前来源断言，请重新解析来源资料')
            if assertion_id in targets:
                if targets[assertion_id] != record['id']:
                    raise StaleSource('同一来源断言关联了不同事实')
                continue
            targets[assertion_id] = record['id']
            if assertion['status'] == 'accepted':
                if assertion['canonical_record_id'] != record['id']:
                    raise StaleSource('来源断言已关联不同的正式事实')
                continue
            if assertion['status'] != 'pending':
                raise StaleSource('来源断言已撤回或拒绝')
            explicit.append({**{key: assertion.get(key) for key in fields},
                             'canonical_record_id': record['id']})
    new = [record for id, record in unique.items() if id not in existing]
    return FormalFactWriter(repository).prepare('adopt_discovery', project_id,
        explicit, {x['id']: 0 for x in new},
        {'records': new, 'suppress_auto_assertions': True}, snapshot=snapshot,
        publication_ontology=publication_ontology)


KINDS = {'entity': 'class', 'relation': 'relation', 'attribute': 'attribute'}


@dataclass
class _SelectionInputs:
    mappings: dict
    overlay: str
    draft_operations: list
    records: list
    materialized_candidate_ids: set


@dataclass
class _IntakeSelection:
    baseline: str
    draft: dict | None
    overlay: str
    draft_operations: list
    page_inputs: dict
    candidates_by_id: dict
    candidates: list


# Immutable discovery runs keep the response only so an idempotent retry can
# return the original receipt. The live response also carries the full draft
# (including every effective operation) and the whole candidate snapshot; both
# are already stored separately on the run and must not be duplicated into
# ``intake_result`` — a 578-candidate run was 51 MB, and every subsequent
# inventory/preview/confirm re-read and re-decoded it.
_REPLAY_RESULT_DROP = frozenset({'associated_fact_scope'})
_REPLAY_DRAFT_KEYS = ('id', 'project_id', 'status', 'revision', 'title',
                      'base_ontology_id', 'published_ontology_id', 'source_kind',
                      'created_at', 'updated_at', 'submitted_at', 'validated_at')
_PREVIEW_CACHE_LIMIT = 4
_PREVIEW_TTL_SECONDS = 300
_PREVIEW_CACHE_MAX_CANDIDATES = 2000


def intake_receipt_response(result):
    """Project the same small draft receipt on first confirmation and replay."""
    draft = result['draft']
    return {
        'draft': {key: draft[key] for key in _REPLAY_DRAFT_KEYS if key in draft},
        'receipt': result['receipt'],
    }


def _replay_result(result):
    """Return a compact copy of the intake response suitable for persistence.

    The first (non-replay) call still returns the full response; only the stored
    copy is trimmed so reading runs stays cheap.
    """
    if not isinstance(result, dict):
        return result
    slim = {key: value for key, value in result.items()
            if key not in _REPLAY_RESULT_DROP}
    draft = slim.get('draft')
    if isinstance(draft, dict):
        slim['draft'] = {key: draft.get(key) for key in _REPLAY_DRAFT_KEYS
                         if key in draft}
    return slim


RDF_KINDS = {'class': OWL.Class, 'relation': OWL.ObjectProperty,
             'attribute': OWL.DatatypeProperty}
MAPPING_GROUPS = {'entity': 'entity_types', 'relation': 'relation_types',
                  'attribute': 'attributes'}


def source_context(candidates):
    documents = {}
    for candidate in candidates:
        document_id = candidate.get('document_id')
        if not document_id:
            continue
        reference = documents.setdefault(document_id, {
            'document_id': document_id,
            'expected_document_version_id': candidate.get('document_version_id'),
            'candidate_ids': [],
        })
        reference['candidate_ids'].append(candidate['id'])
    return {
        'documents': list(documents.values()),
    }


def intake_run_ids(context):
    """Read the explicitly attached intake runs."""
    ids = [x.get('discovery_run_id') for x in context.get('intake_bindings') or []]
    return list(dict.fromkeys(x for x in ids if x))


def materialization_context(records, existing):
    """Read the affected fact component without rewriting historical records.

    Selected dependencies alone omit sibling attributes and incoming relations
    that can change SHACL cardinality/path results. Follow both relation endpoints
    so the validator sees complete connected context, including endpoint types.
    Unrelated historical components retain their original ontology identity.
    """
    by_id = {record['id']: record for record in [*records, *existing]
             if not (record.get('metadata') or {}).get('_deleted')}
    adjacent = {}
    for record in by_id.values():
        endpoints = ([record['id']] if record['kind'] == 'entity' else
                     [record.get('subject_id'), record.get('object_id')])
        for endpoint in endpoints:
            if endpoint:
                adjacent.setdefault(endpoint, []).append(record)
    pending = [endpoint for record in records for endpoint in (
        [record['id']] if record['kind'] == 'entity' else
        [record.get('subject_id'), record.get('object_id')]) if endpoint]
    visited, included = set(), set()
    while pending:
        endpoint = pending.pop()
        if endpoint in visited:
            continue
        visited.add(endpoint)
        for record in adjacent.get(endpoint, []):
            included.add(record['id'])
            if record['kind'] == 'relation':
                pending.extend(value for value in (
                    record.get('subject_id'), record.get('object_id')) if value)
    return [record for key, record in by_id.items() if key in included]


def validation_details(ontology, report, records, existing):
    """Describe the records and field behind each failed preview constraint."""
    from ..core.time import normalize_time
    from ..domain.applicability import normalize_applicability

    by_id = {record['id']: record for record in records}
    existing_ids = {record['id'] for record in existing}
    instant, context = report.get('valid_at'), report.get('applicability_context') or {}

    def reference(record):
        return {'label': record.get('text') or '未命名知识', 'existing': record['id'] in existing_ids,
                'candidate_ids': sorted(_materialized_candidate_ids([record]))}

    def label(iri):
        return str(ontology.graph.value(URIRef(iri), RDFS.label) or '') if iri else ''

    def in_context(record):
        start = normalize_time(record.get('valid_from'))
        end = normalize_time(record.get('valid_until'))
        if instant and ((start and instant < start) or (end and instant >= end)):
            return False
        scope = normalize_applicability((record.get('metadata') or {}).get('applicability'))
        return all(scope[key]['mode'] != 'specific' or value in scope[key]['values']
                   for key, value in context.items())

    details = []
    for error in report.get('errors') or []:
        focus = by_id.get(error.get('record_id'))
        path = error.get('path')
        row = {'focus': reference(focus) if focus else None,
               'field_label': label(path) or error.get('path_label') or label(focus.get('type') if focus else None),
               'constraint': error.get('constraint'), 'related': []}
        if path and focus:
            row['related'] = [reference(record) for record in records if record.get('type') == path
                              and record.get('subject_id') == focus['id'] and in_context(record)]
            if not row['related'] and path in (focus.get('properties') or {}):
                value = focus['properties'][path]
                row['related'] = [{**reference(focus), 'label': f'{row["field_label"]} = {value}'}]
        if not row['constraint'] and focus:
            message = error.get('message') or ''
            for key, predicate, endpoint in (('subject_id', RDFS.domain, '起点' if focus['kind'] == 'relation' else '所属实体'),
                                             ('object_id', RDFS.range, '终点')):
                if message.startswith(f'{key} 类型 '):
                    entity = by_id.get(focus.get(key), {})
                    expected = [label(value) for value in ontology.constraint_types(URIRef(focus['type']), predicate)]
                    row['message'] = f'{endpoint}「{entity.get("text") or "未命名实体"}」的类型为「{label(entity.get("type")) or "未命名类型"}」'
                    if names := '、'.join(name for name in expected if name):
                        row['message'] += f'，定义要求「{names}」'
                    break
            else:
                if error.get('code') == 'unknown_term':
                    row['message'] = '对应的本体术语不可用'
                elif message.startswith(('属性值类型', '属性 datatype')):
                    row['message'] = '属性值的数据类型不符合定义'
                elif message.startswith(('缺少关系端点', '缺少属性主体')):
                    row['message'] = '找不到关联实体'
        details.append(row)
    return details


def published_terms(turtle):
    ontology = Ontology(turtle)
    result = []
    for kind, rdf_kind in RDF_KINDS.items():
        nodes = set(ontology.graph.subjects(RDF.type, rdf_kind))
        if kind == 'class':
            nodes.update(ontology.graph.subjects(RDF.type, RDFS.Class))
        for node in nodes:
            if ontology.is_active_term(node):
                result.append({'iri': str(node), 'kind': kind,
                    'label': str(next(ontology.graph.objects(node, RDFS.label), node))})
    return sorted(result, key=lambda x: (x['kind'], x['label'], x['iri']))


def assert_intake_sources(repository, project_id, context):
    """Assertions can be withdrawn independently of their source document JSON."""
    ids = intake_run_ids(context)
    by_id = repository.intake_source_snapshots(project_id, ids)
    runs, missing_run = [], None
    for run_id in ids:
        try:
            runs.append((run_id, by_id[run_id]))
        except KeyError as exc:
            # A later missing run must not hide an earlier stale snapshot.
            missing_run = exc
            break
    snapshots = [run.get('assertion_snapshots') or [] for _, run in runs]
    batchable = all(isinstance(group, (list, tuple)) and all(
        isinstance(expected, dict) and isinstance(expected.get('id'), str)
        for expected in group) for group in snapshots)
    # Malformed persisted snapshots must fail at their original validation
    # point, after the preceding run checks, with the original exception.
    assertions = None
    if batchable:
        assertion_ids = [expected['id'] for group in snapshots for expected in group]
        assertions = repository.get_assertions(project_id, assertion_ids) if assertion_ids else {}
    for run_id, run in runs:
        if run['status'] != 'draft_created':
            raise StaleSource('关联候选运行已不再等待本草案发布', details={'run_id': run_id})
        for expected in run.get('assertion_snapshots') or []:
            try:
                assertion = (repository.get_assertion(project_id, expected['id'])
                             if assertions is None else assertions[expected['id']])
            except KeyError as exc:
                raise StaleSource('关联候选断言已撤回') from exc
            if _fingerprint(assertion) != expected['fingerprint']:
                raise StaleSource('关联候选断言已发生变化', details={'candidate_id': expected['id']})
    if missing_run is not None:
        raise missing_run
    return [run for _, run in runs]


def close_intake_runs(repository, project_id, context):
    for run_id in intake_run_ids(context):
        run = repository.get_discovery_run(project_id, run_id)
        if run['status'] != 'draft_created':
            continue
        resolved = {x['candidate_id'] for x in run.get('candidate_outcomes') or []}
        repository.transition_discovery_run(project_id, run_id, 'draft_created', 'closed',
            candidate_outcomes=[{'candidate_id': x['candidate_id'], 'status': 'skipped',
                'reason_code': 'draft_closed'} for x in run['candidate_bindings']
                if x['candidate_id'] not in resolved])


class OntologyIntake:
    def __init__(self, service):
        self.service = service
        self.repository = service.data
        self.drafts = service.ontology_drafts(publish=True)
        self._preview_key = os.getenv('KG_JWT_SECRET', '').encode() or _PROCESS_PREVIEW_KEY
        self._preview_cache = OrderedDict()
        self._preview_cache_lock = Lock()

    @staticmethod
    def _preview_cache_identity(p, request, result):
        return (
            p, result.get('source_fingerprint'), result.get('preview_fingerprint'),
            tuple(request['candidate_ids']), request.get('expected_ontology_id'),
            request.get('target_draft_id'), request.get('expected_revision'),
            request.get('create_new_draft', False), request.get('name'),
            tuple(sorted((request.get('confirmed_mappings') or {}).items())),
            request.get('infer_hierarchy', False),
        )

    def _remember_preview(self, key, state, prepared):
        with self._preview_cache_lock:
            self._preview_cache[key] = (monotonic() + _PREVIEW_TTL_SECONDS, state, prepared)
            self._preview_cache.move_to_end(key)
            if len(self._preview_cache) > _PREVIEW_CACHE_LIMIT:
                self._preview_cache.popitem(last=False)

    def _recall_preview(self, p, request):
        key = self._preview_cache_identity(p, request, request)
        with self._preview_cache_lock:
            entry = self._preview_cache.get(key)
            if entry is None:
                return None
            expires, state, prepared = entry
            if expires <= monotonic():
                del self._preview_cache[key]
                return None
        current = PageReads(self.repository).intake_dependency_signature(p, request.get('target_draft_id'))
        return prepared if current == state else None

    def inventory(self, p, *, document_id=None, batch_id=None, run_id=None, offset=0, limit=100):
        with self.repository.independent_read_view() as repository:
            versions = repository.list_ontologies(p)
            parent = versions[-1] if versions else None
            turtle = parent['turtle'] if parent else ''
            terms = published_terms(turtle)
            term_index = PublishedTermIndex(turtle, read_term_bindings(repository, p, parent['id'] if parent else None))
            runs = repository.list_intake_runs(p)
            scope = {key: value for key, value in (
                ('document_id', document_id), ('run_id', run_id), ('batch_id', batch_id))
                if value is not None}
            reads = PageReads(repository)
            if scope:
                inputs = reads.discovery_inputs(p, **scope)
                candidates = [x for x in _candidates(inputs['documents'], inputs['assertions']) if x.get('kind') in KINDS]
                processed = _materialized_candidate_ids(inputs['materialized'])
            else:
                candidates, materialized = reads.discovery_directory(p, dependencies=True)
                candidates = [x for x in candidates if x.get('kind') in KINDS]
                processed = _materialized_candidate_ids(materialized)
            scope_note = None
            if batch_id is not None or run_id is not None:
                # Scope precedes dependency expansion: an unrelated run cannot
                # keep a materialized entity selectable through its endpoints.
                candidates = [x for x in candidates
                    if x.get('document_id') == x.get('assertion_document_id')
                    and (document_id is None or x.get('document_id') == document_id)]
                verified = reads.discovery_candidate_ids(p,
                    [x['id'] for x in candidates], batch_id=batch_id, run_id=run_id)
                candidates = [x for x in candidates if x['id'] in verified]
                scope_note = ('仅展示来源可核实的当前候选；缺少完整来源记录的候选未展示。'
                    if candidates else
                    '此范围没有可核实的当前候选；原处理结果可能已被重新处理替换，或缺少完整来源记录。')
            required_by = {}
            for candidate in candidates:
                if candidate['id'] in processed:
                    continue
                endpoints = ([candidate.get('subject_id'), candidate.get('object_id')]
                    if candidate['kind'] == 'relation' else [candidate.get('entity_id')]
                    if candidate['kind'] == 'attribute' else [])
                for endpoint in endpoints:
                    if endpoint:
                        required_by.setdefault(endpoint, []).append(candidate['id'])
            linked = {}
            for run in runs:
                if not run.get('unified_draft_id'):
                    continue
                accepted_ids = set(run.get('accepted_candidate_ids') or [])
                confirmed = {binding['candidate_id']: {
                    'target_iri': binding['target_iri'], 'target_kind': binding['target_kind']}
                    for binding in run.get('candidate_bindings') or []
                    if binding.get('binding_kind') == 'existing'
                    and binding.get('candidate_id') in accepted_ids}
                for candidate in run.get('candidate_snapshot') or []:
                    link = {'draft_id': run['unified_draft_id'], 'run_id': run['id'], 'status': run['status']}
                    if candidate['id'] in confirmed:
                        link['confirmed_mapping'] = confirmed[candidate['id']]
                    linked.setdefault(candidate['id'], []).append(link)
            items = []
            for candidate in candidates:
                dependency = candidate['kind'] == 'entity' and candidate['id'] in required_by
                if candidate['id'] in processed and not dependency:
                    continue
                if document_id and candidate.get('document_id') != document_id:
                    continue
                items.append(candidate)
            items.sort(key=lambda x: (x.get('document_id') or '', x['id']))
            documents = {}
            for item in items:
                key = item.get('document_id') or ''
                group = documents.setdefault(key, {
                    'document_id': key, 'document_title': item.get('document_title') or key,
                    'total': 0, 'pending_count': 0, 'draft_count': 0, 'dependency_count': 0})
                group['total'] += 1
                materialized = item['id'] in processed
                awaiting_draft = not materialized and any(
                    link['status'] == 'draft_created' for link in linked.get(item['id'], ()))
                group['draft_count' if awaiting_draft else 'pending_count'] += 1
                group['dependency_count'] += int(materialized)
            directory = list(documents.values())
            summary = {'document_count': len(directory), **{key: sum(group[key] for group in directory)
                for key in ('total', 'pending_count', 'draft_count', 'dependency_count')}}
            page = items[offset:offset + limit]
            if page and not scope:
                details = reads.discovery_inputs(p, document_ids={x['document_id'] for x in page})
                index = {(x['document_id'], x['id']): x for x in
                         _candidates(details['documents'], details['assertions'])}
                page = [index[x['document_id'], x['id']] for x in page]
            page = [{**x, 'suggested_mapping': term_index.match(x),
                     'linked_drafts': linked.get(x['id'], []), 'materialized': x['id'] in processed,
                     'dependency_candidate': x['kind'] == 'entity' and x['id'] in required_by,
                     'required_by': sorted(set(required_by.get(x['id'], [])))} for x in page]
            return {'items': page, 'total': len(items),
                    'documents': directory, 'summary': summary,
                    'offset': offset, 'limit': limit, 'published_terms': terms,
                    'expected_ontology_id': parent['id'] if parent else None,
                    'scope_note': scope_note}

    def _selection(self, p, request):
        self.repository.get_project(p)
        ids = request['candidate_ids']
        selected_ids = set(ids)
        if not ids or len(ids) != len(selected_ids):
            raise ValueError('请选择不重复的候选 ID')
        parent_id = self.repository.current_ontology_id(p)
        if request.get('expected_ontology_id') != parent_id:
            raise StaleBase('正式本体发布已变化，请重新预览')
        baseline = self.repository.get_ontology(p, parent_id)['turtle'] if parent_id else ''
        target_id = request.get('target_draft_id')
        new_draft = request.get('create_new_draft', False)
        if target_id and new_draft:
            raise ValueError('请选择现有草案或另建草案，不能同时选择')
        draft = None
        overlay = baseline
        target_operations = []
        if target_id:
            draft = self.drafts.store.get(p, target_id)
            self.drafts._assert_revision(draft, request.get('expected_revision'))
            _status_guard(draft, EDITABLE_STATES, '加入本轮修改')
            self.drafts._check_current(p, draft, draft['revision'])
            if draft['base_ontology_id'] != parent_id:
                raise StaleBase('所选草案不是基于当前正式发布，不能直接加入新候选')
            overlay, target_operations = self.drafts._ontology_for_draft(p, draft)
        elif request.get('expected_revision') is not None:
            raise ValueError('预期修订必须与目标草案一同提交')
        inputs = PageReads(self.repository).discovery_selection_inputs(p, ids)
        by_id = {x['id']: x for x in _candidates(inputs['documents'], inputs['assertions'])
                 if x.get('kind') in KINDS}
        if missing := selected_ids - set(by_id):
            raise StaleSource('所选候选已不存在', details={'candidate_ids': sorted(missing)})
        selected = [by_id[x] for x in sorted(ids)]
        mappings = request.get('confirmed_mappings') or {}
        if request.get('infer_hierarchy'):
            raise ValueError('选择加入采用确定性结构建议；父类发现请在草案中显式发起')
        if set(mappings) - selected_ids:
            raise ValueError('确认映射只能引用本次所选候选')
        return _IntakeSelection(baseline, draft, overlay, target_operations, inputs, by_id, selected)

    def _plan(self, p, request, *, compared_candidates=None):
        selection = self._selection(p, request)
        baseline, draft, overlay = selection.baseline, selection.draft, selection.overlay
        selected, by_id = selection.candidates, selection.candidates_by_id
        if compared_candidates is not None and _fingerprint(selected) != compared_candidates:
            raise StaleSource('类型归并期间所选候选已变化，请重新预览')
        ids = request['candidate_ids']
        selected_ids = set(ids)
        parent_id = request.get('expected_ontology_id')
        target_id = request.get('target_draft_id')
        new_draft = request.get('create_new_draft', False)
        mappings = request.get('confirmed_mappings') or {}
        equivalences = request.get('type_equivalences') or {}
        terms = published_terms(baseline)
        formal = {x['iri']: x for x in terms}
        term_index = PublishedTermIndex(baseline, read_term_bindings(self.repository, p, parent_id))
        overlay_ontology = Ontology(overlay)
        desired_ontology = Ontology.from_graph(overlay_ontology.graph)
        graph = desired_ontology.graph
        vocabulary = IntakeVocabulary(selected, graph, mappings)
        vocabulary.validate(equivalences)
        localized_labels = vocabulary.localized_labels(equivalences, request.get('type_labels') or {})
        original = set(graph)
        bindings, conflicts, dependencies = [], [], []
        normalized_types = {}
        already_bound = set()
        for run in self.repository.overlapping_intake_bindings(p, ids):
            overlap = set(run.get('accepted_candidate_ids') or []) & selected_ids
            if not overlap:
                continue
            if run.get('unified_draft_id') == target_id:
                already_bound.update(overlap)
            else:
                conflicts.append({'candidate_id': sorted(overlap)[0],
                    'code': 'candidate_bound_to_other_draft',
                    'message': '所选候选已关联另一份待处理草案，请先处理原绑定',
                    'draft_id': run.get('unified_draft_id')})
        if selected_ids <= already_bound:
            conflicts.append({'candidate_id': sorted(ids)[0], 'code': 'candidate_already_bound',
                'message': '本次所选候选均已加入目标草案，可继续编辑现有变更，无需重复加入',
                'draft_id': target_id})
        map_groups = {group: {} for group in MAPPING_GROUPS.values()}
        mapping_candidates = {}
        definition_candidates = {}
        datatypes = {}
        visible_candidates = _materialized_candidate_ids(selection.page_inputs['materialized'])
        for candidate in selected:
            kind = KINDS[candidate['kind']]
            label = str(candidate.get('proposed_type') or '').strip()
            if not label:
                conflicts.append({'candidate_id': candidate['id'], 'code': 'missing_type',
                                  'message': '候选缺少结构名称'})
                continue
            if candidate.get('assertion_status') in {'rejected', 'withdrawn', 'retired'}:
                conflicts.append({'candidate_id': candidate['id'], 'code': 'source_withdrawn',
                                  'message': '候选来源断言已撤回或拒绝'})
            elif not candidate.get('assertion_id'):
                conflicts.append({'candidate_id': candidate['id'], 'code': 'source_assertion_missing',
                                  'message': '候选缺少当前来源断言，请重新解析来源资料'})
            elif candidate.get('assertion_status') == 'accepted' and candidate['id'] not in visible_candidates:
                conflicts.append({'candidate_id': candidate['id'], 'code': 'canonical_fact_unavailable',
                                  'message': '关联正式事实已不可见，请先在知识治理中处理'})
            iri = mappings.get(candidate['id'])
            if iri:
                if iri not in formal or formal[iri]['kind'] != kind:
                    conflicts.append({'candidate_id': candidate['id'], 'code': 'invalid_published_mapping',
                                      'message': '映射必须指向当前已发布且启用的同类术语', 'target_iri': iri})
                    continue
                binding_kind = 'existing'
            else:
                if suggested := term_index.match(candidate):
                    conflicts.append({'candidate_id': candidate['id'], 'code': 'mapping_confirmation_required',
                        'message': '请核对并明确确认正式术语映射', 'suggested_iri': suggested['target_iri']})
                    continue
                raw_label = label
                possible = vocabulary.resolve(kind, label, equivalences)
                if len(possible) > 1:
                    conflicts.append({'candidate_id': candidate['id'], 'code': 'ambiguous_type_name',
                        'message': '此类型名或别名指向多个已有定义，请先核对术语映射',
                        'target_label': label})
                    continue
                term = possible[0] if possible else {}
                identity_label = term.get('label', label)
                known_iri = term.get('iri')
                label = identity_label if known_iri else localized_labels.get(
                    kind + ':' + canonical_name(identity_label), identity_label)
                matches = [x for x in terms if x['kind'] == kind and
                           (x['label'] == label or x['iri'] in (known_iri, candidate.get('iri')))]
                if matches:
                    conflicts.append({'candidate_id': candidate['id'], 'code': 'mapping_confirmation_required',
                        'message': '请核对并明确确认正式术语映射', 'suggested_iri': matches[0]['iri']})
                    continue
                iri = known_iri or str(_iri(f'urn:knowledge:ontology:{p}:', identity_label))
                binding_kind = 'proposed'
                node = URIRef(iri)
                other_kinds = [k for k, rdf in RDF_KINDS.items()
                               if (node, RDF.type, rdf) in graph and k != kind]
                if other_kinds:
                    other_candidate = next((definition_candidates[iri, other_kind] for other_kind in other_kinds
                                            if (iri, other_kind) in definition_candidates), None)
                    conflicts.append({'candidate_id': candidate['id'], 'code': 'term_kind_conflict',
                                      'message': '同一术语身份不能属于不同定义种类', 'target_iri': iri,
                                      'target_label': str(graph.value(node, RDFS.label) or label),
                                      'other_candidate_id': other_candidate,
                                      'definition_source': ('selection' if other_candidate else
                                                            'published' if iri in formal or not target_id else 'draft'),
                                      'existing_kinds': other_kinds})
                    continue
                if not known_iri and (node, RDF.type, RDF_KINDS[kind]) not in graph:
                    graph.add((node, RDF.type, RDF_KINDS[kind]))
                    graph.add((node, RDFS.label, Literal(label, lang='zh')))
                    graph.add((node, RDFS.comment, Literal(f'由所选资料候选提出的{label}；发布前核对适用范围。', lang='zh')))
                    definition_candidates[iri, kind] = candidate['id']
                elif not overlay_ontology.is_active_term(node):
                    conflicts.append({'candidate_id': candidate['id'], 'code': 'draft_term_retired',
                                      'message': '目标定义已停用，需明确恢复后再加入', 'target_iri': iri,
                                      'target_label': str(graph.value(node, RDFS.label) or label)})
                if label != raw_label:
                    normalized = normalized_types.setdefault((kind, iri), {
                        'kind': kind, 'target_iri': iri, 'label': label, 'aliases': set(),
                        'separable_keys': set()})
                    normalized['aliases'].add(raw_label)
                    source_key = kind + ':' + canonical_name(raw_label)
                    if source_key in equivalences:
                        normalized['separable_keys'].update((source_key, equivalences[source_key]))
                    if (canonical_name(label) != canonical_name(raw_label)
                            and not any(str(value) == raw_label for value in graph.objects(node, SKOS.altLabel))):
                        language = 'zh' if has_chinese_label(raw_label) else 'en' if raw_label.isascii() else None
                        graph.add((node, SKOS.altLabel, Literal(raw_label, lang=language)))
            group = map_groups[MAPPING_GROUPS[candidate['kind']]]
            mapping_name = candidate['proposed_type']
            mapping_key = (kind, canonical_name(mapping_name))
            previous_mapping = mapping_candidates.get(mapping_key)
            if previous_mapping and previous_mapping[1] != iri:
                conflicts.append({'candidate_id': candidate['id'], 'code': 'mapping_conflict',
                                  'message': '同名候选在本次确认中映射至不同身份',
                                  'target_iri': iri, 'target_label': label,
                                  'other_candidate_id': previous_mapping[0],
                                  'other_target_iri': previous_mapping[1], 'other_target_label': label})
            group[mapping_name] = iri
            mapping_candidates[mapping_key] = (candidate['id'], iri)
            bindings.append({'candidate_id': candidate['id'], 'target_iri': iri,
                'target_kind': kind, 'binding_kind': binding_kind,
                'required_operation_ids': [], 'optional_operation_ids': []})
            roles = ('subject', 'object') if kind == 'relation' else ('entity',) if kind == 'attribute' else ()
            for role in roles:
                endpoint = candidate.get(role + '_id')
                related = by_id.get(endpoint, {})
                reference = {key: related.get(key) for key in ('id', 'kind', 'text', 'proposed_type', 'document_id', 'document_title')} if related else None
                issue = {'candidate_id': endpoint or '', 'required_by': candidate['id'],
                         'endpoint_role': role, 'related_candidate': reference}
                if not endpoint or endpoint not in selected_ids or by_id.get(endpoint, {}).get('kind') != 'entity':
                    dependencies.append({**issue, 'code': 'dependency_missing', 'message': '请明确选择同批关联实体候选'})
                elif by_id[endpoint].get('document_version_id') != candidate.get('document_version_id'):
                    dependencies.append({**issue, 'code': 'dependency_source_mismatch',
                                         'message': '关联实体候选必须属于同一来源文档版本'})
            if kind == 'attribute' and binding_kind == 'proposed':
                try:
                    datatype = primitive_datatype(candidate.get('value'))
                except ValueError as exc:
                    conflicts.append({'candidate_id': candidate['id'], 'code': 'invalid_datatype', 'message': str(exc)})
                    continue
                previous = datatypes.get(iri)
                datatypes[iri] = (datatype, candidate['id'])
                existing = list(graph.objects(URIRef(iri), RDFS.range))
                if previous and previous[0] != datatype:
                    conflicts.append({'candidate_id': candidate['id'], 'code': 'datatype_conflict',
                                      'message': '所选属性值需要不同数据类型', 'datatype': datatype,
                                      'other_candidate_id': previous[1], 'expected_datatypes': [previous[0]]})
                elif existing and existing != [URIRef(datatype)]:
                    conflicts.append({'candidate_id': candidate['id'], 'code': 'datatype_conflict',
                                      'message': '属性数据类型与已有定义不同', 'datatype': datatype,
                                      'expected_datatypes': sorted(map(str, existing))})
                elif not existing:
                    graph.add((URIRef(iri), RDFS.range, URIRef(datatype)))
        for candidate in selected:
            if candidate['kind'] != 'attribute':
                continue
            attribute = map_groups['attributes'].get(candidate.get('proposed_type'))
            entity = by_id.get(candidate.get('entity_id'), {})
            domain = map_groups['entity_types'].get(entity.get('proposed_type'))
            if attribute and domain and candidate['id'] not in mappings:
                graph.add((URIRef(attribute), RDFS.domain, URIRef(domain)))
        # Only append new triples; all pre-existing manual structure survives.
        assert original <= set(graph)
        operations = canonical_graph_diff(
            overlay_ontology, desired_ontology, published=parent_id is not None)
        suggestions = [{**{key: op.get(key) for key in ('action', 'target_iri', 'before', 'after')},
                        'fingerprint': _fingerprint({key: op.get(key) for key in ('action', 'target_iri', 'before', 'after')})}
                       for op in operations]
        proposed = [x for x in bindings if x['binding_kind'] == 'proposed']
        reusable = [x for x in bindings if x['binding_kind'] == 'existing']
        existing = materialized_records(self.repository, p)
        processed = _materialized_candidate_ids(existing)
        relevant = [x for x in existing if _materialized_candidate_ids([x]) & selected_ids]
        fact_context = relevant
        binding_by_id = {x['candidate_id']: x for x in bindings}
        for record in relevant:
            for candidate_id in _materialized_candidate_ids([record]) & selected_ids:
                binding = binding_by_id.get(candidate_id)
                if binding and record.get('type') != binding['target_iri']:
                    conflicts.append({'candidate_id': candidate_id, 'code': 'materialized_mapping_changed',
                        'message': '此候选已有不同映射的正式事实；不能通过再次确认隐式改写',
                        'target_iri': binding['target_iri'], 'other_target_iri': record.get('type'),
                        'existing_fact_label': record.get('text')})
        fact_outcomes = []
        if conflicts or dependencies:
            for candidate in selected:
                issue = next((x for x in conflicts if x.get('candidate_id') == candidate['id']), None)
                dependency = next((x for x in dependencies if x.get('required_by') == candidate['id']), None)
                fact_outcomes.append({'candidate_id': candidate['id'], 'outcome': 'blocked',
                    'reason_code': issue['code'] if issue else 'missing_dependency' if dependency else 'selection_blocked',
                    'message': issue['message'] if issue else dependency['message'] if dependency else '请先处理本次选择中的映射或依赖冲突'})
        else:
            materialization = {'id': target_id or 'preview', 'candidate_snapshot': selected, 'mappings': map_groups}
            records, skipped = _materialize_candidates(p, materialization, parent_id or '__PREVIEW__', repository=self.repository)
            records = _reuse_materialized_records(records, existing, processed)
            # Required fields may only be satisfied by another selected fact;
            # validating the entity prefix would drop a valid complete selection.
            accepted = records
            fact_context = materialization_context(accepted, existing)
            report = desired_ontology.validate_timeline(fact_context)
            if not report['conforms']:
                conflicts.append({'code': 'ontology_validation_failed',
                    'message': '所选事实与现有知识合并后未通过本体校验，请核对约束和冲突事实',
                    'report': report, 'validation_details': validation_details(
                        desired_ontology, report, fact_context, existing)})
            accepted_ids = _materialized_candidate_ids(accepted)
            for candidate in selected:
                candidate_id = candidate['id']
                skip = next((x for x in skipped if x.get('candidate_id') == candidate_id), None)
                if not report['conforms']:
                    outcome, code, message = 'blocked', 'ontology_validation_failed', conflicts[-1]['message']
                elif candidate_id not in accepted_ids:
                    outcome, code, message = 'skip', 'ontology_validation_failed', (skip or {}).get('reason', '所选事实未通过最终结构校验')
                elif candidate_id in processed:
                    outcome, code, message = 'reuse', 'already_materialized', '复用此候选已有的正式事实'
                elif proposed or target_id:
                    outcome = 'pending'
                    code = 'requires_approved_structure' if proposed else 'requires_draft_publication'
                    message = ('按当前建议可通过校验；仍须关联结构最终获批，发布时重新核对' if proposed else
                               '类型已正式发布；确认后加入目标草案，等待该草案发布时处理')
                else:
                    outcome, code, message = 'add', 'published_mapping_valid', '已通过当前正式结构校验，确认后新增事实'
                fact_outcomes.append({'candidate_id': candidate_id, 'outcome': outcome, 'reason_code': code, 'message': message})
        target = {'draft_id': target_id, 'revision': draft['revision'] if draft else None,
                  'base_ontology_id': parent_id, 'create_new_draft': new_draft}
        source_hash = _fingerprint({'project_id': p, 'candidates': selected,
            'baseline': _fingerprint(baseline), 'mappings': mappings,
            **({'type_equivalences': equivalences} if equivalences else {}),
            **({'type_labels': localized_labels} if localized_labels else {})})
        fingerprint = _fingerprint({'source': source_hash, 'target': target,
            'name': request.get('name'), 'suggestions': suggestions,
            'fact_context': sorted((x['id'], x.get('version_id')) for x in fact_context),
            'fact_outcomes': fact_outcomes,
            'target_operations': [x['fingerprint'] for x in selection.draft_operations]})
        warnings = [{'code': 'draft_terms_unpublished', 'message': '加入草案不等于正式发布；关联事实仅在获批结构下处理'}] if proposed else []
        result = {'target': target, 'candidate_ids': sorted(ids), 'suggestions': suggestions,
            'associated_fact_scope': selected, 'new': proposed, 'reused': reusable,
            'normalized_types': [{**item, 'aliases': sorted(item['aliases']),
                                  'separable_keys': sorted(item['separable_keys'])}
                                 for _, item in sorted(normalized_types.items())],
            'fact_outcomes': fact_outcomes,
            'conflicts': conflicts, 'warnings': warnings, 'missing_dependencies': dependencies,
            'source_fingerprint': source_hash,
            'preview_fingerprint': (_preview_fingerprint(fingerprint, equivalences, self._preview_key,
                                                         labels=localized_labels)
                                    if target_id or new_draft else fingerprint),
            'can_add': bool((target_id or (proposed and new_draft)) and not conflicts and not dependencies),
            'can_confirm_reuse': bool(reusable and not proposed and not conflicts and not dependencies
                                      and not target_id and not new_draft)}
        return result, draft, _SelectionInputs(map_groups, overlay, selection.draft_operations, existing, processed)

    def preview(self, p, request, *, retain_plan=False):
        compared_candidates = None
        normalization_warning = None
        draft_target = request.get('create_new_draft') or request.get('target_draft_id')
        if draft_target:
            from .llm_runtime import project_llm, using_llm
            model = project_llm(self.service.llm_models, p)
            if model.configured:
                with self.repository.read_snapshot():
                    selection = self._selection(p, request)
                    compared_candidates = _fingerprint(selection.candidates)
                    vocabulary = IntakeVocabulary(selection.candidates, Ontology(selection.overlay).graph,
                                                  request.get('confirmed_mappings'))
                try:
                    with using_llm(self, model), log_operation(LOG, '候选术语模型归并'):
                        equivalences, label_suggestions, failed_kinds = suggest_type_equivalences(model, vocabulary)
                    if failed_kinds:
                        labels = {'class': '实体类型', 'relation': '关系类型'}
                        failed = '和'.join(labels[kind] for kind in failed_kinds)
                        normalization_warning = (
                            f'{failed}的模型归并未完成，相关类型按同名和已有别名预览。'
                            '请人工核对近义术语后再确认。'
                        )
                except (HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
                    status = exc.response.status_code if isinstance(exc, HTTPStatusError) else '-'
                    LOG.warning('草案候选类型语义归并失败 · 异常=%s HTTP=%s · 保留原类型预览',
                                type(exc).__name__, status)
                    equivalences = {}
                    label_suggestions = {}
                    normalization_warning = '模型归并未完成，本次按同名和已有别名预览。请人工核对近义术语后再确认。'
                separate = set(request.get('separate_type_keys') or ())
                equivalences = {source: target for source, target in equivalences.items()
                                if source not in separate and target not in separate}
                request = {**request, 'type_equivalences': equivalences, 'type_labels': label_suggestions}
            else:
                normalization_warning = '默认模型未配置，本次仅核对同名和已有别名；请在确认前核对近义类型。'
        state = None
        # 用同一读取快照核对选中候选、目标草案、已发布术语与原文版本。返回的指纹用于稍后确认画面上看到的内容。
        with log_operation(LOG, '候选预览本地计算'), self.repository.read_snapshot():
            prepared = self._plan(p, request, compared_candidates=compared_candidates)
            result = prepared[0]
            if retain_plan and result['can_add'] and len(request['candidate_ids']) <= _PREVIEW_CACHE_MAX_CANDIDATES:
                state = PageReads(self.repository).intake_dependency_signature(p, request.get('target_draft_id'))
        if state is not None:
            self._remember_preview(self._preview_cache_identity(p, request, result), state, prepared)
        if normalization_warning:
            result['warnings'].append({'code': 'semantic_normalization_unavailable',
                'message': normalization_warning})
        return result

    @staticmethod
    def _request_identity(p, request, actor, intent, actor_identity=None):
        key = request.get('idempotency_key', '').strip()
        if not key:
            raise ValueError('idempotency_key 不能为空')
        identity = actor_identity or actor
        # 幂等标识包含项目、审核账号与请求键。发生网络重试时可以识别同一人的原操作，另用请求摘要判断是否重用了键但更换了内容。
        run_id = 'intake-' + hashlib.sha256(f'{p}\0{identity}\0{key}'.encode()).hexdigest()
        return run_id, _fingerprint({'project_id': p, 'request': request,
                                    'actor_identity': identity, 'intent': intent})

    def _replay(self, p, run_id, request_hash):
        try:
            run = self.repository.get_discovery_run(p, run_id)
        except KeyError:
            return None
        if run.get('intake_request_hash') != request_hash:
            raise DiscoveryRunConflict('同一请求身份已用于不同写入意图', run_id=run_id)
        return deepcopy(run['intake_result'])

    # 确认时基于已经预览的输入重取计划，避免将新出现的候选混入原有选择。
    def _frozen_plan(self, p, request):
        equivalences, labels = _preview_term_decisions(request.get('preview_fingerprint') or '', self._preview_key)
        if prepared := self._recall_preview(p, request):
            return prepared
        result, draft, inputs = self._plan(p, {**request, 'type_equivalences': equivalences, 'type_labels': labels})
        if request.get('source_fingerprint') != result['source_fingerprint']:
            raise StaleSource('所选来源已变化，请重新预览')
        if request.get('preview_fingerprint') != result['preview_fingerprint']:
            raise ValidationChanged('加入预演已变化，请重新预览')
        return result, draft, inputs

    def _run(self, p, run_id, request_hash, result, mappings, bindings, receipt, response, *,
             draft_id=None, frozen_sources=None, processed=None):
        candidates = result['associated_fact_scope']
        if frozen_sources is None:
            frozen_sources = self.drafts._refresh_source_context(p, source_context(candidates))['documents']
        assertion_ids = [candidate['assertion_id'] for candidate in candidates if candidate.get('assertion_id')]
        by_id = self.repository.get_assertions(p, assertion_ids) if assertion_ids else {}
        assertions = []
        for candidate in candidates:
            if candidate.get('assertion_id'):
                assertion = by_id[candidate['assertion_id']]
                assertions.append({'id': assertion['id'], 'fingerprint': _fingerprint(assertion)})
        if processed is None:
            processed = _materialized_candidate_ids(materialized_records(self.repository, p))
        return {'id': run_id, 'project_id': p,
            'source_fingerprint': result['source_fingerprint'],
            'base_ontology_id': result['target']['base_ontology_id'],
            'candidate_snapshot': candidates, 'accepted_candidate_ids': result['candidate_ids'],
            'candidate_bindings': bindings, 'mappings': mappings,
            'materialized_candidate_ids': sorted(processed & set(result['candidate_ids'])),
            'status': 'draft_created' if draft_id else 'ready_to_finalize',
            'unified_draft_id': draft_id, 'intake_request_hash': request_hash,
            'intake_receipt': receipt, 'intake_result': _replay_result(response),
            'assertion_snapshots': assertions, 'source_documents': frozen_sources}

    def add(self, p, request, *, actor, actor_identity=None, compact_response=False,
            receipt_only=False):
        run_id, request_hash = self._request_identity(p, request, actor, 'add', actor_identity)
        # 在正式确认事务内先检查已有回执，重复请求可直接复用成功结果。没有回执时再按照当前状态核验预览。
        with log_operation(LOG, '候选确认事务'), self.repository.intake_transaction():
            if replay := self._replay(p, run_id, request_hash):
                return replay
            with log_operation(LOG, '候选确认复核预览'):
                result, draft, inputs = self._frozen_plan(p, request)
            if not result['can_add']:
                raise ValidationFailed('所选候选尚不能加入草案', details=result)
            selection = request.get('selected_suggestion_fingerprints')
            suggestions = result['suggestions']
            if selection is not None:
                known = {x['fingerprint'] for x in suggestions}
                if set(selection) - known:
                    raise ValidationChanged('所选结构建议已变化')
                suggestions = [x for x in suggestions if x['fingerprint'] in selection]
            new_context = self.drafts._refresh_source_context(p, source_context(result['associated_fact_scope']))
            if draft is None:
                # 确认阶段才可能创建新草案。审核人浏览候选或取消预览时，项目不会因此多出草案。
                draft = self.drafts.create(p, request.get('expected_ontology_id'), 'manual',
                    request.get('name') or '本轮结构补充', actor)
            context = deepcopy(draft.get('source_context') or {})
            references = {x['document_id']: x for x in context.get('documents') or []}
            for reference in new_context['documents']:
                old = references.get(reference['document_id'])
                if old:
                    reference = {**reference}
                    reference['candidate_ids'] = sorted(set(old.get('candidate_ids') or []) | set(reference['candidate_ids']))
                    for key in ('candidate_fingerprints', 'candidate_statuses'):
                        reference[key] = {**old.get(key, {}), **reference.get(key, {})}
                references[reference['document_id']] = reference
            context['documents'] = list(references.values())
            context.setdefault('intake_bindings', []).append({'discovery_run_id': run_id,
                'selected_candidate_ids': result['candidate_ids'], 'request_id': run_id,
                'source_fingerprint': result['source_fingerprint'], 'actor': actor})
            working, previous = inputs.overlay, inputs.draft_operations
            # The draft guards every accumulated source, but new operations are
            # attributed only to this explicitly confirmed selection.
            # 新操作只关联本轮明确选中的自由发现候选。草案仍累积历次来源用于发布校验，逐条证据则只归到对应本体术语。
            source_draft = {**draft, 'source_kind': 'discovery', 'source_context': new_context}
            # Scope each operation's evidence to the candidates bound to its
            # target term instead of attaching the entire confirmed batch to
            # every operation. The batch-wide list is still authoritative; this
            # only narrows which subset each operation declares.
            bindings_by_target = {}
            for binding in [*result['new'], *result['reused']]:
                bindings_by_target.setdefault(binding['target_iri'], []).append(
                    binding['candidate_id'])
            candidates_by_id = {candidate['id']: candidate
                                for candidate in result['associated_fact_scope']}
            authoritative = self.drafts._authoritative_evidence(source_draft, {})
            evidence_order = {reference: position for position, reference in enumerate(authoritative)}
            document_evidence = {}
            for reference in authoritative:
                if reference.startswith('document-version:'):
                    document_evidence.setdefault(reference.split(':', 2)[1], []).append(reference)

            # 由每个目标术语绑定的候选回溯资料版本。这样审核人查看某项变更时，能定位相关候选与原文，而无需在整批资料中逐条寻找。
            def scoped_evidence(candidate_ids):
                keep = {f'candidate:{candidate_id}' for candidate_id in candidate_ids}
                documents = {candidates_by_id[candidate_id].get('document_id')
                             for candidate_id in candidate_ids
                             if candidate_id in candidates_by_id
                             and candidates_by_id[candidate_id].get('document_id')}
                keep.intersection_update(evidence_order)
                for document_id in documents:
                    keep.update(document_evidence.get(document_id, ()))
                return sorted(keep, key=evidence_order.__getitem__)

            commands = []
            scoped_by_target = {target: scoped_evidence(ids) for target, ids in bindings_by_target.items()}
            for suggestion in suggestions:
                command = {**suggestion, 'reason': '明确选择资料候选加入本轮修改'}
                if evidence_refs := scoped_by_target.get(suggestion.get('target_iri')):
                    command['evidence_refs'] = evidence_refs
                commands.append(command)
            with log_operation(LOG, '候选确认编译草案操作'):
                compiled = self.drafts._compile_intake_commands(p, source_draft, commands, Ontology(working))
            with log_operation(LOG, '候选确认批量保存操作'):
                saved = self.drafts.store.append_operations(p, draft['id'], compiled,
                                                            summary=receipt_only)
            operations_by_target = {(row['target_iri'], row['action']): row['id']
                                    for row in [*previous, *saved]}
            bindings = deepcopy([*result['new'], *result['reused']])
            for binding in bindings:
                if binding['binding_kind'] == 'existing':
                    continue
                actions = {'create_term', 'set_datatype'} if binding['target_kind'] == 'attribute' else {'create_term'}
                for action in actions:
                    operation_id = operations_by_target.get((binding['target_iri'], action))
                    if operation_id is None:
                        raise ValidationFailed('所选建议缺少关联事实必需的结构操作', details={'candidate_id': binding['candidate_id'], 'action': action})
                    binding['required_operation_ids'].append(operation_id)
            updated = self.drafts._cas(p, draft['id'], draft['revision'], {
                'source_context': context, 'validation_report': None,
                'validation_fingerprint': None, 'validated_at': None, 'submitted_at': None})
            # The intake client only needs the draft identity from this response
            # and reloads the full draft afterwards. Building the complete
            # preview here reapplied every accumulated operation (≈7s and ~49MB
            # for a 578-candidate batch), so the transport layer may request a
            # compact draft. Service callers keep the full preview by default.
            if receipt_only:
                current = updated
            elif compact_response:
                current = {**updated, 'draft': updated, 'operations': saved}
            else:
                current = self.drafts._preview(p, updated)
            created_targets = {row['target_iri'] for row in saved if row['action'] == 'create_term'}
            receipt = {'request_id': run_id, 'draft_id': draft['id'], 'revision': updated['revision'],
                'run_id': run_id, 'structure': {'added': len(saved), 'reused': sum(
                    b['target_iri'] not in created_targets for b in bindings)},
                'facts': {'selected': len(bindings), 'pending': len(bindings)},
                'index': {'status': 'not_requested'}}
            response = {**result, 'suggestions': suggestions, 'draft': current, 'receipt': receipt}
            run = self._run(p, run_id, request_hash, result, inputs.mappings, bindings, receipt, response,
                            draft_id=draft['id'], frozen_sources=new_context['documents'],
                            processed=inputs.materialized_candidate_ids)
            self.repository.create_discovery_run(p, run)
            return response

    def confirm_reuse(self, p, request, *, actor, actor_identity=None):
        run_id, request_hash = self._request_identity(p, request, actor, 'reuse', actor_identity)
        with self.repository.intake_transaction():
            if replay := self._replay(p, run_id, request_hash):
                return replay
            result, draft, inputs = self._frozen_plan(p, request)
            if draft is not None or request.get('create_new_draft') or not result['can_confirm_reuse']:
                raise ValidationFailed('只复用正式术语的确认不能建立或使用结构草案', details=result)
            parent_id = request['expected_ontology_id']
            parent = self.repository.get_ontology(p, parent_id)
            existing = inputs.records
            processed = inputs.materialized_candidate_ids
            source = {'id': run_id, 'candidate_snapshot': result['associated_fact_scope'], 'mappings': inputs.mappings}
            proposed, skipped = _materialize_candidates(p, source, parent_id, repository=self.repository)
            proposed = _reuse_materialized_records(proposed, existing, processed)
            accepted = proposed
            report = Ontology(parent['turtle']).validate_timeline(
                materialization_context(accepted, existing))
            if not report['conforms']:
                raise ValidationFailed(
                    '所选事实与现有知识合并后未通过本体校验，请核对约束和冲突事实',
                    details={'report': report})
            validation = {'conforms': True, 'accepted_count': len(accepted),
                          'skipped_count': len(skipped)}
            existing_ids = {x['id'] for x in existing}
            fact_plan = prepare_intake_facts(self.repository, p, accepted, result['associated_fact_scope'])
            written = self.repository.execute_formal_write(fact_plan)
            saved = list({x['id']: x for x in written['accepted_records'] if x['id'] not in existing_ids}.values())
            materialized = _materialized_candidate_ids(accepted)
            batch = {'run_id': run_id, 'selected': len(result['candidate_ids']),
                'added': len(saved), 'reused': len(set(result['candidate_ids']) & materialized) - len(saved),
                'skipped': len(set(result['candidate_ids']) - materialized)}
            # Durable projection work uses the same existing outbox as ontology publication.
            from ..core.time import utc_now
            job_id = f'ontology-sync:{run_id}'
            self.repository.save_artifact('ontology_sync_job', {'id': job_id, 'project_id': p,
                'status': 'pending', 'ontology_id': parent_id, 'draft_id': None,
                'fingerprint': result['source_fingerprint'], 'record_ids': [x['id'] for x in saved],
                'created_at': utc_now(), 'completed_at': None})
            receipt = {'request_id': run_id, 'ontology': {'id': parent_id, 'published': False},
                'facts': {**{k: batch[k] for k in ('selected', 'added', 'reused', 'skipped')}, 'per_batch': [batch]},
                'index': {'task_id': job_id, 'status': 'pending'}, 'validation': validation,
                'skipped_candidates': skipped}
            response = {**result, 'receipt': receipt}
            run = self._run(p, run_id, request_hash, result, inputs.mappings, result['reused'], receipt, response)
            self.repository.create_discovery_run(p, run)
            self.repository.transition_discovery_run(p, run_id, 'ready_to_finalize', 'finalized_no_change',
                candidate_outcomes=[{'candidate_id': x, 'status': 'materialized' if x in materialized else 'skipped',
                    'reason_code': 'materialized' if x in materialized else 'ontology_validation_failed'} for x in result['candidate_ids']])
            return response
