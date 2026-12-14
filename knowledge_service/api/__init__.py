"""应用装配：create_app 只负责搭骨架（lifespan/中间件/异常处理/路由挂载/静态资源）。

路由按资源拆分在 api/ 下的独立模块，每个模块提供 install(app, service)：
- projects.py          项目管理（列表/创建/查看/改名/删除）
- knowledge.py         知识 CRUD + 摄取 + 检索/问答/图谱 + 本体/SPARQL
- workspace.py         工作台 API（探索/实体选项/时间线/本体维护/索引任务）
- parity.py            文档预览、批量摄取与完整快照
- evidence.py          证据定位
- reviews.py           知识审核
- ontology_changes.py  本体变更草案
- ontology_discovery.py 开放本体发现
"""
from contextlib import ExitStack, asynccontextmanager
from importlib.metadata import PackageNotFoundError, version
import logging
import os
from pathlib import Path
from datetime import datetime, timezone

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
import httpx

from ..core.config import load_environment
from ..core.database_errors import InterfaceError, OperationalError
from ..core.logging import configure_logging, failure_location, log_id, log_operation
from ..utils.diagnostics import redact
from .error_responses import database_unavailable_response
from .request_logging import REQUEST_ID_HEADER, RequestLoggingMiddleware
from ..bootstrap import (
    DocumentParseError,
    EmbeddingDimensionConfigurationError,
    MilvusStore,
    MilvusSchemaMismatch,
    Neo4jProjectionAdapter,
    VectorDimensionMismatch,
    OntologyNotPublished,
    OntologyPublicationConflict,
    Repository,
    UserStore,
    configured_encoder,
    encoder_dimension,
    install_neo4j,
    resolve_dsn,
    start_semantica_snapshot_warmup,
)
from ..services.document_uploads import DocumentUploads
from ..services.ontology_drafts import OntologyDraftError
from ..services.service import KnowledgeService
from ..services.runtime_capabilities import RuntimeCapabilities
from ..services.ontology_sync import OntologySync
from ..services.projection_sync import ProjectionSync
from ..services.retrieval import PROJECTION_SCHEMA_VERSIONS
from ..services.projection_runtime import (
    MilvusProjectionAdapter,
    ProjectionWorker,
)
from ..core.time import utc_now

ROOT = Path(__file__).resolve().parents[2]
LOG = logging.getLogger(__name__)


def _resolve_milvus_dim(encoder=None):
    """在连接 Milvus 前解析并校验向量维度。

    编码器能声明维度时，它是唯一事实来源；``KG_MILVUS_DIM`` 只做旧配置兼容
    校验，不能覆盖编码器。远端等无法自描述的编码器则必须显式给出正整数，绝不
    猜测 1024。
    """
    # 向量维度决定 Milvus 集合的字段结构。先把配置字符串转成正整数，才能与编码器给出的实际维度作同一种比较。
    declared = (os.environ.get('KG_MILVUS_DIM') or '').strip()
    declared_dim = None
    if declared:
        try:
            declared_dim = int(declared)
        except ValueError as exc:
            raise EmbeddingDimensionConfigurationError(
                'KG_MILVUS_DIM 必须是正整数。') from exc
        if declared_dim <= 0:
            raise EmbeddingDimensionConfigurationError('KG_MILVUS_DIM 必须是正整数。')

    encoder_dim = encoder_dimension(encoder)
    if encoder_dim is not None:
        try:
            encoder_dim = int(encoder_dim)
        except (TypeError, ValueError) as exc:
            raise EmbeddingDimensionConfigurationError(
                '编码器声明的 embedding 维度必须是正整数。') from exc
        if encoder_dim <= 0:
            raise EmbeddingDimensionConfigurationError(
                '编码器声明的 embedding 维度必须是正整数。')
        # 两个来源同时配置时必须一致。让其中一个值悄悄覆盖另一个，会把部署问题推迟到索引或查询首次发送向量时才暴露。
        if declared_dim is not None and declared_dim != encoder_dim:
            raise EmbeddingDimensionConfigurationError(
                f'KG_MILVUS_DIM={declared_dim} 与编码器维度 {encoder_dim} 不一致；'
                f'请把 KG_MILVUS_DIM 改成 {encoder_dim}，并显式重建已有 collection。')
        LOG.info('按编码器声明的 %s 维建/用 Milvus 索引。', encoder_dim)
        return encoder_dim
    if declared_dim is not None:
        LOG.info('编码器维度未知：按显式 KG_MILVUS_DIM=%s 建/用 Milvus 索引。', declared_dim)
        return declared_dim
    raise EmbeddingDimensionConfigurationError(
        '无法确定 embedding 维度；远端编码器请设置正整数 KG_EMBEDDING_DIMENSION'
        '（或为旧部署显式设置 KG_MILVUS_DIM），拒绝猜测 1024。')


