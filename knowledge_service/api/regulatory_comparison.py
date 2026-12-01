"""HTTP endpoints for matching and reviewing regulatory evidence."""
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import StringConstraints

from .audit_identity import audit_actor
from ..models import Request as Model
from ..services.regulatory_comparison import ComparisonConflict, RegulatoryComparison


class Match(Model):
    chunk_version_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    platform: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ''
    requirement: Annotated[str, StringConstraints(strip_whitespace=True, max_length=800)] = ''


class NotFound(Match):
    platform: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    match_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    attested: Literal[True]
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class Decision(Model):
    status: Literal['confirmed', 'rejected']
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


def install(app, service):
    comparisons = RegulatoryComparison(service)
    router = APIRouter(prefix='/api/projects/{p}/regulatory-comparison')

    def invoke(operation, *args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except KeyError as exc:
            raise HTTPException(404, detail='找不到指定的法规资料或切片。') from exc
        except ComparisonConflict as exc:
            raise HTTPException(409, detail=str(exc)) from exc

    @router.get('/articles/{document_id}')
    def articles(p: str, document_id: str):
        return {'items': invoke(comparisons.articles, p, document_id)}

    @router.post('/match')
    def match(p: str, body: Match):
        return invoke(comparisons.match, p, body.chunk_version_id, body.platform, body.requirement)

    @router.post('/not-found')
    def not_found(p: str, body: NotFound, request: Request):
        return invoke(comparisons.mark_not_found, p, body.chunk_version_id, body.platform,
                      body.requirement, body.match_id, body.reason, audit_actor(request))

    @router.get('/documents/{document_id}')
    def details(p: str, document_id: str, offset: int = Query(default=0, ge=0),
                source_version: str | None = Query(default=None, max_length=200)):
        return invoke(comparisons.listing, p, document=document_id, source_version=source_version, offset=offset)

    @router.get('/reviews')
    def listing(p: str, status: Literal['pending', 'confirmed', 'rejected', 'not_found'] = 'pending',
                offset: int = Query(default=0, ge=0), document_id: str | None = Query(default=None, max_length=200)):
        return invoke(comparisons.listing, p, document=document_id, status=status, offset=offset)

    @router.post('/reviews/{identifier}')
    def decide(p: str, identifier: str, body: Decision, request: Request):
        return invoke(comparisons.decide, p, identifier, body.status, body.reason, audit_actor(request))

    app.include_router(router)
