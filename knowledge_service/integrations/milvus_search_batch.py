"""Group compatible Milvus queries without changing their result boundaries."""
from collections import Counter
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import logging
from threading import Event, Lock
from time import monotonic

import numpy as np


LOG = logging.getLogger(__name__)
_active_batch = ContextVar('milvus_search_batch', default=None)


@dataclass
class _PendingSearches:
    ready: Event = field(default_factory=Event)
    requests: list = field(default_factory=list)


class MilvusSearchBatch:
    def __init__(self, *, wait_seconds=.1, max_queries=16, read_wait_seconds=.006):
        self.wait_seconds = wait_seconds
        self.read_wait_seconds = read_wait_seconds
        self.max_queries = max_queries
        self._lock = Lock()
        self._pending = {}
        self.stats = Counter()

    @staticmethod
    def current():
        return _active_batch.get()

    @contextmanager
    def activate(self):
        token = _active_batch.set(self)
        try:
            yield
        finally:
            _active_batch.reset(token)

    def search(self, store, request):
        # Every option other than the input must match, including the index
        # generation, channel, authorization filters, and candidate limit.
        options = {key: value for key, value in request.items() if key != 'data'}
        key = ('search', store, json.dumps(options, sort_keys=True))
        return self._group(key, request['data'], self.wait_seconds,
                           lambda requests: self._flush(store, options, requests))

    def _group(self, key, value, timeout, flush):
        future = Future()
        with self._lock:
            group = self._pending.get(key)
            leader = group is None
            if leader:
                group = self._pending[key] = _PendingSearches()
            group.requests.append((value, future))
            if len(group.requests) == self.max_queries:
                del self._pending[key]
                group.ready.set()

        if leader:
            group.ready.wait(timeout)
            with self._lock:
                if self._pending.get(key) is group:
                    del self._pending[key]
            try:
                flush(group.requests)
            except BaseException as exc:
                for _, waiting in group.requests:
                    if not waiting.done():
                        waiting.set_exception(exc)
                raise
        return future.result()

    def read_rows(self, key, ids, load):
        """Share only concurrent reads. Never cache authority rows across calls."""
        def flush(requests):
            unique = list(dict.fromkeys(i for requested, _ in requests for i in requested))
            started = monotonic()
            rows = load(unique)
            with self._lock:
                self.stats.update(read_calls=1, read_requests=len(requests), read_ids=len(unique),
                                  read_ms=round((monotonic() - started) * 1000))
            for requested, waiting in requests:
                wanted = set(requested)
                waiting.set_result([row for row in rows if row['id'] in wanted])

        # A single qualified ID lookup accepts at most 5000 IDs.
        if len(ids) * self.max_queries > 5000:
            return load(ids)
        return self._group(('read', key), ids, self.read_wait_seconds, flush)

    def _flush(self, store, options, requests):
        def execute(data):
            started = monotonic()
            try:
                return store._search_rpc(store._client.search, **options, data=data)
            finally:
                with self._lock:
                    self.stats.update(search_calls=1, search_inputs=len(data),
                                      search_ms=round((monotonic() - started) * 1000))

        if len(requests) > 1:
            try:
                # Each search supplies one normalized float32 row or one text.
                # Reuse exact duplicates only within this single RPC.
                dense = options['anns_field'] == 'embedding'
                inputs, positions, seen = [], [], {}
                for data, _ in requests:
                    token = data.tobytes() if dense else data[0]
                    if token not in seen:
                        seen[token] = len(inputs)
                        inputs.append(data)
                    positions.append(seen[token])
                data = np.concatenate(inputs, axis=0) if dense else [item[0] for item in inputs]
                results = list(execute(data))
                if len(results) != len(inputs):
                    raise RuntimeError('Milvus returned a different number of query results')
            except Exception:
                LOG.debug('Milvus 批量检索失败，改为逐条重试 · 查询数=%d', len(requests))
            else:
                LOG.debug('Milvus 批量检索完成 · 通道=%s 查询数=%d', options['anns_field'], len(requests))
                for (_, future), position in zip(requests, positions):
                    future.set_result([results[position]])
                return

        for data, future in requests:
            try:
                future.set_result(execute(data))
            except Exception as exc:
                future.set_exception(exc)


def search_milvus(store, **request):
    batch = _active_batch.get()
    if batch is None:
        return store._search_rpc(store._client.search, **request)
    return batch.search(store, request)
