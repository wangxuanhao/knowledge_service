"""与抽取知识候选关联的受治理本体变更（路由层）。

业务逻辑与请求模型在 services.ontology_changes；本文件只负责挂载路由
/api/projects/{p}/ontology-change-proposals 并调用业务函数。
"""
from uuid import uuid4

from fastapi import APIRouter

from ..core.time import utc_now
from ..services.ontology import Ontology, generated_term_iri, absolute_iri
from ..services.ontology_changes import (
    ProposalCreate, ProposalDecision, apply, impact, revalidation,
    document_and_candidate,
)


def install(app, service):
    router = APIRouter(prefix='/api/projects/{p}/ontology-change-proposals')
    governed = service.ontology_drafts(publish=True)

    # 列出指定项目从知识候选发起的本体变更提案，供工作台跟踪待处理和已提交的提案。
    # 先确认项目存在，清单按项目归属读取。
    @router.get('')
    def listing(p: str):
        service.data.get_project(p)
        return {'proposals': service.data.list_artifacts('ontology_change', p)}

    # 审核抽取候选时，若现有本体术语无法表达候选，可为它申请增加或调整定义。
    # 会同时检查当前本体和来源文档版本、候选状态与类型。创建后返回待处理提案、关联草案及影响预演。
    @router.post('', status_code=201)
    def create(p: str, request: ProposalCreate):
        with service.lock:
            latest = service.data.get_ontology(p)
            # 锁内完成当前版本检查、候选核对和提案登记，避免同一服务实例并发为同一候选发起重复申请。
            if latest['id'] != request.expected_ontology_id:
                raise ValueError('版本冲突：本体已更新，请刷新后再创建草案')
            document, candidate = document_and_candidate(
                service, p, request.document_id, request.candidate_id)
            if document['version'] != request.expected_document_version:
                raise ValueError('版本冲突：审核候选已更新，请刷新')
            # 候选的知识形态决定可申请的定义种类。实体对应类，关系和属性各对应其本体术语。
            expected = {'entity': 'class', 'relation': 'relation', 'attribute': 'attribute'}.get(
                candidate.get('kind', 'relation'))
            if request.kind != expected:
                raise ValueError(f'该知识候选只能申请 {expected} 类型的本体变更')
            # IRI 是本体术语的唯一标识。新增时允许根据项目和名称生成，更新时必须提供具体术语，防止调整到错误定义。
            uri = request.uri.strip()
            if request.operation == 'add' and not uri:
                uri = generated_term_iri(p, request.label_zh or request.label)
            if not absolute_iri(uri):
                message = '调整现有定义时必须选择有效的本体术语' if request.operation == 'update' else '无法生成有效的本体 IRI'
                raise ValueError(message)
            proposal = {**request.model_dump(), 'uri': uri, 'id': str(uuid4()), 'project_id': p,
                        'status': 'pending', 'revision': 1,
                        'created_at': utc_now(), 'updated_at': utc_now()}
            # 一个候选只能同时有一份待处理提案。审核人可以沿同一份提案查看影响和历史。
            if any(item.get('status') == 'pending' and item.get('document_id') == request.document_id and
                   item.get('candidate_id') == request.candidate_id
                   for item in service.data.list_artifacts('ontology_change', p)):
                raise ValueError('该知识候选已有待处理的本体变更草案')
            # 先在内存预演定义变更，评估涉及的现有知识、约束和待审候选，并检查应用新定义后候选是否还缺实体或违反约束。
            ontology = Ontology(latest['turtle'])
            turtle, _ = apply(ontology, proposal)
            proposal['impact'] = impact(service, p, proposal, ontology, candidate)
            candidate_revalidation = revalidation(
                service, p, document, candidate, Ontology(turtle),
                '__PUBLISHED_ONTOLOGY_ID__', proposal)
            # 关联受治理草案，记录当前文档版本、候选状态和未来发布时所需的复核信息，使发布环节能再次检查原始条件。
            created = governed.create(
                p, latest['id'], 'candidate',
                f"候选本体变更：{proposal['label_zh'] or proposal['label']}",
                'api:ontology-change',
                source_context={
                    'documents': [{
                        'document_id': document['id'],
                        'expected_document_version': document['version'],
                        'expected_document_version_id': document['version_id'],
                        'candidate_id': candidate['id'],
                        'expected_candidate_status': candidate.get('status'),
                    }],
                    'proposal': proposal,
                    'publication_effects': {
                        'kind': 'candidate',
                        'document_id': document['id'],
                        'candidate_id': candidate['id'],
                        'expected_document_version': document['version'],
                        'proposal_id': proposal['id'],
                        'revalidation': candidate_revalidation,
                    },
                },
                summary=proposal['rationale'])
            # 将预演后的 RDF 文本转成逐项草案操作，进入和手工本体变更共用的审核与发布流程。
            preview = governed.command(p, created['id'], created['revision'], {
                'action': 'diff_turtle', 'edited_turtle': turtle,
                'reason': proposal['rationale'],
            })
            proposal.update(
                draft_id=created['id'], draft_revision=preview['revision'])
            service.data.save_artifact('ontology_change', proposal)
            return proposal

    # 读取提案及其草案修订、来源候选和影响摘要。提案 ID 属于其他项目或找不到时按不存在处理。
    # 调用方在操作前可先读取最新修订和风险分级，以便提交对应版本的决定。
    @router.get('/{proposal_id}')
    def get(p: str, proposal_id: str):
        proposal = service.data.get_artifact('ontology_change', proposal_id)
        if proposal.get('project_id') != p:
            raise KeyError(proposal_id)
        return proposal

    # 决定是否让候选提出的变更进入正式本体审核。驳回会关闭关联草案，批准会提交关联草案供后续审核和发布。
    # 只允许处理当前修订的待处理提案。批准还要核对预演时的本体版本，高影响变更需要明确确认影响。
    @router.post('/{proposal_id}/decision')
    def decision(p: str, proposal_id: str, request: ProposalDecision):
        with service.lock:
            proposal = service.data.get_artifact('ontology_change', proposal_id)
            if proposal.get('project_id') != p:
                raise KeyError(proposal_id)
            if proposal['status'] != 'pending':
                raise ValueError('该本体变更草案已经处理')
            if proposal['revision'] != request.expected_revision:
                raise ValueError('版本冲突：草案已更新，请刷新')
            proposal.update(decision_note=request.note, decided_at=utc_now(), updated_at=utc_now(),
                            revision=proposal['revision'] + 1)
            # 驳回提案时同步保存理由、关闭后的草案修订和提案状态，详情能同时回看关联草案的处理结果。
            if request.action == 'reject':
                proposal['status'] = 'rejected'
                current = governed.get(p, proposal['draft_id'])
                closed = governed.close(
                    p, proposal['draft_id'], current['revision'],
                    'api:ontology-change', request.note)
                proposal['draft_revision'] = closed['revision']
                service.data.save_artifact('ontology_change', proposal)
                return {'proposal': proposal, 'ontology': None, 'draft': closed}
            latest = service.data.get_ontology(p)
            # 批准依据是创建时评估的本体。版本改变后需要重新评估，避免沿用已经过时的影响范围。
            if latest['id'] != request.expected_ontology_id or latest['id'] != proposal['expected_ontology_id']:
                raise ValueError('版本冲突：本体已更新，请重新评估草案影响')
            if proposal.get('impact', {}).get('risk') == 'high' and not request.confirm_impact:
                raise ValueError('高影响本体变更必须明确确认影响范围')
            current = governed.get(p, proposal['draft_id'])
            # 提案批准只推动流程到 submitted，响应返回供审核的草案，正式本体写入和候选重新校验由发布流程处理。
            submitted = governed.submit(
                p, proposal['draft_id'], current['revision'])
            proposal.update(status='submitted', draft_revision=submitted['revision'],
                            submitted_at=utc_now())
            service.data.save_artifact('ontology_change', proposal)
            return {'proposal': proposal, 'ontology': None, 'draft': submitted,
                    'revalidation': None}

    app.include_router(router)