def _build_milvus_store(encoder=None, diagnostics=None):
    """仅连接 Milvus；集合和索引由项目页面的显式重建任务创建。

    未显式设置 KG_VECTOR_BACKEND=milvus 或连接失败时返回 None。
    """
    if os.environ.get('KG_VECTOR_BACKEND', '') != 'milvus':
        return None
    try:
        host = os.environ.get('KG_MILVUS_HOST', 'localhost')
        port = os.environ.get('KG_MILVUS_PORT', '19530')
        dim = _resolve_milvus_dim(encoder)
        identity = getattr(encoder, 'identity', '') if encoder is not None else ''
        store = MilvusStore(
            host=host, port=port, dim=dim, encoder_identity=identity,
            collection='knowledge_vectors')
        store.connect()
        return store
    # 集合已经存在但结构不兼容时保留适配器和故障说明，恢复流程仍能拿到连接并显式重建对应索引。
    except (VectorDimensionMismatch, MilvusSchemaMismatch) as exc:
        LOG.warning('Milvus collection 需要重建: %s', redact(exc))
        if diagnostics is not None:
            diagnostics.append(redact(exc))
        return store
    except EmbeddingDimensionConfigurationError:
        # 配置矛盾不是暂时性外部故障；静默降级会让部署看似成功、实际永不写 Milvus。
        raise
    except Exception as exc:
        # 维度不一致时这里会打印带"怎么修"的说明（VectorDimensionMismatch），
        # 而不是一句无法下手的内部错误。
        LOG.warning('Milvus 不可用，语义与混合检索暂停: %s', redact(exc))
        if diagnostics is not None:
            diagnostics.append(redact(exc))
        return None


def _ensure_seed_superadmin(users) -> None:
    """保证系统始终有一个可登录的**超级管理员**，否则没人能进入与管理服务。

    三种情况：
      1. 空库（一个用户都没有）：播种超级管理员。
         凭据来自 ``KG_SEED_ADMIN_USERNAME`` / ``KG_SEED_ADMIN_PASSWORD``，
         默认 ``admin`` / ``admin123`` —— 仅为本地开发零配置可用，故打印醒目告警，
         提醒尽快改口令；生产环境务必通过环境变量提供强口令。
      2. 已有用户、但**没有任何超级管理员**（从 0008 两档时代升级上来的老库）：
         把种子账号（默认 admin；不存在则取最早创建的管理员）**就地提升**为
         超级管理员，保留其原口令，不新建重复账号。
      3. 已存在超级管理员：什么都不做，不重复建、不覆盖既有权限。
    """
    from ..core.security import hash_password

    if users.count() == 0:
        username = (os.environ.get('KG_SEED_ADMIN_USERNAME') or 'admin').strip()
        password = (os.environ.get('KG_SEED_ADMIN_PASSWORD') or 'admin123').strip()
        users.create(username, hash_password(password), role='superadmin',
                     display_name='系统管理员')
        LOG.warning('已创建初始超级管理员账号 %s（默认口令，登录后请尽快修改）。', username)
        return

    # 老库升级：没有超级管理员时，把种子管理员提升为超级管理员。
    if users.count_active_superadmins() == 0:
        username = (os.environ.get('KG_SEED_ADMIN_USERNAME') or 'admin').strip()
        seed_row = users.get_by_username(username)
        if seed_row is None or seed_row['role'] != 'admin':
            # 种子账号不在或不是管理员：退而取最早创建的一个管理员来提升。
            managers = [u for u in users.list_users() if u['role'] == 'admin']
            if not managers:
                # 既无超级管理员也无管理员（极端脏数据）：直接补建一个超级管理员。
                password = (os.environ.get('KG_SEED_ADMIN_PASSWORD') or 'admin123').strip()
                users.create(username, hash_password(password),
                             role='superadmin', display_name='系统管理员')
                LOG.warning('未发现可提升的管理员，已补建超级管理员账号 %s。', username)
                return
            seed_row = managers[0]
        users.update(seed_row['id'], role='superadmin')
        LOG.warning('已把账号 %s 提升为超级管理员（老库权限升级）。', seed_row['username'])
        return

    _warn_if_default_password(users)


