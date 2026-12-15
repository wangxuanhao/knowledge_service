"""显式 embedding 后端；演示哈希被标记为非语义。"""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from collections import OrderedDict
from functools import lru_cache
import hashlib
import json
import logging
import os
import re
import threading
import time
from math import fsum, hypot, isfinite
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from ..core.net import external_client
from ..utils.diagnostics import redact


_scoped_remote_client = ContextVar('embedding_http_client', default=None)
LOG = logging.getLogger('knowledge_service.embedding')


@lru_cache(maxsize=1)
def _bge_m3_tokenizer():
    path = Path(__file__).resolve().parents[2] / 'data/model/embedding/bge-m3/tokenizer.json'
    if not path.is_file():
        return None
    try:
        from tokenizers import Tokenizer
        tokenizer = Tokenizer.from_file(str(path))
        tokenizer.no_truncation()
        tokenizer.no_padding()
        return tokenizer
    except Exception as exc:
        LOG.warning('无法加载 BGE-M3 tokenizer · 异常类型=%s', type(exc).__name__)
        return None


class EmbeddingDimensionConfigurationError(ValueError):
    """无法在 Milvus 初始化前得到一致、有效的 embedding 维度。"""


class EmbeddingDimensionMismatch(RuntimeError):
    """模型权重的实际输出维度与轻量配置声明不一致。"""


class _EmbeddingProviderUnavailable(RuntimeError):
    """A remote failure for which an explicitly enabled fallback can recover."""


class _EmbeddingInputRejected(RuntimeError):
    """The provider rejected this request without indicating an outage."""


def _validate_vectors(vectors, count, dimension):
    if len(vectors) != count:
        raise ValueError('embedding 返回的向量数量不正确')
    for vector in vectors:
        if not isinstance(vector, (list, tuple)):
            raise ValueError('embedding 返回了无效向量')
        if dimension is not None and len(vector) != dimension:
            raise EmbeddingDimensionMismatch(
                f'embedding 配置声明 {dimension} 维，实际向量 {len(vector)} 维；拒绝继续。')
        if any(type(value) not in (int, float) or not isfinite(value) for value in vector):
            raise ValueError('embedding 返回了无效向量')


def _positive_dimension(value):
    if isinstance(value, bool):
        return None
    try:
        dimension = int(value)
    except (TypeError, ValueError):
        return None
    return dimension if dimension > 0 else None


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None


def _dimension_from(config, keys):
    if not isinstance(config, dict):
        return None, None
    for key in keys:
        dimension = _positive_dimension(config.get(key))
        if dimension is not None:
            return dimension, key
    return None, None


def _local_model_dimension_info(path):
    """从 SentenceTransformer 的轻量配置推导最终输出维度及来源。

    根 ``config.json`` 只提供 transformer 的兜底维度。``modules.json`` 才描述
    SentenceTransformer 的实际流水线，因此按其顺序读取各模块 ``config.json``；
    后置 Pooling/Dense/输出投影声明的维度会覆盖前面的声明。

    为什么要提前知道：Milvus 的 collection 维度在**建表时固定**，必须和编码器一致；
    这里只读 KB 级 JSON，绝不为了建表加载数 GB 模型权重。
    """
    root = Path(path)
    dimension, key = _dimension_from(
        _read_json(root / 'config.json'),
        ('sentence_embedding_dimension', 'hidden_size', 'd_model'),
    )
    source = f'config.json:{key}' if key else 'unavailable'

    modules = _read_json(root / 'modules.json')
    if not isinstance(modules, list):
        return dimension, source

    for module in modules:
        if not isinstance(module, dict):
            continue
        relative = module.get('path')
        if not isinstance(relative, str):
            continue
        config_path = (root / relative / 'config.json').resolve()
        try:
            config_path.relative_to(root.resolve())
        except ValueError:
            continue
        module_dimension, module_key = _dimension_from(
            _read_json(config_path),
            ('output_dimension', 'out_features', 'word_embedding_dimension'),
        )
        if module_dimension is not None:
            dimension = module_dimension
            relative_config = (Path(relative) / 'config.json').as_posix()
            source = f'{relative_config}:{module_key}'
    return dimension, source


