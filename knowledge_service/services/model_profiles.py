"""Resolve the saved model version selected by each project."""
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
import json
from threading import RLock
from uuid import uuid4

from cryptography.fernet import InvalidToken

from ..core.llm_config import LLMConfig, runtime_options, validate_base_url
from ..repository.model_profiles import ModelConflict, ModelProfileStore
from .llm_models import LLMKeyError, LLMModels


KINDS = ('llm', 'ocr', 'embedding', 'asr')
PROTOCOLS = {'ocr': ('blocks', 'deepseek-chat'), 'asr': ('openai-transcriptions',)}


@dataclass(frozen=True)
class ModelProfile:
    id: str
    name: str
    kind: str
    backend: str
    base_url: str
    model: str
    dimension: int | None
    protocol: str
    api_key: str = field(repr=False)
    settings: dict = field(repr=False, default_factory=dict)

    def llm_config(self):
        return LLMConfig(profile_id=self.id, name=self.name, base_url=self.base_url,
                         model=self.model, api_key=self.api_key, expose_endpoint=False, **runtime_options())


class ModelProfiles:
    def __init__(self, repository):
        self.repository = repository
        self.store = ModelProfileStore(repository)
        self.cipher = LLMModels(repository)
        self._use_lock = RLock()
        self._in_use = Counter()

    @staticmethod
    def _summary(row):
        return {key: row[key] for key in ('id', 'kind', 'name', 'backend', 'model', 'dimension')}

    def _public(self, row):
        return self._summary(row) | {
            'base_url': row['base_url'], 'protocol': row['protocol'],
            'has_api_key': bool(row['api_key_encrypted']), 'enabled': row['enabled'],
            'builtin': row['builtin'], 'projects': self.store.references(row['family_id']),
        }

    def list(self):
        return {'items': [self._public(row) for row in self.store.list()]}

    def resolve_id(self, ident):
        row = self.store.row(ident)
        encrypted = row['api_key_encrypted']
        try:
            key = self.cipher._fernet().decrypt(encrypted.encode()).decode() if encrypted else ''
        except (InvalidToken, UnicodeError):
            raise LLMKeyError('模型凭据无法解密，请检查部署提供的加密密钥') from None
        return ModelProfile(
            **self._summary(row), base_url=row['base_url'], protocol=row['protocol'],
            api_key=key, settings=json.loads(row['settings']))

    def selected_id(self, project_id, kind, *, pending=False):
        row = self.store.binding(project_id, kind)
        if row:
            return (row['pending_model_id'] if pending else None) or row['model_id']
        return None if kind == 'llm' else 'local-' + kind

    def selected_ids(self, project_id, kinds, *, reader=None):
        store = self.store if reader is None else ModelProfileStore(reader, initialize=False)
        bindings = store.bindings(project_id)
        return {kind: bindings[kind]['model_id'] if kind in bindings
                else None if kind == 'llm' else 'local-' + kind for kind in kinds}

    def resolve(self, project_id, kind, *, pending=False):
        ident = self.selected_id(project_id, kind, pending=pending)
        return self.resolve_id(ident) if ident else None

    @contextmanager
    def using(self, profile):
        ident = profile.profile_id if isinstance(profile, LLMConfig) else profile.id
        with self._use_lock:
            self.store.row(ident)
            self._in_use[ident] += 1
        try:
            yield profile
        finally:
            with self._use_lock:
                self._in_use[ident] -= 1
                if not self._in_use[ident]:
                    del self._in_use[ident]

    def _normalize(self, kind, name, base_url, model, api_key, dimension, protocol, *, previous=None):
        protocols = PROTOCOLS.get(kind, ())
        if protocol and protocol not in protocols:
            raise ValueError('接口协议与模型类型不匹配')
        protocol = protocol or (protocols[0] if protocols else '')
        if (kind == 'embedding') != (dimension is not None):
            raise ValueError('向量化配置需要填写向量维度')
        if dimension is not None and (type(dimension) is not int or not 1 <= dimension <= 65536):
            raise ValueError('向量维度必须在 1 到 65536 之间')
        name = LLMModels._text(name, '配置名称', 128)
        model = (LLMModels._text(model, '模型名称', 256)
                 if model or kind != 'ocr' else '')
        encrypted = previous or ''
        if api_key and api_key.strip():
            key = LLMModels._text(api_key, 'API Key', 8192)
            encrypted = self.cipher._fernet().encrypt(key.encode()).decode()
        if not encrypted and (kind in ('llm', 'embedding') or protocol == 'deepseek-chat'):
            raise ValueError('此模型接口需要 API Key')
        endpoint = validate_base_url(base_url)
        return {'name': name, 'base_url': base_url if kind == 'ocr' else endpoint,
                'model': model, 'api_key_encrypted': encrypted, 'dimension': dimension, 'protocol': protocol}

    def create(self, *, kind, name, base_url, model, api_key='', dimension=None, protocol='',
               ident=None, settings=None):
        if kind not in KINDS:
            raise ValueError('未知模型类型')
        ident = ident or str(uuid4())
        values = self._normalize(kind, name, base_url, model, api_key, dimension, protocol)
        with self.repository._transaction():
            return self._public(self.store.insert({
                'id': ident, 'family_id': ident, 'revision': 1, 'kind': kind,
                'backend': 'api', 'enabled': True, 'settings': settings or {}, **values,
            }))

    def update(self, ident, **changes):
        with self.repository._transaction():
            row = self.store.row(ident, lock=True)
            if row['builtin'] or not row['latest']:
                raise ModelConflict('请选择当前可编辑的模型配置')
            enabled = changes.pop('enabled', row['enabled'])
            fields = {key: changes.get(key, row[key])
                      for key in ('name', 'base_url', 'model', 'dimension', 'protocol')}
            values = self._normalize(row['kind'], **fields, api_key=changes.get('api_key', ''),
                                     previous=row['api_key_encrypted'])
            if all(row[key] == value for key, value in values.items()):
                self.store.db.execute('UPDATE model_profiles SET enabled=? WHERE id=?', (enabled, ident))
                return self._public(self.store.row(ident))
            settings = json.loads(row['settings'])
            if any(values[key] != row[key] for key in ('base_url', 'model', 'dimension')):
                settings.pop('legacy_identity', None)
                settings.pop('local_fallback', None)
            self.store.db.execute('UPDATE model_profiles SET latest=false WHERE id=?', (ident,))
            return self._public(self.store.insert(row | values | {
                'id': str(uuid4()), 'revision': row['revision'] + 1,
                'enabled': enabled, 'settings': settings,
            }))

    def delete(self, ident):
        with self._use_lock, self.repository._transaction():
            row = self.store.row(ident)
            if row['builtin']:
                raise ModelConflict('本地内置模型不能删除')
            self.store.delete(row['family_id'], self._in_use)

    def project(self, project_id, *, dimension=None):
        self.repository.get_project(project_id)
        bindings = self.store.bindings(project_id)
        selection = {kind: self._summary(self.store.row(bindings[kind]['model_id']))
                     if kind in bindings else None for kind in KINDS}
        pending = bindings.get('embedding', {}).get('pending_model_id')
        options = {kind: [] for kind in KINDS}
        for row in self.store.list():
            compatible = (row['kind'] != 'embedding' or row['builtin']
                          or (dimension is not None and row['dimension'] == dimension))
            if row['enabled'] and compatible:
                options[row['kind']].append(self._summary(row))
        return {'bindings': selection, 'options': options,
                'pending_embedding': self._summary(self.store.row(pending)) if pending else None}

    def bind(self, project_id, kind, ident, *, dimension=None, pending_embedding=True):
        if kind not in KINDS or (ident is None and kind != 'llm'):
            raise ValueError('该能力需要选择一个模型配置')
        with self.repository._transaction():
            self.repository.get_project(project_id)
            if ident:
                row = self.store.row(ident, lock=True)
                if row['kind'] != kind:
                    raise ValueError('配置不适用于所选模型类型')
                current = self.store.binding(project_id, kind)
                if not (current and current['model_id'] == ident) and (not row['enabled'] or not row['latest']):
                    raise ModelConflict('该配置已停用或已被新版本替代')
                if kind == 'embedding' and not row['builtin'] and row['dimension'] != dimension:
                    raise ValueError('向量模型维度与现有索引不兼容')
            self.store.select(project_id, kind, ident, pending=kind == 'embedding' and pending_embedding)

    def promote_embedding(self, project_id, candidate_id):
        self.store.promote_embedding(project_id, candidate_id)
