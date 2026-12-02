"""Manage the two document-processing provider settings stored in .env."""
# 管理文档处理用的模型提供方设置，更新配置时只处理该提供方负责的字段。
from dataclasses import dataclass
from io import StringIO
import os
from pathlib import Path
from shutil import copymode
from tempfile import NamedTemporaryFile
from threading import RLock

from dotenv import dotenv_values, set_key

from ..core.llm_config import validate_base_url


@dataclass(frozen=True)
class ProviderKeys:
    prefix: str
    local: str
    external: str
    url: str


PROVIDERS = {
    'embedding': ProviderKeys('KG_EMBEDDING_', 'local', 'openai', 'KG_EMBEDDING_BASE_URL'),
    'image-ocr': ProviderKeys('KG_IMAGE_OCR_', 'rapidocr', 'remote', 'KG_IMAGE_OCR_URL'),
}


def _dimension(value):
    try:
        result = int(value)
    except (ValueError, TypeError):
        return None
    return result if 0 < result <= 65_536 else None


class RuntimeModelConfig:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self._lock = RLock()

    def _read(self):
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return b''

    def _settings(self, data):
        saved = dotenv_values(stream=StringIO(data.decode('utf-8-sig')), interpolate=False)
        return {**os.environ, **{key: value for key, value in saved.items() if value}}

    def _public(self, kind, settings):
        keys = PROVIDERS[kind]
        url = (settings.get(keys.url) or '').strip()
        try:
            if url:
                validate_base_url(url)
        except ValueError:
            url = ''
        public = {
            'backend': 'external' if settings.get(keys.prefix + 'BACKEND') == keys.external else 'local',
            'url': url,
            'model': settings.get(keys.prefix + 'MODEL') or '',
            'dimension': _dimension(settings.get(keys.prefix + 'DIMENSION')) if kind == 'embedding' else None,
            'has_api_key': bool(settings.get(keys.prefix + 'API_KEY')),
        }
        if kind == 'image-ocr':
            public['protocol'] = settings.get(keys.prefix + 'PROTOCOL') or 'blocks'
        return public

    def read(self, kind):
        with self._lock:
            return self._public(kind, self._settings(self._read()))

    def save(self, kind, backend, url='', model='', dimension=None, api_key='', protocol=None):
        keys = PROVIDERS[kind]
        if protocol is not None and kind != 'image-ocr':
            raise ValueError('接口协议仅用于图片 OCR')
        changes = {keys.prefix + 'BACKEND': keys.local if backend == 'local' else keys.external}
        with self._lock:
            before = self._read()
            settings = self._settings(before)
            if backend == 'external':
                url, model, api_key = url.strip(), model.strip(), api_key.strip()
                valid_url = validate_base_url(url)
                if any(ord(char) < 32 or ord(char) == 127 for value in (model, api_key) for char in value):
                    raise ValueError('模型名和密钥不能包含控制字符')
                effective_key = api_key or settings.get(keys.prefix + 'API_KEY')
                if kind == 'embedding':
                    if not model or not effective_key or not dimension:
                        raise ValueError('外部向量接口需要模型名、向量维度和 API key')
                    fixed = settings.get('KG_MILVUS_DIM')
                    if fixed and _dimension(fixed) != dimension:
                        raise ValueError('向量维度与当前 KG_MILVUS_DIM 不一致')
                    changes[keys.prefix + 'DIMENSION'] = str(dimension)
                    if (valid_url, model, dimension) != (
                        (settings.get(keys.url) or '').rstrip('/'), settings.get(keys.prefix + 'MODEL'),
                        _dimension(settings.get(keys.prefix + 'DIMENSION')),
                    ):
                        changes[keys.prefix + 'LOCAL_FALLBACK'] = '0'
                elif protocol is not None:
                    changes[keys.prefix + 'PROTOCOL'] = protocol
                if kind == 'image-ocr' and (protocol or settings.get(keys.prefix + 'PROTOCOL')) == 'deepseek-chat' and not effective_key:
                    raise ValueError('DeepSeek-OCR 接口需要 API key')
                changes.update({keys.url: valid_url if kind == 'embedding' else url,
                                keys.prefix + 'MODEL': model})
                if api_key:
                    changes[keys.prefix + 'API_KEY'] = api_key
            self._replace(before, changes)
            return self._public(kind, {**settings, **changes})

    def _replace(self, before, changes):
        encoding = 'utf-8-sig' if before.startswith(b'\xef\xbb\xbf') else 'utf-8'
        with NamedTemporaryFile(dir=self.path.parent, prefix='.provider-settings-', delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(before)
        try:
            for key, value in changes.items():
                set_key(temporary, key, value, encoding=encoding)
            if self._read() != before:
                raise ValueError('.env 已被其他操作修改，请刷新后重试')
            if self.path.exists():
                copymode(self.path, temporary)
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)
