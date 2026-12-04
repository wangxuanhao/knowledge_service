"""Disposable document-vector cache; it never publishes searchable records."""
# 缓存只复用相同输入的文档向量，正式索引仍由投影流程写入。
import hashlib
import logging
import os
from pathlib import Path
import threading
import time
from uuid import uuid4

import numpy as np

LOG = logging.getLogger(__name__)
_cleanup_lock = threading.Lock()
_cleanup_due = {}
_CLEANUP_INTERVAL = 300


class CachedDocumentEncoder:
    def __init__(self, encoder, root, *, max_bytes=512 * 1024 * 1024, ttl=7 * 86400):
        self.encoder, self.root = encoder, Path(root).absolute()
        self.max_bytes, self.ttl = max_bytes, ttl
        self.lock = threading.RLock()

    def __getattr__(self, name):
        return getattr(self.encoder, name)

    def _key(self, text):
        return hashlib.sha256((self.identity + '\0' + str(getattr(self.encoder, 'dimension', ''))
                              + '\0' + text).encode('utf-8')).hexdigest()

    def _valid(self, vector):
        value = np.asarray(vector, dtype='float32')
        dimension = getattr(self.encoder, 'dimension', None)
        if (value.ndim != 1 or not value.size or (dimension is not None and value.size != dimension)
                or not np.isfinite(value).all() or not np.linalg.norm(value)):
            raise RuntimeError('文档编码器返回无效向量')
        return value

    def _read(self, key):
        path = self.root / (key + '.npy')
        try:
            if time.time() - path.stat().st_mtime > self.ttl:
                return None
            return self._valid(np.load(path, allow_pickle=False))
        except (OSError, ValueError, RuntimeError, EOFError):
            return None

    def _save(self, key, vector):
        temporary = self.root / (key + '.' + uuid4().hex + '.tmp')
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            with temporary.open('wb') as stream:
                np.save(stream, vector, allow_pickle=False)
            os.replace(temporary, self.root / (key + '.npy'))
        except OSError:
            # Cache availability must not determine formal indexing success.
            LOG.warning('文档向量缓存暂不可写，正式索引继续使用本次编码结果')
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def _schedule_cleanup(self):
        with _cleanup_lock:
            if time.monotonic() < _cleanup_due.get(self.root, 0):
                return
            # Model-specific encoders may share this directory.
            _cleanup_due[self.root] = float('inf')
        try:
            threading.Thread(target=self._run_cleanup, name='document-vector-cache-cleanup', daemon=True).start()
        except RuntimeError:
            self._defer_cleanup()

    def _defer_cleanup(self):
        with _cleanup_lock:
            _cleanup_due[self.root] = time.monotonic() + _CLEANUP_INTERVAL

    def _run_cleanup(self):
        try:
            self._cleanup()
        finally:
            self._defer_cleanup()

    def _cleanup(self):
        files = []
        try:
            with os.scandir(self.root) as entries:
                for entry in entries:
                    if entry.name.endswith('.npy') and entry.is_file(follow_symlinks=False):
                        try:
                            current = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        files.append((current.st_mtime_ns, current.st_size, entry.path))
        except OSError:
            return

        total = sum(size for _, size, _ in files)
        expire_before = time.time_ns() - self.ttl * 1_000_000_000
        for modified, size, path in sorted(files):
            if modified >= expire_before and total <= self.max_bytes:
                break
            try:
                with self.lock:
                    current = os.stat(path, follow_symlinks=False)
                    if (current.st_mtime_ns, current.st_size) != (modified, size):
                        continue
                    os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError:
                continue
            total -= size

    def encode(self, texts):
        texts = list(texts)
        with self.lock:
            keys = [self._key(text) for text in texts]
            values = {key: self._read(key) for key in dict.fromkeys(keys)}
            missing = {key: text for key, text in zip(keys, texts) if values[key] is None}
            pairs = list(missing.items())
            batch_size = min(64, getattr(self.encoder, 'request_item_limit', 64))
            for start in range(0, len(pairs), batch_size):
                batch = pairs[start:start + batch_size]
                vectors = self.encoder.encode([text for _, text in batch])
                if len(vectors) != len(batch):
                    raise RuntimeError('文档编码器返回向量数量不符')
                checked = [self._valid(vector) for vector in vectors]
                for (key, _), vector in zip(batch, checked):
                    values[key] = vector
                    self._save(key, vector)
            result = [values[key].copy().tolist() for key in keys]
        self._schedule_cleanup()
        return result
