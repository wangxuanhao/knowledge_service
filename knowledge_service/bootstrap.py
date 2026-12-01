"""Application composition dependencies.

Only this module knows the concrete persistence and integration adapters.  The
HTTP package imports these composition-time values from here and otherwise
talks to application services.
"""
# 集中装配运行时依赖。接入新的文档向量缓存时，从这里统一启用，避免不同启动入口拿到不同的编码器。
from .integrations.document_parser import DocumentParseError
from .integrations.embeddings import (
    EmbeddingDimensionConfigurationError,
    configured_encoder,
    encoder_dimension,
)
from .integrations.milvus_store import MilvusSchemaMismatch, MilvusStore, VectorDimensionMismatch
from .integrations.neo4j_store import Neo4jProjectionAdapter, install as install_neo4j
from .integrations.pdf_preview import render_pdf_page
from .repository import (
    OntologyNotPublished,
    OntologyPublicationConflict,
    Repository,
)
from .repository.connection import resolve_dsn
from .repository.users_store import UserStore


def cached_document_encoder(encoder, cache_root):
    from .integrations.embedding_cache import CachedDocumentEncoder

    return CachedDocumentEncoder(encoder, cache_root)


# 按需加载适配器。只有启动配置开启预热时才导入和启动后台线程。
def start_semantica_snapshot_warmup():
    from .integrations.semantica_adapter import start_snapshot_warmup

    return start_snapshot_warmup()


__all__ = [
    'DocumentParseError', 'EmbeddingDimensionConfigurationError',
    'configured_encoder', 'encoder_dimension', 'MilvusStore', 'MilvusSchemaMismatch',
    'VectorDimensionMismatch', 'Neo4jProjectionAdapter', 'install_neo4j', 'OntologyNotPublished',
    'OntologyPublicationConflict', 'Repository', 'resolve_dsn', 'UserStore',
    'cached_document_encoder', 'render_pdf_page', 'start_semantica_snapshot_warmup',
]
