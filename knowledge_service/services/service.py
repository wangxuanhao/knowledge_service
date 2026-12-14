"""共享同一存储、范围与本体规则的应用操作。"""
from __future__ import annotations

import json
import hashlib
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4
from contextlib import contextmanager, nullcontext
from copy import copy, deepcopy

from ..core.logging import copy_log_context, log_context, project_operation
from ..core.net import external_client
from ..core.llm_config import completion_options, current_llm
from .llm_runtime import llm_operation

from ..models import IngestSettings, RecordWrite
from ..domain.applicability import (
    dimension_mode, dimension_values, matches_applicability,
    normalize_applicability,
)
from ..domain.formal_facts import SOURCE_METADATA
from .ontology import Ontology, UnknownOntologyTerm, match_query_expansion
from .retrieval import RetrievalEngine
from . import structure_pending
from ..utils.ingest_runs import readiness
from ..core.time import normalize_time, utc_now
from ..utils.diagnostics import event, stage, timed
from ..utils.attributes import primitive_datatype
from .api_workflows import ApplicationData

SYSTEM = {'project_id', 'version', 'version_id', 'recorded_at', 'superseded_at', 'embedding', 'embedding_model'}

LOG = logging.getLogger('knowledge_service.service')


def _write_record(raw):
    row = RecordWrite.model_validate(raw).model_dump(exclude_none=True)
    row['metadata'].pop('_manual_actor', None)
    row.setdefault('id', str(uuid4()))
    return row


def _normalize_write_interval(row):
    for key in ('valid_from', 'valid_until'):
        row[key] = normalize_time(row.get(key))
    if row['valid_from'] and row['valid_until'] and row['valid_from'] >= row['valid_until']:
        raise ValueError('业务时间区间必须具有正时长')


def _attach_write_source(row, source, *, inherit_metadata=True):
    if inherit_metadata:
        metadata = deepcopy({key: value for key, value in source.get('metadata', {}).items()
                             if key not in ('review_candidates', 'discovery_candidates')})
        row['metadata'] = {**metadata, **row['metadata']}
    row['metadata']['source_version_id'] = source.get('version_id')


def _is_unanchored_ledger_record(record):
    if (not isinstance(record, dict) or record.get('kind') not in structure_pending.KNOWLEDGE_KINDS
            or record.get('source_id') or record.get('properties')):
        return False
    metadata = record.get('metadata', {})
    return (isinstance(metadata, dict) and not SOURCE_METADATA.intersection(metadata)
            and all(isinstance(key, str) and (not key.startswith('_') or key == '_manual_actor')
                    for key in metadata))


# 源码文件指纹缓存：checkpoint 指纹在每片抽取时都要参与计算，但源码文件在
# 进程生命周期内不会变。原先每片都 read_bytes 三个整文件并 sha256，切片越多
# 纯 IO 越线性放大。缓存键带 mtime_ns + size，文件变化立即失效。
_SOURCE_FILE_FINGERPRINTS = {}
_SOURCE_FILE_FINGERPRINTS_LOCK = threading.Lock()


def _source_file_fingerprint(path):
    path = Path(path)
    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _SOURCE_FILE_FINGERPRINTS_LOCK:
        cached = _SOURCE_FILE_FINGERPRINTS.get(key)
    if cached is not None:
        return cached
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with _SOURCE_FILE_FINGERPRINTS_LOCK:
        _SOURCE_FILE_FINGERPRINTS[key] = digest
    return digest



def _withdrawn_conflict_owners(snapshot, conflict_actions):
    """Prove withdrawn identities from the CAS-protected authority snapshot.

    Only reject-only conflict closure may omit an identity that once had an
    accepted declaration and now has no active accepted identity support.
    Legacy direct declarations stay conservative; metadata flags prove nothing.
    """
    records = {row['id']: row for row in snapshot['records']}
    rejected = {decision['attribute_id'] for action in conflict_actions or []
                if action.get('kind') == 'conflict_set_resolve' and action.get('decisions')
                and all(item.get('decision') == 'reject' for item in action['decisions'])
                for decision in action['decisions']}
    owners = {row['subject_id'] for record_id in rejected if (row := records.get(record_id))
              and row.get('kind') == 'attribute' and row.get('metadata', {}).get('_quarantined')}
    identity_assertions = {row['id']: row for row in snapshot.get('assertions', [])
                           if row['kind'] == 'entity'}
    historical = {event.get('canonical_record_id') for event in snapshot.get('assertion_events', [])
                  if event['assertion_id'] in identity_assertions and event.get('to_status') == 'accepted'}
    historical |= {mapping['record_id'] for mapping in snapshot.get('record_version_assertions', [])
                   if mapping['assertion_id'] in identity_assertions}
    active = set()
    for assertion in identity_assertions.values():
        if assertion['status'] != 'accepted':
            continue
        document_id = assertion.get('document_id')
        document = records.get(document_id)
        if document_id is None or (document and document['kind'] == 'document'
                                    and not document.get('metadata', {}).get('_deleted')):
            active.add(assertion.get('canonical_record_id'))
    return owners & historical - active


class OntologyValidationError(ValueError):
    """简洁的任务错误，结构化细节保留在文档收据上。"""
    def __init__(self, errors):
        self.errors=list(errors)
        examples='；'.join(str(item.get('message',item)) for item in self.errors[:3])
        suffix=f'；示例：{examples}' if examples else ''
        super().__init__(f'本体校验未通过，共 {len(self.errors)} 条{suffix}')


def public(record):
    return {k: v for k, v in record.items() if k != 'embedding'}


def _same_processing_receipt(prior, document):
    if not prior or prior.get('kind') != 'document':
        return False
    if any(prior.get(key) != document.get(key) for key in ('text', 'valid_from', 'valid_until')):
        return False
    task_fields = {'active_stage', 'uploaded_at'}
    return ({key: value for key, value in prior['metadata'].items() if key not in task_fields}
            == {key: value for key, value in document['metadata'].items() if key not in task_fields})


