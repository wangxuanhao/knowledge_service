"""Application-facing workflows used by the HTTP layer.

This module is the public boundary between transport code and persistence.  It
deliberately exposes the repository's already-stable application operations
while keeping the concrete repository type, connection and private primitives
out of route modules.  Larger use cases can be moved behind explicit methods
without changing their HTTP contracts.
"""
# 给 HTTP 层提供应用操作入口，统一连接业务服务的调用方式。
from __future__ import annotations


# 应用数据入口把 HTTP 路由需要的项目读取、事务和业务查询集中起来。
# 仓储对象、连接和私有写入方法留在服务与持久化模块，路由可以在存储实现调整时继续使用原有接口。
class ApplicationData:
    """Public application data port.

    ``Repository`` remains an implementation detail of the service layer.  The
    explicit transaction helpers below are the only write orchestration seams;
    ordinary public repository operations are forwarded to preserve the
    existing API while route-owned use cases are incrementally deepened.
    """

    def __init__(self, repository):
        self.__repository = repository

    @property
    def backend_label(self):
        return self.__repository.backend_label

    @property
    def ontology_drafts_store(self):
        """Public store port required by the governed ontology workflow."""
        return self.__repository._ontology_drafts

    # 一项业务涉及多次写入时用工作单元绑定同一事务。可序列化模式用于需要检测并发状态变化的流程，发生冲突时可以按整笔业务重试。
    def unit_of_work(self, *, serializable=False):
        return self.__repository.unit_of_work(serializable=serializable)

    def delete_project(self, project_id):
        return self.__repository.delete_project_on_separate_connection(project_id)

    # 断言表示某次来源出现或审核对正式知识的支撑。台账先分页拿记录 ID，再一次取这一页的证据，减少逐行发请求。
    def assertions_batch(self, project_id, record_ids):
        """Bounded evidence for a displayed ledger page."""
        from ..repository.page_reads import PageReads
        return PageReads(self.__repository).assertions_batch(project_id,record_ids)

    # 读取单条断言已经绑定的来源版本，避免引用在原资料被重处理后跳到新的正文或附件。
    def assertion_evidence(self, project_id, assertion_id):
        """Resolve frozen sources using the concrete persistence dependency."""
        from .evidence import resolve_assertion_evidence
        return resolve_assertion_evidence(self.__repository, project_id, assertion_id)

    def latest_document_processing_status(self, project_id, document_id):
        return self.__repository.ingest_batches.latest_document_status(project_id, document_id)

    # 按当前业务范围统计不同 metadata 对象及各自出现次数，页面可据此生成字段筛选项与计数。
    def metadata_groups(self, project_id, scope):
        """Scoped metadata objects weighted by their record counts."""
        from ..repository.page_reads import PageReads
        return PageReads(self.__repository).metadata_groups(project_id, scope)

    def regulatory_issuer_options(self, project_id, known_at, query):
        from ..repository.page_reads import PageReads
        return PageReads(self.__repository).regulatory_issuer_options(project_id, known_at, query)

    def projection_status(self, project_id, projection_sync, *, include_counts=True):
        """Selected-project index delivery state and active collection."""
        from ..repository.projection_store import milvus_delivery_state, projection_is_ready
        from ..utils.diagnostics import redact
        with self.__repository.independent_read_view() as reader:
            reader.get_project(project_id)
            # watermark 是项目最新事件序号，applied_seq 表示投影已处理到哪里。用同一次只读视图取它们，避免混用两个提交时点的状态。
            cursor = reader.projections.cursor(project_id, 'milvus')
            watermark = reader.projections.project_watermark(project_id)
            rebuild = (cursor or {}).get('rebuild_state') or {}
            schema_version = projection_sync.schema_version
            state = milvus_delivery_state(cursor, schema_version)
            adapter = projection_sync.adapters.get('milvus')
            published = None
            read_published = getattr(reader.projections, 'published_search_index', None)
            if adapter is not None and callable(read_published):
                try:
                    published = read_published(project_id, schema_version)
                except RuntimeError:
                    pass
            # 完整模式取覆盖计数与构建详情，紧凑模式只取任务并按需判断是否有可索引记录，适合页面高频读取构建状态。
            if include_counts:
                details = reader.projections.index_summary(project_id, rebuild.get('index_version'))
                details['reconciliation'] = reader.projections.reconciliation_job(project_id)
            else:
                details = {'job': reader.projections.index_job(project_id)}
                if adapter is not None and state == 'not_built' and details['job'] is None:
                    details['has_indexable_records'] = reader.projections.has_indexable_records(project_id)
            generation = (published or rebuild).get('index_version')
            if generation:
                failed, failures = reader.projections.encoding_failures.summary(project_id, generation)
                details['encoding_failure_count'] = failed
                if include_counts:
                    details['encoding_failures'] = failures
        if state == 'leased':
            state = 'building'
        elif state == 'available':
            state = 'ready' if projection_is_ready(watermark, cursor, schema_version) else 'building'
        if adapter is not None and (rebuild.get('embedding_model') or published):
            # Compare the indexed model with the same project profile used by retrieval.
            from ..integrations.milvus_store import VectorDimensionMismatch
            models = getattr(projection_sync, 'embedding_models', None)
            try:
                encoder = models.encoder(project_id) if models is not None else getattr(adapter, '_encoder', None)
            except VectorDimensionMismatch:
                state = 'requires_rebuild'
                published = None
            else:
                if encoder and rebuild.get('embedding_model') != encoder.identity:
                    state = 'requires_rebuild'
                if published and encoder and published['embedding_model'] != encoder.identity:
                    published = None
        job = details.get('job')
        if job and job['status'] in {'queued','running','retry_wait'}:
            state = 'building'
        return {'project_id': project_id, 'state': state,
                'last_error': redact((cursor or {}).get('last_error') or (job or {}).get('error') or ''),
                'collection': (cursor or {}).get('active_destination'),
                'automatic': adapter is not None, 'watermark': watermark,
                'searchable': published is not None,
                'search_applied_seq': published['applied_seq'] if published is not None else None,
                'applied_seq': (cursor or {}).get('applied_seq', 0),
                'verified_seq': rebuild.get('verified_seq'),
                'index_version': rebuild.get('index_version'),
                'embedding_model': rebuild.get('embedding_model'),
                **details}

    def insert_if_absent(self, project_id, record):
        return self.__repository.insert_if_absent(project_id, record)

    # 旧路由仍可通过这层调用公开的仓储方法。拒绝下划线开头的属性，使连接和内部写入原语继续由应用层统一管理。
    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)
        return getattr(self.__repository, name)
