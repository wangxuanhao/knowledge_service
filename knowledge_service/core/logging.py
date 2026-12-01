"""统一日志配置：终端 + 文件落盘（data/log/）。

配置父 logger ``knowledge_service`` 挂 FileHandler + StreamHandler；所有子 logger
（如 knowledge_service.timing / .qa）靠 propagate 继承，避免重复 handler。
文件按天滚动、保留 30 天；文件存全量 DEBUG，终端级别由 KG_LOG_LEVEL 控制
（默认 INFO，设 DEBUG 时终端也打印详细逻辑）。

幂等：tests 会在一个进程里多次 build app，不能叠加 handler；uvicorn 也不能
把每行打两遍。
"""
from contextlib import contextmanager
from contextvars import Context, ContextVar
from copy import copy
from functools import wraps
from inspect import signature
import logging
import os
from pathlib import Path
import re
from time import perf_counter
import traceback

_HANDLER_MARK = '_knowledge_service_timing_handler'
_context = ContextVar('knowledge_log_context', default={})
_FIELDS = {
    'request_id': '请求ID', 'project_id': '项目ID', 'task_id': '任务ID',
    'batch_id': '批次ID', 'item_id': '批次条目ID', 'document_id': '文档ID',
    'file_id': '文件ID', 'asset_id': '附件ID', 'source_version_id': '来源版本ID',
    'draft_id': '本体草案ID', 'task_kind': '任务类型', 'platform': '适用平台',
}
_IDENTIFIER = re.compile(r'[\w.:-]{1,128}')


def log_id(value):
    """保留可检索的标识符，避免把任意路径片段或日志控制字符写入日志。"""
    return value if isinstance(value, str) and _IDENTIFIER.fullmatch(value) else None


@contextmanager
def log_context(**fields):
    token = _context.set({**_context.get(), **{key: value for key, value in fields.items()
                                               if value is not None}})
    try:
        yield
    finally:
        _context.reset(token)


def copy_log_context():
    """给新线程传递日志字段，保留各线程独立的业务上下文。"""
    context = Context()
    context.run(_context.set, _context.get())
    return context


def failure_location(exc):
    frames = traceback.extract_tb(exc.__traceback__)[-8:]
    locations = ' → '.join(f'{Path(frame.filename).name}:{frame.lineno}:{frame.name}'
                           for frame in frames)
    return f'异常类型={type(exc).__name__} 位置={locations or "-"}'


class LogFormatter(logging.Formatter):
    def __init__(self):
        super().__init__(
            '%(asctime)s.%(msecs)03d %(levelname)-7s [%(name)s %(filename)s:%(lineno)d %(funcName)s] '
            '%(context_zh)s%(message)s', datefmt='%Y-%m-%d %H:%M:%S')

    def format(self, record):
        record = copy(record)
        context = _context.get()
        fields = [f'{label}={value}' for key, label in _FIELDS.items()
                  if (value := log_id(context.get(key)))]
        record.context_zh = (' '.join(fields) + ' · ') if fields else ''
        record.msg = record.getMessage().replace('\r', r'\r').replace('\n', r'\n')
        record.args = ()
        if record.exc_info and record.exc_info[1] is not None:
            record.msg += ' · ' + failure_location(record.exc_info[1])
        record.exc_info = record.exc_text = record.stack_info = None
        return super().format(record)


@contextmanager
def log_operation(logger, name, *, level=logging.DEBUG, stacklevel=3):
    started = perf_counter()
    logger.log(level, '%s开始', name, stacklevel=stacklevel)
    try:
        yield
    except Exception as exc:
        logger.warning('%s失败 · 耗时=%.1f ms · %s', name,
                       (perf_counter() - started) * 1000, failure_location(exc),
                       stacklevel=stacklevel)
        raise
    else:
        logger.log(level, '%s完成 · 耗时=%.1f ms', name,
                   (perf_counter() - started) * 1000, stacklevel=stacklevel)


def project_operation(logger, name):
    """标记以项目标识为首个参数的同步业务操作。"""
    def decorate(function):
        project_key = tuple(signature(function).parameters)[1]
        label = f'{name}（{function.__qualname__}）'

        @wraps(function)
        def traced(self, *args, **kwargs):
            project_id = args[0] if args else kwargs.get(project_key)
            with log_context(project_id=project_id), log_operation(logger, label, stacklevel=4):
                return function(self, *args, **kwargs)
        return traced
    return decorate


def configure_logging(stream=None):
    """配置统一日志：终端 + 文件落盘（data/log/），多级别（DEBUG/INFO/WARNING/ERROR）。"""
    import logging.handlers
    from pathlib import Path
    parent = logging.getLogger('knowledge_service')
    level = getattr(logging, os.environ.get('KG_LOG_LEVEL', 'INFO').upper(), logging.INFO)
    parent.setLevel(logging.DEBUG)  # 父 logger 放行所有级别，由各 handler 决定实际输出
    parent.propagate = False
    if any(getattr(handler, _HANDLER_MARK, False) for handler in parent.handlers):
        return parent

    fmt = LogFormatter()

    # 终端 handler：级别受 KG_LOG_LEVEL 控制（默认 INFO，开发时看关键步骤）
    stream_handler = logging.StreamHandler(stream)
    stream_handler.setLevel(level)
    stream_handler.setFormatter(fmt)
    setattr(stream_handler, _HANDLER_MARK, True)
    parent.addHandler(stream_handler)

    # 文件 handler：落盘 data/log/service.log，存全量 DEBUG（排查问题时能看清完整链路）
    try:
        # 本文件位于 knowledge_service/core/，仓库根是其上两级
        configured_dir = os.environ.get('KG_LOG_DIR')
        log_dir = (Path(configured_dir) if configured_dir
                   else Path(__file__).resolve().parents[2] / 'data' / 'log')
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.TimedRotatingFileHandler(
            log_dir / 'service.log', when='midnight', backupCount=30, encoding='utf-8')
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(fmt)
        setattr(file_handler, _HANDLER_MARK, True)
        parent.addHandler(file_handler)
    except OSError as exc:
        parent.warning('无法启用文件日志 · %s', failure_location(exc))

    return parent
