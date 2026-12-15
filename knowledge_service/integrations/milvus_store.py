"""The single shared native Milvus index, scoped by project and build version."""
# 共享集合的读写都以项目和索引代际隔离。版本化重建可以先写新代际，再切换可见范围。
from __future__ import annotations

import ast
import json
import logging
from collections.abc import Mapping
from threading import RLock
from time import monotonic, sleep

import numpy as np
from grpc import RpcError
from pymilvus import (CollectionSchema, DataType, FieldSchema,
                      Function, FunctionType, MilvusClient)
from pymilvus.exceptions import MilvusException
from pymilvus.milvus_client.index import IndexParams

from ..core.logging import project_operation
from ..domain.search_filter_catalog import FilterCatalog, INT64_MAX
from ..domain.search_projection import _validate_columns, projection_fingerprint
from .milvus_filters import compile_eligible_source_contexts, compile_scope
from .milvus_search_batch import search_milvus

LOG = logging.getLogger(__name__)
UPSERT_BATCH_ROWS = 256


def row_bytes(row):
    """Conservative scalar/vector payload estimate, including per-field overhead."""
    def size(value):
        if isinstance(value, str):
            return len(value.encode('utf-8')) + 16
        if isinstance(value, np.ndarray):
            return int(value.nbytes) + 32
        if isinstance(value, (list, tuple)):
            return 32 + sum(size(item) for item in value)
        return 16
    return 256 + sum(len(name.encode('utf-8')) + 64 + size(value)
                     for name, value in row.items())


def bounded_batches(rows, *, max_rows=UPSERT_BATCH_ROWS, max_bytes=24 * 1024 * 1024):
    """Bound every RPC by both row count and payload bytes."""
    batch, used = [], 0
    for row in rows:
        required = row_bytes(row)
        if required > max_bytes:
            raise ValueError('平铺投影单行超过 RPC 字节预算')
        if batch and (len(batch) >= max_rows or used + required > max_bytes):
            yield batch
            batch, used = [], 0
        batch.append(row)
        used += required
    if batch:
        yield batch


COLLECTION = 'knowledge_vectors'
_TYPES = {'varchar': DataType.VARCHAR, 'bool': DataType.BOOL,
          'int64': DataType.INT64, 'double': DataType.DOUBLE,
          'array_varchar': DataType.ARRAY, 'float_vector': DataType.FLOAT_VECTOR,
          'sparse_float_vector': DataType.SPARSE_FLOAT_VECTOR}


def _metadata_object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return {}
    return value if isinstance(value, dict) else {}


def _metadata_names(value):
    # SDK versions expose either protobuf repeated fields or list repr strings.
    if isinstance(value, str):
        try:
            value = ast.literal_eval(value)
        except (ValueError, SyntaxError):
            return []
    if isinstance(value, (str, bytes, Mapping, set, frozenset)):
        return []
    try:
        names = list(value)
    except TypeError:
        return []
    return names if all(isinstance(name, str) for name in names) else []


def _metadata_bool(value):
    return value is True or value == 1 or (isinstance(value, str) and value.lower() == 'true')


def _metadata_int(value, default=-1):
    try:
        return int(value)
    except (ValueError, TypeError):
        return default


class MilvusSchemaMismatch(RuntimeError):
    requires_rebuild = True


class MilvusIndexesPending(RuntimeError):
    def __init__(self, names):
        self.names = tuple(sorted(names))
        super().__init__('Milvus 索引尚未就绪: ' + ', '.join(self.names))


def _index_is_pending(name, definition):
    state = str((definition or {}).get('state', '')).lower()
    if state in {'finished', '3'}:
        return False
    if state in {'unissued', '1', 'inprogress', '2', 'retry', '5'}:
        return True
    if state in {'failed', '4'}:
        reason = definition.get('index_state_fail_reason') or definition.get('fail_reason')
        suffix = f'（{reason}）' if reason else ''
        raise RuntimeError(f'Milvus 索引构建失败: {name}{suffix}')
    raise RuntimeError(f'Milvus 索引状态无效: {name}（{state or "缺失"}）')


class VectorDimensionMismatch(MilvusSchemaMismatch):
    def __init__(self, collection, collection_dim, expected_dim, encoder_identity=''):
        self.collection = collection
        self.collection_dim = collection_dim
        self.expected_dim = expected_dim
        self.encoder_identity = encoder_identity
        super().__init__(f'Milvus {collection} 向量维度 {collection_dim} 与配置 {expected_dim} 不符；请统一模型配置')


