"""Driver error types shared by persistence and HTTP error handling."""
# 集中导出数据库驱动异常类型，持久层和 HTTP 错误处理可以共享同一组异常定义。
from psycopg import InterfaceError, OperationalError

__all__ = ['InterfaceError', 'OperationalError']