def _local_model_dimension(path):
    return _local_model_dimension_info(path)[0]


def encoder_dimension(encoder=None):
    """当前编码器产出的向量维度；无法在编码前确定时返回 None。

    这是"维度"的**唯一出处**：Milvus 建表、索引重建、错误提示都读它，
    别再在别处抄一个 1024。
    """
    return getattr(encoder if encoder is not None else configured_encoder(), 'dimension', None)


class HashingEncoder:
    identity = 'demo-character-bigrams-sha256-256-v1'
    semantic = False
    dimension = 256   # 与 encode() 里的 256 桶一致；Milvus 建表维度据此推导
    dimension_source = 'built-in demo encoder'

    def encode(self, texts):
        output = []
        for text in texts:
            vector = [0.] * 256
            text = text.lower().strip()
            for token in [text[i:i + 2] for i in range(max(1, len(text) - 1))]:
                vector[int.from_bytes(hashlib.sha256(token.encode()).digest()[:4], 'big') % 256] += 1
            output.append(vector)
        return output


class LocalEncoder:
    semantic = True

    def __init__(self, path, *, identity=None):
        self.path = str(Path(path).resolve())
        self.identity = identity or f'sentence-transformers:{self.path}:normalized-v1'
        self._model = None
        self.runtime_ready = False
        self._lock = threading.RLock()
        self._state_lock = threading.Lock()
        self._query_vectors = OrderedDict()
        self._warmup_thread = None
        self.initialization_state = 'cold'
        self.initialization_error = None
        self.dimension, self.dimension_source = _local_model_dimension_info(self.path)

    def __repr__(self):
        return f'LocalEncoder({self.path}, dim={self.dimension})'

    def start_warmup(self):
        """Start one preload without waiting for the model's long-held lock."""
        with self._state_lock:
            if self.runtime_ready or self.initialization_state in {'loading', 'failed'}:
                return self._warmup_thread
            self.initialization_state = 'loading'
            self._warmup_thread = threading.Thread(
                target=self._warmup, name='embedding-warmup', daemon=True)
            self._warmup_thread.start()
            return self._warmup_thread

    def _warmup(self):
        log = logging.getLogger('knowledge_service.embedding')
        started = time.perf_counter()
        log.info('本地语义模型开始预热，完成前语义与混合检索会明确提示准备状态。')
        try:
            self.encode(['语义检索初始化'])
        except Exception as exc:
            log.error('本地语义模型预热失败，耗时 %.2f s：%s',
                      time.perf_counter() - started, redact(exc))
        else:
            log.info('本地语义模型预热完成，耗时 %.2f s。', time.perf_counter() - started)

    def prepare_query(self):
        if self.runtime_ready:
            return
        # A previously loaded model can recover from a transient inference error
        # through the existing encode path, without reimporting/loading weights.
        if self._model is not None and self.initialization_state == 'failed':
            return
        self.start_warmup()
        if self.runtime_ready:
            return
        if self.initialization_state == 'failed':
            raise RuntimeError('本地语义模型初始化失败：' +
                               (self.initialization_error or '模型未就绪'))
        raise RuntimeError('本地语义模型正在初始化，请稍后重试；关键词检索仍可使用。')

    def encode(self, texts):
        if self._model is None:
            with self._state_lock:
                self.initialization_state = 'loading'
        with self._lock:
            try:
                output = self._encode_locked(texts)
            except Exception as exc:
                with self._state_lock:
                    self.runtime_ready = False
                    self.initialization_state = 'failed'
                    self.initialization_error = redact(exc)
                raise
            with self._state_lock:
                self.runtime_ready = bool(output) and self.dimension is not None
                self.initialization_state = 'ready' if self.runtime_ready else 'failed'
                self.initialization_error = None
            return output

    def encode_query(self, text):
        # Cache only the deterministic local model output. Never retain user
        # text, search scopes, results or a remote provider's fallback vector.
        key = (self.identity, self.dimension, hashlib.sha256(text.encode('utf-8')).digest())
        with self._state_lock:
            cached = self._query_vectors.get(key) if self.runtime_ready else None
            if cached is not None:
                self._query_vectors.move_to_end(key)
                return list(cached)
        vector = self.encode([text])[0]
        with self._state_lock:
            self._query_vectors[key] = tuple(vector)
            if len(self._query_vectors) > 128:
                self._query_vectors.popitem(last=False)
        return vector

    def _encode_locked(self, texts):
        if self._model is None:
            try:
                started = time.perf_counter()
                runtime = os.environ.get('KG_LOCAL_EMBEDDING_RUNTIME', 'auto').strip().lower()
                if runtime not in {'auto', 'onnx', 'sentence-transformers'}:
                    raise ValueError('KG_LOCAL_EMBEDDING_RUNTIME 必须是 auto、onnx 或 sentence-transformers')
                activation = Path(self.path) / 'onnx-runtime' / 'active.json'
                prepared = activation.exists() or activation.is_symlink()
                if runtime == 'onnx' and not prepared:
                    raise ValueError('ONNX 推理制品尚未准备，请先运行 scripts/prepare_embedding_runtime.py')
                if runtime == 'onnx' or runtime == 'auto' and prepared:
                    from .onnx_embeddings import OnnxSentenceEncoder as Model
                else:
                    from sentence_transformers import SentenceTransformer as Model
                log = logging.getLogger('knowledge_service.embedding')
                log.info('本地语义模型依赖导入完成，耗时 %.2f s，运行时 %s。',
                         time.perf_counter() - started, getattr(Model, '__name__', type(Model).__name__))
                started = time.perf_counter()
                self._model = Model(self.path, local_files_only=True)
                log.info('本地语义模型权重加载完成，耗时 %.2f s。', time.perf_counter() - started)
            except Exception as exc:
                raise RuntimeError(f'本地 embedding 模型不可用：{redact(exc)}') from exc
        reported = None
        get_dimension = getattr(self._model, 'get_sentence_embedding_dimension', None)
        if callable(get_dimension):
            reported = _positive_dimension(get_dimension())
        if self.dimension is not None and reported is not None and reported != self.dimension:
            raise EmbeddingDimensionMismatch(
                f'embedding 配置声明 {self.dimension} 维（{self.dimension_source}），'
                f'实际模型 {reported} 维；拒绝继续，以免写入错误维度的 Milvus collection。')
        batch_size=int(os.environ.get('KG_EMBEDDING_BATCH_SIZE','4'))
        if not 1<=batch_size<=64: raise ValueError('KG_EMBEDDING_BATCH_SIZE 必须在 1..64 之间')
        encoded = self._model.encode(
            texts, normalize_embeddings=True, batch_size=batch_size)
        output = encoded.tolist() if hasattr(encoded, 'tolist') else list(encoded)
        if self.dimension is not None:
            for vector in output:
                try:
                    actual = len(vector)
                except TypeError as exc:
                    raise RuntimeError('本地 embedding 模型返回了无效向量') from exc
                if actual != self.dimension:
                    raise EmbeddingDimensionMismatch(
                        f'embedding 配置声明 {self.dimension} 维（{self.dimension_source}），'
                        f'实际向量 {actual} 维；拒绝继续，以免写入错误维度的 Milvus collection。')
        return output