class MilvusStore:
    def __init__(self, host='localhost', port='19530', dim=1024,
                 collection=COLLECTION, encoder_identity=''):
        if collection != COLLECTION:
            raise ValueError('本服务只使用 knowledge_vectors 共享集合')
        self.host, self.port, self.dim = host, port, dim
        self.collection_name = COLLECTION
        self.encoder_identity = encoder_identity
        self._client = None
        self._preparation_lock = RLock()
        self._schema_cache = None
        self._validated = {}
        self._loaded_at = 0
        self._community_vectors = None

    @staticmethod
    def _rpc(method, *args, **kwargs):
        return method(*args, timeout=20, **kwargs)

    def connect(self):
        with self._preparation_lock:
            self._schema_cache = None
            self._validated.clear()
            self._loaded_at = 0
            self._client = MilvusClient(uri=f'http://{self.host}:{self.port}')
        return self

    @property
    def available(self):
        return self._client is not None

    @property
    def community_vectors(self):
        from .community_vectors import CommunityVectors

        with self._preparation_lock:
            if self._community_vectors is None:
                self._community_vectors = CommunityVectors(self)
            return self._community_vectors

    def ping(self):
        if self._client is None:
            return False
        self._rpc(self._client.list_collections)
        return True

    def collection_dim(self):
        """Probe the existing schema only; health checks never prepare indexes."""
        if self._client is None:
            return None
        with self._preparation_lock:
            if not self._rpc(self._client.has_collection, COLLECTION):
                return None
            info = self._rpc(self._client.describe_collection, COLLECTION)
            field = next((item for item in info.get('fields', [])
                          if item.get('name') == 'embedding'), None)
            if field is None:
                return None
            params = field.get('params') or field.get('type_params') or {}
            dimension = params.get('dim')
            return int(dimension) if dimension is not None else None

    def close(self):
        with self._preparation_lock:
            if self._client is not None:
                try:
                    self._client.close()
                finally:
                    self._client = None
                    self._schema_cache = None
                    self._validated.clear()
                    self._loaded_at = 0

    def _scope(self, project_id, index_version):
        if not isinstance(project_id, str) or not project_id or len(project_id.encode('utf-8')) > 800:
            raise ValueError('无效的 project_id')
        if type(index_version) is not int or not 1 <= index_version <= INT64_MAX:
            raise ValueError('index_version 必须为正 INT64')
        return 'project_id == {project} and index_version == {index}', {'project': project_id, 'index': index_version}

    def _field_params(self, column):
        params = {'nullable': column.nullable}
        if column.name == 'vector_id':
            params['is_primary'] = True
        if column.name == 'project_id':
            params['is_partition_key'] = True
        if column.max_length is not None:
            params['max_length'] = column.max_length
        if column.max_capacity is not None:
            params.update(max_capacity=column.max_capacity, element_type=DataType.VARCHAR)
        if column.name == 'embedding':
            params['dim'] = self.dim
        if column.name == 'text':
            params.update(enable_analyzer=True, analyzer_params={'type': 'chinese'})
        return params

    def _indexes(self, columns):
        indexes = IndexParams()
        for column in columns:
            if column.name == 'embedding':
                indexes.add_index('embedding', index_name='dense', index_type='HNSW',
                                  metric_type='COSINE', M=16, efConstruction=256)
            elif column.name == 'sparse':
                indexes.add_index('sparse', index_name='bm25', index_type='SPARSE_INVERTED_INDEX', metric_type='BM25')
            elif column.index:
                indexes.add_index(column.name, index_name='filter_' + column.name, index_type='INVERTED')
        return indexes

    def _invalidate(self):
        self._schema_cache = None
        self._validated.clear()
        self._loaded_at = 0

    def _create_collection(self, *, catalog):
        columns = catalog.column_defs()
        fields = [FieldSchema(name=c.name, dtype=_TYPES[c.field_type], **self._field_params(c)) for c in columns]
        schema = CollectionSchema(fields, description='knowledge_service shared page search', enable_dynamic_field=False)
        schema.add_function(Function(name='text_bm25', function_type=FunctionType.BM25,
                                     input_field_names=['text'], output_field_names=['sparse']))
        self._rpc(self._client.create_collection, COLLECTION, schema=schema)
        indexes = self._indexes(columns)
        self._rpc(self._client.create_index, COLLECTION, indexes, sync=False)
        self._wait_for_indexes([item.index_name for item in indexes])
        self._rpc(self._client.load_collection, COLLECTION)
        self._invalidate()
        return self

    def _wait_for_indexes(self, names, *, timeout_seconds=180):
        """Bound the explicit build's readiness wait separately from submit RPC."""
        pending = set(names)
        deadline = monotonic() + timeout_seconds
        while pending:
            for name in tuple(pending):
                info = self._rpc(self._client.describe_index,
                                 collection_name=COLLECTION, index_name=name)
                if not _index_is_pending(name, info):
                    pending.remove(name)
            if pending:
                if monotonic() >= deadline:
                    raise MilvusIndexesPending(pending)
                sleep(min(.5, max(0, deadline - monotonic())))

    def _metadata(self):
        if self._client is None:
            raise RuntimeError('Milvus 未连接')
        now = monotonic()
        if self._schema_cache is None or now - self._schema_cache[0] >= 60:
            if not self._rpc(self._client.has_collection, COLLECTION):
                raise MilvusSchemaMismatch('Milvus 尚未向量化，请在项目页面显式向量化')
            info = self._rpc(self._client.describe_collection, COLLECTION) or {}
            names = self._rpc(self._client.list_indexes, collection_name=COLLECTION)
            indexes = {}
            for name in names:
                definition = self._rpc(self._client.describe_index, collection_name=COLLECTION, index_name=name)
                if isinstance(definition, Mapping):
                    indexes[name] = definition
            self._schema_cache = (now, info, indexes)
        return self._schema_cache[1:]

    def _schema_issues(self, catalog, info, indexes):
        columns = catalog.column_defs()
        fields = {f.get('name'): f for f in info.get('fields', [])}
        issues = []
        if _metadata_bool(info.get('enable_dynamic_field', False)):
            issues.append('dynamic fields are forbidden')
        if _metadata_bool(info.get('auto_id', False)):
            issues.append('auto_id is forbidden')
        unexpected = set(fields) - {column.name for column in columns}
        if unexpected:
            issues.append('unexpected columns: ' + ', '.join(sorted(map(str, unexpected))))
        if any(str(name).startswith('bf_') for name in fields):
            issues.append('legacy bf_ columns require explicit schema cleanup')
        for column in columns:
            actual = fields.get(column.name)
            if actual is None:
                issues.append('missing column ' + column.name)
                continue
            if _metadata_int(actual.get('type', actual.get('data_type'))) != int(_TYPES[column.field_type]):
                issues.append(column.name + ' dtype differs')
            if _metadata_bool(actual.get('nullable', False)) != column.nullable:
                issues.append(column.name + ' nullable differs')
            if _metadata_bool(actual.get('is_primary', False)) != (column.name == 'vector_id'):
                issues.append(column.name + ' primary differs')
            if _metadata_bool(actual.get('is_partition_key', False)) != (column.name == 'project_id'):
                issues.append(column.name + ' partition key differs')
            if _metadata_bool(actual.get('auto_id', False)):
                issues.append(column.name + ' auto_id is forbidden')
            params = _metadata_object(actual.get('params') or actual.get('type_params'))
            for name, required in (('max_length', column.max_length), ('max_capacity', column.max_capacity)):
                if required is not None and _metadata_int(params.get(name), 0) < required:
                    issues.append(column.name + ' capacity differs')
            if column.name == 'embedding' and _metadata_int(params.get('dim'), 0) != self.dim:
                raise VectorDimensionMismatch(COLLECTION, _metadata_int(params.get('dim'), 0), self.dim, self.encoder_identity)
            if column.field_type == 'array_varchar' and _metadata_int(actual.get('element_type', params.get('element_type'))) != int(DataType.VARCHAR):
                issues.append(column.name + ' array dtype differs')
            if column.name == 'text' and (not _metadata_bool(params.get('enable_analyzer'))
                    or _metadata_object(params.get('analyzer_params')) != {'type': 'chinese'}):
                issues.append('text analyzer differs')
            index = ('dense' if column.name == 'embedding' else 'bm25' if column.name == 'sparse'
                     else 'filter_' + column.name if column.index else None)
            if index is not None and index not in indexes:
                issues.append('missing index ' + index)
            elif index is not None:
                definition = indexes[index]
                expected_type = ('HNSW' if column.name == 'embedding' else
                                 'SPARSE_INVERTED_INDEX' if column.name == 'sparse' else 'INVERTED')
                if definition.get('field_name') != column.name:
                    issues.append(index + ' field differs')
                if str(definition.get('index_type', '')).upper() != expected_type:
                    issues.append(index + ' type differs')
        functions = info.get('functions') or []
        if (len(functions) != 1 or not any(f.get('name') == 'text_bm25'
                and _metadata_int(f.get('type', f.get('function_type'))) == int(FunctionType.BM25)
                and _metadata_names(f.get('input_field_names')) == ['text']
                and _metadata_names(f.get('output_field_names')) == ['sparse'] for f in functions)):
            issues.append('BM25 function differs')
        for name, metric in (('dense', 'COSINE'), ('bm25', 'BM25')):
            if name in indexes and str(indexes[name].get('metric_type', '')).upper() != metric:
                issues.append(name + ' metric differs')
        return issues

    @staticmethod
    def _pending_indexes(catalog, indexes):
        pending = []
        for column in catalog.column_defs():
            name = ('dense' if column.name == 'embedding' else 'bm25' if column.name == 'sparse'
                    else 'filter_' + column.name if column.index else None)
            if name in indexes and _index_is_pending(name, indexes[name]):
                pending.append(name)
        return pending

    def check_collection(self, *, catalog):
        return self._check_collection(catalog, require_ready=True)

    def check_writable(self, *, catalog):
        return self._check_collection(catalog, require_ready=False)

    def _check_collection(self, catalog, *, require_ready):
        if not isinstance(catalog, FilterCatalog):
            raise ValueError('需要项目冻结的筛选字段清单')
        cache_key = (catalog.fingerprint, require_ready)
        with self._preparation_lock:
            checked = self._validated.get(cache_key)
            if checked is not None and monotonic() - checked < 60:
                return self
            try:
                info, indexes = self._metadata()
                issues = self._schema_issues(catalog, info, indexes)
                if issues:
                    raise MilvusSchemaMismatch('共享集合与本项目字段不符: ' + ', '.join(issues))
                pending = self._pending_indexes(catalog, indexes)
                if pending and require_ready:
                    raise MilvusIndexesPending(pending)
            except Exception:
                self._invalidate()
                raise
            self._validated[cache_key] = monotonic()
        return self

    def _upgrade_context_columns(self,catalog,info,indexes):
        """Explicit builds may add exactly the six nullable v4 system fields.

        Existing rows, vectors, old generations and unrelated fields are never
        rewritten. An interrupted additive upgrade can resume from its subset.
        Ordinary reads and delivery use check_collection and cannot enter here.
        """
        names={'owner_id','support_context_id','support_context_version','window_index','window_start','window_end'}
        columns=catalog.column_defs();existing={field.get('name') for field in info.get('fields',[])}
        missing=[column for column in columns if column.name not in existing and column.name in names]
        if not missing:return False
        allowed={'missing column '+column.name for column in missing}
        allowed.update('missing index filter_'+column.name for column in columns if column.index)
        problems=[issue for issue in self._schema_issues(catalog,info,indexes) if issue not in allowed]
        if problems:raise MilvusSchemaMismatch('共享结构无法追加来源上下文字段：'+', '.join(problems))
        for column in missing:
            options={'nullable':True}
            if column.max_length:options['max_length']=column.max_length
            self._rpc(self._client.add_collection_field,collection_name=COLLECTION,
                field_name=column.name,data_type=_TYPES[column.field_type],**options)
            self._invalidate()
        return True

    def _materialize_context_columns(self,*,timeout_seconds=180):
        """Explicit schema upgrades must cover sealed rows before indexing them.

        Milvus 3.0 can leave added scalar indexes pending on old segments until
        a schema-version compaction. This preserves rows and all project scopes.
        """
        def behind(*,required=False):
            stats=self._rpc(self._client.get_collection_stats,COLLECTION)
            if not isinstance(stats,Mapping) or not {
                    'schema_version_consistent_segments','schema_version_total_segments'}<=stats.keys():
                if required:raise RuntimeError('旧分段结构升级进度缺失，不能确认升级完成')
                return False
            consistent=_metadata_int(stats['schema_version_consistent_segments'])
            total=_metadata_int(stats['schema_version_total_segments'])
            if consistent<0 or total<0 or consistent>total:raise RuntimeError('旧分段结构升级状态无效')
            return consistent<total
        if not behind():return False
        job=self._rpc(self._client.compact,collection_name=COLLECTION)
        deadline=monotonic()+timeout_seconds
        while True:
            state=str(self._rpc(self._client.get_compaction_state,job)).lower()
            if state in {'failed','timeout','timedout'}:raise RuntimeError('旧分段结构升级失败，请核对 Milvus 分段压缩状态后重试')
            if not behind(required=True):return True
            if monotonic()>=deadline:
                raise RuntimeError('旧分段结构尚未完成升级，请等待 Milvus 分段压缩后显式重试')
            sleep(min(.5,max(0,deadline-monotonic())))

    def ensure_collection(self, *, project_id, index_version, catalog):
        """Explicit builds prepare known system fields and their fixed indexes."""
        self._scope(project_id, index_version)
        catalog.column_defs()
        if self._client is None:
            raise RuntimeError('Milvus 未连接')
        with self._preparation_lock:
            if not self._rpc(self._client.has_collection, COLLECTION):
                return self._create_collection(catalog=catalog)
            info, indexes = self._metadata()
            upgraded=self._upgrade_context_columns(catalog,info,indexes)
            if upgraded:
                info,indexes=self._metadata()
            columns = catalog.column_defs()
            issues = self._schema_issues(catalog, info, indexes)
            missing_indexes = [c for c in columns if c.index
                               and 'filter_' + c.name not in indexes]
            allowed = {'missing index filter_' + c.name for c in missing_indexes}
            remaining = [issue for issue in issues if issue not in allowed]
            if remaining:
                raise MilvusSchemaMismatch(', '.join(remaining))
            pending = self._pending_indexes(catalog, indexes)
            if missing_indexes:
                params = self._indexes(missing_indexes)
                self._rpc(self._client.create_index, COLLECTION, params, sync=False)
                pending.extend(item.index_name for item in params)
            if upgraded or {'filter_owner_id','filter_support_context_id'}&set(pending):
                materialized=self._materialize_context_columns()
                if upgraded or materialized:
                    self._rpc(self._client.load_collection,COLLECTION,refresh=True)
                    self._invalidate()
            if pending and (upgraded or missing_indexes):
                self._wait_for_indexes(pending)
                self._invalidate()
            return self.check_writable(catalog=catalog)

    def upsert_rows(self, rows, *, project_id, index_version, catalog, flush=False):
        self._scope(project_id, index_version)
        expected = {c.name for c in catalog.column_defs()} - {'sparse'}
        prepared = []
        for incoming in rows:
            if set(incoming) != expected:
                raise ValueError('Milvus 只接受完整平铺投影')
            row = dict(incoming)
            if row['project_id'] != project_id or row['index_version'] != index_version:
                raise ValueError('平铺投影与项目构建范围不符')
            _validate_columns(row, catalog.column_defs())
            vector = np.asarray(row['embedding'], dtype='float32').reshape(-1)
            if vector.size != self.dim:
                raise VectorDimensionMismatch(COLLECTION, self.dim, vector.size, self.encoder_identity)
            if not np.isfinite(vector).all() or not np.linalg.norm(vector):
                raise ValueError('无效的投影向量')
            row['embedding'] = vector
            prepared.append(row)
        if not prepared:
            return 0
        self.check_writable(catalog=catalog)
        for batch in bounded_batches(prepared):
            try:
                self._rpc(self._client.upsert, COLLECTION, batch)
            except Exception as exc:
                exc.uncertain_write = True
                raise
        if flush:
            self._rpc(self._client.flush, COLLECTION)
        return len(prepared)

    def delete_records(self, record_ids, *, project_id, index_version, catalog):
        expression, params = self._scope(project_id, index_version)
        if record_ids is not None:
            values = list(record_ids)
            if not values:
                return 0
            if len(values) > 1000 or any(not isinstance(v, str) or not v for v in values):
                raise ValueError('删除记录 ID 必须为不超过 1000 项的字符串列表')
            expression += ' and record_id in {records}'
            params['records'] = values
        return self._delete_projection_rows(expression, params, catalog)

    def delete_vectors(self, vector_ids, *, project_id, index_version, catalog):
        expression, params = self._scope(project_id, index_version)
        if not vector_ids:
            return 0
        if len(vector_ids) > 1000 or any(not isinstance(value, str) or not value for value in vector_ids):
            raise ValueError('删除向量 ID 必须为不超过 1000 项的字符串列表')
        params['vectors'] = list(vector_ids)
        return self._delete_projection_rows(expression + ' and vector_id in {vectors}', params, catalog)

    def _delete_projection_rows(self, expression, params, catalog):
        self.check_writable(catalog=catalog)
        try:
            result = self._rpc(self._client.delete, COLLECTION, filter=expression, filter_params=params)
        except Exception as exc:
            exc.uncertain_write = True
            raise
        return int(result.get('delete_count', result.get('deleted_count', 0)))

    def cleanup_project(self, project_id):
        """Deleted-project cleanup intentionally removes all of its builds."""
        if not isinstance(project_id, str) or not project_id:
            raise ValueError('无效的项目 ID')
        deleted = 0
        if self._rpc(self._client.has_collection, COLLECTION):
            result = self._rpc(self._client.delete, COLLECTION,
                               filter='project_id == {project}', filter_params={'project': project_id})
            deleted = int(result.get('delete_count', result.get('deleted_count', 0)))
        return {'deleted': deleted + self.community_vectors.cleanup_project(project_id)}

    def delete_versions(self, project_id, versions):
        scopes = [self._scope(project_id, version) for version in sorted(set(versions))]
        if not scopes or not self._rpc(self._client.has_collection, COLLECTION):
            return 0
        deleted = 0
        for expression, params in scopes:
            result = self._rpc(self._client.delete, COLLECTION, filter=expression, filter_params=params)
            deleted += int(result.get('delete_count', result.get('deleted_count', 0)))
        return deleted

    def _query_pages(self, expression, params, output_fields):
        iterator = self._rpc(self._client.query_iterator, collection_name=COLLECTION,
                             filter=expression, expr_params=params,
                             output_fields=output_fields, batch_size=512,
                             consistency_level='Strong')
        try:
            while True:
                page = iterator.next()
                if not page:
                    return
                yield from page
        finally:
            iterator.close()

    def validate_projection(self, expected, *, project_id, index_version, catalog):
        """Compare authoritative PG receipts with every native row in this scope."""
        self._load_if_needed(catalog=catalog)
        expression, params = self._scope(project_id, index_version)
        fields = [c.name for c in catalog.column_defs() if c.name not in {'embedding', 'sparse'}]
        count, ok, page = 0, True, []
        expected_count = len(expected)
        vector_lookup=getattr(expected,'lookup_vectors',None)
        lookup = vector_lookup or getattr(expected, 'lookup', None)
        if lookup is None:
            lookup = lambda ids: {record_id: expected[record_id] for record_id in ids if record_id in expected}
        def compare(values):
            actual = {row['vector_id'] if vector_lookup else row['record_id']: {'version_id': row['version_id'],
                      'fingerprint': projection_fingerprint(row)} for row in values}
            return len(actual) == len(values) and actual == lookup(list(actual))
        for row in self._query_pages(expression, params, fields):
            count += 1
            page.append(row)
            if len(page) == 512:
                ok = compare(page) and ok
                page = []
        if page:
            ok = compare(page) and ok
        return {'ok': ok and count == expected_count, 'count': count,
                'expected_count': expected_count}

    def validate_projection_subset(self,expected,*,project_id,index_version,catalog):
        if len(expected)>512:raise ValueError('原生对账分页最多512个向量')
        self.check_collection(catalog=catalog)
        expression,params=self._scope(project_id,index_version)
        expression+=' and vector_id in {vectors}';params['vectors']=list(expected)
        fields=[column.name for column in catalog.column_defs() if column.name not in {'embedding','sparse'}]
        values=list(self._query_pages(expression,params,fields)) if expected else []
        actual={row['vector_id']:{'version_id':row['version_id'],'fingerprint':projection_fingerprint(row)} for row in values}
        return {'ok':len(values)==len(expected) and actual==expected,'count':len(values)}

    def projection_record_rows(self, record_ids, *, project_id, index_version, catalog):
        self.check_collection(catalog=catalog)
        expression, params = self._scope(project_id, index_version)
        expression += ' and record_id in {records}'
        params['records'] = list(record_ids)
        fields = [column.name for column in catalog.column_defs() if column.name not in {'embedding', 'sparse'}]
        fields_by_id = {}
        for row in self._query_pages(expression, params, fields):
            vector_id = row['vector_id']
            if vector_id in fields_by_id:
                raise RuntimeError('Milvus 对账发现重复的向量 ID')
            fields_by_id[vector_id] = {'record_id': row['record_id'], 'version_id': row['version_id'],
                                       'fingerprint': projection_fingerprint(row)}
        return fields_by_id

    def read_projection_embeddings(self, vector_ids, *, project_id, index_version, catalog):
        """Read the exact prior chunk rows within the current generation."""
        expression, params = self._scope(project_id, index_version)
        expression += " and kind == 'chunk' and vector_id in {vectors}"
        params['vectors'] = list(vector_ids)
        fields = ['vector_id', 'record_id', 'version_id', 'text', 'embedding']
        try:
            self.check_collection(catalog=catalog)
            candidates = list(self._query_pages(expression, params, fields))
        except (MilvusException, MilvusIndexesPending, RpcError):
            LOG.info('读取上一版本向量失败，本批按正文重新编码')
            return []
        result = []
        for row in candidates:
            try:
                vector = np.asarray(row['embedding'], dtype=np.float32)
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if vector.shape != (self.dim,) or not np.isfinite(vector).all() or not np.linalg.norm(vector):
                continue
            result.append({**row, 'embedding': vector.tolist()})
        return result

    def validate_projection_records(self, record_ids, expected, *, project_id, index_version, catalog):
        """Compare every row for the affected records, including rows expected to be absent."""
        actual = self.projection_record_rows(record_ids, project_id=project_id,
                                             index_version=index_version, catalog=catalog)
        content = {vector_id: {'version_id': row['version_id'], 'fingerprint': row['fingerprint']}
                   for vector_id, row in actual.items()}
        return {'ok': content == expected, 'count': len(actual),
                'expected_count': len(expected)}

    def validate_projection_count(self,expected_count,*,project_id,index_version,catalog):
        """Complete a paged audit without fetching the generation's payloads."""
        if type(expected_count) is not int or expected_count<0:raise ValueError('原生对账数量必须为非负整数')
        self.check_collection(catalog=catalog)
        expression,params=self._scope(project_id,index_version)
        result=self._rpc(self._client.query,COLLECTION,filter=expression,filter_params=params,
                         output_fields=['count(*)'],consistency_level='Strong')
        if len(result)!=1 or type(result[0].get('count(*)')) is not int:
            raise RuntimeError('原生索引数量对账返回格式不正确')
        count=result[0]['count(*)']
        return {'ok':count==expected_count,'count':count,'expected_count':expected_count}

    def _load_if_needed(self, *, catalog):
        with self._preparation_lock:
            try:
                self.check_collection(catalog=catalog)
                if monotonic() - self._loaded_at >= 60:
                    self._rpc(self._client.load_collection, COLLECTION)
                    self._loaded_at = monotonic()
            except Exception:
                self._invalidate()
                raise

    def _search_rpc(self, operation, **kwargs):
        try:
            return self._rpc(operation, **kwargs)
        except Exception:
            with self._preparation_lock:
                self._invalidate()
            raise

    def _query_vector(self, value):
        vector = np.asarray(value, dtype='float32').reshape(1, -1)
        if vector.shape[1] != self.dim or not np.isfinite(vector).all() or not np.linalg.norm(vector):
            raise ValueError('查询编码器向量维度或数值无效')
        return vector

    @project_operation(LOG, '执行 Milvus 检索')
    def search(self, project_id, query, *, retrieval_mode, query_vector=None,
               kinds=None, k=10, scope=None, index_version, catalog, platform_match=None,
               eligible_version_ids=None, lexical_outputs=None, eligible_source_contexts=None):
        self._scope(project_id, index_version)
        if retrieval_mode not in {'keyword', 'semantic', 'hybrid'}:
            raise ValueError('不支持的检索模式')
        if type(k) is not int or not 1 <= k <= 16384:
            raise ValueError('检索数量必须为 1 到 16384')
        context_expression, context_params = '', {}
        if eligible_source_contexts is not None:
            context_expression, context_params = compile_eligible_source_contexts(eligible_source_contexts)
            if not context_expression:
                return []
        if eligible_version_ids is not None:
            from ..domain.search_projection import SOURCE_CHUNK_VERSION_BATCH_SIZE
            cap = SOURCE_CHUNK_VERSION_BATCH_SIZE if kinds == ['chunk'] and lexical_outputs is not None else 1000
            if (not isinstance(eligible_version_ids, (list, tuple)) or len(eligible_version_ids) > cap
                    or any(not isinstance(value, str) or not value
                           or len(value.encode('utf-8')) > 800 for value in eligible_version_ids)):
                raise ValueError(f'PG 资格批次必须是不超过 {cap} 项的非空版本 ID 列表')
            if not eligible_version_ids:
                return []
        from ..domain.retrieval_policy import retrieval_policy
        policy = retrieval_policy(scope)
        scope = {key: value for key, value in (scope or {}).items() if key not in policy}
        if retrieval_mode == 'hybrid' and policy['hybrid_strategy'] == 'keyword_rerank':
            # Keep the lexical pool bounded and fetch only identity columns.
            lexical_fields = {'record_id', 'version_id', 'kind'}
            if eligible_source_contexts is not None:
                lexical_fields.update({'support_context_id', 'support_context_version'})
            # Directory batches can contain 5,000 qualified chunks. Grouping
            # by record_id bounds the lexical result to one row per version.
            # Keep every match eligible for the subsequent dense ranking.
            lexical_limit = max(1000, len(eligible_version_ids or ()))
            lexical = self.search(project_id, query, retrieval_mode='keyword', kinds=kinds,
                k=lexical_limit, scope=scope, index_version=index_version, catalog=catalog,
                platform_match=platform_match, eligible_version_ids=eligible_version_ids,
                eligible_source_contexts=eligible_source_contexts, lexical_outputs=lexical_fields)
            versions = list(dict.fromkeys(hit['version_id'] for hit in lexical if hit.get('version_id') and hit['score'] > 0))
            if not versions:
                return []
            if eligible_source_contexts is not None:
                # The dense leg can score another window of a lexical match,
                # but both channels must come from the same source context.
                matched_contexts = {(hit['version_id'], hit['support_context_id'], hit['support_context_version'])
                                    for hit in lexical}
                eligible_source_contexts = [context for context in eligible_source_contexts
                                            if tuple(context) in matched_contexts]
            ranked = self.search(project_id, query, retrieval_mode='semantic', query_vector=query_vector,
                kinds=kinds, k=k, scope={**scope, **policy}, index_version=index_version,
                catalog=catalog, platform_match=platform_match, eligible_version_ids=versions,
                eligible_source_contexts=eligible_source_contexts, lexical_outputs=lexical_outputs)
            return [{**hit,'match_channels':['keyword','semantic']} for hit in ranked]
        if retrieval_mode == 'hybrid':
            # Milvus rejects radius range-search combined with group_by. Keep
            # grouped top-k, filter dense scores, then fuse the two rankings.
            rankings = [self.search(project_id, query, retrieval_mode=mode,
                query_vector=query_vector if mode == 'semantic' else None,
                kinds=kinds, k=k, scope={**scope, **policy}, index_version=index_version,
                catalog=catalog, platform_match=platform_match, eligible_version_ids=eligible_version_ids,
                eligible_source_contexts=eligible_source_contexts, lexical_outputs=lexical_outputs)
                for mode in ('semantic','keyword')]
            scores = {}
            for ranking in rankings:
                for rank, hit in enumerate(ranking, 1):
                    key = (hit['record_id'], hit['version_id'])
                    if key not in scores:scores[key] = {**hit, 'score': 0.}
                    scores[key]['match_channels']=sorted(set(scores[key].get('match_channels') or [])|set(hit.get('match_channels') or []))
                    scores[key]['score'] += 1. / (60 + rank)
            return sorted(scores.values(), key=lambda hit:(-hit['score'],hit['record_id'],hit['version_id']))[:k]
        compiled = compile_scope(project_id, scope, catalog, kinds=kinds,
                                 platform_match=platform_match)
        expression = '(' + compiled.expr + ') and index_version == {index_version}'
        params = dict(compiled.filter_params, index_version=index_version)
        if eligible_version_ids is not None:
            expression += ' and version_id in {eligible_versions}'
            params['eligible_versions'] = list(dict.fromkeys(eligible_version_ids))
        if context_expression:
            expression += f' and ({context_expression})'
            params.update(context_params)
        self._load_if_needed(catalog=catalog)
        outputs = ['record_id','version_id','kind','type','text','owner_id',
                   'support_context_id','support_context_version','window_index','window_start','window_end']
        if lexical_outputs is not None:
            # Internal candidate pools may only need identity/score columns;
            # dropping text here avoids transferring and decoding chunk bodies
            # that the caller never reads.
            outputs = [name for name in outputs if name in lexical_outputs]
        dense = retrieval_mode == 'semantic'
        result = search_milvus(self, collection_name=COLLECTION,
                     data=self._query_vector(query_vector) if dense else [query],
                     anns_field='embedding' if dense else 'sparse', filter=expression,
                     filter_params=params, limit=k,
                     search_params={'metric_type': 'COSINE' if dense else 'BM25'},
                     output_fields=outputs,consistency_level='Strong',group_by_field='record_id',group_size=1)
        hits = self._hits(result)
        if retrieval_mode == 'semantic':
            hits = [hit for hit in hits if hit['score'] >= policy['min_semantic_score']]
        elif retrieval_mode == 'keyword':
            hits = [hit for hit in hits if hit['score'] > 0]
        return [{**hit,'match_channels':[retrieval_mode]} for hit in hits]

    @staticmethod
    def _hits(result):
        hits = []
        for batch in result:
            for hit in batch:
                entity = hit.get('entity') or {}
                row = {**{key: entity.get(key) for key in ('record_id','version_id','kind','type','text','owner_id',
                    'support_context_id','support_context_version','window_index','window_start','window_end')},
                       'score': float(hit.get('distance', 0.0))}
                vector_id = hit.get('id') or entity.get('vector_id')
                if isinstance(vector_id, str) and vector_id:
                    row['vector_id'] = vector_id
                hits.append(row)
        return hits
