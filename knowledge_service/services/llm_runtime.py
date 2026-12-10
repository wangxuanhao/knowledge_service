"""Bind one immutable model configuration to each operation and stream step."""
# 把模型配置固定在操作或流式迭代的上下文中，管理员切换默认值后已开始操作仍读原配置。
from contextlib import nullcontext
from functools import wraps
import json

from ..core.llm_config import LLMConfig, bound_llm, bound_llm_config, current_llm, runtime_options


def project_llm(manager, project_id):
    return manager.resolve(project_id) if getattr(manager, 'catalog', None) else manager.resolve()


def pin_project_llm(manager, task_id, project_id, *, profile_id=None):
    if profile_id is not None:
        return manager.pin(task_id, project_id=project_id, profile_id=profile_id)
    if getattr(manager, 'catalog', None):
        return manager.pin(task_id, project_id=project_id)
    return manager.pin(task_id)


def _project_id(args, kwargs):
    for key in ('project_id', 'project', 'p'):
        if key in kwargs:
            return kwargs[key]
    if not args:
        return None
    value = args[0]
    return value.get('project_id') if isinstance(value, dict) else value


def _operation_config(owner, project_id, task_id=None):
    if task_id is None and bound_llm_config() is not None:
        return bound_llm_config()
    service = getattr(owner, 'service', owner)
    manager = getattr(service, 'llm_models', None)
    if manager is None and hasattr(service, 'repository'):
        from .llm_models import LLMModels
        manager = LLMModels(service.repository)
    # 后台任务使用按任务编号固定的模型配置。管理员切换默认模型后，正在运行或重试的任务仍可复用当时使用的模型。
    if task_id is not None and manager is not None:
        return pin_project_llm(manager, task_id, project_id)
    return bound_llm_config() or (project_llm(manager, project_id) if manager else current_llm())


def using_llm(owner, config):
    service = getattr(owner, 'service', owner)
    catalog = getattr(getattr(service, 'llm_models', None), 'catalog', None)
    return catalog.using(config) if catalog and config.configured else nullcontext()


def llm_operation(function=None, *, task_key=None, uses_llm=None):
    """Resolve at the outer boundary, retaining bindings in nested operations."""
    def decorate(operation):
        @wraps(operation)
        def run(owner, *args, **kwargs):
            required = uses_llm is None or uses_llm(owner, *args, **kwargs)
            task_id = task_key(owner, *args, **kwargs) if required and task_key else None
            # 只有实际调用语言模型的操作才装载当前模型配置。只看证据或只索引正文的请求在模型不可用时仍能独立运行。
            config = (_operation_config(owner, _project_id(args, kwargs), task_id)
                      if required else LLMConfig(**runtime_options()))
            with using_llm(owner, config), bound_llm(config):
                return operation(owner, *args, **kwargs)
        return run
    return decorate(function) if function is not None else decorate


def llm_stream(function=None, *, uses_llm=None):
    """Restore the caller context at every yield, including thread-pool iteration."""
    def decorate(operation):
        @wraps(operation)
        def stream(owner, *args, **kwargs):
            try:
                required = uses_llm is None or uses_llm(owner, *args, **kwargs)
                config = (_operation_config(owner, _project_id(args, kwargs))
                          if required else LLMConfig(**runtime_options()))
            except (RuntimeError, ValueError):
                detail = '模型配置不可用，请检查项目模型配置及加密密钥'
                yield 'event: error\ndata: ' + json.dumps({'detail': detail}, ensure_ascii=False) + '\n\n'
                return
            with using_llm(owner, config):
                yield from _stream_bound(operation(owner, *args, **kwargs), config)
        return stream
    return decorate(function) if function is not None else decorate


def _stream_bound(iterator, config):
    advance, arguments = iterator.__next__, ()
    try:
        while True:
            with bound_llm(config):
                try:
                    item = advance(*arguments)
                except StopIteration:
                    return
            try:
                value = yield item
            except GeneratorExit:
                raise
            except BaseException as error:
                # Forward the original cancellation/exception at the
                # suspended inner yield, under the pinned model context.
                advance, arguments = iterator.throw, (error,)
            else:
                advance, arguments = iterator.send, (value,)
    finally:
        with bound_llm(config):
            iterator.close()