class RemoteEncoder:
    semantic = True
    _fallback_retry_seconds = 30
    _bge_m3_retry_min_bytes = 8000
    _bge_m3_fragment_bytes = 4096
    _bge_m3_retry_batch_bytes = 32768
    _bge_m3_max_tokens = 8192

    @property
    def request_item_limit(self):
        if urlsplit(self.url).hostname in {'api.siliconflow.cn', 'api.siliconflow.com'}:
            return 32
        return 64

    def __init__(self, *, profile=None, local_fallback=None, profile_usage=None):
        self._profile_usage = profile_usage
        if profile is not None:
            self.url = profile.base_url.rstrip('/')
            self.model = profile.model
            self.key = profile.api_key
            identity = hashlib.sha256(
                f'{profile.id}\0{self.url}\0{self.model}'.encode()).hexdigest()
            self.identity = (profile.settings or {}).get('legacy_identity') or 'embedding-api:' + identity
            self.dimension = _positive_dimension(profile.dimension)
            if self.dimension is None:
                raise EmbeddingDimensionConfigurationError('外部向量模型配置必须声明有效维度')
            self.dimension_source = 'model_profile'
            self.runtime_ready = False
            self._local_fallback = None
            if local_fallback is not None:
                self._set_local_fallback(local_fallback)
            self._retry_remote_at = 0.0
            return
        self.url = os.environ.get('KG_EMBEDDING_BASE_URL', '').rstrip('/')
        self.model = os.environ.get('KG_EMBEDDING_MODEL', '')
        self.key = os.environ.get('KG_EMBEDDING_API_KEY', '')
        self.identity = f'openai:{self.url}:{self.model}'
        self.runtime_ready = False
        # 远端模型的维度无法在建 Milvus collection 前探测，必须显式声明。
        declared = os.environ.get('KG_EMBEDDING_DIMENSION', '').strip()
        if declared:
            self.dimension = _positive_dimension(declared)
            if self.dimension is None:
                raise EmbeddingDimensionConfigurationError(
                    'KG_EMBEDDING_DIMENSION 必须是正整数。')
            self.dimension_source = 'KG_EMBEDDING_DIMENSION'
        else:
            self.dimension = None
            self.dimension_source = 'unavailable'
        self._local_fallback = None
        self._retry_remote_at = 0.0
        if os.environ.get('KG_EMBEDDING_LOCAL_FALLBACK', '').strip().lower() in {'1', 'true', 'yes', 'on'}:
            # Explicit opt-in asserts that the local model shares the remote vector space.
            self._set_local_fallback(_configured_local_encoder())

    def _set_local_fallback(self, local):
        if self.dimension is None or getattr(local, 'dimension', None) != self.dimension:
            raise EmbeddingDimensionConfigurationError(
                '启用本地 embedding 回退时，远程声明维度必须与本地模型维度一致。')
        self._local_fallback = local

    def using(self):
        return self._profile_usage() if self._profile_usage is not None else nullcontext()

    @contextmanager
    def reuse_http_client(self):
        """Reuse one transport across sequential requests in an index build."""
        active = _scoped_remote_client.get()
        if active is not None and active[0] is self:
            yield
            return
        with external_client(120, limits=httpx.Limits(keepalive_expiry=60)) as client:
            token = _scoped_remote_client.set((self, client))
            try:
                yield
            finally:
                _scoped_remote_client.reset(token)

    def encode(self, texts):
        try:
            with self.using():
                output = self._encode_with_fallback(texts)
        except Exception:
            self.runtime_ready = False
            raise
        self.runtime_ready = bool(output) and self.dimension is not None
        return output

    # 仅在允许回退的远程故障发生时使用本地编码器，返回前仍校验向量的数量和维度。
    def _encode_with_fallback(self, texts):
        local = self._local_fallback
        if local is None:
            return self._encode_remote(texts)
        remote_error = None
        if time.monotonic() >= self._retry_remote_at:
            try:
                return self._encode_remote(texts)
            except (_EmbeddingProviderUnavailable, _EmbeddingInputRejected, EmbeddingDimensionMismatch) as exc:
                # Only BGE-M3 has a request-specific recovery path for rejected
                # inputs. Other models must surface malformed requests.
                if isinstance(exc, _EmbeddingInputRejected) and self.model.casefold().rsplit('/', 1)[-1] != 'bge-m3':
                    raise
                remote_error = exc
                cause = exc.__cause__
                reason = (f'HTTP {cause.response.status_code}' if isinstance(cause, httpx.HTTPStatusError)
                          else type(cause or exc).__name__)
                logging.getLogger('knowledge_service.embedding').warning(
                    '远程 embedding 请求失败（%s），尝试本地模型。', reason)
        try:
            output = local.encode(texts)
            _validate_vectors(output, len(texts), self.dimension)
        except Exception as exc:
            self._retry_remote_at = 0.0
            if remote_error is None or isinstance(exc, EmbeddingDimensionMismatch):
                raise
            reason = redact(remote_error).splitlines()[0]
            raise RuntimeError(f'远程向量化失败（{reason}），本地向量化也失败（{redact(exc)}）') from exc
        if isinstance(remote_error, (_EmbeddingProviderUnavailable, EmbeddingDimensionMismatch)):
            self._retry_remote_at = time.monotonic() + self._fallback_retry_seconds
        return output

    def _encode_remote(self, texts):
        provider_limit = self.request_item_limit
        bge_m3 = self.model.casefold().rsplit('/', 1)[-1] == 'bge-m3'
        if provider_limit == 32 and bge_m3 and all(isinstance(text, str) for text in texts):
            groups = self._bge_m3_preflight(texts)
            if any(len(group) > 1 for group in groups):
                return self._encode_fragment_groups(groups, provider_limit)
        try:
            if provider_limit == 32 and len(texts) > provider_limit:
                vectors = []
                for start in range(0, len(texts), provider_limit):
                    vectors.extend(self._encode_request(texts[start:start + provider_limit]))
                return vectors
            return self._encode_request(texts)
        except RuntimeError as error:
            cause = error.__cause__
            if (not bge_m3
                    or not isinstance(cause, httpx.HTTPStatusError)
                    or cause.response.status_code != 400
                    or not all(isinstance(text, str) for text in texts)):
                raise
            groups = [self._bge_m3_fragments(text) for text in texts]
            if all(len(group) == 1 for group in groups):
                raise
        return self._encode_fragment_groups(groups, provider_limit)

    def _encode_fragment_groups(self, groups, item_limit):
        # Encode every part of an oversized input while preserving its original
        # vector slot, record identity, and full text in the index.
        vectors, batch, batch_bytes = [], [], 0
        for group in groups:
            for part in group:
                part_bytes = len(part.encode('utf-8'))
                if batch and (len(batch) >= item_limit or batch_bytes + part_bytes > self._bge_m3_retry_batch_bytes):
                    vectors.extend(self._encode_request(batch))
                    batch, batch_bytes = [], 0
                batch.append(part)
                batch_bytes += part_bytes
        if batch:
            vectors.extend(self._encode_request(batch))

        output, start = [], 0
        for group in groups:
            pieces = vectors[start:start + len(group)]
            start += len(group)
            if len(pieces) == 1:
                output.append(pieces[0])
                continue
            weights = [len(part) for part in group]
            combined = [fsum(value * weight for value, weight in zip(axis, weights)) for axis in zip(*pieces)]
            norm = hypot(*combined)
            if not isfinite(norm) or norm == 0:
                raise _EmbeddingInputRejected('长文本分段合并后没有得到有效 embedding')
            output.append([value / norm for value in combined])
        _validate_vectors(output, len(groups), self.dimension)
        return output

    def _bge_m3_preflight(self, texts):
        tokenizer = _bge_m3_tokenizer()
        if tokenizer is None:
            return [self._bge_m3_fragments(text) for text in texts]

        def split(text):
            parts = self._bge_m3_fragments(text)
            if len(parts) == 1:
                if len(text) < 2:
                    raise _EmbeddingInputRejected('单个文字无法在 BGE-M3 token 限制内编码')
                middle = len(text) // 2
                parts = [text[:middle], text[middle:]]
            return [fragment for part, tokens in zip(parts, tokenizer.encode_batch(parts))
                    for fragment in ([part] if len(tokens.ids) <= self._bge_m3_max_tokens else split(part))]

        return [[text] if len(tokens.ids) <= self._bge_m3_max_tokens else split(text)
                for text, tokens in zip(texts, tokenizer.encode_batch(texts))]

    def _log_bad_request(self, response, texts):
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        code = str(payload.get('code', '')) if isinstance(payload, dict) else ''
        request_id = response.headers.get('x-request-id') or response.headers.get('request-id', '')
        code = code if re.fullmatch(r'[A-Za-z0-9_.-]{1,40}', code) else '-'
        request_id = request_id if re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', request_id) else '-'
        counts, digests = [], []
        if all(isinstance(text, str) for text in texts):
            digests = [hashlib.sha256(text.encode()).hexdigest()[:12] for text in texts]
            tokenizer = _bge_m3_tokenizer() if self.model.casefold().rsplit('/', 1)[-1] == 'bge-m3' else None
            if tokenizer is not None:
                try:
                    counts = [len(tokens.ids) for tokens in tokenizer.encode_batch(texts)]
                except Exception:
                    pass
        LOG.warning('Embedding HTTP 400 · 模型=%s · 供应商错误码=%s · 请求ID=%s · 条目=%d · 单条token=%s · 文本摘要=%s',
                    self.model, code, request_id, len(texts), counts, digests)

    def _bge_m3_fragments(self, text):
        data = text.encode('utf-8')
        if len(data) <= self._bge_m3_retry_min_bytes or not text.strip():
            return [text]
        # The remote model can reject oversized token sequences. A conservative
        # byte budget keeps fragments small without requiring local model files.
        parts, start = [], 0
        while start < len(data):
            end = min(start + self._bge_m3_fragment_bytes, len(data))
            while end < len(data) and data[end] & 0xc0 == 0x80:
                end -= 1
            parts.append(data[start:end].decode('utf-8'))
            start = end
        return parts

    def _encode_request(self, texts):
        if not all([self.url, self.model, self.key]):
            raise RuntimeError('请配置向量模型的接口地址、模型名和 API key')
        try:
            active = _scoped_remote_client.get()
            session = nullcontext(active[1]) if active is not None and active[0] is self else external_client(120)
            with session as client:
                response = client.post(self.url + '/embeddings', headers={'Authorization': f'Bearer {self.key}'},
                                       json={'model': self.model, 'input': texts})
                response.raise_for_status()
                data = sorted(response.json()['data'], key=lambda row: row['index'])
                if any(type(row['index']) is not int or row['index'] != index
                       for index, row in enumerate(data)):
                    raise ValueError('embedding 提供商返回的向量索引不正确')
                output = [row['embedding'] for row in data]
                _validate_vectors(output, len(texts), self.dimension)
                return output
        except (httpx.HTTPError, ValueError, KeyError, TypeError, OverflowError) as exc:
            # 保留底层原因（经 redact 脱敏）：只报异常类型会让「模型名不存在」
            # 这类可自愈的配置错误看起来和网络故障一样，无法自查。
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            if status == 400:
                self._log_bad_request(exc.response, texts)
            unavailable = status is None or status in {401, 402, 403, 408, 429} or 500 <= status < 600
            error = (_EmbeddingProviderUnavailable if unavailable else
                     _EmbeddingInputRejected if status == 400 else RuntimeError)
            raise error(f'embedding 提供商不可用或返回无效响应：{redact(exc)}') from exc


def _configured_local_encoder():
    root = Path(__file__).resolve().parents[2] / 'data' / 'model'
    default = root / 'embedding' / 'bge-m3'
    if not default.is_dir():
        default = root
    return LocalEncoder(os.environ.get('KG_EMBEDDING_PATH', str(default)),
                        identity=os.environ.get('KG_EMBEDDING_IDENTITY') or None)


def configured_encoder(*, backend=None):
    backend = backend or os.environ.get('KG_EMBEDDING_BACKEND', 'local')
    if backend == 'local':
        return _configured_local_encoder()
    if backend == 'openai':
        return RemoteEncoder()
    if backend == 'demo':
        return HashingEncoder()
    raise ValueError('KG_EMBEDDING_BACKEND 必须是 local、openai 或 demo')
