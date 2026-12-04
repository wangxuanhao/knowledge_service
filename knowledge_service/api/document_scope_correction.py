"""HTTP boundary for document scope correction preview and commit."""
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field, StringConstraints, field_validator

from .audit_identity import audit_actor
from ..models import ApplicabilityDimension, Request as Model
from ..services.document_scope_correction import DocumentScopeCorrection, ScopeCorrectionError


MaterialText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]


class ScopeChanges(Model):
    applicability: dict[Literal['platforms', 'businesses', 'audiences'], ApplicabilityDimension] = Field(
        default_factory=dict, min_length=1)
    valid_from: str | None = Field(default=None, max_length=40)
    valid_until: str | None = Field(default=None, max_length=40)
    material_category: Literal['regulatory', 'platform_rule'] = 'platform_rule'
    regulatory_type: Literal['law', 'policy', 'standard', 'other'] | None = None
    regulatory_issuer: MaterialText | None = None
    regulatory_number: MaterialText | None = None
    regulatory_edition: MaterialText | None = None
    regulatory_source_url: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2048)] | None = None

    @field_validator('regulatory_source_url')
    @classmethod
    def check_regulatory_source_url(cls, value):
        if value is not None:
            url = urlsplit(value)
            if url.scheme not in {'http', 'https'} or not url.hostname or url.username or url.password:
                raise ValueError('来源链接必须是有效的 HTTP 或 HTTPS 地址')
        return value


class PreviewCorrection(Model):
    expected_version: int = Field(ge=1, strict=True)
    changes: ScopeChanges


class ApplyCorrection(PreviewCorrection):
    preview_fingerprint: str = Field(pattern=r'^[0-9a-f]{64}$')
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


def install(app, service):
    operations = DocumentScopeCorrection(service.repository)
    router = APIRouter(prefix='/api/projects/{project_id}/documents/{document_id}/scope-correction')

    def invoke(operation, *args):
        try:
            return operation(*args)
        except ScopeCorrectionError as exc:
            raise HTTPException(exc.status_code, detail={'code': exc.code, 'message': str(exc),
                                                         **exc.details}) from exc
        except KeyError as exc:
            raise HTTPException(404, detail='找不到指定资料。') from exc
        except ValueError as exc:
            raise HTTPException(422, detail=str(exc)) from exc

    @router.post('/preview')
    def preview(project_id: str, document_id: str, body: PreviewCorrection):
        return invoke(operations.preview, project_id, document_id, body.expected_version,
                      body.changes.model_dump(exclude_unset=True))

    @router.post('/apply')
    def apply(project_id: str, document_id: str, body: ApplyCorrection, request: Request):
        return invoke(operations.apply, project_id, document_id, body.expected_version,
                      body.changes.model_dump(exclude_unset=True), body.preview_fingerprint,
                      body.reason, audit_actor(request))

    app.include_router(router)
