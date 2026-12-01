"""Shared contract for rejected atomic ontology publications."""


# 统一表示原子发布失败的冲突，供本体服务和 HTTP 错误响应共享。
class OntologyPublicationConflict(ValueError):
    """Stable conflict raised by the atomic ontology publication boundary."""

    def __init__(self, code, message, *, details=None, retryable=False):
        self.code = code
        self.details = dict(details or {})
        self.retryable = retryable
        super().__init__(message)
