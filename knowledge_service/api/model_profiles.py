"""System catalog for superadmins and model selectors for project administrators."""
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from ..services.llm_models import LLMKeyError
from ..services.model_profiles import LLM_LIMITS, ModelConflict
from .llm_models import _PrivateValidationRoute, _superadmin

Kind = Literal['llm', 'ocr', 'embedding', 'asr']


class LLMCapacity(BaseModel):
    context_window: int | None = Field(default=None, strict=True, ge=1024, le=10_000_000)
    max_input_tokens: int | None = Field(default=None, strict=True, ge=512, le=10_000_000)
    max_output_tokens: int | None = Field(default=None, strict=True, ge=128, le=10_000_000)
    extraction_concurrency: int | None = Field(default=None, strict=True, ge=1)


class CreateProfile(LLMCapacity):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
    kind: Kind
    name: str = Field(max_length=128)
    base_url: str = Field(max_length=2048)
    model: str = Field(default='', max_length=256)
    api_key: str = Field(default='', max_length=8192, repr=False)
    dimension: int | None = Field(default=None, strict=True, ge=1, le=65536)
    protocol: str = Field(default='', max_length=64)


class UpdateProfile(LLMCapacity):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
    name: str | None = Field(default=None, max_length=128)
    base_url: str | None = Field(default=None, max_length=2048)
    model: str | None = Field(default=None, max_length=256)
    api_key: str | None = Field(default=None, max_length=8192, repr=False)
    dimension: int | None = Field(default=None, strict=True, ge=1, le=65536)
    protocol: str | None = Field(default=None, max_length=64)
    enabled: bool | None = None
    apply_to_projects: bool | None = None


class SelectProfile(BaseModel):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
    kind: Kind
    model_id: str | None = Field(max_length=128)


class ExtractionConcurrencySettings(BaseModel):
    model_config = ConfigDict(extra='forbid')
    shared_limit: int | None = Field(strict=True, ge=1, le=9_007_199_254_740_991)


def _admin(request: Request):
    if getattr(request.app.state, 'auth_disabled', False):
        return
    actor = getattr(request.state, 'user', None) or {}
    if actor.get('role') not in ('admin', 'superadmin'):
        raise HTTPException(403, '只有管理员可以配置项目模型')


def _run(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except KeyError:
        raise HTTPException(404, '项目或模型配置不存在') from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except ModelConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except LLMKeyError as exc:
        raise HTTPException(503, str(exc)) from None


def register(app, service):
    catalog = service.model_profiles
    system = APIRouter(prefix='/api/model-profiles', dependencies=[Depends(_superadmin)],
                       route_class=_PrivateValidationRoute)
    project = APIRouter(prefix='/api/projects/{project_id}/model-config', dependencies=[Depends(_admin)],
                        route_class=_PrivateValidationRoute)

    def with_service_capacity(result):
        settings = app.state.ingest_batch_runner.llm_concurrency_settings()
        return {**result, 'capabilities': {**result['capabilities'],
                                          'llm_service_concurrency': settings['shared_limit'],
                                          'llm_concurrency_settings': settings}}

    @system.get('')
    def list_profiles():
        return with_service_capacity(_run(catalog.list))

    @system.post('', status_code=201)
    def create_profile(body: CreateProfile):
        return _run(catalog.create, **(body.model_dump(exclude_none=True)))

    @system.get('/extraction-concurrency')
    def get_extraction_concurrency():
        return app.state.ingest_batch_runner.llm_concurrency_settings()

    @system.patch('/extraction-concurrency')
    def set_extraction_concurrency(body: ExtractionConcurrencySettings):
        return app.state.ingest_batch_runner.configure_llm_concurrency(body.shared_limit)

    @system.patch('/{ident}')
    def update_profile(ident: str, body: UpdateProfile):
        changes = body.model_dump(exclude_none=True)
        changes.update({key: getattr(body, key) for key in LLM_LIMITS if key in body.model_fields_set})
        return _run(catalog.update, ident, **changes)

    @system.delete('/{ident}', status_code=204, response_class=Response)
    def delete_profile(ident: str):
        _run(catalog.delete, ident)
        return Response(status_code=204)

    @system.post('/{ident}/test')
    def test_profile(ident: str):
        profile = _run(catalog.resolve_id, ident)
        with catalog.using(profile):
            if profile.kind == 'llm':
                return catalog.cipher.probe(profile.llm_config())
            if profile.kind == 'embedding':
                try:
                    service.embedding_models.for_profile(profile, allow_fallback=False).encode(['向量模型连接测试'])
                    return {'ok': True, 'detail': '向量接口返回了有效向量'}
                except (httpx.HTTPError, RuntimeError, ValueError):
                    return {'ok': False, 'detail': '向量模型不可用，请检查连接、依赖或维度'}
            from ..services.source_media import test_media_profile
            return test_media_profile(profile)

    @project.get('')
    def get_project_models(project_id: str):
        return with_service_capacity(_run(catalog.project, project_id, dimension=service.embedding_models.dimension))

    @project.patch('')
    def bind_project_model(project_id: str, body: SelectProfile):
        dimension = service.embedding_models.dimension
        _run(catalog.bind, project_id, body.kind, body.model_id, dimension=dimension)
        result = _run(catalog.project, project_id, dimension=dimension)
        if body.kind == 'embedding' and result['pending_embedding'] is not None:
            app.state.jobs.enqueue_index(project_id)
        return with_service_capacity(result)

    app.include_router(system)
    app.include_router(project)
