"""Authenticated project experiment endpoints; execution uses durable Jobs."""
# 实验接口保存待执行的输入，后台任务按持久化参数执行，HTTP 请求结束后仍可继续。
from typing import Literal

from fastapi import APIRouter, Request as HttpRequest
from fastapi.responses import JSONResponse
from pydantic import Field

from ..models import Request, Scope
from ..services.retrieval_experiments import RetrievalExperiments
from .audit_identity import audit_identity


# 每题固定一个查询，可附人工标注的标准依据 ID 和答案文本。标准依据用于算命中精确率与召回率，
# 标准答案用于生成结果的文本精确匹配。没有相应标注时，该题对应指标留空。
class ExperimentQuestion(Request):
    id: str | None = Field(default=None, max_length=100)
    query: str = Field(min_length=1, max_length=10000)
    expected_record_ids: list[str] = Field(default_factory=list, max_length=1000)
    expected_answer: str | None = Field(default=None, max_length=20000)


# 消融实验指对同一批问题逐项关闭检索能力，比较各配置对答案和证据的影响。basic 为基线，
# document_only 仅检索片段，no_graph 或 no_ontology 各关闭一类能力，combined 同时关闭两类。
# 所有变体共享适用范围、时间和检索预算，来源资格、时态与结构治理继续生效，保证比较口径一致。
class ExperimentCreate(Request):
    name: str = Field(default='检索与问答消融', max_length=200)
    questions: list[ExperimentQuestion] = Field(min_length=1, max_length=100)
    variants: list[Literal['basic', 'document_only', 'no_graph', 'no_ontology', 'combined']] = Field(
        default_factory=lambda: ['basic', 'document_only', 'no_graph', 'no_ontology', 'combined'], min_length=1, max_length=5)
    scope: Scope = Field(default_factory=Scope)
    retrieval_mode: Literal['keyword', 'semantic', 'hybrid'] = 'hybrid'
    k: int = Field(default=10, ge=1, le=100)
    k_entities: int = Field(default=5, ge=0, le=50)
    k_chunks: int = Field(default=5, ge=0, le=50)
    k_relations: int = Field(default=5, ge=0, le=50)
    k_per_platform: int = Field(default=5, ge=1, le=20)
    k_unknown: int = Field(default=3, ge=1, le=20)
    hops: int = Field(default=2, ge=0, le=3)
    include_references: bool = True
    reference_k: int = Field(default=5, ge=1, le=20)
    generate: bool = False


def install(app, service):
    manager = RetrievalExperiments(service, app.state.jobs,
        auth_disabled=getattr(app.state, 'auth_disabled', False))
    app.state.retrieval_experiments = manager
    app.state.jobs.handlers['retrieval_experiment'] = manager.run_job
    router = APIRouter(prefix='/api/projects/{project}/retrieval-experiments')

    # 统一把账号权限、资源缺失和实验状态错误映射为 403、404 或 409。前端可据此区分权限不足、
    # 资源不存在，以及需要调整请求或重新创建实验的冲突。
    def call(operation):
        try:
            return operation()
        except PermissionError as exc:
            return JSONResponse(status_code=403, content={'detail': str(exc)})
        except KeyError:
            return JSONResponse(status_code=404, content={'detail': '实验或项目不存在'})
        except ValueError as exc:
            return JSONResponse(status_code=409, content={'detail': str(exc), 'code': 'experiment_invalid'})

    # 管理员提交固定题集、待比较配置和范围。服务冻结知识版本、本体、索引、编码器，以及模型配置的身份摘要。
    # 持久化运行计划与后台任务后立即返回排队状态，工作量为题数乘以配置数。这样 HTTP 请求结束后仍能继续执行，
    # 变体也能在相同输入上比较。
    @router.post('')
    def create(project: str, body: ExperimentCreate, request: HttpRequest):
        actor = audit_identity(request)['id']
        return call(lambda: manager.create(project, body.model_dump(), actor_id=actor))

    # 列出当前项目中属于本人账号的运行，返回名称、状态、时间和进度等摘要，供历史列表和轮询使用。
    # 服务同时校验固定输入是否仍有效，源数据后来发生变化时将运行标记为失效。
    @router.get('')
    def list_runs(project: str, request: HttpRequest):
        return call(lambda: manager.list(project, actor_id=audit_identity(request)['id']))

    # 打开某次运行，查看输入清单、逐题各配置的结果、汇总指标和当前进度。每次读取都校验项目与所有者。
    # 知识、本体或索引等固定输入变化时，返回失效状态并隐藏清单和产出，避免继续使用已无法复核的结果。
    @router.get('/{run_id}')
    def detail(project: str, run_id: str, request: HttpRequest):
        return call(lambda: manager.get(project, run_id, actor_id=audit_identity(request)['id']))

    # 管理员可取消本人仍在排队或运行的实验。服务先落库取消状态，再通知已关联的后台任务停止。
    # 已进入终态的任务直接按当前状态返回，重复请求可用来确认取消结果。
    @router.post('/{run_id}/cancel')
    def cancel(project: str, run_id: str, request: HttpRequest):
        return call(lambda: manager.cancel(project, run_id, actor_id=audit_identity(request)['id']))

    # 管理员只可重试本人失败或已取消、且原始输入仍有效的实验。服务保留成功的逐题结果，再排队运行缺失或失败项。
    # 沿用同一运行 ID 和原输入清单，避免因重试引入新的知识版本。固定输入变化后需创建新实验。
    @router.post('/{run_id}/retry')
    def retry(project: str, run_id: str, request: HttpRequest):
        return call(lambda: manager.retry(project, run_id, actor_id=audit_identity(request)['id']))

    # 导出本人实验的公开清单、逐题结果和汇总数据，供评审复核结果来源。响应附带格式版本，方便下游程序识别。
    # 和详情使用相同的所有者及输入有效性检查。失效实验返回 409，避免把已失效材料当成可复现记录导出。
    @router.get('/{run_id}/export')
    def export(project: str, run_id: str, request: HttpRequest):
        return call(lambda: manager.export(project, run_id, actor_id=audit_identity(request)['id']))

    app.include_router(router)