def _warn_if_default_password(users) -> None:
    """默认口令还在用就每次都告警。

    只在**没设置** ``KG_SEED_ADMIN_PASSWORD``（也就是默认值 ``admin123``）时检查：
    设置了自定义口令的项目，播种口令由环境变量保证，不必每次启动白跑一次 24 万次
    PBKDF2。命中时说明这个账号能被任何知道默认值的人登录并写入 —— 这是安全风险，
    不是提醒。
    """
    if (os.environ.get('KG_SEED_ADMIN_PASSWORD') or '').strip():
        return
    from ..core.security import verify_password
    username = (os.environ.get('KG_SEED_ADMIN_USERNAME') or 'admin').strip()
    try:
        row = users.get_by_username(username)
    except Exception:                      # 用户表还没建（未迁移）时不要卡住启动
        return
    if row is not None and verify_password('admin123', row['password_hash']):
        LOG.warning('账号 %s 仍在使用默认口令。'
                    '请登录后在「用户与权限」里修改口令。', username)


def create_app(dsn=None, encoder=None, upload_temp=None, auth_disabled=None):
    """装配应用。

    第一个参数是**连接目标**：显式传入时原样转交 `Repository`（测试靠它注入
    隔离的 PostgreSQL 槽位），否则从环境解析 PostgreSQL DSN。

    刻意**不再回退**到遗留的 `KG_DATABASE` / 本地 `data/service/knowledge.sqlite`：
    那种静默回退会让人以为数据写进了 PostgreSQL，实际写到了别处（规划 §5.1）。
    缺配置时 `resolve_dsn()` 会直接抛错并说明缺哪个键，而不是悄悄建一个 SQLite 文件。

    :param auth_disabled: 是否关闭认证授权中间件。
       * None（默认）：读环境变量 ``KG_AUTH_DISABLED``，等于 ``1`` 时关闭；
       * True/False：显式决定，环境变量不再参与。
       关闭只应用于**测试进程**（conftest 设置），生产部署绝不设置该变量；
       关闭时 /api/* 与接入鉴权前行为一致。
    """
    if auth_disabled is None:
        auth_disabled = os.environ.get('KG_AUTH_DISABLED', '').strip() == '1'
    # 统一配置入口：**任何**构造应用的路径都先加载仓库根 `.env`
    # （`python -m knowledge_service`、直接 uvicorn、脚本、测试……）。
    # load_environment 只补缺失的键，不覆盖已存在的 shell 环境变量，
    # 因此重复调用是安全的、且 shell 优先级仍然最高。
    load_environment(ROOT)
    configure_logging()
    connection_dsn = dsn or resolve_dsn()
    with log_operation(LOG, '连接 PostgreSQL 并校验存储版本', level=logging.INFO):
        repository = Repository(connection_dsn)
    from ..services.model_profiles import ModelProfiles
    profiles = ModelProfiles(repository)
    with log_operation(LOG, '初始化向量编码器和检索存储', level=logging.INFO):
        default_backend = 'demo' if os.environ.get('KG_EMBEDDING_BACKEND') == 'demo' else 'local'
        encoder = encoder or configured_encoder(backend=default_backend)
        milvus_errors = []
        milvus_store = _build_milvus_store(encoder, diagnostics=milvus_errors)
    # 应用装配把权威数据库、模型和检索适配器接到同一个服务对象，再把它交给各组路由。
    # 这样请求、长期运行的任务以及项目索引更新都能使用同一套项目和存储配置。
    service = KnowledgeService(repository, encoder, milvus_store=milvus_store)
    # 文档编码可以复用磁盘缓存，目录按数据库命名空间隔离，测试库或另一份部署使用自己的缓存范围。
    service.model_profiles = profiles
    service.llm_models.catalog = profiles
    cache_root = Path(upload_temp) if upload_temp else ROOT / 'data' / 'cache'
    from ..services.project_embeddings import ProjectEmbeddingModels
    service.embedding_models = ProjectEmbeddingModels(
        profiles, encoder, cache_root / 'embeddings' / repository.storage_namespace,
        dimension=getattr(milvus_store, 'dim', None))
    service.document_encoder = service.embedding_models.local_documents
    service.vector_connector = lambda: _build_milvus_store(encoder)
    service.runtime_capabilities = RuntimeCapabilities(
        encoder=encoder,
        milvus_store=milvus_store,
        milvus_configured=os.environ.get('KG_VECTOR_BACKEND', '') == 'milvus',
        milvus_error=milvus_errors[-1] if milvus_errors else None,
        llm_models=service.llm_models,
    )
    document_uploads = DocumentUploads(upload_temp)

    # ── 认证基础设施：用户仓储 / JWT 密钥 / 访问令牌有效期 ──
    from ..core.security import resolve_jwt_secret
    users = UserStore(repository)
    jwt_secret, jwt_ephemeral = resolve_jwt_secret()
    if jwt_ephemeral:
        # 进程级随机密钥：零配置可用，但重启后所有人需重新登录。生产应显式设置。
        LOG.warning('未配置 KG_JWT_SECRET，已生成进程级随机签名密钥；'
                    '服务重启后现有登录将全部失效。生产环境请在 .env 设置 KG_JWT_SECRET。')
    jwt_ttl = int(os.environ.get('KG_JWT_TTL_SECONDS', '43200'))  # 默认 12 小时
    _ensure_seed_superadmin(users)

    ontology_sync = OntologySync(service,
        configured=os.environ.get('KG_VECTOR_BACKEND', '') == 'milvus')
    projection_worker = None
    milvus_lease_repository = None

    # 由应用生命周期统一启动后台任务。ExitStack 逆序执行清理回调，确保后台任务先于数据库连接关闭。
    @asynccontextmanager
    async def lifespan(app):
        try:
            with log_operation(LOG, '启动模型预热和后台执行器', level=logging.INFO):
                warmup = getattr(encoder, 'start_warmup', None)
                if callable(warmup):
                    warmup()
                app.state.ontology_drafts.start_quality_warmup()
                # 先让持久化任务恢复到可继续处理的状态，并收集任务仍引用的暂存文件。
                # 清理时跳过这些文件，后台任务重启后才有完整输入可用。
                document_uploads.cleanup_old(protected_paths=service.data.prepare_jobs_startup())
                ontology_sync.start()
                projection_worker.start()
                app.state.jobs.start()
                app.state.community_refresh.start()
                app.state.ingest_batch_runner.start()
                app.state.preparation_runner.start()
                if os.environ.get('KG_WARMUP_SEMANTICA_SNAPSHOT') == '1':
                    start_semantica_snapshot_warmup()
            yield
        finally:
            with log_operation(LOG, '停止后台执行器并关闭存储连接', level=logging.INFO), ExitStack() as cleanup:
                cleanup.callback(repository.close)
                if milvus_lease_repository is not None:
                    cleanup.callback(milvus_lease_repository.close)
                cleanup.callback(app.state.neo4j.close)
                cleanup.callback(app.state.preparation_runner.close)
                cleanup.callback(app.state.ingest_batch_runner.close)
                cleanup.callback(app.state.jobs.close)
                cleanup.callback(app.state.community_refresh.close)
                cleanup.callback(projection_worker.close)
                cleanup.callback(ontology_sync.close)

    app = FastAPI(title='Knowledge Service', version='1.0.0', lifespan=lifespan,
                  description='项目本体、双时态知识与 metadata 前置过滤检索。时间区间为左闭右开。')
    app.state.service = service
    app.state.ontology_sync = ontology_sync
    app.state.document_uploads = document_uploads

    app.state.auth_disabled = bool(auth_disabled)
    # 进程探针只确认 HTTP 应用能响应。重启策略通常看这个端点，避免数据库短时故障导致应用被反复重启。
    @app.get('/livez')
    def livez():
        return {'status': 'alive'}

    # 就绪探针用于判断流量是否可以切入。它汇总数据库、迁移和编码器状态。配置了 Milvus 时也检查语义能力。
    # 全部检查就绪才返回 200，否则返回 503 和各项状态，调用方可以区分启动中与依赖故障。
    @app.get('/readyz')
    def readyz():
        checks = {}
        try:
            checks.update(service.data.storage_readiness())
        except Exception as exc:
            # 数据库故障也要返回可解析的探针结果。诊断信息先脱敏，避免将连接串中的凭据带到响应中。
            checks.update(database='degraded', migrations='degraded', error=redact(exc))
        runtime = service.runtime_capabilities.snapshot()
        checks['embedding'] = 'ready' if runtime['embedding']['ready'] else 'degraded'
        required_semantic = os.environ.get('KG_VECTOR_BACKEND', '') == 'milvus'
        if required_semantic:
            checks['semantic'] = runtime['capability_matrix']['semantic']['status']
        ready = all(value == 'ready' for value in checks.values())
        return JSONResponse({'status': 'ready' if ready else 'degraded',
                             'checks': checks}, status_code=200 if ready else 503)
    # ── 认证 / 授权：默认挂载真实中间件；测试进程显式 auth_disabled 时跳过 ──
    if not auth_disabled:
        from .security_middleware import install_auth_middleware
        install_auth_middleware(app, users=users, jwt_secret=jwt_secret)
    from .auth import install as install_auth
    install_auth(app, users=users, jwt_secret=jwt_secret, ttl_seconds=jwt_ttl)
    # 用户管理（列表 / 建号 / 改角色 / 停启用 / 重置口令 / 删除）。
    # "是否管理员" 的访问策略写在 security_middleware 的 _MANAGER_ONLY_PATTERNS 里，
    # 三级角色之间的越权与超级管理员保护写在 api/users.py —— 两处分工不重复。
    from .users import install as install_users
    install_users(app, users=users)
    from .model_profiles import register as register_model_profiles
    register_model_profiles(app, service)

    # 工作台入口和本地脚本、样式要求客户端重新验证缓存。这样即使打开了旧标签页，下次请求也能检查部署后的资源版本。
    @app.middleware('http')
    async def fresh_workbench_assets(request, call_next):
        response = await call_next(request)
        if request.url.path == '/' or request.url.path.startswith('/assets/'):
            response.headers['Cache-Control'] = 'no-cache'
        return response

    # ── 路由挂载（按资源拆分，统一 install(app, service) 模式）──
    from .projects import install as install_projects
    install_projects(app, service)
    from .knowledge import install as install_knowledge
    install_knowledge(app, service)
    from .qa_conversations import install as install_qa_conversations
    install_qa_conversations(app, service)
    from .source_documents import install as install_source_documents
    install_source_documents(app, service)
    # 这组路由同时装配任务执行器和摄取批次服务，后续暂存解析及资料重处理需要使用这些已挂载的应用依赖。
    from .parity import install
    install(app, service)
    from .communities import install as install_communities
    install_communities(app, service)
    from .preparations import install as install_preparations
    install_preparations(app, service)
    from .document_reprocessing import install as install_document_reprocessing
    install_document_reprocessing(app, service)
    from .document_scope_correction import install as install_document_scope_correction
    from ..services.document_scope_correction import DocumentScopeCorrection
    install_document_scope_correction(app, DocumentScopeCorrection(repository))
    install_neo4j(app, service)
    projection_adapters = {}
    cleanup_handlers = {'neo4j': app.state.neo4j.delete_project}
    if app.state.neo4j.status()['configured']:
        # Neo4j 投影是从 PostgreSQL 派生的图。写入投影前核对领取令牌、序号范围和过期时间。
        # 后台实例失去处理权后，即使迟到的写入仍持有旧令牌，也无法更新其他实例接管的投影。
        def neo4j_fence_is_current(project_id, seq, fence):
            cursor = repository.projections.cursor(project_id, 'neo4j') or {}
            expiry = cursor.get('claim_until')
            return bool(
                cursor.get('claim_token') == fence
                and int(cursor.get('claimed_from_seq') or 0) <= int(seq)
                <= int(cursor.get('claimed_to_seq') or -1)
                and expiry
                and datetime.fromisoformat(expiry.replace('Z', '+00:00'))
                > datetime.now(timezone.utc))

        neo4j_adapter = Neo4jProjectionAdapter(
            app.state.neo4j._driver,
            namespace=repository.storage_namespace,
            database=app.state.neo4j.database,
            fence_is_current=neo4j_fence_is_current)

        # 修复单条投影时回读权威版本及项目水位，确保补写内容对应数据库记录和已知的事件进度。
        def repair_neo4j_authority(project_id, record_id, destination):
            bundle = repository.projections.authority_bundle(project_id, record_id)
            return neo4j_adapter.repair_record(
                project_id, record_id, bundle, destination,
                repository.projections.project_watermark(project_id))

        neo4j_adapter._repair_authority = repair_neo4j_authority
        projection_adapters['neo4j'] = neo4j_adapter
        service.neo4j_projection = neo4j_adapter
    if os.environ.get('KG_VECTOR_BACKEND', '') == 'milvus':
        # 租约校验使用独立连接，避免排队等待资料入库的长事务。
        milvus_lease_repository = Repository(connection_dsn, bootstrap=False)
        # Milvus 同样按项目领取连续事件。验证领取范围与有效期，是为了阻止过期任务把旧数据写进仍在使用的检索代际。
        def fence_is_current(project_id, seq, fence):
            cursor = milvus_lease_repository.projections.cursor(project_id, 'milvus') or {}
            expiry = cursor.get('claim_until')
            return bool(
                cursor.get('claim_token') == fence
                and int(cursor.get('claimed_from_seq') or 0) <= int(seq)
                <= int(cursor.get('claimed_to_seq') or -1)
                and expiry
                and datetime.fromisoformat(expiry.replace('Z', '+00:00'))
                > datetime.now(timezone.utc))

        projection_adapters['milvus'] = MilvusProjectionAdapter(
            lambda: service.milvus_store, fence_is_current=fence_is_current,
            encoder=service.document_encoder)

        def cleanup_milvus(project_id):
            store = service.milvus_store
            if store is None:
                raise RuntimeError('Milvus projection store is unavailable')
            return store.cleanup_project(project_id)

        cleanup_handlers['milvus'] = cleanup_milvus
    # 投影同步器负责按已提交事件追赶外部存储。写入服务只通知消费者及时处理，正式数据的事务仍在 PostgreSQL 内完成。
    projection_sync = ProjectionSync(
        repository.projections, projection_adapters, schema_version=PROJECTION_SCHEMA_VERSIONS,
        embedding_models=service.embedding_models,
        milvus_lease_store=milvus_lease_repository.projections if milvus_lease_repository is not None else None)
    projection_worker = ProjectionWorker(
        repository, projection_sync, cleanup_handlers=cleanup_handlers,
        reconnect=(service.reconnect_vector_store
                   if 'milvus' in projection_adapters else None))
    service.projection_drain = projection_worker.wake
    service.projection_sync = projection_sync
    service.projection_worker = projection_worker
    app.state.projection_sync = projection_sync
    app.state.projection_worker = projection_worker
    if 'milvus' in projection_adapters:
        # 后台发现项目需要构建索引时，复用持久化任务队列。运行页面可以用同一套进度和失败状态追踪自动任务。
        projection_worker.auto_rebuild = lambda project: app.state.jobs.enqueue_index(project, automatic=True)
        from ..services.regulatory_sync import JOB_KIND, RegulatorySync
        regulatory_sync = RegulatorySync(service)
        projection_worker.after_delivery = regulatory_sync.schedule_delivered
        app.state.jobs.completion_handlers[JOB_KIND] = regulatory_sync.schedule
    from .workspace import install as install_workspace
    install_workspace(app, service)
    from .search_indexes import install as install_search_indexes
    install_search_indexes(app, service)
    from .evidence import install as install_evidence
    install_evidence(app, service)
    from .provenance import install as install_provenance
    install_provenance(app, service)
    from .reviews import install as install_reviews
    install_reviews(app, service)
    from .regulatory_comparison import install as install_regulatory_comparison
    install_regulatory_comparison(app, service)
    from .ontology_changes import install as install_ontology_changes
    install_ontology_changes(app, service)
    from .ontology_discovery import install as install_ontology_discovery
    install_ontology_discovery(app, service)
    from .ontology_drafts import install as install_ontology_drafts
    install_ontology_drafts(app, service)
    from .graph_sessions import install as install_graph_sessions
    install_graph_sessions(app, service)
    from .retrieval_experiments import install as install_retrieval_experiments
    install_retrieval_experiments(app, service)

    # ── 异常处理 ──
    # 兜底错误只返回通用文本和已有请求 ID。调用方可以凭 ID 对照服务端日志定位，响应体无需暴露内部堆栈。
    @app.exception_handler(500)
    async def internal_error(request: Request, exc: Exception):
        request_id = getattr(request.state, 'request_id', None)
        return PlainTextResponse('Internal Server Error', status_code=500,
                                 headers={REQUEST_ID_HEADER: request_id} if request_id else None)

    # 仓储或服务用 KeyError 表示请求中的资源找不到。这里统一转换为 HTTP 404 和可显示的 detail，路由可专注处理正常流程。
    @app.exception_handler(KeyError)
    async def missing(request: Request, exc: KeyError):
        return JSONResponse(status_code=404, content={'detail': f'未找到：{exc.args[0]}'})

    # 本体是项目对实体类型、关系和属性的定义。某些读写依赖已发布版本，空项目此时返回稳定错误码，界面可引导到发现或发布入口。
    @app.exception_handler(OntologyNotPublished)
    async def ontology_missing(request: Request, exc: OntologyNotPublished):
        return JSONResponse(status_code=404, content={
            'detail': '本项目尚未发布本体。可先持续开放发现并累计候选，再在本体发现中生成、审核和发布本体版本；仅文档检索模式不产生图谱本体。',
            'code': 'ontology_not_published'})

    # 校验时看到的草案修订、来源或基础版本可能已经变化。用 409 提示重新加载，其他草案校验问题用 422 提示补齐或更正。
    # 保留 code 与 details，使客户端可以定位相应的修订或操作，而无需解析展示文案。
    @app.exception_handler(OntologyDraftError)
    async def ontology_draft_error(request: Request, exc: OntologyDraftError):
        status = 409 if exc.code in {
            'revision_conflict', 'stale_base', 'stale_source',
            'validation_changed',
        } else 422
        LOG.debug('本体草案操作被拒绝 · 错误码=%s', log_id(exc.code) or '-')
        return JSONResponse(status_code=status, content={
            'detail': str(exc), 'code': exc.code, 'details': exc.details})

    # 正式发布会同时核对草案校验和关联影响。422 表示校验或采用方式被拒绝，409 表示发布依赖发生冲突。
    # 前端据此区分需要修正的草案内容与需要重新核对的发布条件。
    @app.exception_handler(OntologyPublicationConflict)
    async def ontology_publication_error(
            request: Request, exc: OntologyPublicationConflict):
        status = 422 if exc.code in {
            'validation_failed', 'batch_not_allowed',
        } else 409
        LOG.debug('本体发布未通过 · 错误码=%s', log_id(exc.code) or '-')
        return JSONResponse(status_code=status, content={
            'detail': str(exc), 'code': exc.code, 'details': exc.details})

    # 兼容服务层已有的业务校验异常。版本已变化时返回 409，其他业务输入错误统一用 422。
    @app.exception_handler(ValueError)
    async def invalid(request: Request, exc: ValueError):
        return JSONResponse(status_code=409 if '版本冲突' in str(exc) else 422, content={'detail': str(exc)})

    # 解析器给出的状态码和错误代码保留到响应中。上传界面可以定位失败文件，并区分文件问题与解析依赖不可用。
    @app.exception_handler(DocumentParseError)
    async def document_parse_error(request: Request, exc: DocumentParseError):
        LOG.warning('文档解析失败 · 错误码=%s · %s', log_id(exc.code) or '-', failure_location(exc))
        return JSONResponse(status_code=exc.status_code, content={
            'detail': {'code': exc.code, 'message': exc.message},
            'code': exc.code,
            'message': exc.message,
        })

    # 路由内部再次校验请求衍生参数时也可能抛出 Pydantic 校验错误。统一以 422 报告字段问题。
    @app.exception_handler(ValidationError)
    async def invalid_model(request: Request, exc: ValidationError):
        return JSONResponse(status_code=422, content={'detail': str(exc)})

    # 连接中断或驱动接口错误属于服务依赖故障。记录定位信息后返回统一的数据库不可用响应，客户端可按临时不可用处理。
    @app.exception_handler(OperationalError)
    @app.exception_handler(InterfaceError)
    async def database_unavailable(request: Request, exc):
        LOG.warning('数据库连接不可用 · %s', failure_location(exc))
        return database_unavailable_response()

    # 应用运行中发现某项能力暂不可用时，统一提供 503 和业务提示，便于界面显示恢复原因。
    @app.exception_handler(RuntimeError)
    async def unavailable(request: Request, exc: RuntimeError):
        LOG.warning('操作不可用 · %s', failure_location(exc))
        return JSONResponse(status_code=503, content={'detail': str(exc)})

    @app.exception_handler(httpx.HTTPError)
    async def provider_error(request: Request, exc: httpx.HTTPError):
        # 带上底层原因（经 redact 脱敏）：只回异常类型无法区分
        # 「模型名不存在」「鉴权失败」「网络超时」，用户无法自查。
        LOG.warning('外部模型提供商不可用 · %s', failure_location(exc))
        return JSONResponse(status_code=503,
                            content={'detail': f'模型提供商不可用：{redact(exc)}'})

    # ── 健康检查 ──
    # 工作台和运维可读取服务版本、所启用的存储与检索能力、鉴权状态及运行时能力矩阵。
    # 这里提供能力明细，依赖探针的 HTTP 就绪状态由 /readyz 给出。
    @app.get('/api/health')
    def health():
        try:
            semantica = version('semantica')
        except PackageNotFoundError:
            semantica = None
        import sys
        runtime = service.runtime_capabilities.snapshot()
        return {'status': runtime['status'], 'version': '1.1.0',
                'database': service.data.backend_label, 'time_model': 'bitemporal',
                'python_executable': sys.executable,
                'capabilities': ['interactive_graph_api', 'governance', 'semantica_merge',
                                 'jobs', 'snapshots', 'dual_channel_qa', 'typed_reviews',
                                 'ontology_change_proposals', 'ontology_discovery', 'unified_provenance',
                                 'semantica_document_uploads', 'docling_ocr_ready'],
                'semantica_version': semantica, 'embedding_model': service.encoder.identity,
                'semantic': service.encoder.semantic, 'time': utc_now(),
                'embedding': runtime['embedding'], 'vector': runtime['vector'],
                'capability_matrix': runtime['capability_matrix'],
                # 公开字段 auth_enabled：告诉前端本进程是否真的启用了鉴权，
                # 前端只在**确知启用**时才要求先登录；测试桩 / KG_AUTH_DISABLED=1 的
                # 起法没这个字段或为 false，按"不等"处理，免得页面永远拉不到数据。
                'auth_enabled': not auth_disabled}

    # ── 静态资源 ──
    web = Path(__file__).resolve().parents[1] / 'web'
    if web.exists():
        # 应用随包提供静态资源，浏览器在同一个服务地址加载 HTML、脚本和样式并访问 API。
        app.mount('/assets', StaticFiles(directory=web), name='assets')

        # 工作台首页是单页应用入口，后续数据按项目由浏览器调用 API 加载。
        @app.get('/')
        def index():
            return FileResponse(web / 'index.html')

        # 独立登录页：未登录 / 令牌失效时前端跳到这里。与主页分开，不加载业务脚本。
        # 登录界面只加载账户入口需要的资源。登录成功后再进入工作台并按当前账户加载业务数据。
        @app.get('/login')
        def login_page():
            return FileResponse(web / 'login.html')

    # Starlette 后挂载的中间件位于外层，鉴权拒绝和流式响应也经过请求日志。
    app.add_middleware(RequestLoggingMiddleware)
    return app
