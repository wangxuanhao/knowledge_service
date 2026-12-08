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
LLM_LIMITS = ('context_window', 'max_input_tokens', 'max_output_tokens', 'extraction_concurrency')
LLM_CAPABILITIES = {'llm_capacity': True, 'llm_extraction_concurrency': True,
                    'llm_apply_to_projects': True, 'llm_auto_apply_configuration': True}


def _llm_settings(kind, stored, changes):
    if not changes:
        return stored
    if kind != 'llm':
        raise ValueError('上下文、生成额度和抽取并发只适用于 LLM')
    settings = {**stored, **changes}
    for key, minimum in (('context_window', 1024), ('max_input_tokens', 512), ('max_output_tokens', 128)):
        value = settings.get(key)
        if value is not None and (type(value) is not int or not minimum <= value <= 10_000_000):
            raise ValueError(f'{key} 必须是在允许范围内的整数')
    if settings.get('context_window') and (settings.get('max_output_tokens') or 0) >= settings['context_window']:
        raise ValueError('最大输出额度必须小于总上下文长度')
    concurrency = settings.get('extraction_concurrency')
    if concurrency is not None and (type(concurrency) is not int or concurrency < 1):
        raise ValueError('抽取并发上限必须是正整数')
    return {key: value for key, value in settings.items() if key not in LLM_LIMITS or value is not None}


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
        runtime = runtime_options()
        context = self.settings.get('context_window')
        if self.settings.get('max_output_tokens') is not None:
            runtime['max_tokens'] = self.settings['max_output_tokens']
        elif context is not None:
            runtime['max_tokens'] = min(runtime['max_tokens'], context // 4)
        return LLMConfig(profile_id=self.id, name=self.name, base_url=self.base_url,
                         model=self.model, api_key=self.api_key, expose_endpoint=False,
                         context_window=context, max_input_tokens=self.settings.get('max_input_tokens'),
                         extraction_concurrency=self.settings.get('extraction_concurrency'), **runtime)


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

    def _selection_summary(self, row):
        summary = self._summary(row)
        if row['kind'] == 'llm':
            settings = json.loads(row['settings'])
            summary.update({key: settings[key] for key in LLM_LIMITS if key in settings})
            summary['revision'] = row['revision']
        return summary

    def _public(self, row):
        return self._selection_summary(row) | {
            'base_url': row['base_url'], 'protocol': row['protocol'],
            'has_api_key': bool(row['api_key_encrypted']), 'enabled': row['enabled'],
            'builtin': row['builtin'], 'projects': self.store.references(row['family_id']),
        }

    def list(self):
        return {'items': [self._public(row) for row in self.store.list()],
                'capabilities': LLM_CAPABILITIES}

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
               ident=None, settings=None, **limits):
        if kind not in KINDS:
            raise ValueError('未知模型类型')
        ident = ident or str(uuid4())
        values = self._normalize(kind, name, base_url, model, api_key, dimension, protocol)
        settings = _llm_settings(kind, settings or {}, limits)
        with self.repository.unit_of_work():
            return self._public(self.store.insert({
                'id': ident, 'family_id': ident, 'revision': 1, 'kind': kind,
                'backend': 'api', 'enabled': True, 'settings': settings, **values,
            }))

    def update(self, ident, *, apply_to_projects=None, **changes):
        with self.repository.unit_of_work():
            row = self.store.row(ident, lock=True)
            if row['builtin'] or not row['latest']:
                raise ModelConflict('请选择当前可编辑的模型配置')
            enabled = changes.pop('enabled', row['enabled'])
            if apply_to_projects and (row['kind'] != 'llm' or not enabled):
                raise ValueError('只有已启用的大语言模型可以应用到项目')
            fields = {key: changes.get(key, row[key])
                      for key in ('name', 'base_url', 'model', 'dimension', 'protocol')}
            values = self._normalize(row['kind'], **fields, api_key=changes.get('api_key', ''),
                                     previous=row['api_key_encrypted'])
            changed_connection = any(values[key] != row[key] for key in
                                     ('base_url', 'model', 'protocol', 'api_key_encrypted'))
            auto_apply = (apply_to_projects is None and row['kind'] == 'llm' and enabled
                          and bool(changes) and not changed_connection)
            current_settings = json.loads(row['settings'])
            changed_model = any(values[key] != row[key] for key in ('base_url', 'model', 'dimension'))
            base_settings = ({key: value for key, value in current_settings.items() if key not in LLM_LIMITS}
                             if changed_model else current_settings)
            settings = _llm_settings(row['kind'], base_settings,
                                     {key: changes[key] for key in LLM_LIMITS if key in changes})
            if settings == current_settings and all(row[key] == value for key, value in values.items()):
                self.store.db.execute('UPDATE model_profiles SET enabled=? WHERE id=?', (enabled, ident))
                saved = self.store.row(ident)
            else:
                if changed_model:
                    settings = dict(settings)
                    settings.pop('legacy_identity', None)
                    settings.pop('local_fallback', None)
                self.store.db.execute('UPDATE model_profiles SET latest=false WHERE id=?', (ident,))
                saved = self.store.insert(row | values | {
                    'id': str(uuid4()), 'revision': row['revision'] + 1,
                    'enabled': enabled, 'settings': settings,
                })
            result = self._public(saved)
            if auto_apply or apply_to_projects:
                result['applied_projects'] = self.store.apply_llm_revision(saved['id'], same_connection=auto_apply)
            return result

    def delete(self, ident):
        with self._use_lock, self.repository.unit_of_work():
            row = self.store.row(ident)
            if row['builtin']:
                raise ModelConflict('本地内置模型不能删除')
            self.store.delete(row['family_id'], self._in_use)

    def project(self, project_id, *, dimension=None):
        self.repository.get_project(project_id)
        bindings = self.store.bindings(project_id)
        selection = {kind: self._selection_summary(self.store.row(bindings[kind]['model_id']))
                     if kind in bindings else None for kind in KINDS}
        pending = bindings.get('embedding', {}).get('pending_model_id')
        options = {kind: [] for kind in KINDS}
        for row in self.store.list():
            compatible = (row['kind'] != 'embedding' or row['builtin']
                          or (dimension is not None and row['dimension'] == dimension))
            if row['enabled'] and compatible:
                options[row['kind']].append(self._selection_summary(row))
        return {'bindings': selection, 'options': options,
                'capabilities': LLM_CAPABILITIES,
                'pending_embedding': self._summary(self.store.row(pending)) if pending else None}

    def bind(self, project_id, kind, ident, *, dimension=None, pending_embedding=True):
        if kind not in KINDS or (ident is None and kind != 'llm'):
            raise ValueError('该能力需要选择一个模型配置')
        with self.repository.unit_of_work():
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
