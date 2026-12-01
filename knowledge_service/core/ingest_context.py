"""Thread-local commit boundary supplied by leased ingestion, consumed by storage."""
# 摄取线程通过这个上下文传递提交前校验，使落库步骤能在同一个执行路径上检查租约。
from contextvars import ContextVar

ingest_commit_guard = ContextVar('ingest_commit_guard', default=None)
