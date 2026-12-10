"""项目管理路由（/api/projects*）。

负责项目生命周期：列表、创建、查看、改名、删除。删除会同时清理
PostgreSQL 主表 + FTS + Milvus 分区 + Neo4j 副本（外部副本失败不阻断，只告警）。
"""
import logging
from pathlib import Path
from typing import Literal
from uuid import uuid4

from anyio import CapacityLimiter, to_thread
from fastapi import APIRouter

from ..core.logging import failure_location, log_context, log_operation
from ..models import ProjectCreate, ProjectUpdate
from ..services.ontology import Ontology

LOG = logging.getLogger(__name__)


def _cleanup_project_projections(app, service, repository, project_id):
    """Try cleanup now; durable events remain when a projection is unavailable."""
    # PostgreSQL 保存项目主数据，Milvus 的向量索引和 Neo4j 的图谱是可重建的外部副本，称为投影。
    # 请求可尝试立即清理这两个投影。根据目标分别领取事件，使请求与后台清理任务可共享同一套记录。
    cleaned = {'milvus': False, 'neo4j': False}
    owner = f'api-delete:{uuid4()}'
    targets = []
    if service.milvus_store is not None:
        targets.append(('milvus', lambda: service.milvus_store.cleanup_project(project_id)))
    targets.append(('neo4j', lambda: app.state.neo4j.delete_project(project_id)))
    for target, cleanup in targets:
        # 只有拿到此次领取令牌才执行外部操作。事件可能已被后台领取或处理，因此领取不到可以跳过。
        try:
            claim = repository.claim_projection_cleanup(
                project_id, target, owner)
        except Exception:
            LOG.exception('领取项目 %s 的 %s 清理事件时出错', project_id, target)
            continue
        if claim is None:
            continue
        # 成功后以本次令牌确认事件。失败则释放领取权并记录原因，让后续任务能重新领取。
        # cleaned 只表示本次请求是否完成外部调用，事件确认失败仍可能导致后台重复清理。
        token = claim['claim_token']
        try:
            cleanup()
            cleaned[target] = True
        except Exception as exc:
            try:
                repository.release_projection_cleanup(
                    project_id, target, owner, token, exc)
            except Exception:
                LOG.exception('记录项目 %s 的 %s 清理失败状态时出错', project_id, target)
            LOG.warning('项目删除后清理 %s 投影失败，已保留重试事件 · %s',
                        target, failure_location(exc))
            continue
        try:
            repository.ack_projection_cleanup(
                project_id, target, owner, token)
        except Exception:
            # External deletion is idempotent. Keeping the event safely retries it.
            LOG.exception('确认项目 %s 的 %s 清理事件时出错', project_id, target)
    return cleaned


def install(app, service):
    router = APIRouter()
    repository = service.data
    # Give project details and other quick reads room in the shared reader pool.
    statistics_budget = CapacityLimiter(2)

    def read_projects(include_counts):
        with repository.independent_read_view() as reader:
            return reader.list_projects() if include_counts else reader.list_project_directory()

    @router.get('/api/projects')
    async def projects(include_counts: bool = True):
        rows = await to_thread.run_sync(read_projects, include_counts,
                                         limiter=statistics_budget if include_counts else None)
        return {'projects': rows}

    # 管理员提交名称、元数据和可选的项目模式，系统生成项目 ID，并用 201 返回创建结果。
    # 模式决定后续如何处理知识：ontology 使用本体约束，discovery 用于发现候选，documents 用于文档检索。
    # 本体是实体类型、关系和属性的定义。按默认选项创建 ontology 项目时，装载内置 Turtle 本体提供起点。
    @router.post('/api/projects', status_code=201)
    def create_project(request: ProjectCreate):
        mode = request.ontology_mode or 'ontology'
        # 把经过请求模型校验的模式写入元数据，覆盖同名自定义字段，后续流程以这个值为准。
        metadata = {**request.metadata, 'ontology_mode': mode}
        p = repository.create_project(request.name, metadata)
        with log_context(project_id=p['id']):
            LOG.info('已创建项目 · 本体模式=%s', mode)
            if request.use_default_ontology and mode == 'ontology':
                with log_operation(LOG, '安装项目默认本体'):
                    turtle = (Path(__file__).resolve().parents[1] / 'resources/default_ontology.ttl').read_text(encoding='utf-8')
                    repository.bootstrap_ontology(
                        p['id'], turtle, Ontology(turtle).summary(),
                        {'actor': 'api:projects'})
        return p

    # 打开工作台时按项目 ID 取单个项目的名称、元数据和创建时间。
    # 查询走独立读视图，可读取已提交的项目资料。不存在的项目由通用错误处理返回 404。
    @router.get('/api/projects/{project_id}')
    def project(project_id: str, include_has_documents: bool = False):
        with repository.independent_read_view() as reader:
            result = reader.get_project(project_id)
            if include_has_documents:
                result['has_documents'] = reader.project_has_documents(project_id)
            return result

    # 为适用范围的筛选器提供平台、业务和受众三个维度的实际可选值。
    # 查询限定在该项目当前且未删除的记录版本，并提取显式指定的值，避免把历史值和通用规则当成选项。
    # 先确认项目存在，让客户端可区分无可选值的空项目与失效的项目链接。
    def read_applicability_values(project_id, material_category):
        with repository.independent_read_view() as reader:
            if material_category is None:
                return reader.distinct_applicability_values(project_id)
            return reader.distinct_applicability_values(project_id, material_category=material_category)

    @router.get('/api/projects/{project_id}/applicability-values')
    async def applicability_values(project_id: str,
                                   material_category: Literal['regulatory', 'platform_rule'] | None = None):
        return await to_thread.run_sync(read_applicability_values, project_id, material_category,
                                        limiter=statistics_budget)

    # 项目名称编辑框提交新名称，路径继续用原项目 ID，因此已有链接和知识归属仍可沿用。
    # 仓储校验名称并去掉首尾空格，返回更新后的项目资料供界面刷新。
    @router.put('/api/projects/{project_id}')
    def rename_project(project_id: str, request: ProjectUpdate):
        return repository.rename_project(project_id, request.name)

    # 删除项目时，先在同一个数据库事务中删除主数据和全文索引，并记录需要清理的外部投影事件。
    # 默认随后尝试清理向量索引和图谱副本。调用方可传 defer_cleanup=true，省去在请求内等待外部系统。
    # 响应里的 deleted 是已删除的主库数据计数，cleaned 表示本次外部清理结果，延后执行时另有 cleanup_queued。
    @router.delete('/api/projects/{project_id}')
    def delete_project(project_id: str, defer_cleanup: bool = False):
        deleted = repository.delete_project(project_id)
        if defer_cleanup:
            # Deletion has committed both the authoritative changes and the
            # cleanup events. The signal only wakes the existing worker.
            app.state.projection_worker.wake()
            return {'deleted': deleted, 'cleaned': {'milvus': False, 'neo4j': False},
                    'cleanup_queued': True}
        cleaned = _cleanup_project_projections(
            app, service, repository, project_id)
        return {'deleted': deleted, 'cleaned': cleaned}

    app.include_router(router)