class KnowledgeService:
    def __init__(self, repository, encoder, milvus_store=None,
                 projection_drain=None):
        self.repository = repository
        from .llm_models import LLMModels
        self.llm_models = LLMModels(repository)
        self.data = ApplicationData(repository)
        self.encoder = encoder
        self.milvus_store = milvus_store
        self.projection_drain = projection_drain
        self.vector_connector = None
        self.lock = threading.RLock()
        self._ontology_cache_lock = threading.RLock()
        self._ontology_label_cache = {}
        self._ontology_expansion_cache = {}
        self._ontology_family_cache = {}
        self._structure_pending_cache = {}

    @contextmanager
    def independent_read_view(self):
        """Keep bounded data and ontology presentation on one read snapshot."""
        with self.repository.independent_read_view() as repository:
            if repository is self.repository:
                yield self
                return
            reader = copy(self)
            reader.repository = repository
            reader.data = ApplicationData(repository)
            yield reader

    def semantica_snapshot(self, rows, valid_at):
        """Return the Semantica projection without exposing the adapter to HTTP."""
        from ..integrations.semantica_adapter import snapshot
        return snapshot(rows, valid_at)

    def embedding_for(self, project_id, *, pending=False, document=False, allow_fallback=True):
        models = getattr(self, 'embedding_models', None)
        if models is not None:
            if not allow_fallback:
                return models.resolve(project_id, pending=pending, document=document, allow_fallback=False)[1]
            return models.encoder(project_id, pending=pending, document=document)
        return getattr(self, 'document_encoder', None) if document else self.encoder

    def entity_resolver(self, project_id=None):
        """Use the current Milvus connection for every entity matching request."""
        from .entity_resolution import EntityResolver
        encoder = self.encoder if project_id is None else self.embedding_for(project_id)
        return EntityResolver(self.repository, encoder, self.milvus_store)

    def ontology_drafts(self, *, publish=False):
        """Construct the governed ontology workflow inside the service layer."""
        from .ontology_drafts import OntologyDrafts
        drafts = OntologyDrafts(self.repository, publisher=self.repository if publish else None)
        drafts.llm_models = self.llm_models
        return drafts

    def reconnect_vector_store(self, force=False):
        """Retry a failed startup connection through the composition boundary."""
        with self.lock:
            if self.milvus_store is not None and not force:
                try:
                    ping = getattr(self.milvus_store, 'ping', None)
                    if ping is None or ping():
                        return self.milvus_store
                except Exception:
                    force = True
            if force and self.milvus_store is not None:
                try:
                    self.milvus_store.close()
                finally:
                    self.milvus_store = None
            if self.milvus_store is None and callable(self.vector_connector):
                self.milvus_store = self.vector_connector()
                capabilities = getattr(self, 'runtime_capabilities', None)
                if capabilities is not None:
                    capabilities.milvus_store = self.milvus_store
                    if self.milvus_store is not None:
                        capabilities.milvus_error = None
            return self.milvus_store

    def structure_pending_ontology(self, project_id):
        """当前（最新）版本的 ``Ontology`` 对象，「结构待定」判断用；随本体版本签名缓存。

        为什么要缓存：``scoped`` 是共享的成本中心，每个请求都会路过；
        本体是整段 Turtle，重复解析会把"顺手标一下"变成性能问题。
        为什么只认当前本体：概念一进本体就要自动解除待定，判据只能盯当前的那一版。
        签名只用版本 ID 列表，不必为一次比对读回全部历史 Turtle。
        """
        signature = self.repository.ontology_version_signature(project_id)
        with self._ontology_cache_lock:
            cached = self._structure_pending_cache.get(project_id)
            if cached and cached[0] == signature:
                return cached[1]
        from ..repository import OntologyNotPublished
        try:
            ontology = (Ontology(self.repository.get_ontology(project_id)['turtle'])
                        if signature else Ontology(''))
        except OntologyNotPublished:
            ontology = Ontology('')
        with self._ontology_cache_lock:
            self._structure_pending_cache[project_id] = (signature, ontology)
        return ontology

    def annotate_structure_pending(self, project_id, rows):
        """给范围内的知识记录补「结构待定」推导态（口径见 services/structure_pending.py）。

        只在这里做一次：网页、问答、图谱、检索读的都是同一份 ``scoped`` 结果，
        各自再判一遍必然出现"两个地方说法不一样"。
        """
        if not any(row.get('kind') in structure_pending.KNOWLEDGE_KINDS for row in rows):
            return 0
        return structure_pending.annotate(self.structure_pending_ontology(project_id), rows)

    def structure_pending_report(self, project_id):
        """收件箱数据：现在还缺哪些概念、各被多少条知识用到（只读，不改任何东西）。"""
        rows = self.scoped(project_id, {'kinds': list(structure_pending.KNOWLEDGE_KINDS)})
        ontology = self.structure_pending_ontology(project_id)
        versions = self.repository.list_ontologies(project_id)
        return {**structure_pending.summary(ontology, rows, project_id=project_id),
                'ontology_id': versions[-1]['id'] if versions else None}

    def _latest(self, project_id):
        return self.repository.current_records(project_id)

    def _timeline_check(self, project_id, version, prospective, relation_constraint_mode='strict',*,quarantine_conflicts=None,before_graph=None):
        """对某个本体版本重算一次"时间一致性 + 结构待定"检查。

        返回 ``(ontology, relevant, own_unknown, pending_ids, report)``：

        * ``relevant`` —— 这次要看这个版本的记录（该版本的全部记录，加上被本次改动
          牵到的端点记录：端点类型变了会让关系失效，不能静默放过）；
        * ``own_unknown`` —— 逐条："它自己的类型在本体里查不到"时缺的是哪些术语；
        * ``pending_ids`` —— 结构待定（含端点传染），**不参与约束校验**（C1 口径）；
        * ``report`` —— ``validate_timeline`` 在**剔掉待定记录之后**的结论。

        抽出来是因为 **C2 受控重分类的预演要给出和真正写入一模一样的结论**：
        两处各写一套校验，迟早出现"预演说没问题、真跑却被拒"（或反过来），
        那时用户没有任何办法判断谁对。所以两个调用点共用这一个函数。
        """
        # 按要检查的本体发布版本加载声明。一个写入批次可能涉及多个版本，时间轴校验需要保持每条记录与它使用的定义相匹配。
        ontology = Ontology(self.repository.get_ontology(project_id, version)['turtle'])
        relevant = [r for r in prospective.values() if r.get('ontology_id') == version and not (r.get('metadata') or {}).get('_quarantined')]
        endpoint_ids = {r.get(k) for r in relevant if r['kind'] == 'relation'
                        for k in ('subject_id', 'object_id')}
        endpoint_ids |= {r.get('subject_id') for r in relevant if r['kind'] == 'attribute'}
        relevant_ids = {r['id'] for r in relevant}
        missing_endpoints = endpoint_ids - relevant_ids
        relevant += [r for r in prospective.values() if r['id'] in missing_endpoints]
        # C1「结构待定」：类型在本体里查不到的记录，**收下并打标**，不整批拒绝。
        # 只放行"缺术语"这一种失败；约束/端点/datatype 仍然照旧抛错 —— 标错了会盖住真问题。
        # 抽取结果可能出现尚未定义的类型或字段。标为结构待定后仍可保留来源和候选，等发布相应定义后再由读取侧重新判断。
        own_unknown = {row['id']: structure_pending.unknown_terms(ontology, row)
                       for row in relevant}
        pending_ids = {row_id for row_id, terms in own_unknown.items() if terms}
        # 端点传染：端点实体待定的关系/属性同样待定（它的 domain/range 根本没法校验）。
        # 关系的端点只可能是实体（上面已校验），所以一趟就够。
        for row in relevant:
            if row['id'] in pending_ids or row['kind'] not in ('relation', 'attribute'):
                continue
            keys = (('subject_id', 'object_id') if row['kind'] == 'relation'
                    else ('subject_id',))
            if any(row.get(key) in pending_ids for key in keys):
                pending_ids.add(row['id'])
        # 关系或属性依赖实体的结构，任一端点结构待定时也暂缓标准验证。已知结构继续接受本体约束，避免草案中的缺项挡住可用知识。
        checkable = [row for row in relevant if row['id'] not in pending_ids]
        acknowledge=None
        if quarantine_conflicts is not None:
            from .attribute_conflicts import allow_quarantine_deficits
            before_report=self._timeline_check(project_id,version,before_graph,relation_constraint_mode)[-1]
            # Legacy facts may store a short published term, while SHACL paths
            # are stable IRIs. Only unique declared paths grant an exemption;
            # predicates from another ontology version grant no exemption here.
            contexts = quarantine_conflicts if isinstance(quarantine_conflicts, list) else [quarantine_conflicts]
            quarantine_context = []
            for context in contexts:
                quarantine_paths = []
                for predicate in context.get('predicates', []):
                    try:quarantine_paths.append(str(ontology.resolve(predicate,ontology.attributes)))
                    except UnknownOntologyTerm:continue
                quarantine_context.append({**context, 'predicates': quarantine_paths})
            acknowledge=lambda report:allow_quarantine_deficits(report,before_report,quarantine_context)
        report = ontology.validate_timeline(
            checkable, enforce_relationship_constraints=relation_constraint_mode == 'strict',
            **({'acknowledge_report':acknowledge} if acknowledge is not None else {}))
        return ontology, relevant, own_unknown, pending_ids, report

    @project_operation(LOG, '校验并写入知识')
    def write(self, project_id, records, expected_version=None, revision=False, completion=None, expected_versions=None,
              relation_constraint_mode='strict', shacl_mode='strict', shacl_review_out=None,
              operation='manual_write', assertions=None, pending_assertions=None,
              assertion_decisions=None, resolution_reviews=None, ledger=None,
              resolution_decisions=None,suppress_auto_assertions=False, recorded_at=None,
              defer_milvus_sync=False, operation_context=None,conflict_actions=None,quarantine_conflicts=None,
              manual_actor=None, *, _document_plan=None):
        event(f'等待写入锁 · 待写记录 {len(records)}', 85)
        with self.lock:
            if _document_plan is not None:
                event(f'{self.repository.backend_label} 原子落库 · 开始',97)
                result = self.repository.execute_formal_write(_document_plan)
                return self._written_records(project_id, result, defer_milvus_sync)
            event('校验知识结构、来源与关系端点 · 开始')
            self.repository.get_project(project_id)
            from .formal_writes import FormalFactWriter, unchanged_source_attachment
            from .text_revision import try_manual_revision
            # 单条实体文本编辑有专用规划入口。涉及冲突裁决时走完整事务，才能同时核对实体、断言和冲突集合。
            scoped = None if (conflict_actions or quarantine_conflicts) else try_manual_revision(
                self, project_id, records, expected_version=expected_version,
                revision=revision, completion=completion, expected_versions=expected_versions,
                operation=operation, assertions=assertions, pending_assertions=pending_assertions,
                assertion_decisions=assertion_decisions, resolution_reviews=resolution_reviews,
                ledger=ledger, resolution_decisions=resolution_decisions,
                suppress_auto_assertions=suppress_auto_assertions, recorded_at=recorded_at,
                operation_context=operation_context, relation_constraint_mode=relation_constraint_mode,
                shacl_mode=shacl_mode, shacl_review_out=shacl_review_out,
                defer_milvus_sync=defer_milvus_sync, manual_actor=manual_actor)
            if scoped is not None:
                self.annotate_structure_pending(project_id, scoped)
                return scoped
            prepared = []
            planning_snapshot = None
            if (operation == 'extract' and completion and expected_versions is not None
                    and not (revision or assertions or assertion_decisions
                             or resolution_reviews or resolution_decisions or ledger
                             or conflict_actions or quarantine_conflicts)):
                planning_snapshot = self.repository._document_completion_snapshot(
                    project_id, completion[0], records, pending_assertions or ())
            ledger_snapshot = getattr(self.repository, 'ledger_write_snapshot', None)
            if (operation == 'manual_write' and records and callable(ledger_snapshot)
                    and expected_versions is None and recorded_at is None and operation_context is None
                    and relation_constraint_mode == shacl_mode == 'strict' and shacl_review_out is None
                    and not (completion or assertions or pending_assertions or assertion_decisions
                             or resolution_reviews or ledger or resolution_decisions or conflict_actions
                             or suppress_auto_assertions or quarantine_conflicts)
                    and all(_is_unanchored_ledger_record(row) for row in records)):
                # Assign new record IDs before planning so the snapshot can
                # detect collisions with documents as well as knowledge.
                records = [row if row.get('id') is not None else {**row, 'id': str(uuid4())}
                           for row in records]
                record_ids = sorted({row[key] for row in records for key in ('id', 'subject_id', 'object_id')
                                     if isinstance(row.get(key), str) and row[key]})
                planning_snapshot = ledger_snapshot(project_id, record_ids)
            if planning_snapshot is None:
                planning_snapshot = self.repository.formal_write_snapshot(project_id)
            current = {r['id']: r for r in planning_snapshot['records']}
            ids = set()
            for raw in records:
                row = _write_record(raw)
                if row['id'] in ids:
                    raise ValueError('批次中存在重复 ID')
                ids.add(row['id'])
                if not revision and expected_versions is None and row['id'] in current:
                    raise ValueError('版本冲突：请使用修订接口处理已有记录')
                _normalize_write_interval(row)
                saved = current.get(row['id'])
                is_new = saved is None
                if (operation == 'manual_write' and row['kind'] in {'entity', 'relation', 'attribute'}
                        and not row['metadata'].get('_deleted')):
                    metadata = row['metadata']
                    start = row['valid_from']
                    if is_new:
                        if start is not None:
                            metadata.setdefault('effective_time_source', 'explicit')
                    elif start != normalize_time(saved.get('valid_from')):
                        metadata['effective_time_source'] = 'explicit' if start is not None else 'unknown'
                        metadata.pop('temporal_source_text', None)
                        metadata.pop('temporal_confidence', None)
                    elif (source := (saved.get('metadata') or {}).get('effective_time_source')) is not None:
                        metadata.setdefault('effective_time_source', source)
                if ((row.get('metadata') or {}).get('_quarantined') or
                        (current.get(row['id'],{}).get('metadata') or {}).get('_quarantined')):
                    created_members={member for action in (conflict_actions or []) if action.get('kind')=='conflict_set_create'
                                     for member in action.get('member_ids',[])}
                    resolved_members={decision.get('attribute_id') for action in (conflict_actions or [])
                                      if action.get('kind')=='conflict_set_resolve' for decision in action.get('decisions',[])}
                    authorized=(operation=='merge_rewrite' and ledger and quarantine_conflicts and row['id'] in created_members
                        or operation=='approve_review' and row['id'] in resolved_members
                        or operation=='merge_reversal' and ledger and ledger.get('reversal_of')
                        or operation=='retract_source' and ledger and (row.get('metadata') or {}).get('_deleted'))
                    if not authorized:raise ValueError('隔离属性只能通过身份融合或统一冲突审核事务维护')
                if row['kind'] in ('entity', 'relation', 'attribute'):
                    try:
                        ontology_version = self.repository.get_ontology(project_id, row.get('ontology_id'))
                    except KeyError as exc:
                        raise ValueError('写入实体、关系或属性前，请先保存项目本体') from exc
                    row['ontology_id'] = ontology_version['id']
                prepared.append(row)
                if row['kind'] == 'entity' and is_new and row.get('properties'):
                    properties = row['properties']
                    row['properties'] = {}
                    from .formal_writes import canonical_attribute_key
                    for field, value in properties.items():
                        datatype = primitive_datatype(value)
                        attribute = {
                            'kind': 'attribute', 'type': field, 'value': value,
                            'datatype': datatype, 'subject_id': row['id'],
                            'text': f"{row['text']} · {field} = {json.dumps(value, ensure_ascii=False, allow_nan=False)}",
                            'metadata': dict(row.get('metadata', {})), 'properties': {},
                            'ontology_id': row['ontology_id'],
                            'valid_from': row.get('valid_from'),
                            'valid_until': row.get('valid_until'),
                        }
                        if row.get('source_id'):
                            attribute['source_id'] = row['source_id']
                        attribute['id'] = 'attr_' + canonical_attribute_key(attribute)[len('fact_'):]
                        if attribute['id'] in ids:
                            raise ValueError('批次中存在重复 ID')
                        if attribute['id'] in current:
                            raise ValueError('版本冲突：请使用修订接口处理已有记录')
                        ids.add(attribute['id'])
                        prepared.append(attribute)
            prospective = {key: row for key, row in current.items()
                           if not row.get('metadata', {}).get('_deleted')}
            for row in prepared:
                if row.get('metadata', {}).get('_deleted'):
                    prospective.pop(row['id'], None)
                else:
                    prospective[row['id']] = row
            for row in prepared:
                if row.get('metadata',{}).get('_deleted'):
                    continue
                source = prospective.get(row.get('source_id'))
                if row.get('source_id') and (not source or source['kind'] != 'document'):
                    raise ValueError('source_id 必须引用本项目中的文档')
                if source:
                    attaching = (operation == 'manual_write'
                                 and (revision or (row['id'] in (expected_versions or {})))
                                 and unchanged_source_attachment(row, current.get(row['id'])))
                    _attach_write_source(row, source, inherit_metadata=not attaching)
            # 用预计写入后的图检查关系和属性依赖。这样同一批中新建的实体可以被引用，已有实体的类型变化也会触发相邻事实校验。
            endpoint_ontologies={}
            for row in prospective.values():
                if row['kind'] not in {'relation', 'attribute'}:
                    continue
                if (row.get('metadata') or {}).get('_quarantined'):continue
                keys = ('subject_id', 'object_id') if row['kind'] == 'relation' else ('subject_id',)
                for key in keys:
                    endpoint = prospective.get(row.get(key))
                    if not endpoint or endpoint['kind'] != 'entity':
                        raise ValueError(f'缺少实体端点 {row.get(key)}')
                    from ..domain.entity_identity import policy_source_qualified, require_projection_ready
                    endpoint_ontology_id=endpoint.get('ontology_id')
                    if endpoint_ontology_id not in endpoint_ontologies:
                        endpoint_ontologies[endpoint_ontology_id]=Ontology(self.repository.get_ontology(project_id,endpoint_ontology_id)['turtle'])
                    endpoint_ontology=endpoint_ontologies[endpoint_ontology_id]
                    # 端点术语尚未进入本体时，关系正是"结构待定"的对象；
                    # 这里不能因为身份策略解析不了就硬拒绝整批写入，
                    # 否则待定机制永远走不到标注那一步。
                    try:
                        endpoint_policy=endpoint_ontology.identity_policy(endpoint.get('type'))
                    except UnknownOntologyTerm:
                        endpoint_policy=None
                    if endpoint_policy is not None and policy_source_qualified(endpoint,endpoint_policy):
                        outside=(endpoint.get('valid_from') and (not row.get('valid_from') or row['valid_from']<endpoint['valid_from'])
                            or endpoint.get('valid_until') and (not row.get('valid_until') or row['valid_until']>endpoint['valid_until']))
                        if outside:require_projection_ready(self.repository,project_id)
                        continue
                    if endpoint.get('valid_from') and (not row.get('valid_from') or row['valid_from'] < endpoint['valid_from']):
                        raise ValueError('关系有效区间必须在端点有效区间之内')
                    if endpoint.get('valid_until') and (not row.get('valid_until') or row['valid_until'] > endpoint['valid_until']):
                        raise ValueError('关系有效区间必须在端点有效区间之内')
            # Deletion still changes the owner's required-property/cardinality
            # constraints. Include both revisions and their endpoint ontologies.
            changed_knowledge = [row for row in [*prepared, *[current[id] for id in ids if id in current]]
                                 if row['kind'] in {'entity', 'relation', 'attribute'}]
            versions = {row.get('ontology_id') for row in changed_knowledge}
            changed_endpoints = {row.get(key) for row in changed_knowledge
                                 for key in (('subject_id', 'object_id') if row['kind'] == 'relation'
                                             else ('subject_id',) if row['kind'] == 'attribute' else ())}
            versions |= {prospective[id].get('ontology_id') for id in changed_endpoints
                         if id in prospective and prospective[id]['kind'] == 'entity'}
            # 在每个受影响的本体下重新校验预期图谱；端点类型变更不能静默使关系失效。
            versions |= {r.get('ontology_id') for r in prospective.values() if r['kind'] == 'relation'
                         and (r.get('subject_id') in ids or r.get('object_id') in ids)}
            versions |= {r.get('ontology_id') for r in prospective.values() if r['kind'] == 'attribute'
                         and r.get('subject_id') in ids}
            # 大多数操作用完整的预计图做时态校验。属性冲突中的撤回裁决单独排除部分已失去支撑的实体，仍会校验本次新增或重新接受的实体。
            validation_graph = prospective
            if operation == 'approve_review' and suppress_auto_assertions and not assertions:
                withdrawn = _withdrawn_conflict_owners(planning_snapshot, conflict_actions)
                # A simultaneous identity write/acceptance must receive its
                # normal validation, even if its previous support was withdrawn.
                withdrawn -= {row['id'] for row in prepared if row['kind'] == 'entity'}
                for decision in assertion_decisions or []:
                    if decision.get('status') == 'accepted':
                        withdrawn.discard(decision.get('canonical_record_id'))
                if withdrawn:
                    validation_graph = {id: row for id,row in prospective.items()
                        if id not in withdrawn and not withdrawn.intersection(
                            row.get(key) for key in (('subject_id', 'object_id') if row['kind'] == 'relation'
                                                    else ('subject_id',) if row['kind'] == 'attribute' else ()))}
            shacl_reviews=[]
            for version in versions:
                event(f'本体时间一致性校验 · 版本 {version}')
                ontology, relevant, own_unknown, pending_ids, report = self._timeline_check(
                    project_id, version, validation_graph, relation_constraint_mode,
                    quarantine_conflicts=(quarantine_conflicts if operation=='merge_rewrite' and ledger else None),before_graph=current)
                # 标记只打得进**本批次**的记录（别人的记录不在这次写入里，动不了）。
                # 打不上标不等于看不见：读取侧的状态是推导的，收件箱/台账一样会显示它们是结构待定。
                marked = 0
                for row in relevant:
                    if row['id'] not in pending_ids or row['id'] not in ids:
                        continue
                    terms = own_unknown[row['id']]
                    if not terms:
                        # 传染时记的必须是**真正待定的那一端**：先 subject 会把"端点正常"的
                        # 关系错记成 subject 的类型（真机复验抓到过：关系被归到「文件」名下）。
                        endpoint_keys = (('subject_id', 'object_id') if row['kind'] == 'relation'
                                         else ('subject_id',))
                        # 注意：`row.get(key)` 才是记录 id —— 直接 `prospective.get(key)`
                        # 拿的是字符串 "object_id"，永远取不到记录（真机复验抓到过）。
                        endpoint = next((prospective.get(row.get(key)) for key in endpoint_keys
                                         if row.get(key) in pending_ids), None) or {}
                        terms = [endpoint.get('type') or '(未命名类型)']
                    structure_pending.mark(
                        row, terms,
                        reason=(structure_pending.REASON_UNKNOWN_TERM if own_unknown[row['id']]
                                else structure_pending.REASON_ENDPOINT_TERM))
                    marked += 1
                if pending_ids:
                    event(f'结构待定 · {marked} 条本次收下并打标，共 {len(pending_ids)} 条不参与约束校验')
                if not report['conforms']:
                    if shacl_mode == 'review' and report.get('violations'):
                        for violation in report['violations']:
                            shacl_reviews.append({**violation,'ontology_id':version,
                                **({'valid_at':report['valid_at']} if report.get('valid_at') else {})})
                    else:
                        raise OntologyValidationError(report['errors'])
            if shacl_reviews:
                event(f'SHACL 本体约束异常 · {len(shacl_reviews)} 条转入审核，合法知识继续保存')
                if shacl_review_out is not None:
                    shacl_review_out.extend(shacl_reviews)
            event('知识与本体校验 · 完成',90)
            LOG.info('本体校验完成，准备原子落库 %d 条记录', len(prepared))
            event(f'{self.repository.backend_label} 原子落库 · 开始',97)
            # 将单条修订、批次修订和资料完成回执统一为一组预期版本。写事务中统一核对，避免资料状态已完成但派生事实只保存了一部分。
            formal_expected = dict(expected_versions or {})
            if revision:
                formal_expected[prepared[0]['id']] = expected_version
            if completion:
                doc, expected = completion
                formal_expected[doc['id']] = expected
            # 应用层在这里交付已经检查过的记录、断言、审核和冲突动作。计划执行仍会和最新依赖版本核对，再在同一正式事务写入。
            result = FormalFactWriter(self.repository).apply(
                operation, project_id, assertions or [], formal_expected,
                {'records': prepared, 'completion': completion,
                 'resolution_reviews': resolution_reviews or [], 'ledger': ledger,
                 'pending_assertions': pending_assertions or [],
                 'assertion_decisions': assertion_decisions or [],
                 'resolution_decisions':resolution_decisions or [],
                 'conflict_actions':conflict_actions or [], 'manual_actor':manual_actor,
                 'suppress_auto_assertions': suppress_auto_assertions}, recorded_at=recorded_at,
                operation_context=operation_context, snapshot=planning_snapshot)
            return self._written_records(project_id, result, defer_milvus_sync)

    def _written_records(self, project_id, result, defer_milvus_sync):
        accepted = result['accepted_records']
        self.annotate_structure_pending(project_id, accepted)
        if defer_milvus_sync:
            sync_note = '，外部投影已进入持久队列'
        else:
            self._drain_projections(project_id)
            sync_note = ('（外部投影已进入持久队列，未配置即时投递）' if self.projection_drain is None
                         else '并触发外部投影队列投递')
        LOG.info('写入完成：%d 条记录落库%s', len(accepted), sync_note)
        return accepted

    def _prepare_new_document_completion(self, project_id, document, chunks, receipt, operation_context):
        """Build a plan for fresh, unbound chunks before the publication transaction."""
        from .formal_writes import FormalFactWriter

        with self.repository.independent_read_view() as reader:
            if reader is self.repository:
                return None
            snapshot = reader._document_completion_snapshot(project_id, document, chunks)
        if not snapshot or len(snapshot['records']) != 1:
            return None
        source, = snapshot['records']
        if (source['version_id'] != receipt['version_id']
                or source.get('metadata', {}).get('_deleted')
                or any(row.get('metadata', {}).get('_quarantined') for row in chunks)):
            return None

        expected = {row['id']: 0 for row in chunks}
        if len(expected) != len(chunks):
            raise ValueError('批次中存在重复 ID')
        expected[document['id']] = receipt['version']
        prepared = []
        for raw in chunks:
            row = _write_record(raw)
            _normalize_write_interval(row)
            if not row['metadata'].get('_deleted'):
                _attach_write_source(row, source)
            prepared.append(row)
        return FormalFactWriter(self.repository).prepare(
            'extract', project_id, [], expected, {'records': prepared, 'completion': (document, receipt['version'])},
            operation_context=operation_context, snapshot=snapshot)

    def _drain_projections(self, project_id):
        """Nudge the leased outbox worker after commit without bypassing it."""
        if not callable(self.projection_drain):
            return
        try:
            return self.projection_drain(project_id)
        except Exception as exc:
            LOG.warning('外部投影队列即时投递失败，后台任务将重试 · 异常类型=%s', type(exc).__name__)

    def scoped(self, project_id, scope):
        """Read source-qualified records in bounded pages of one authority snapshot."""
        if scope.get('_reference_mode'):
            params = {key:scope.get(key) for key in ('filters','valid_at','known_at')}
            params.update(_reference_mode=True, _reference_limit=501,
                          kinds=scope.get('kinds'), applicability=scope.get('applicability'))
            if '_reference_terms' in scope:
                params['_reference_terms'] = scope['_reference_terms']
            result = self.repository.query(project_id, **params)
        else:
            from ..repository.scoped_reads import ScopedReads
            result, cursor = [], None
            # All pages share one authority snapshot; each SQL page qualifies
            # correlated support before decoding and limiting records.
            with self.repository.independent_read_view() as repository:
                reads = ScopedReads(repository)
                while True:
                    page = reads.page(project_id, scope, kinds=scope.get('kinds'),
                                      after=cursor, limit=1000, include_total=False)
                    result.extend(page['records'])
                    cursor = page['next_cursor']
                    if cursor is None:
                        break
        with timed('结构待定标记') as stage_record:
            stage_record['pending'] = self.annotate_structure_pending(project_id, result)
        return result

    def ontology_labels(self, project_id):
        """在保留的各本体版本间，将稳定类型 IRI 解析为业务标签。"""
        signature = self.repository.ontology_version_signature(project_id)
        with self._ontology_cache_lock:
            cached = self._ontology_label_cache.get(project_id)
            if cached and cached[0] == signature:
                return dict(cached[1])
        labels={}
        for version in self.repository.list_ontologies(project_id):
            summary=Ontology(version['turtle']).summary()
            for item in summary['classes']+summary['relations']+summary['attributes']:
                label=item.get('label_zh') or (item.get('label') if item.get('label')!=item.get('name') else '') or item.get('label_en') or {'name':'名称'}.get(item.get('name')) or item.get('name')
                labels[item['id']]=label
                labels[item['name']]=label
        with self._ontology_cache_lock:
            self._ontology_label_cache[project_id] = (signature, dict(labels))
        return labels

    def record_family(self, project_id, row):
        """Explain an entity using its bound release, never a guessed current one."""
        ontology_id = row.get('ontology_id')
        if not ontology_id:
            return {}
        try:
            family = self.ontology_family(project_id, ontology_id)
        except KeyError:
            return {}
        entry = family.get(row.get('type') or '')
        return {**entry, 'ontology_id': ontology_id} if entry else {}

    def ontology_family(self, project_id, ontology_id=None):
        """Class hierarchy for an explicit immutable release, or the current model.

        Record consumers use record_family so unknown bindings never fall back.
        Explicit releases are immutable and can reuse their cache without a query.
        Cache validation only needs the current release ID, not every Turtle.
        """
        cache_key = (project_id, ontology_id)
        if ontology_id is not None:
            with self._ontology_cache_lock:
                cached = self._ontology_family_cache.get(cache_key)
                if cached:
                    return dict(cached[1])
        latest_id = self.repository.current_ontology_id(project_id)
        signature = ontology_id or latest_id
        with self._ontology_cache_lock:
            cached = self._ontology_family_cache.get(cache_key)
            if cached and cached[0] == signature:
                return dict(cached[1])
        selected = (self.repository.get_ontology(project_id, ontology_id)
                    if signature else None)
        if ontology_id is not None and selected is None:
            raise KeyError(ontology_id)
        index = (Ontology(selected['turtle']).expansion_index()
                 if selected else {'labels': {}, 'parents': {}, 'ancestors': {}})
        labels, direct = index['labels'], index.get('parents', {})
        family = {}
        for class_id in set(labels) | set(direct):
            if '/' not in class_id and ':' not in class_id:
                continue          # ontology_labels 里还放了 name 键，这里只要 IRI
            parents = [{'id': parent, 'label': labels.get(parent, parent)}
                       for parent in direct.get(class_id, [])]
            family[class_id] = {'label': labels.get(class_id, class_id),
                                'parents': parents, 'ancestors': self._class_chain(class_id, direct, labels)}
        with self._ontology_cache_lock:
            self._ontology_family_cache[cache_key] = (signature, dict(family))
        return family

    @staticmethod
    def _class_chain(class_id, direct, labels, limit=12):
        """从直接父类往上走到根的**有序**继承链：[{id,label}, …]（父类 → 祖父类 → …）。

        为什么要专门排序：`expansion_index` 给的是祖先**集合**，集合迭代顺序不稳定，
        界面上"父类：A → B"会闪；而用户要看的正是这条能读懂的链。
        环（本体里理论上不该有，但编辑器可能造出来）用 seen 集合兜住，最多走 limit 层。
        """
        chain, seen, pending = [], {class_id}, list(direct.get(class_id, []))
        while pending and len(chain) < limit:
            current = pending.pop(0)
            if current in seen:
                continue
            seen.add(current)
            chain.append({'id': current, 'label': labels.get(current, current)})
            pending.extend(parent for parent in direct.get(current, []) if parent not in seen)
        return chain

    def ontology_expansion(self, project_id, query, enabled=False, *, scope=None):
        """按需计算本体查询扩展；已授权 scope 下也解析实体名与别名。

        * 关的时候直接返回 ``None``：不读本体、不碰缓存，调用方拼出的 scope 与改动前
          完全一样（"关时逐字节等价"是硬约束，不是尽力而为）；
        * 开启时只读**当前（最新）版本**的本体：扩展要表达的是"现在这个本体怎么理解
          查询词"，把历史版本的陈旧层级掺进来会造出已经不成立的父子关系；
        * 索引按本体版本签名缓存，与 ``ontology_labels`` 用同一套签名 —— 查询是逐次
          来的，而解析 Turtle 建索引的成本只与本体版本有关（发布新版本自然失效）。
        """
        if not enabled:
            return None
        signature = self.repository.ontology_version_signature(project_id)
        with self._ontology_cache_lock:
            cached = self._ontology_expansion_cache.get(project_id)
            index = cached[1] if cached and cached[0] == signature else None
        if index is None:
            from ..repository import OntologyNotPublished
            try:
                latest = (self.repository.get_ontology(project_id)['turtle']
                          if signature else '')
            except OntologyNotPublished:
                latest = ''
            index = (Ontology(latest).expansion_index()
                     if latest else {'surfaces': [], 'labels': {}, 'ancestors': {}})
            with self._ontology_cache_lock:
                self._ontology_expansion_cache[project_id] = (signature, index)
        # Ontology-only callers retain the literal class helper contract. Search
        # supplies its full authorized scope before entity records may be read.
        if scope is None:
            return match_query_expansion(index, query)
        from ..repository.scoped_reads import ScopedReads
        from .entity_ontology_expansion import expand_entity_query
        seed_scope = {**scope, 'valid_at': scope.get('valid_at') or utc_now()}
        entities = (ScopedReads(self.repository).mentioned_entities(project_id, seed_scope, query)
                    if index.get('labels') else [])
        return expand_entity_query(index, query, entities)

    @project_operation(LOG, '检索知识')
    def search(self, project_id, request, *, include_presentation=True, query_embedding=None, native_batch=None):
        scope = dict(request)
        # Query words express relevance. Only explicit metadata controls scope.
        applicability = normalize_applicability(request.get('applicability'), query=True)
        if any(dimension['mode'] != 'unknown' for dimension in applicability.values()):
            scope['applicability'] = applicability
        if scope.get('kinds') is None:
            scope['kinds'] = ['entity', 'relation', 'attribute', 'chunk']
        expansion = self.ontology_expansion(
            project_id, request.get('query', ''),
            request.get('ontology_expansion', False), scope=scope)
        if expansion:
            scope['_ontology_expansion'] = expansion
        quotas = {
            'entity': request.get('k_entities', 5),
            'chunk': request.get('k_chunks', 5),
            'relation': request.get('k_relations', 5),
            'attribute': request.get('k_attributes', 5),
        }
        encoder = self.embedding_for(project_id)
        engine = RetrievalEngine(self.repository, encoder, self.milvus_store)
        platform_filter = applicability['platforms']
        platforms = platform_filter['values']
        explicit_platform = bool(platforms)
        per_platform_k = max(1, min(20, request.get('k_per_platform', 5)))
        # 同一请求可能按平台和内容类型发起多路检索，共用查询向量可避免重复编码。
        query_vector_cache = {'lock': threading.Lock()}
        if query_embedding is not None and query_embedding[0] == encoder.identity:
            query_vector_cache['vectors'] = {request['query']: query_embedding[1]}

        def retrieve(group_scope, platform_match=None, query_platform=None,
                     source_scope=None, group_k=None):
            limit = request.get('k', 10) if group_k is None else group_k
            with native_batch.activate() if native_batch is not None else nullcontext():
                result = engine.search(
                    project_id, request['query'],
                    retrieval_mode=request.get('retrieval_mode', 'hybrid'),
                    scope=group_scope, content_channels=scope['kinds'], k=limit,
                    content_k={kind: (quotas[kind] if group_k is None else min(quotas[kind], group_k))
                               for kind in scope['kinds'] if kind in quotas},
                    platform_match=platform_match,
                    query_vector_cache=query_vector_cache)
            if source_scope:
                result['hits'] = [{**row, 'query_platform': query_platform,
                                   'source_scope': source_scope}
                                  for row in result.get('hits', ())]
            return result

        group_results = []
        def platform_result(platform):
            platform_scope = dict(scope)
            platform_scope['applicability'] = {
                **applicability,
                'platforms': {'mode': 'specific', 'values': [platform]},
            }
            with log_context(platform=platform):
                return platform, retrieve(
                    platform_scope, 'specific_only', platform, 'specific',
                    per_platform_k)

        # 明确选择的平台各自拥有候选额度，避免内容最多的平台占满整个列表。并行检索共享本次查询编码，最后保留分组及来源范围。
        if platforms:
            with ThreadPoolExecutor(max_workers=min(4, len(platforms))) as pool:
                pending = [pool.submit(copy_log_context().run, platform_result, platform)
                           for platform in platforms]
                platform_results = [future.result() for future in pending]
            group_results.extend((platform, 'specific', result)
                                 for platform, result in platform_results)
        common_scope = dict(scope)
        common_scope['applicability'] = applicability
        unrestricted = None
        if explicit_platform:
            group_results.append((None, 'all', retrieve(
                common_scope, 'all_only', None, 'all', per_platform_k)))
            # “指定范围并包含未知”会额外查出没有填写平台的记录。单独分组和限额，界面可以说明它们的范围还需确认。
            if platform_filter['mode'] == 'specific_or_unknown':
                unfilled_limit = max(1, min(20, request.get('k_unknown', 3)))
                group_results.append((None, 'unknown', retrieve(
                    common_scope, 'unknown_only', None, 'unknown', unfilled_limit)))
        else:
            # One global ranking: grouping is presentation, not a hidden set of
            # platform searches or per-platform recall limits.
            unrestricted = retrieve(common_scope)
            grouped_hits = {}
            for row in unrestricted.get('hits', []):
                source = ((row.get('matched_source_context') or {}).get('metadata') or row.get('metadata') or {}).get('applicability')
                mode = dimension_mode(source, 'platforms')
                values = dimension_values(source, 'platforms') if mode == 'specific' else [None]
                for platform in values:
                    grouped_hits.setdefault((platform, mode), []).append({
                        **row, 'query_platform': platform, 'source_scope': mode})
            group_results.extend((platform, mode, {
                **unrestricted, 'hits': hits, 'candidate_count': len(hits)})
                for (platform, mode), hits in grouped_hits.items())
            if not group_results:
                group_results.append((None, 'unrestricted', unrestricted))
        template = group_results[0][2]
        groups = [{
            'platform': platform, 'source_scope': source_scope,
            'hits': grouped.get('hits', []),
            'candidate_count': grouped.get('candidate_count', 0),
            'active_mode': grouped.get('active_mode'),
            '_backend': grouped.get('_backend'),
            'complete': grouped.get('complete', True),
            'incomplete_reason': grouped.get('incomplete_reason'),
            'backends': grouped.get('backends', {}),
            'degraded': grouped.get('degraded', False),
            'retrieval_errors': {
                name: info.get('error')
                for name, info in grouped.get('backends', {}).items()
                if info.get('error')},
        } for platform, source_scope, grouped in group_results]
        flattened = []
        version_positions = {}
        supplemental_channels = {'ontology_entity_type', 'ontology_type'}
        for group in groups:
            for row in group['hits']:
                identity = row.get('version_id') or ('record', row.get('id'))
                if identity in version_positions:
                    position = version_positions[identity]
                    if (explicit_platform
                            and flattened[position].get('retrieval_channel') in supplemental_channels
                            and row.get('retrieval_channel') not in supplemental_channels):
                        # Any direct group membership wins at the original version position.
                        flattened[position] = row
                    continue
                version_positions[identity] = len(flattened)
                flattened.append(row)
        if unrestricted is not None:
            tagged = {(row.get('version_id') or ('record', row.get('id'))): row
                      for group in groups for row in group['hits']}
            flattened, seen_versions = [], set()
            for row in unrestricted.get('hits', []):
                identity = row.get('version_id') or ('record', row.get('id'))
                if identity not in seen_versions:
                    seen_versions.add(identity)
                    flattened.append(tagged.get(identity, row))
        backends = {
            item[2].get('_backend') or 'postgres_local'
            for item in group_results
        }
        grouped_errors = {}
        aggregate_backends = {}
        for group in groups:
            label = group.get('platform') or group['source_scope']
            for name, info in group['backends'].items():
                aggregate = aggregate_backends.setdefault(
                    name, {'active': False, 'hits': 0})
                aggregate['active'] = aggregate['active'] or bool(info.get('active'))
                aggregate['hits'] += int(info.get('hits') or 0)
                if info.get('error'):
                    grouped_errors[f'{label}:{name}'] = info['error']
        result = {
            **template, 'hits': flattened, 'platform_groups': groups,
            'candidate_count': (unrestricted.get('candidate_count', 0) if unrestricted is not None
                                else sum(group['candidate_count'] for group in groups)),
            'applicability': applicability,
            '_backend': (next(iter(backends)) if len(backends) == 1 else 'mixed'),
            'degraded': any(item[2].get('degraded', False)
                            for item in group_results),
            'backends': aggregate_backends,
            'retrieval_errors': grouped_errors,
            'complete': all(group['complete'] for group in groups),
        }
        pending_coverage = [item[2]['index_coverage'] for item in group_results
                            if item[2].get('index_pending')]
        if pending_coverage:
            # Report the least-covered selected snapshot if the index advanced between group reads.
            result['index_pending'] = True
            result['index_coverage'] = max(pending_coverage, key=lambda item: item['watermark'] - item['applied_seq'])
        partial = [{'platform': group['platform'], 'source_scope': group['source_scope'],
                    'reason': group.get('incomplete_reason') or 'authority_refill_budget'}
                   for group in groups if not group['complete']]
        if partial:
            result['incomplete_groups'] = partial
            reasons = {group['reason'] for group in partial}
            result['incomplete_reason'] = next(iter(reasons)) if len(reasons) == 1 else 'multiple_scope_limits'
        else:
            result.pop('incomplete_reason', None)
        LOG.debug('检索排序完成 · 后端=%s 命中数=%d',
                  result.get('_backend'),
                  len(result.get('hits', ())))
        if not include_presentation:
            return result
        labels=(self.ontology_labels(project_id)
                if request.get('ontology_context', True) is not False else {})
        result['hits']=[{**row,'type_label':labels.get(row.get('type',''),row.get('type',''))}
                        for row in result['hits']]
        attribute_hits=[row for row in result['hits'] if row.get('kind')=='attribute']
        if attribute_hits:
            from ..repository.scoped_reads import ScopedReads
            owner_ids=sorted({row.get('subject_id') or row.get('owner_id') for row in attribute_hits if not row.get('owner_label')}-{None})
            owners={row.get('owner_id') or row.get('subject_id'):row['owner_label'] for row in attribute_hits if row.get('owner_label')}
            # Attribute qualification has already verified these exact endpoint
            # identities; its output filter selects the fact rather than names.
            owner_scope={'known_at':scope.get('known_at'),'_endpoint_identity':True}
            for start in range(0,len(owner_ids),256):
                owners.update({row['id']:row['text'] for row in ScopedReads(self.repository).by_ids(
                    project_id,owner_scope,owner_ids[start:start+256],kinds=['entity'])})
            for row in attribute_hits:
                row['owner_id']=row.get('subject_id') or row.get('owner_id')
                row['owner_label']=owners.get(row['owner_id'],row['owner_id'])
                row['property_label']=row.get('property_label') or row['type_label']
                actual=row.get('matched_value',row.get('value'))
                text=actual if isinstance(actual,str) else json.dumps(actual,ensure_ascii=False)
                row['text']=f"{str(row['owner_label'])[:2000]} → {row['property_label']}: {text}"
        if result.get('platform_groups'):
            by_id = {(row['id'], row.get('query_platform'), row.get('source_scope')): row
                     for row in result['hits']}
            for group in result['platform_groups']:
                group['hits'] = [by_id.get(
                    (row['id'], row.get('query_platform'), row.get('source_scope')), row)
                    for row in group['hits']]
        # Both native and degraded retrieval backfill exact authority sources.
        # The reader batches only hit anchors and same-source-version neighbors.
        from .retrieval_context import enrich_source_context
        headings = enrich_source_context(self.repository, project_id, scope, result) or {}
        from ..domain.search_match import record_retrieval_match
        strategy = (result.get('retrieval_policy') or {}).get('hybrid_strategy')
        for group in [result, *result['platform_groups']]:
            for row in group['hits']:
                document = headings.get((row.get('version_id'), row.get('query_platform', group.get('platform')),
                                         row.get('source_scope', group.get('source_scope'))))
                row['retrieval_match'] = record_retrieval_match(
                    row, request['query'], mode=group.get('active_mode'), strategy=strategy,
                    backend=group.get('_backend'), document=document)
                if document:
                    title = document.get('title') or document.get('source_file')
                    if isinstance(title, str) and title:
                        row['search_source_title'] = title[:300]
        # The same published index and scoped seeds explain every delivery path.
        if request.get('ontology_expansion'):
            diagnostic = result.setdefault('ontology_expansion', {})
            for key in ('terms', 'subclasses', 'type_iris', 'literal_terms', 'entity_terms', 'entity_matches'):
                diagnostic.setdefault(key, expansion.get(key, []))
            diagnostic['has_hierarchy'] = expansion['has_hierarchy']
            diagnostic['matched'] = expansion['matched']
            diagnostic['used_hits'] = sum(row.get('retrieval_channel') in {'ontology_entity_type', 'ontology_type'}
                                          for row in result['hits'])
            diagnostic['type_hits'] = (unrestricted.get('ontology_expansion', {}).get('type_hits', 0)
                if unrestricted is not None else sum(
                    item[2].get('ontology_expansion', {}).get('type_hits', 0) for item in group_results))
        result.update(embedding_model=encoder.identity, semantic=encoder.semantic)
        result['applicability'] = applicability
        LOG.info('检索完成：mode=%s 命中=%d 后端=%s', result.get('requested_mode', ''),
                 len(result['hits']), result.get('_backend', '本地'))
        return result

    # 分块抽取给出单片结果，跨片融合、范围校验和正式写入在后续文档阶段处理。
    def extract_ingest_chunk(self, extractor, text, *, ontology=None, discovery_options=None,
                             checkpoint_context=None, ordinal=0, settings=None, window=None):
        """Persist raw extraction before ID remapping, reconciliation and formal writes."""
        from .ingest_checkpoints import checkpoint_fingerprint
        from ..core.llm_config import ExtractionContextLimit
        metadata = ({'bounds': window['bounds'], 'model_input_budget': current_llm().input_budget,
                     'references_sha256': hashlib.sha256(repr(window.get('references', ())).encode()).hexdigest(),
                     'discovery_context_version': 2} if window else
                    checkpoint_context.chunks[ordinal].get('metadata', {}) if checkpoint_context else {})
        has_ocr = metadata.get('source_kind') == 'image_ocr' or metadata.get('ocr_block_ids')
        def extract():
            slot = getattr(self, 'llm_extraction_slot', None)
            with (slot(current_llm()) if slot else nullcontext()):
                if checkpoint_context:checkpoint_context.guard()
                try:
                    records=(extractor.discover(text,**discovery_options) if discovery_options is not None
                             else extractor.extract(text,ontology))
                except ExtractionContextLimit:
                    if window and window['can_split']:
                        return {'split_required': True}
                    raise
            return {'records':deepcopy(records),
                    'llm':current_llm().public_identity(),
                    'review_candidates':deepcopy(getattr(extractor,'review_candidates',[])),
                    'diagnostics':deepcopy(getattr(extractor,'extraction_diagnostics',{}))}
        if checkpoint_context is None:
            result=extract()
        else:
            fingerprint=checkpoint_fingerprint(file_hash=checkpoint_context.file_hash,
                text_hash=hashlib.sha256(text.encode()).hexdigest(),mode='discovery' if discovery_options is not None else 'ontology',
                ontology=ontology.turtle if hasattr(ontology,'turtle') else checkpoint_context.ontology_fingerprint,
                model=current_llm().model,base_url=current_llm().base_url,
                prompt_version='semantica-v2' if has_ocr else 'semantica-v1',extractor_version=_source_file_fingerprint(
                    __import__('pathlib').Path(__file__).resolve().parents[1]/'integrations/semantica_adapter.py'),
                parser_version=_source_file_fingerprint(
                    __import__('pathlib').Path(__file__).resolve().parents[1]/'integrations/markdown_parser.py'),
                chunk_version=_source_file_fingerprint(
                    __import__('pathlib').Path(__file__).resolve().parent/'chunking.py'),
                max_tokens=str(current_llm().max_tokens),active_ontology=checkpoint_context.expected_active_ontology,
                chunk_metadata=metadata,document_generation=checkpoint_context.item.get('document_generation',0),settings=settings)
            result = (checkpoint_context.execute(ordinal, fingerprint, extract, window=window) if window else
                      checkpoint_context.execute(ordinal, fingerprint, extract))
        if result.get('split_required'):
            return None
        extractor.review_candidates=deepcopy(result['review_candidates'])
        extractor.extraction_diagnostics=deepcopy(result['diagnostics'])
        return result['records']

    def ingest_runs(self,project_id,document_id=None):
        from .ingest_retry import public_failure
        return [{**row,'failure':public_failure(row.get('failure'))}
                for row in self.repository.list_ingest_runs(project_id,document_id)]

    @llm_operation(uses_llm=lambda self, project_id, request: request.get('extraction_mode', 'ontology') != 'documents')
    @project_operation(LOG, '摄取文档并生成知识')
    def ingest(self, project_id, request):
        """文档收据在抽取失败时依然保留；派生知识原子化提交。"""
        # API 请求通常已经通过 Ingest 校验；重试/内部调用还会附带 checkpoint 等私有字段。
        # 只校验公共设置并合并回来，既统一发布时间回退，也不丢内部执行上下文。
        previous_source = (request.get('metadata') or {}).get('effective_time_source')
        public_settings = {key: value for key, value in request.items()
                           if key in IngestSettings.model_fields}
        settings = IngestSettings.model_validate(public_settings).model_dump()
        if settings['document_time_mode'] == 'manual' and previous_source in {'explicit', 'published_at', 'unknown'}:
            settings['metadata']['effective_time_source'] = previous_source
        from .document_temporal import discovery_effective_start, resolve_document_temporal, temporal_evidence_text
        settings = resolve_document_temporal(request['text'], {**settings, 'title': request['title']},
            excluded_ranges=request.get('_document_temporal_exclusions', ()))
        request.update(settings)
        extraction_mode=request['extraction_mode']
        event(f"文档开始 · {request['title']} · {len(request['text'])} 字符 · 项目 {project_id} · 模式 {extraction_mode}",5)
        self.repository.get_project(project_id)
        checkpoint_context=request.get('_checkpoint_context')
        if checkpoint_context and extraction_mode in ('ontology','discovery'):
            from ..repository import OntologyNotPublished
            checkpoint_context.ontology_checked=True
            try:checkpoint_context.expected_active_ontology=self.repository.get_ontology(project_id)['id']
            except OntologyNotPublished:checkpoint_context.expected_active_ontology=None
        requested_ontology_id=request.get('ontology_id')
        selected_ontology_version=(
            self.repository.get_ontology(project_id,requested_ontology_id)
            if requested_ontology_id is not None and extraction_mode in ('ontology','discovery')
            else None)
        for key in ('valid_from', 'valid_until'):
            request[key] = normalize_time(request.get(key))
        if request['valid_from'] and request['valid_until'] and request['valid_from'] >= request['valid_until']:
            raise ValueError('业务时间区间必须具有正时长')
        checkpoint_context=request.get('_checkpoint_context')
        doc_id = request.get('_document_id') or str(uuid4())
        prior=None
        if request.get('_document_id'):
            try:prior=self.repository.get_record(project_id,doc_id)
            except KeyError:pass
            if (prior and prior.get('metadata',{}).get('status')=='ready'
                    and prior.get('metadata',{}).get('document_generation',0)==request.get('metadata',{}).get('document_generation',0)):
                return {'document':public(prior),'records':[],'replayed':True}

        # 整篇文档的批次系统时间点：收据/切片/抽取结果/完成标记共享同一 recorded_at，
        # timeline 里"上传一个文档"= 一个时间点，且 known_at 时间旅行永远看到完整文档。
        operation_context = self.repository._reserve_record_operation(project_id)
        initial_readiness=readiness(document_ready=True)
        metadata = {**request.get('metadata', {}), 'title': request['title'], 'uploaded_at': utc_now(),
                    'status': 'processing','active_stage':'document','extraction_mode':extraction_mode,
                    'readiness':initial_readiness}
        if extraction_mode in ('ontology', 'discovery'):
            metadata['llm'] = current_llm().public_identity()
        document = dict(id=doc_id, kind='document', text=request['text'], metadata=metadata,
                        valid_from=request.get('valid_from'), valid_until=request.get('valid_until'))
        with self.repository._formal_write_transaction(project_id) if checkpoint_context else nullcontext():
            # The batch has a readable processing receipt. Keep it as the
            # evidence anchor when OCR and time resolution leave its content unchanged.
            if checkpoint_context and _same_processing_receipt(prior, document):
                receipt = prior
            else:
                receipt = self.repository._put_record_for_operation(
                    project_id, document, expected_version=prior['version'] if prior else 0,
                    operation=operation_context)
            run=self.repository.create_ingest_run(project_id,doc_id,receipt['version_id'])
        has_prepared_chunks='_prepared_chunks' in request
        chunk_stage='reusing_chunks' if has_prepared_chunks else 'chunking'
        run=self.repository.update_ingest_run(project_id,run['id'],run['version'],status='running',active_stage=chunk_stage)
        metadata['run_id']=run['id']
        event(f'原文收据已保存 · 文档 ID {doc_id}',8)
        keep_parsed_chunks = False
        try:
            derived = []
            chunk_records = []
            processed_chunks = 0
            review_candidates = []
            discovery_candidates = []
            # 重叠段落保留来源偏移，并继承文档元数据/有效性。
            if checkpoint_context:
                checkpoint_context.update_progress(chunk_stage, 10)
            if has_prepared_chunks:
                chunks=request['_prepared_chunks']
                event(f'已复用解析切片 · 共 {len(chunks)} 片',12)
            else:
                from .chunking import split_document
                with stage(f"切片 · 策略 {request.get('chunk_strategy','fixed')} · 长度 {request.get('chunk_size',1800)} · 重叠 {request.get('chunk_overlap',200)}",10):
                    chunks=split_document(request['text'], request)
                event(f'切片完成 · 共 {len(chunks)} 片',12)
            run=self.repository.update_ingest_run(project_id,run['id'],run['version'],active_stage='extraction',
                counts_patch={'chunks_total':len(chunks)})
            for index, chunk in enumerate(chunks):
                start, text = chunk['start_char'], chunk['text']
                chunk_records.append(dict(id=f'{doc_id}:chunk:{index}', kind='chunk', text=text,
                                    metadata={**chunk.get('metadata',{}),'start_char': start, 'end_char': chunk.get('end_char', start + len(text)),
                                              'chunk_strategy': request.get('chunk_strategy', 'fixed'),
                                              'chunk_size': request.get('chunk_size', 1800),
                                              'chunk_overlap': request.get('chunk_overlap', 200)}))
            indexed_at=utc_now()
            for row in chunk_records:
                row.update(source_id=doc_id,valid_from=request.get('valid_from'),valid_until=request.get('valid_until'))
                row['metadata']={**metadata,**row['metadata'],
                    'applicability':metadata['applicability'],
                    'published_at':metadata.get('published_at'),
                    'effective_time_source':metadata['effective_time_source'],
                    'source_version_id':receipt['version_id'],
                    'status':'ready','indexed_at':indexed_at}
            if checkpoint_context and extraction_mode in ('ontology', 'discovery'):
                checkpoint_context.update_progress('extracting', 15)
            keep_parsed_chunks = bool(chunk_records and request.get('_retain_parsed_on_extraction_failure')
                                      and extraction_mode in ('ontology', 'discovery'))
            if extraction_mode == 'ontology':
                from ..integrations.semantica_adapter import SemanticaExtractor
                from .attribute_extraction import extract_attributes
                extract_method = SemanticaExtractor.extract
                if (getattr(extract_method, '__module__', '').endswith('.semantica_adapter')
                        and getattr(extract_method, '__name__', '') == 'extract'
                        and not current_llm().configured):
                    raise RuntimeError('请在「项目管理 → 设置 → 模型配置」为本项目启用大模型')
                version = selected_ontology_version or self.repository.get_ontology(project_id)
                extractor = SemanticaExtractor(
                    attribute_extractor=extract_attributes)
                extractor.include_attributes=request.get('extract_attributes',False)
                extractor.attribute_max_per_entity=request.get('attribute_max_per_entity',50)
                extractor.attribute_max_total=request.get('attribute_max_total',500)
                extractor.relation_constraint_mode=request.get('relation_constraint_mode','review')
                ontology = Ontology(version['turtle'])
                from .ontology_slice import OntologySliceSelector
                slice_selector = OntologySliceSelector(
                    roots=request.get('ontology_slice_roots') or ())
                full_summary = ontology.summary()
                event(f"本体已加载 · 版本 {version['id']} · 实体类 {len(ontology.classes)} · 关系类 {len(ontology.relations)}",15)
                # 与切片无关的哈希只算一次：正文哈希原先在候选循环内每条重算，
                # 一张文档有数百候选时等于把整篇正文编码数百遍。
                source_text_hash = hashlib.sha256(request['text'].encode('utf-8')).hexdigest()
                ontology_turtle_hash = hashlib.sha256(version['turtle'].encode('utf-8')).hexdigest()
                # 每文档稳定 ID 保留证据，而不是合并不同来源的事实。
                for index, chunk in enumerate(chunk_records):
                    slice_receipt = slice_selector.select_terms(
                        chunk['text'], ontology, ontology_id=version['id'])
                    selected_iris = {
                        item['term_iri'] for item in slice_receipt['terms']}
                    if selected_iris:
                        extractor.ontology_slice_summary = {
                            key: [item for item in full_summary.get(key, ())
                                  if item.get('id') in selected_iris]
                            for key in ('classes', 'relations', 'attributes')
                        }
                        slice_receipt['fallback'] = None
                    else:
                        extractor.ontology_slice_summary = full_summary
                        slice_receipt['degraded'] = True
                        slice_receipt['fallback'] = 'full_ontology'
                    slice_hash = hashlib.sha256(json.dumps({
                        'ontology_id': version['id'],
                        'selector_version': slice_receipt['selector_version'],
                        'text': chunk['text'],
                    }, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()
                    self.repository.store_ingest_stage_output(
                        project_id, receipt['version_id'], chunk['id'],
                        'ontology_slice', slice_hash, slice_receipt)
                    with stage(f"片段 {index+1}/{len(chunks)} · 位置 {chunk['metadata']['start_char']}–{chunk['metadata']['end_char']} · {len(chunk['text'])} 字符",15+int(60*index/len(chunks))):
                        extracted = self.extract_ingest_chunk(extractor,chunk['text'],ontology=ontology,
                            checkpoint_context=checkpoint_context,ordinal=index,settings={
                                **{k:v for k,v in request.items() if not k.startswith('_') and k not in ('title','text','metadata')},
                                'ontology_id':version['id'],'ontology_hash':ontology_turtle_hash,
                                'slice':slice_receipt})
                    processed_chunks += 1
                    event(f"片段 {index+1}/{len(chunks)} 结果 · 实体 {sum(r['kind']=='entity' for r in extracted)} · 关系 {sum(r['kind']=='relation' for r in extracted)}",15+int(60*(index+1)/len(chunks)))
                    diagnostics=getattr(extractor,'extraction_diagnostics',{})
                    if diagnostics:
                        event('片段校验汇总 · '+ ' · '.join(f'{key} {value}' for key,value in diagnostics.items() if value))
                    id_map = {r['id']: f"{chunk['id']}:{r['id']}" for r in extracted}
                    for candidate in getattr(extractor,'review_candidates',[]):
                        if candidate.get('kind')=='entity':
                            rid=candidate['record_id'];id_map[rid]=f"{chunk['id']}:{rid}"
                    for candidate in getattr(extractor,'review_candidates',[]):
                        candidate={**candidate}
                        for key in ('record_id','subject_id','object_id','entity_id'):
                            if key in candidate:candidate[key]=id_map[candidate[key]]
                        candidate_evidence=(candidate.get('attribute_evidence') or
                            candidate.get('evidence') or chunk['text'])
                        local_offset=chunk['text'].find(candidate_evidence)
                        candidate_start=(chunk['metadata']['start_char']+local_offset
                            if local_offset>=0 else chunk['metadata']['start_char'])
                        candidate_end=(candidate_start+len(candidate_evidence)
                            if local_offset>=0 else chunk['metadata']['end_char'])
                        review_candidates.append({**candidate,'id':str(uuid4()),'status':'pending',
                            'ontology_id':version['id'],'chunk_id':chunk['id'],
                            'start_char':candidate_start,'end_char':candidate_end,
                            'source_hash':source_text_hash,
                            'evidence':candidate_evidence,'source_version_id':receipt['version_id'],
                            'valid_from':request.get('valid_from'),'valid_until':request.get('valid_until'),
                            'applicability':metadata['applicability'],
                            'published_at':metadata.get('published_at'),
                            'effective_time_source':metadata['effective_time_source'],
                            'created_at':utc_now()})
                    for row in extracted:
                        row['id'] = id_map[row['id']]
                        for key in ('subject_id', 'object_id'):
                            if row.get(key) in id_map:
                                row[key] = id_map[row[key]]
                        row['ontology_id'] = version['id']
                        row['metadata'] = {**row.get('metadata', {}), 'chunk_id': chunk['id'],
                                           'start_char': chunk['metadata']['start_char'], 'extraction_backend': 'semantica',
                                           'ontology_slice': {
                                               'ontology_id': version['id'],
                                               'selector_version': slice_receipt['selector_version'],
                                               'term_count': len(slice_receipt['terms']),
                                               'degraded': slice_receipt['degraded'],
                                               'fallback': slice_receipt.get('fallback'),
                                           }}
                        if row['kind'] == 'attribute' or (
                                row['kind'] == 'relation' and row['metadata'].get('evidence_status') == 'exact'):
                            # Locate the quotation itself in the source before storing its offsets.
                            meta = row['metadata']
                            quote = (meta.get('attribute_evidence') or meta.get('passage')
                                     or meta.get('evidence') or row.get('text'))
                            if quote:
                                meta['passage'] = quote
                            offset = chunk['text'].find(quote) if isinstance(quote, str) and quote else -1
                            start = chunk['metadata']['start_char'] + offset
                            if (offset >= 0 and chunk['text'].find(quote, offset + 1) < 0
                                    and request['text'][start:start + len(quote)] == quote):
                                meta.update(start_char=start, end_char=start + len(quote))
                            else:
                                # Keep the frozen source/quote but never invent an exact location.
                                meta.pop('start_char', None)
                                meta.pop('end_char', None)
                    derived.extend(extracted)
            elif extraction_mode == 'discovery':
                from ..integrations.semantica_adapter import SemanticaExtractor
                from ..repository import OntologyNotPublished
                from .ontology_slice import OntologySliceSelector
                from .ontology_vocabulary import index_governed_vocabulary
                extractor=SemanticaExtractor()
                baseline_version=selected_ontology_version
                if baseline_version is None:
                    try:
                        baseline_version=self.repository.get_ontology(project_id)
                    except OntologyNotPublished:
                        pass
                if baseline_version is None:
                    baseline_summary = None
                    baseline_class_names=frozenset()
                else:
                    baseline_ontology=Ontology(baseline_version['turtle'])
                    baseline_summary=baseline_ontology.summary(active_only=True)
                    slice_selector=OntologySliceSelector()
                    baseline_class_names=frozenset(
                        name
                        for record in index_governed_vocabulary(baseline_ontology.graph)
                        if 'class' in record.kinds
                        for name in (record.local_name,*record.labels)
                        if str(name).strip())
                event('开放本体发现已启用 · 候选不会直接进入正式图谱',15)
                discovery_source_hash = hashlib.sha256(request['text'].encode('utf-8')).hexdigest()
                time_evidence = temporal_evidence_text(request['text'], request.get('_document_temporal_exclusions', ()))
                adaptive = request.get('extraction_context') == 'adaptive'
                discovery_settings = {k: v for k, v in request.items()
                                      if not k.startswith('_') and k not in ('title', 'text', 'metadata',
                                                                              'extraction_context', 'extraction_window_tokens')}
                discovery_settings['baseline'] = baseline_version['id'] if baseline_version else None

                def discover_input(text, bounds, ordinal, index, total, window=None):
                    with stage(f"开放发现范围 {index+1}/{total} · 位置 {bounds[0]}–{bounds[1]}",15+int(60*index/total)):
                        detailed_iris = set()
                        if baseline_version is not None:
                            slice_receipt = slice_selector.select_terms(
                                text, baseline_ontology, ontology_id=baseline_version['id'])
                            detailed_iris = {item['term_iri'] for item in slice_receipt['terms']}
                        options = {
                            'include_attributes':request.get('extract_attributes',False),
                            'reserved_class_names':baseline_class_names,
                            'ontology_summary':baseline_summary,'detailed_iris':detailed_iris}
                        if window:
                            options['contextual'] = True
                            if window.get('references'):
                                options['reference_context'] = window['references']
                        parameters = {'window': window} if window else {}
                        return self.extract_ingest_chunk(extractor,text,discovery_options=options,
                            checkpoint_context=checkpoint_context,ordinal=ordinal,settings=discovery_settings,**parameters)

                if adaptive:
                    from .discovery_context import (EvidenceIndex, RegulatoryReferences, adaptive_windows,
                                                    TokenizerUnavailable, bind_candidates, plan_token_windows,
                                                    plan_windows, vllm_token_count, window_budget)
                    from ..core.llm_config import ExtractionContextLimit
                    text = request['text']
                    input_budget = current_llm().input_budget
                    if input_budget is not None and input_budget < 4096:
                        raise ExtractionContextLimit('抽取模型的输入空间不足以容纳提示和正文')
                    budget = window_budget(input_budget, request.get('extraction_window_tokens'))
                    discovery_settings['extraction_window_budget'] = budget
                    if request.get('_model_token_windows') and len(text.encode())>budget:
                        config = current_llm()

                        def count_tokens(value):
                            return vllm_token_count(config, value)

                        def build_window_plan():
                            try:
                                return {'unit':'tokens','windows':plan_token_windows(text,chunk_records,budget,count_tokens)}
                            except TokenizerUnavailable:
                                return {'unit':'utf8_bytes','windows':plan_windows(text,chunk_records,budget)}

                        plan=checkpoint_context.discovery_window_plan(discovery_source_hash,budget,build_window_plan)
                        windows=plan['windows']
                        if plan['unit']=='tokens':
                            discovery_settings['extraction_window_unit']='tokens'
                    else:
                        windows=plan_windows(text,chunk_records,budget)
                    evidence = EvidenceIndex(text, chunk_records)
                    references = (RegulatoryReferences(text, chunk_records)
                                  if request.get('chunk_strategy') == 'regulatory' else None)
                    anchors = {chunk['id']: chunk['metadata'] for chunk in chunk_records}
                    ends = iter(sorted(value['end_char'] for value in anchors.values()))
                    next_end = next(ends, None)

                    def run_window(start, end, ordinal, root, total, can_split, tail):
                        window = {'bounds': (start, end), 'text': text[start:end], 'root': root,
                                  'total': total, 'can_split': can_split, 'tail': tail}
                        if references:
                            window['references'] = references.outside((start, end), min(2048, budget // 5))
                        return discover_input(window['text'], window['bounds'], ordinal, root, total, window)

                    inputs = ((None, bounds, bind_candidates(candidates, evidence, bounds, receipt['version_id']))
                              for bounds, candidates in adaptive_windows(text, windows, run_window))
                else:
                    inputs = ((chunk, bounds, discover_input(chunk['text'], bounds, index, index, len(chunk_records)))
                              for index, chunk in enumerate(chunk_records)
                              for bounds in [(chunk['metadata']['start_char'], chunk['metadata']['end_char'])])

                emitted = set()
                for chunk,bounds,candidates in inputs:
                    if adaptive:
                        while next_end is not None and next_end <= bounds[1]:
                            processed_chunks += 1
                            next_end = next(ends, None)
                    else:
                        processed_chunks += 1
                    id_map = {} if adaptive else {item['id']:f"{chunk['id']}:discovery:{item['id']}" for item in candidates}
                    for item in candidates:
                        if adaptive and item['id'] in emitted:
                            continue
                        emitted.add(item['id'])
                        item_metadata = dict(item.get('metadata') or {})
                        item_metadata.pop('effective_time_source', None)
                        anchor = anchors.get(item.get('chunk_id')) if adaptive else chunk['metadata']
                        fact_start = discovery_effective_start(item_metadata, time_evidence,
                            anchor['start_char'], anchor['end_char']) if anchor else None
                        if fact_start and request['valid_until'] and fact_start >= request['valid_until']:
                            fact_start = None
                        if fact_start:
                            item_metadata.update(valid_from=fact_start, effective_time_source='extracted')
                        if not adaptive:
                            quote = item.get('attribute_evidence') or item.get('evidence') or chunk['text']
                            offset = chunk['text'].find(quote)
                            start = bounds[0] + offset if offset >= 0 else bounds[0]
                            end = start + len(quote) if offset >= 0 else bounds[1]
                            item = {**item, 'id': id_map[item['id']], 'chunk_id': chunk['id'],
                                    'start_char': start, 'end_char': end, 'evidence': quote}
                            for key in ('subject_id', 'object_id', 'entity_id'):
                                if item.get(key) in id_map:
                                    item[key] = id_map[item[key]]
                        item={**item,
                            'source_version_id':receipt['version_id'],'source_hash':discovery_source_hash,
                            'status':'pending','created_at':utc_now(),
                            'applicability':metadata['applicability'],
                            'published_at':metadata.get('published_at'),
                            'effective_time_source':'extracted' if fact_start else metadata['effective_time_source'],
                            'valid_from':fact_start or request.get('valid_from'),
                            'valid_until':request.get('valid_until')}
                        if item_metadata or 'metadata' in item:
                            item['metadata'] = item_metadata
                        discovery_candidates.append(item)
                    event(f"开放发现范围 {bounds[0]}–{bounds[1]} · 实体 {sum(x['kind']=='entity' for x in candidates)} · 关系 {sum(x['kind']=='relation' for x in candidates)} · 属性 {sum(x['kind']=='attribute' for x in candidates)}")
            keep_parsed_chunks = False
            extracted_at = utc_now()
            extracted_source_hash = hashlib.sha256(request['text'].encode('utf-8')).hexdigest()
            for row in derived:
                extracted_start = row.get('valid_from')
                valid_from = extracted_start or request.get('valid_from')
                valid_until = row.get('valid_until') or request.get('valid_until')
                if valid_from and valid_until and normalize_time(valid_from) >= normalize_time(valid_until):
                    raise ValueError('业务时间区间必须具有正时长')
                row.update(source_id=doc_id, valid_from=valid_from, valid_until=valid_until)
                effective_source = ('explicit' if extracted_start else
                                    metadata.get('effective_time_source', 'unknown'))
                row['metadata'] = {**metadata, **row.get('metadata', {}),
                    'source_version_id': receipt['version_id'],
                    'source_hash': extracted_source_hash,
                    'applicability':metadata['applicability'],
                    'published_at':metadata.get('published_at'),
                    'effective_time_source':effective_source,
                    'status': 'ready', 'extracted_at': extracted_at}
            # 写入前完成向量化与校验；收据完成状态与派生记录一并存储。
            # 资料正文、候选及图谱是不同的就绪标记。仅资料模式保留可查看的正文和切片，抽取模式才有候选或结构化知识。
            final_readiness=readiness(document_ready=True,keyword_ready=True,semantic_ready=True,
                candidate_ready=extraction_mode in ('ontology','discovery'),
                graph_ready=extraction_mode=='ontology')
            document['metadata'] = {**metadata, 'status': 'ready', 'active_stage':None,
                                    'readiness':final_readiness,'extracted_at': extracted_at,
                                    'review_candidates':review_candidates,
                                    **({'discovery_candidates':discovery_candidates} if discovery_candidates else {})}
            if review_candidates:event(f'本次 {len(review_candidates)} 条知识候选等待审核；其余合法知识继续保存')
            pending_assertions=[]
            for candidate in [*review_candidates,*discovery_candidates]:
                if candidate.get('kind')=='exception':
                    continue
                start=candidate.get('start_char');end=candidate.get('end_char')
                if type(start) is int and end is None:
                    end=start+len(candidate.get('evidence',''))
                pending_assertions.append({
                    'id':candidate['id'],'kind':candidate.get('kind','relation'),
                    'document_id':doc_id,
                    'document_version_id':candidate.get('source_version_id',receipt['version_id']),
                    'chunk_id':candidate.get('chunk_id'),'source_hash':candidate.get('source_hash'),
                    'start_char':start,'end_char':end,'quote':candidate.get('evidence'),
                    'payload':candidate,'actor':'extractor'})
            document_plan = None
            if (extraction_mode == 'documents' and not metadata.get('reprocessing')
                    and not (derived or pending_assertions or request.get('_resolution_reviews'))):
                document_plan = self._prepare_new_document_completion(
                    project_id, document, chunk_records, receipt, operation_context)
            event('抽取阶段结束；等待融合／写入锁',78)
            should_reconcile = extraction_mode == 'ontology' and request.get('resolve_entities', True)
            if checkpoint_context:
                if should_reconcile:
                    checkpoint_context.update_progress('merging', 78)
                else:
                    checkpoint_context.update_progress('committing', 85)
            with self.lock:
                if checkpoint_context:
                    checkpoint_context.guard()
                    if extraction_mode in ('ontology','discovery'):
                        from ..repository import OntologyNotPublished
                        try:active_id=self.repository.get_ontology(project_id)['id']
                        except OntologyNotPublished:active_id=None
                        if active_id!=checkpoint_context.expected_active_ontology:
                            error=ValueError('ontology changed during extraction')
                            error.code='ontology_version_changed'
                            raise error
                existing_chunks={chunk['id']:0 for chunk in chunk_records}
                retired_chunks=[]
                if prior:
                    current_ids={chunk['id'] for chunk in chunk_records}
                    unseen_ids=current_ids.copy()
                    for old in self.repository.document_chunks(project_id,doc_id):
                        existing_chunks[old['id']]=old['version']
                        unseen_ids.discard(old['id'])
                        if old['id'] in current_ids:continue
                        tombstone={key:value for key,value in old.items() if key in RecordWrite.model_fields}
                        tombstone['metadata']={**tombstone.get('metadata',{}),'_deleted':True}
                        retired_chunks.append(tombstone)
                    # An ID absent from live chunks may have a historical tombstone.
                    existing_chunks.update(self.repository.latest_record_revision_numbers(project_id, unseen_ids))
                if document_plan is not None and (retired_chunks or any(existing_chunks.values())):
                    document_plan = None
                from ..domain.entity_identity import IdentityResolutionStale
                original_derived=deepcopy(derived)
                original_reviews=deepcopy(request.get('_resolution_reviews',[]))
                for identity_attempt in range(3):
                    derived=deepcopy(original_derived)
                    request['_resolution_reviews']=deepcopy(original_reviews)
                    expected_versions=dict(existing_chunks)
                    if should_reconcile:
                        if checkpoint_context:
                            checkpoint_context.update_progress('merging', 80)
                        from .reconciliation import reconcile
                        with stage(f"实体消歧融合 · 语义自动合并 {bool(request.get('auto_merge'))} · 阈值 {request.get('merge_threshold',.88)}",80):
                            derived,revisions=reconcile(self,project_id,derived,request,receipt)
                        expected_versions.update({r['id']:revisions.get(r['id'],0) for r in derived})
                        if checkpoint_context:
                            checkpoint_context.update_progress('committing', 85)
                    else:
                        expected_versions.update({row['id']:0 for row in derived})
                    shacl_reviews=[]
                    try:
                        with self.repository._formal_write_transaction(project_id):
                            # 把新切片、退役切片、派生知识和资料完成回执放进同一写入。这样客户端重新处理后可以按一个已提交版本查看完整结果。
                            committed=self.write(project_id,[*chunk_records,*retired_chunks,*derived],
                                completion=(document,receipt['version']),expected_versions=expected_versions,
                                relation_constraint_mode=request.get('relation_constraint_mode','review'),
                                shacl_mode='review',shacl_review_out=shacl_reviews,operation='extract',
                                resolution_reviews=request.get('_resolution_reviews',[]),pending_assertions=pending_assertions,
                                operation_context=operation_context,defer_milvus_sync=True,
                                _document_plan=document_plan)
                            completed=committed[0]
                            saved=[row for row in committed[1:] if not row.get('metadata',{}).get('_deleted')]
                            chunks_by_id={row['id']:row for row in saved if row['kind']=='chunk'}
                            saved_chunks=[chunks_by_id[chunk['id']] for chunk in chunk_records]
                            # 切片正式落库后获得固定记录版本，再把原文范围映射到这些版本。问答和资料阅读器之后可用它们定位同一段原文。
                            if checkpoint_context:checkpoint_context.map_chunks(project_id,saved_chunks)
                            if request.get('_source_span_mapper'):request['_source_span_mapper'](saved_chunks)
                            if shacl_reviews:
                                source_hash = extracted_source_hash
                                derived_by_id = {r['id']: r for r in derived}
                                seen=set()
                                for violation in shacl_reviews:
                                    key=(violation.get('record_id'),violation.get('path'),violation.get('constraint'),violation.get('message'))
                                    if key in seen:continue
                                    seen.add(key)
                                    row = derived_by_id.get(violation.get('record_id'), {})
                                    start=row.get('metadata', {}).get('start_char', 0)
                                    review_candidates.append({
                                        'id': str(uuid4()), 'status': 'pending', 'kind': 'validation',
                                        'record_id': violation.get('record_id'), 'record_kind':row.get('kind'),
                                        'text': row.get('text', ''),
                                        'proposed_type': row.get('type', ''),
                                        'reason': '本体约束异常已记录；知识已保存，请确认例外或标记整改',
                                        'constraint':violation.get('constraint'), 'path':violation.get('path'),
                                        'path_label':violation.get('path_label'), 'severity':violation.get('severity'),
                                        'message':violation.get('message'), 'actual_value':violation.get('value'),
                                        'valid_at':violation.get('valid_at'),
                                        'ontology_id': violation.get('ontology_id') or row.get('ontology_id', ''),
                                        'chunk_id': row.get('metadata', {}).get('chunk_id', ''),
                                        'start_char': start,
                                        'end_char': row.get('metadata', {}).get('end_char', start+len(row.get('text',''))),
                                        'source_hash': source_hash,
                                        'evidence': row.get('text', ''),
                                        'source_version_id': receipt['version_id'],
                                        'valid_from': request.get('valid_from'),
                                        'valid_until': request.get('valid_until'),
                                        'applicability': metadata['applicability'],
                                        'published_at': metadata.get('published_at'),
                                        'effective_time_source': metadata['effective_time_source'],
                                        'created_at': utc_now()})
                                event(f'SHACL 本体异常 {len(seen)} 条已加入审核；知识未被阻塞')
                                completed['metadata'] = {**completed.get('metadata', {}), 'review_candidates': review_candidates}
                                completed = self.repository._put_record_for_operation(project_id,
                                    {k: v for k, v in completed.items() if k not in ('embedding', 'embedding_model',
                                     'version', 'version_id', 'recorded_at', 'superseded_at', 'project_id')},
                                    expected_version=completed['version'], operation=operation_context)
                            completed_run=self.repository.update_ingest_run(
                                project_id,run['id'],run['version'],status='completed',active_stage='completed',
                                readiness_patch={key:value for key,value in final_readiness.items() if key!='search_ready'},
                                counts_patch={'chunks_succeeded':len(saved_chunks),
                                    'assertions_pending':len(review_candidates),'records_accepted':len(saved)})
                            summary = {'pending_reviews': len(review_candidates),
                                       'discovery_candidates': sum(candidate.get('kind') in {'entity', 'relation', 'attribute'}
                                                                   for candidate in discovery_candidates),
                                       'discovery_exceptions': sum(candidate.get('kind') == 'exception'
                                                                   for candidate in discovery_candidates),
                                       'run_id': completed_run['id'], 'status': completed_run['status'],
                                       'active_stage': completed_run['active_stage'],
                                       'readiness': completed_run['readiness']}
                            if checkpoint_context:
                                checkpoint_context.record_publication(completed, saved, summary, public_settings)
                        run=completed_run
                        break
                    except IdentityResolutionStale:
                        if identity_attempt==2:raise
                        event('实体身份候选在写入前发生变化，重新解析后重试')
            self._drain_projections(project_id)
            event(f'文档检索已就绪 · 切片 {len(saved_chunks)} 条',98)
            event(f'落库完成 · {len(saved)} 条派生记录 · 文档 {doc_id}',99)
            return {'document': public(completed), 'records': [public(r) for r in saved], **summary}
        except Exception as exc:
            if checkpoint_context:checkpoint_context.guard()
            failure_details={}
            if isinstance(exc,OntologyValidationError):
                failure_details={'validation_error_count':len(exc.errors),'validation_errors':exc.errors[:100]}
            failure_readiness=run['readiness'] if run else initial_readiness
            last_published = None
            if metadata.get('reprocessing'):
                last_published = next((revision for revision in reversed(self.repository.history(project_id,doc_id))
                    if revision.get('metadata',{}).get('status') in ('ready','completed')), None)
            document['metadata'] = {**metadata, 'status': 'failed', 'active_stage':'failed',
                                    'readiness':failure_readiness,'failed_at': utc_now(),
                                    'error_type': type(exc).__name__,**failure_details}
            if last_published:
                # A failed reprocessing attempt owns its run status. Restore the
                # published document and its candidate/evidence pointers.
                document = {key: value for key,value in last_published.items() if key in RecordWrite.model_fields}
            try:
                if keep_parsed_chunks:
                    # A new upload already has a complete parsed source. Keep
                    # its independently usable text without publishing facts.
                    with self.lock, self.repository._formal_write_transaction(project_id):
                        parsed_only = [{**chunk, 'metadata': {
                            **chunk['metadata'], 'retained_after_extraction_failure': True}}
                            for chunk in chunk_records]
                        committed = self.write(
                            project_id, parsed_only, completion=(document, receipt['version']),
                            expected_versions={chunk['id']: 0 for chunk in chunk_records},
                            operation='extract', operation_context=operation_context,
                            defer_milvus_sync=True)
                        saved = {row['id']: row for row in committed if row['kind'] == 'chunk'}
                        request['_source_span_mapper']([saved[row['id']] for row in chunk_records])
                    self._drain_projections(project_id)
                else:
                    with self.repository._formal_write_transaction(project_id) if checkpoint_context else nullcontext():
                        self.repository._put_record_for_operation(
                            project_id, document, expected_version=receipt['version'],
                            operation=operation_context)
            except ValueError as conflict:
                if '版本冲突' not in str(conflict):
                    raise
                raise RuntimeError(f'文档 {doc_id} 在摄取期间已变更；已保留更新的修订版本') from exc
            if run:
                from .ingest_retry import classify_error
                public_error=classify_error(exc)
                run=self.repository.update_ingest_run(project_id,run['id'],run['version'],status='failed',
                    active_stage='failed',
                    counts_patch={'chunks_failed':max(0,len(chunk_records)-processed_chunks)},
                    failure={'type':type(exc).__name__,'code':public_error.code,'message':public_error.message,
                             'retryable':public_error.retryable})
            error=RuntimeError(f'文档 {doc_id} 已保留；摄取失败')
            error.failed_chunk_ordinal=getattr(exc,'failed_chunk_ordinal',None)
            raise error from exc

    @llm_operation(uses_llm=lambda self, project_id, request: bool(request.get('generate')))
    @project_operation(LOG, '基于证据回答问题')
    def answer(self, project_id, request):
        from time import perf_counter
        from .answers import prepare_answer, final_answer, answer_messages, finish_timings, generation_state
        from .answer_validity import freeze_qa_request
        from .qa_follow_up import resolve_knowledge_request
        from .provenance import ProvenanceService
        from .qa_policy import model_evidence
        started = perf_counter()
        request = freeze_qa_request(self, project_id, resolve_knowledge_request(request))
        provenance = ProvenanceService(self.repository)
        run_id = provenance.begin_retrieval(project_id, request)
        answer_id = None
        try:
            retrieval, evidence, answer_id = prepare_answer(self, project_id, request, provenance, run_id)
            answer = '\n\n'.join(f"[{row['citation']}] {row['text']}" for row in evidence)
            mode = 'evidence_only'
            called = False
            material = model_evidence(evidence, retrieval)
            if request.get('generate') and material:
                llm_started = perf_counter()
                config = current_llm()
                url, key, model = config.base_url, config.api_key, config.model
                if not all((url, key, model)):
                    raise RuntimeError('请在「项目管理 → 设置 → 模型配置」为本项目启用大模型')
                called = True
                with external_client(120) as client:
                    response = client.post(url+'/chat/completions', headers={'Authorization': f'Bearer {key}'}, json={
                        'model': model, 'messages': answer_messages(request['query'], material,
                            as_of=retrieval.get('as_of'), known_at=retrieval.get('known_at'),
                            answer_purpose=retrieval.get('answer_purpose'),attribute_conflicts=retrieval.get('attribute_conflicts')),
                        **completion_options(model)})
                    response.raise_for_status()
                    try:
                        answer = response.json()['choices'][0]['message']['content']
                        if not isinstance(answer, str) or not answer.strip():
                            raise ValueError('期望非空的回答文本')
                    except (ValueError, KeyError, IndexError, TypeError) as exc:
                        raise RuntimeError('LLM 提供商返回了无效的回答响应') from exc
                mode = 'llm'
                called = True
                retrieval['timings_ms']['llm'] = (perf_counter() - llm_started) * 1000
            complete_started = perf_counter()
            answer, mode, audit = final_answer(answer, mode, evidence, retrieval)
            provenance.complete_answer(project_id, answer_id, run_id, answer, mode, evidence,
                                       eligibility_audit=audit,
                                       generation=generation_state(request, evidence, retrieval, called=called))
            retrieval['timings_ms']['complete'] = (perf_counter() - complete_started) * 1000
            finish_timings(retrieval, started)
            return {**retrieval, 'answer': answer, 'evidence': evidence, 'mode': mode,
                    'generation': generation_state(request, evidence, retrieval, called=called),
                    'answer_id': answer_id, 'retrieval_run_id': run_id,
                    'provenance_complete': True, 'eligibility_audit': audit}
        except Exception as exc:
            provenance.fail_activity(project_id, answer_id or run_id, 'failed',
                                     {'type': type(exc).__name__, 'message': '回答不可用。'})
            raise
