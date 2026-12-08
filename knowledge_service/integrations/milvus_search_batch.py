"""Group compatible Milvus queries without changing their result boundaries."""
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import logging
from threading import Event, Lock

import numpy as np


LOG = logging.getLogger(__name__)
_active_batch = ContextVar('milvus_search_batch', default=None)


@dataclass
class _PendingSearches:
    ready: Event = field(default_factory=Event)
    requests: list = field(default_factory=list)


class MilvusSearchBatch:
    def __init__(self, *, wait_seconds=.1, max_queries=16):
        self.wait_seconds = wait_seconds
        self.max_queries = max_queries
        self._lock = Lock()
        self._pending = {}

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
        key = (store, json.dumps(options, sort_keys=True))
        future = Future()
        with self._lock:
            group = self._pending.get(key)
            leader = group is None
            if leader:
                group = self._pending[key] = _PendingSearches()
            group.requests.append((request['data'], future))
            if len(group.requests) == self.max_queries:
                del self._pending[key]
                group.ready.set()

        if leader:
            group.ready.wait(self.wait_seconds)
            with self._lock:
                if self._pending.get(key) is group:
                    del self._pending[key]
            self._flush(store, options, group.requests)
        return future.result()

    @staticmethod
    def _flush(store, options, requests):
        def execute(data):
            return store._search_rpc(store._client.search, **options, data=data)

        if len(requests) > 1:
            try:
                inputs = [data for data, _ in requests]
                data = (np.concatenate(inputs, axis=0) if options['anns_field'] == 'embedding'
                        else [query for group in inputs for query in group])
                results = list(execute(data))
                if len(results) != len(requests):
                    raise RuntimeError('Milvus returned a different number of query results')
            except Exception:
                LOG.debug('Milvus 批量检索失败，改为逐条重试 · 查询数=%d', len(requests))
            else:
                LOG.debug('Milvus 批量检索完成 · 通道=%s 查询数=%d', options['anns_field'], len(requests))
                for (_, future), result in zip(requests, results):
                    future.set_result([result])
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
