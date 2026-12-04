"""版本化实体治理：Semantica 建议、事务化服务写入。"""
import json
import hashlib
import logging
from contextlib import contextmanager, nullcontext
from uuid import uuid4

from ..core.logging import project_operation
from ..models import RecordWrite
from ..domain.applicability import scope_identity
from ..domain.entity_identity import (compatible_identity, require_projection_ready, source_boundary)
from ..repository.attribute_conflicts import ConflictReads
from .project_embeddings import entity_resolver_for
from .service import public
from ..core.time import utc_now

LOG = logging.getLogger(__name__)


def writable(row):
    return {key:value for key,value in row.items() if key in RecordWrite.model_fields}


class Governance:
    def __init__(self, service):
        self.service = service
        self.repo = service.repository
        self._conflict_reads = ConflictReads(self.repo)

    def _rows(self,p):
        return {r['id']:r for r in self.repo.current_records(p)}

    def alias(self,p,entity_id,alias,expected_version):
        alias = alias.strip()
        if not alias or len(alias)>500:
            raise ValueError('别名必须包含 1..500 个字符')
        with self.service.lock:
            rows=self._rows(p)
            row=rows.get(entity_id)
            if not row or row['kind']!='entity' or row.get('metadata',{}).get('_deleted'):
                raise KeyError(entity_id)
            for other in rows.values():
                if other['id']!=entity_id and other['kind']=='entity' and not other.get('metadata',{}).get('_deleted'):
                    names=[other['text'],*other.get('metadata',{}).get('aliases',[])]
                    if alias.casefold() in [x.casefold() for x in names if isinstance(x,str)]:
                        raise ValueError('该别名已属于另一个实体；请显式解析或合并')
            updated=writable(row)
            updated['metadata']={**row.get('metadata',{}),'aliases':list(dict.fromkeys([*row.get('metadata',{}).get('aliases',[]),alias]))}
            return public(self.service.write(p,[updated],expected_versions={entity_id:expected_version})[0])

    def resolve(self,p,text,scope=None,threshold=0.7):
        if not isinstance(text,str) or not text.strip() or not 0<=threshold<=1:
            raise ValueError('需要文本且阈值在 0..1 之间')
        kinds=(scope or {}).get('kinds')
        rows=([r for r in self.service.scoped(p,{**(scope or {}),'kinds':['entity']})
               if r['kind']=='entity' and not (r.get('metadata') or {}).get('_deleted')]
              if kinds is None or 'entity' in kinds else [])
        exact=[]
        for row in rows:
            names=[row['text'],*row.get('metadata',{}).get('aliases',[])]
            if text.casefold() in [x.casefold() for x in names if isinstance(x,str)]:
                exact.append(row)
        if len(exact)==1:
            row=exact[0]
            return {'status':'exists' if text==row['text'] else 'alias','canonical':public(row),'candidates':[],'backend':'exact+aliases'}
        if exact:
            return {'status':'exact_duplicates','canonical':None,
                'candidates':[{**public(row),'score':1.0,'reasons':['exact_name_or_alias']} for row in exact[:12]],
                'backend':'exact+aliases'}
        hits=(entity_resolver_for(self.service, p).semantic_candidates(
            p,text,rows,scope=scope,limit=12) if rows else [])
        candidates=[{**public(row),'reasons':['milvus_embedding']} for row in hits
                    if row['score']>=threshold]
        return {'status':'candidates','canonical':None,'candidates':candidates,
                'backend':'milvus' if rows else 'exact+aliases'}

    def _commit(self,p,before,updates,operation,backend='service',redirects=None,reversal_of=None,
                resolution_decisions=None,assertion_decisions=None,audit_extra=None,expected_dependencies=None,
                conflict_actions=None,quarantine_conflicts=None,defer_milvus_sync=False):
        op_id=str(uuid4())
        expected={**(expected_dependencies or {}), **{r['id']:r['version'] for r in before}}
        for row in updates:
            row['metadata']={**row.get('metadata',{}),'_operation_id':op_id}
        audit=dict(id='audit:'+op_id,kind='document',text=f'{operation}: '+', '.join(r['id'] for r in before),
                   metadata={'_audit':True,'operation':operation,'operation_id':op_id,'backend':backend,'created_at':utc_now(),
                             'before':[public(r) for r in before],**(audit_extra or {})})
        expected[audit['id']]=0
        # 'reclassify'（C2 受控重分类）映射到 formal_writes 里早就留好的 'ontology_remap'：
        # 审计记录里 operation 仍是 'reclassify'（UI 才认得出"迁到新本体"），
        # 正式写入用的是 FORMAL_OPERATIONS 白名单里的名字（不能自造）。
        formal_operation={'merge':'merge_rewrite','undo':'merge_reversal',
                          'delete':'retract_source',
                          'reclassify':'ontology_remap'}.get(operation,'manual_write')
        ledger={'id':op_id,'operation':formal_operation,'redirects':redirects or {},
                'before_state':[public(r) for r in before],
                'expected_versions':expected,'reversal_of':reversal_of}
        for action in conflict_actions or []:
            if action['kind']=='conflict_set_create':action['operation_id']=op_id
        saved=self.service.write(p,[*updates,audit],expected_versions=expected,
            operation=formal_operation,ledger=ledger,resolution_decisions=resolution_decisions,
            assertion_decisions=assertion_decisions,conflict_actions=conflict_actions,
            quarantine_conflicts=quarantine_conflicts,defer_milvus_sync=defer_milvus_sync)
        return {'operation_id':op_id,'backend':backend,'records':[public(r) for r in saved if r['id']!=audit['id']]}

    @staticmethod
    def _attribute_identity(row):
        return json.dumps([row.get('datatype'),row.get('value')],ensure_ascii=False,
                          allow_nan=False,sort_keys=True,separators=(',',':'))

    def _attribute_conflicts(self,p,keep,attributes):
        from .ontology import Ontology
        ontologies={}
        by_predicate={}
        for row in attributes:
            by_predicate.setdefault(row['type'],[]).append(row)
        conflicts=[]
        for predicate,candidates in by_predicate.items():
            constrained=False
            for row in candidates:
                ontology_id=row.get('ontology_id')
                if ontology_id not in ontologies:
                    ontologies[ontology_id]=Ontology(
                        self.repo.get_ontology(p,ontology_id)['turtle'])
                if ontologies[ontology_id].attribute_max_count_one(predicate,keep['type']):
                    constrained=True
                    break
            if not constrained:
                continue
            by_id={row['id']:row for row in candidates}
            instants=sorted({row.get('valid_from') for row in candidates
                             if row.get('valid_from')})
            if any(not row.get('valid_from') for row in candidates):
                instants.insert(0,None)
            active_sets=set()
            for instant in instants:
                active_rows=[row for row in candidates if
                    (instant is None and not row.get('valid_from')) or
                    (instant is not None and
                     (not row.get('valid_from') or row['valid_from']<=instant) and
                     (not row.get('valid_until') or instant<row['valid_until']))]
                from ..domain.validation_scope import validation_contexts
                for scoped,_ in validation_contexts(active_rows):
                    active=frozenset(row['id'] for row in scoped)
                    if len(active)>1 and len({self._attribute_identity(by_id[record_id])
                                              for record_id in active})>1:
                        active_sets.add(active)
            maximal=[group for group in active_sets
                     if not any(group<other for other in active_sets)]
            for group in sorted(maximal,key=lambda item:sorted(item)):
                rows=[by_id[record_id] for record_id in sorted(group)]
                conflicts.append({'predicate':predicate,'record_ids':[r['id'] for r in rows],
                    'values':[{key:r.get(key) for key in
                               ('id','version','version_id','value','datatype','valid_from','valid_until')} for r in rows]})
        return conflicts

    def _merge_inputs(self,p,keep_id,drop_id,expected_versions):
        if keep_id==drop_id:
            raise ValueError('请选择两个不同的实体')
        from ..repository.duplicate_entities import DuplicateReads
        rows=DuplicateReads(self.repo).merge_rows(p,[keep_id,drop_id])
        keep,drop=rows.get(keep_id),rows.get(drop_id)
        if not keep or not drop:
            raise KeyError(keep_id if not keep else drop_id)
        if any(r['kind']!='entity' or r.get('metadata',{}).get('_deleted') for r in (keep,drop)):
            raise ValueError('合并需要两个有效实体')
        if expected_versions!={keep_id:keep['version'],drop_id:drop['version']}:
            raise ValueError('版本冲突：请刷新实体版本')
        if keep['type']!=drop['type']:
            raise ValueError('合并要求相同的稳定类型 IRI')
        from .ontology import Ontology
        ontology=Ontology(self.repo.get_ontology(p)['turtle'])
        from .formal_writes import _published_identity_policy
        policy=_published_identity_policy(ontology,keep['type'])
        if not compatible_identity(keep,drop,policy):
            raise ValueError('合并要求相同身份范围、无唯一键冲突及兼容的业务时间区间/适用范围')
        if source_boundary(keep)!=source_boundary(drop):
            require_projection_ready(self.repo,p)
        if any(r.get('metadata',{}).get('_quarantined') and r.get('subject_id') in {keep_id,drop_id} for r in rows.values()):
            raise ValueError('实体已有待审核属性冲突，请先处理冲突集合')
        attributes=[r for r in rows.values() if r['kind']=='attribute' and
                    not r.get('metadata',{}).get('_deleted') and
                    not r.get('metadata',{}).get('_quarantined') and
                    r.get('subject_id') in {keep_id,drop_id}]
        conflicts=self._attribute_conflicts(p,keep,attributes)
        supports=self._conflict_reads.support_versions(p,[row['id'] for row in attributes])
        return rows,keep,drop,attributes,conflicts,supports

    @staticmethod
    def _affected_relations(rows,drop_id):
        return [r for r in rows.values() if r['kind']=='relation' and
                not r.get('metadata',{}).get('_deleted') and
                drop_id in (r.get('subject_id'),r.get('object_id'))]

    def _merge_fingerprint(self,p,rows,keep,drop,attributes,conflicts,supports):
        # Freeze exact revisions, values and affected membership, including
        # unchanged keep-side attributes and newly added attributes/relations.
        payload={'project_id':p,'keep':public(keep),'drop':public(drop),
                 'attributes':[public(row) for row in sorted(attributes,key=lambda r:r['id'])],
                 'relations':[public(row) for row in sorted(
                     self._affected_relations(rows,drop['id']),key=lambda r:r['id'])],
                 'conflicts':sorted(conflicts,key=lambda c:(c['predicate'],c['record_ids']))}
        payload['assertions']=supports
        encoded=json.dumps(payload,ensure_ascii=False,allow_nan=False,sort_keys=True,separators=(',',':'))
        return hashlib.sha256(encoded.encode('utf-8')).hexdigest()

    @contextmanager
    def _merge_commit_guard(self,p,keep_id,drop_id,expected_versions,fingerprint):
        # Despite its ingestion-era name, this seam runs every formal-write
        # precondition after the repository takes its transaction/table locks.
        # Compose the existing lease/source guard instead of replacing it.
        from ..core.ingest_context import ingest_commit_guard
        previous=ingest_commit_guard.get()

        @contextmanager
        def verify():
            with previous() if previous else nullcontext():
                inputs=self._merge_inputs(p,keep_id,drop_id,expected_versions)
                if self._merge_fingerprint(p,*inputs)!=fingerprint:
                    raise ValueError('融合预览已变化：属性、冲突或影响记录已更新，请重新预览并确认。')
                yield

        token=ingest_commit_guard.set(verify)
        try:
            yield
        finally:
            ingest_commit_guard.reset(token)

    def merge_preview(self,p,keep_id,drop_id,expected_versions):
        """Read the same compatibility and conflict rules used by the atomic merge."""
        with self.service.lock:
            rows,keep,drop,attributes,conflicts,supports=self._merge_inputs(
                p,keep_id,drop_id,expected_versions)
            relations=self._affected_relations(rows,drop_id)
            return {'keep':public(keep),'drop':public(drop),
                    'expected_versions':{keep_id:keep['version'],drop_id:drop['version']},
                    'attribute_conflicts':conflicts,
                    'preview_fingerprint':self._merge_fingerprint(p,rows,keep,drop,attributes,conflicts,supports),
                    'affected_records':{'relations':len(relations),'attributes':len(attributes)},
                    'attributes':[public(row) for row in attributes]}

    @project_operation(LOG, '合并实体')
    def merge(self,p,keep_id,drop_id,expected_versions,resolution_decision=None,
              attribute_winners=None, actor='merge-governance',preview_fingerprint=None,
              confirmed_identity=False,defer_milvus_sync=False):
        with self.service.lock:
            rows,keep,drop,attributes,conflicts,supports=self._merge_inputs(
                p,keep_id,drop_id,expected_versions)
            fingerprint=self._merge_fingerprint(p,rows,keep,drop,attributes,conflicts,supports)
            if preview_fingerprint is not None and preview_fingerprint!=fingerprint:
                raise ValueError('融合预览已变化：属性、冲突或影响记录已更新，请重新预览并确认。')
            winners=list(attribute_winners or [])
            if confirmed_identity and (not preview_fingerprint or winners):
                raise ValueError('确认身份融合需要最新预览指纹，且不能同时指定属性胜出值')
            conflict_ids={record_id for conflict in conflicts
                          for record_id in conflict['record_ids']}
            unrelated=sorted(set(winners)-conflict_ids)
            details=json.dumps(conflicts,ensure_ascii=False,sort_keys=True)
            if len(winners)!=len(set(winners)):
                raise ValueError(f'属性胜出记录不能重复；冲突详情：{details}')
            if unrelated:
                raise ValueError(f'属性胜出记录与冲突无关：{", ".join(unrelated)}；冲突详情：{details}')
            selected=[]
            for conflict in conflicts:
                if confirmed_identity:continue
                choices=[record_id for record_id in winners
                         if record_id in conflict['record_ids']]
                if len(choices)!=1:
                    raise ValueError('每个 maxCount 1 属性冲突组必须选择恰好一个现有记录 ID；'
                                     f'候选 {", ".join(conflict["record_ids"])}；冲突详情：{details}')
                selected.append((choices[0],conflict))
            if winners and not conflicts:
                raise ValueError(f'属性胜出记录与任何 maxCount 1 冲突无关：{", ".join(winners)}')
            from semantica.deduplication import EntityMerger
            operation=EntityMerger(preserve_provenance=True).merge_entity_group([
                {'id':r['id'],'name':r['text'],'type':r['type'],'properties':r.get('properties',{})} for r in (keep,drop)],strategy='keep_first')
            updated=writable(keep)
            # 将冲突的元数据/属性保留在原始不可变版本和断言事件中；
            # 选定的规范值优先。
            updated['properties']={**drop.get('properties',{}),**keep.get('properties',{})}
            aliases=[*keep.get('metadata',{}).get('aliases',[]),drop['text'],*drop.get('metadata',{}).get('aliases',[])]
            ontology_versions=list(dict.fromkeys(value for value in [
                *keep.get('metadata',{}).get('ontology_versions',[]),
                *drop.get('metadata',{}).get('ontology_versions',[]),
                keep.get('ontology_id'),drop.get('ontology_id')] if value))
            updated['metadata']={**keep.get('metadata',{}),'aliases':list(dict.fromkeys(aliases)),
                'ontology_versions':ontology_versions,
                'merge_backend':'semantica.EntityMerger','merge_advice':operation.metadata}
            from ..domain.entity_identity import merge_identity_keys
            from .formal_writes import _published_identity_policy
            from .ontology import Ontology
            policy=_published_identity_policy(Ontology(self.repo.get_ontology(p)['turtle']),keep['type'])
            updated['metadata']['identity_keys']=merge_identity_keys(keep,drop,policy)
            removed=writable(drop)
            removed['metadata']={**drop.get('metadata',{}),'_deleted':True,'merged_into':keep_id}
            before=[keep,drop]; updates=[updated,removed]
            for row in rows.values():
                if row['kind']=='relation' and not row.get('metadata',{}).get('_deleted') and drop_id in (row.get('subject_id'),row.get('object_id')):
                    before.append(row); edge=writable(row)
                    for key in ('subject_id','object_id'):
                        if edge[key]==drop_id: edge[key]=keep_id
                    updates.append(edge)
            attribute_by_id={row['id']:row for row in attributes}
            losing={}
            for winner_id,conflict in selected:
                winner=attribute_by_id[winner_id]
                winner_value=self._attribute_identity(winner)
                for record_id in conflict['record_ids']:
                    if self._attribute_identity(attribute_by_id[record_id])!=winner_value:
                        losing[record_id]=winner_id
            assertion_decisions=[]
            conflict_actions=[]
            accepted_supports={}
            for support in supports:
                if support['status']=='accepted':
                    accepted_supports.setdefault(support['canonical_record_id'],[]).append(support)
            if confirmed_identity:
                by_predicate={}
                for conflict in conflicts:by_predicate.setdefault(conflict['predicate'],set()).update(conflict['record_ids'])
                for predicate,member_ids in sorted(by_predicate.items()):
                    conflict_actions.append(dict(kind='conflict_set_create',id='conflict:'+str(uuid4()),
                        entity_id=keep_id,predicate=predicate,member_ids=sorted(member_ids)))
            for row in attributes:
                if confirmed_identity and row['id'] in conflict_ids:
                    before.append(row);candidate=writable(row);candidate['subject_id']=keep_id
                    candidate['metadata']={**row.get('metadata',{}),'_quarantined':True,
                        'conflict_set_ids':[a['id'] for a in conflict_actions if row['id'] in a['member_ids']]}
                    updates.append(candidate)
                    for assertion in accepted_supports.get(row['id'],()):
                        assertion_decisions.append(dict(id=assertion['id'],expected_version=assertion['decision_version'],
                            status='contradicting',reason='确认身份融合；单值属性全部保留并隔离，等待集合审核',actor=actor,canonical_record_id=row['id']))
                elif row['id'] in losing:
                    before.append(row)
                    loser=writable(row)
                    loser['metadata']={**row.get('metadata',{}),'_deleted':True,
                        'superseded_by_attribute':losing[row['id']],
                        'merge_conflict':'shacl_max_count_1'}
                    updates.append(loser)
                    for assertion in accepted_supports.get(row['id'],()):
                        reason=(f'实体合并后的 {row["type"]} 违反 maxCount 1；'
                                f'已选择属性记录 {losing[row["id"]]}')
                        assertion_decisions.extend([
                            {'id':assertion['id'],'expected_version':assertion['decision_version'],
                             'status':'contradicting','reason':reason,'actor':actor,
                             'canonical_record_id':row['id']},
                            {'id':assertion['id'],'expected_version':assertion['decision_version']+1,
                             'status':'superseded','reason':reason,'actor':actor,
                             'canonical_record_id':row['id']},
                        ])
                elif row.get('subject_id')==drop_id:
                    before.append(row)
                    attribute=writable(row)
                    attribute['subject_id']=keep_id
                    updates.append(attribute)
            decisions=[resolution_decision] if resolution_decision else None
            with self._merge_commit_guard(p,keep_id,drop_id,expected_versions,fingerprint):
                result=self._commit(p,before,updates,'merge','semantica',redirects={drop_id:keep_id},
                    resolution_decisions=decisions,assertion_decisions=assertion_decisions,
                    expected_dependencies={row['id']:row['version'] for row in attributes},
                    audit_extra={'actor': actor,'preview_fingerprint':fingerprint,'attribute_winners':winners},
                    conflict_actions=conflict_actions,
                    quarantine_conflicts=dict(entity_id=keep_id,predicates=[c['predicate'] for c in conflicts],
                        member_ids=sorted(conflict_ids),preview_fingerprint=fingerprint) if confirmed_identity and conflicts else None,
                    defer_milvus_sync=defer_milvus_sync)
                if confirmed_identity:
                    result['conflict_sets']=[self.conflict_read(p,a['id'],{}) for a in conflict_actions]
                return result

    def conflict_page(self, project_id, scope, *, limit, cursor, entity_id):
        return self._conflict_reads.page(project_id, scope, limit=limit, cursor=cursor, entity_id=entity_id)

    def conflict_read(self, project_id, set_id, scope):
        return self._conflict_reads.read(project_id, set_id, scope)

    def conflict_member(self, project_id, set_id, record_id, scope, *, expected_version_id):
        return self._conflict_reads.member(project_id, set_id, record_id, scope,
                                           expected_version_id=expected_version_id)

    def conflict_sources(self, project_id, set_id, record_id, scope, *, expected_version_id, limit, cursor):
        return self._conflict_reads.sources(project_id, set_id, record_id, scope,
                                            expected_version_id=expected_version_id, limit=limit, cursor=cursor)

    def delete(self,p,record_id,expected_version):
        with self.service.lock:
            rows=self._rows(p)
            row=rows.get(record_id)
            if not row: raise KeyError(record_id)
            if row['version']!=expected_version: raise ValueError('版本冲突：请刷新记录')
            affected=[row]+[r for r in rows.values() if r['id']!=record_id and
                (r.get('source_id')==record_id or r['kind']=='relation' and record_id in (r.get('subject_id'),r.get('object_id')))]
            # 若删除文档同时删除其来源实体，则一并移除相关关系边。
            deleted_ids={r['id'] for r in affected}
            affected += [r for r in rows.values() if r['id'] not in deleted_ids and r['kind']=='relation' and
                         deleted_ids.intersection((r.get('subject_id'),r.get('object_id')))]
            affected_ids={r['id'] for r in affected}
            deleted_entity_ids={r['id'] for r in affected if r['kind']=='entity'}
            affected += [r for r in rows.values() if r['id'] not in affected_ids and
                         r['kind']=='attribute' and
                         not r.get('metadata',{}).get('_deleted') and
                         r.get('subject_id') in deleted_entity_ids]
            updates=[{**writable(r),'metadata':{**r.get('metadata',{}),'_deleted':True}} for r in affected]
            result=self._commit(p,affected,updates,'delete')
            return {**result,'deleted':len(affected)}

    def operations(self,p):
        return [public(r) for r in self.repo.current_records(p) if r.get('metadata',{}).get('_audit')]

    def operation_detail(self,p,operation_id):
        audit = self.repo.latest_record_revision(p, 'audit:' + operation_id)
        metadata = audit.get('metadata', {})
        if not metadata.get('_audit') or metadata.get('operation_id') != operation_id:
            raise KeyError(operation_id)
        snapshots = self.repo.merge_operation_snapshots(p, operation_id)
        if snapshots is None:
            return {'before': metadata.get('before') or [], 'after': [], 'redirects': {}}
        return {
            'before': snapshots['before_state'],
            'after': [row for row in snapshots['after_state'] if not row.get('metadata', {}).get('_audit')],
            'redirects': snapshots['redirects'],
        }

    def duplicate_groups(self,p):
        """同名同类型的实体分组 —— 台账顶部「疑似重复」数字与"点进去直接合并"的入口。

        口径写死为**名称完全相同（忽略大小写与首尾空白）且本体类型相同**，
        也就是查重向导第一步 exact_name_or_alias 的同一档；这里**不做模糊匹配** ——
        模糊分会给出用户没法自己核对的数字（"这三组凭什么算重复"）。
        近名重复仍然走「查重」按钮的语义档（DuplicateDetector）。
        已软删除的实体不参与统计；没有名字的记录跳过（无意义的分组）。
        """
        groups={}
        for row in self.repo.current_records(p,kinds=['entity']):
            if row.get('metadata',{}).get('_deleted'):continue
            name=' '.join(str(row.get('text') or '').split()).casefold()
            if not name:continue
            groups.setdefault((name,row.get('type') or ''),[]).append({
                'id':row['id'],'text':row['text'],'type':row.get('type') or '',
                'version':row.get('version'),'ontology_id':row.get('ontology_id'),
                'source_id':row.get('source_id')})
        return [{'name':members[0]['text'],'type':key[1],'members':members}
                for key,members in sorted(groups.items()) if len(members)>1]

    @project_operation(LOG, '扫描重复实体')
    def scan_duplicates(self,p,*,limit=20,cursor=None,document_id=None,document_version_id=None,document_mode=None,
                        reviewer=None):
        from ..repository.duplicate_entities import DuplicateReads
        with self.repo.independent_read_view() as reader:
            return DuplicateReads(reader).scan(p,limit=limit,cursor=cursor,document_id=document_id,
                document_version_id=document_version_id,document_mode=document_mode,reviewer=reviewer)

    def deferred_duplicate_groups(self, p, *, reviewer, limit=20, before=None):
        from ..repository.duplicate_entities import DuplicateReads
        with self.repo.independent_read_view() as reader:
            return DuplicateReads(reader).deferred_groups(p, reviewer, limit=limit, before=before)

    def defer_duplicate_group(self, p, key, membership, *, reviewer):
        from ..repository.duplicate_entities import DuplicateReads
        return DuplicateReads(self.repo).defer_group(p, reviewer, key, membership)

    def restore_duplicate_group(self, p, ident, *, reviewer, **scope):
        from ..repository.duplicate_entities import DuplicateReads
        return DuplicateReads(self.repo).restore_deferred_group(p, reviewer, ident, **scope)

    def preview_duplicate_group(self,p,key):
        from .duplicate_governance import DuplicateGovernance
        from copy import copy
        with self.service.lock,self.repo.independent_read_view() as reader:
            scoped=copy(self);scoped.repo=reader
            return DuplicateGovernance(scoped).preview(p,key)

    def preview_duplicate_groups(self, p, keys):
        from copy import copy
        from .duplicate_governance import DuplicateGovernance
        with self.repo.independent_read_view() as reader:
            scoped = copy(self)
            scoped.repo = reader
            return DuplicateGovernance(scoped).preview_batch(p, keys)

    def duplicate_members(self,p,key,*,limit=10,after_id=None):
        from .duplicate_governance import DuplicateGovernance
        from copy import copy
        with self.repo.independent_read_view() as reader:
            scoped=copy(self);scoped.repo=reader
            return DuplicateGovernance(scoped).members(p,key,limit=limit,after_id=after_id)

    def duplicate_sources(self,p,key,preview_fingerprint,entity_id,expected_version_id,*,limit=10,cursor=None):
        from .duplicate_governance import DuplicateGovernance
        from copy import copy
        with self.service.lock,self.repo.independent_read_view() as reader:
            scoped=copy(self);scoped.repo=reader
            return DuplicateGovernance(scoped).sources(p,key,preview_fingerprint,entity_id,expected_version_id,limit=limit,cursor=cursor)

    def confirm_duplicate_groups(self,p,groups,*,actor):
        from .duplicate_governance import DuplicateGovernance
        with self.service.lock:
            return DuplicateGovernance(self).batch(p,groups,actor=actor)

    def preview_duplicate_partition(self, p, key, assignments, expected_versions):
        from copy import copy
        from .duplicate_partitions import DuplicatePartitions
        with self.repo.independent_read_view() as reader:
            scoped = copy(self)
            scoped.repo = reader
            return DuplicatePartitions(scoped).plan(p, key, assignments, expected_versions).preview()

    @project_operation(LOG, '确认重复实体分区')
    def confirm_duplicate_partition(self, p, key, assignments, expected_versions, preview_fingerprint, *, actor):
        from .duplicate_partitions import DuplicatePartitions
        with self.service.lock:
            return DuplicatePartitions(self).confirm(p, key, assignments, expected_versions, preview_fingerprint, actor)

    def undo_merge(self,p,operation_id):
        with self.service.lock:
            rows=self._rows(p)
            audit=rows.get('audit:'+operation_id)
            if not audit or not audit.get('metadata',{}).get('_audit'): raise KeyError(operation_id)
            before=audit['metadata']['before']
            current=[rows[r['id']] for r in before]
            if any(r.get('metadata',{}).get('_operation_id')!=operation_id for r in current):
                raise ValueError('版本冲突：受影响记录已变更；撤销会覆盖更新的编辑')
            result=self._commit(p,current,[writable(r) for r in before],'undo',reversal_of=operation_id,
                conflict_actions=[dict(kind='conflict_sets_reverse',operation_id=operation_id)])
            return {**result,'restored':len(before)}

    def restore(self,p,record_id,version,expected_version):
        with self.service.lock:
            versions=self.repo.history(p,record_id)
            chosen=next((r for r in versions if r['version']==version),None)
            if not chosen: raise KeyError(record_id)
            return public(self.service.write(p,[writable(chosen)],expected_versions={record_id:expected_version})[0])
