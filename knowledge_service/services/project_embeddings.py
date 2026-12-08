"""Resolve the encoder used by a project's active or pending index."""
from contextlib import nullcontext

from ..bootstrap import cached_document_encoder
from ..integrations.embeddings import LocalEncoder, RemoteEncoder
from ..integrations.milvus_store import VectorDimensionMismatch


class ProjectEmbeddingModels:
    def __init__(self, profiles, local_encoder, cache_root, *, dimension=None):
        self.profiles = profiles
        self.local_encoder = local_encoder
        self.cache_root = cache_root
        self.local_documents = cached_document_encoder(local_encoder, cache_root)
        self.dimension = dimension if dimension is not None else getattr(local_encoder, 'dimension', None)

    def resolve(self, project, *, pending=False, document=False, allow_fallback=True):
        profile = self.profiles.resolve(project, 'embedding', pending=pending)
        return profile, self.for_profile(profile, document=document, allow_fallback=allow_fallback)

    def for_profile(self, profile, *, document=False, allow_fallback=True):
        if profile is None or profile.id == 'local-embedding':
            encoder = self.local_documents if document else self.local_encoder
        else:
            if profile.backend == 'local':
                settings = profile.settings or {}
                encoder = LocalEncoder(settings['path'], identity=settings.get('identity'))
            else:
                use_local = allow_fallback and (profile.settings or {}).get('local_fallback') is True
                encoder = RemoteEncoder(
                    profile=profile, local_fallback=self.local_encoder if use_local else None,
                    profile_usage=lambda: self.profiles.using(profile))
            if document:
                encoder = cached_document_encoder(encoder, self.cache_root)
        declared = getattr(encoder, 'dimension', None)
        if declared is not None and self.dimension is not None and declared != self.dimension:
            raise VectorDimensionMismatch('knowledge_vectors', self.dimension, declared, encoder.identity)
        return encoder

    def encoder(self, project, *, pending=False, document=False):
        return self.resolve(project, pending=pending, document=document)[1]


def use_encoder(encoder):
    using = getattr(encoder, 'using', None)
    return using() if callable(using) else nullcontext()


def encoder_for(service, project, *, document=False):
    models = getattr(service, 'embedding_models', None)
    if models is not None:
        return models.encoder(project, document=document)
    return getattr(service, 'document_encoder', None) if document else service.encoder


def entity_resolver_for(service, project):
    if getattr(service, 'embedding_models', None) is not None:
        return service.entity_resolver(project)
    return service.entity_resolver()
