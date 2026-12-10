"""Transactional batch control and fenced document leases."""
# 批次状态和文档租约持久化在同一存储层，文档完成写入前再次核对租约归属。
from contextlib import contextmanager
import hashlib
import json
import os
from uuid import uuid4

_CLAIMABLE = """((status IN ('pending','interrupted') AND (lease_until IS NULL OR lease_until<=clock_timestamp()))
                  OR (status='retry_wait' AND next_retry_at<=clock_timestamp()))"""
ITEM_FAILURE_FIELDS = ('error_code', 'error_message', 'public_error', 'failed_chunk_ordinal', 'next_retry_at')
_RESULT_REFERENCE_FIELDS = ('result_attempt', 'result_document_id', 'result_run_id')
_RESULT_DOCUMENT = "COALESCE(NULLIF(result#>>'{document,id}',''),NULLIF(result->>'document_id',''))"
_RESULT_RUN = "COALESCE(NULLIF(result->>'run_id',''),NULLIF(result#>>'{document,metadata,run_id}',''))"


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),allow_nan=False)


def _row(row):
    if row is None:
        return None
    value = dict(row)
    for name in _RESULT_REFERENCE_FIELDS:
        value.pop(name, None)
    for name in ('settings_json', 'options_json', 'result', 'metadata'):
        if isinstance(value.get(name), str):
            value[name] = json.loads(value[name])
    if 'settings_json' in value:
        value['settings'] = value['settings_json']
    if 'options_json' in value:
        value['options'] = value['options_json']
    if value.get('content') is not None:
        value['content'] = bytes(value['content'])
    return value


# 一个批次记录某个项目的一组导入文档及控制状态。每个文件有独立的处理任务和尝试历史。
# HTTP 接口按项目、批次和文档查询这些记录，后台通过有期限的租约取得某次处理的写入资格。
class IngestBatchStore:
    def __init__(self, repository):
        self.repo = repository
        self.db = repository._db

    def llm_concurrency_settings(self):
        with self.repo._lock:
            row = self.db.execute('SELECT value FROM service_settings WHERE key=?',
                                  ('ingest_llm_concurrency',)).fetchone()
        return json.loads(row['value']) if row else None

    def save_llm_concurrency_settings(self, shared_limit):
        with self.repo._transaction():
            self.db.execute('''INSERT INTO service_settings(key,value) VALUES (?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value''',
                ('ingest_llm_concurrency', _json({'shared_limit': shared_limit})))

    # 建批次时把配置序列化并计算指纹，保存用户启动处理时采用的参数。
    # 后台可从持久化批次读取设置，即使接手工作的是另一进程，仍能使用本批配置。
    def create_batch(self, project_id, settings, created_by=None):
        settings = settings.model_dump() if hasattr(settings, 'model_dump') else dict(settings)
        encoded = _json(settings)
        batch_id = uuid4().hex
        with self.repo._transaction():
            self.db.execute('''INSERT INTO ingest_batches
                (id,project_id,settings_json,settings_fingerprint,requested_concurrency,created_by)
                VALUES (?,?,?::jsonb,?,?,?)''', (batch_id, project_id, encoded,
                hashlib.sha256(encoded.encode()).hexdigest(), str(settings.get('requested_concurrency', 'auto')), created_by))
        return self.get_batch(project_id, batch_id)

    def get_batch(self, project_id, batch_id):
        with self.repo._transaction():
            return self._read_batch(project_id, batch_id)

    def _read_batch(self, project_id, batch_id):
        batch = _row(self.db.execute('SELECT * FROM ingest_batches WHERE project_id=? AND id=?',
                                     (project_id, batch_id)).fetchone())
        if batch is None:
            return None
        self._add_batch_totals([batch])
        return batch

    def require_batch(self, project_id, batch_id):
        with self.repo._lock:
            row = self.db.execute('SELECT 1 FROM ingest_batches WHERE project_id=? AND id=?',
                                  (project_id, batch_id)).fetchone()
        if row is None:
            raise KeyError(batch_id)

    def _add_batch_totals(self, batches):
        by_id = {batch['id']: batch for batch in batches}
        for batch in batches:
            batch.update(total=0, total_bytes=0, counts=dict.fromkeys(
                ('pending', 'running', 'retry_wait', 'succeeded', 'failed', 'cancelled', 'interrupted'), 0))
        for row in self.db.execute('''SELECT batch_id,status,COUNT(*) AS count,COALESCE(SUM(size_bytes),0) AS total_bytes
            FROM ingest_batch_items WHERE batch_id=ANY(?::text[]) GROUP BY batch_id,status''', (list(by_id),)):
            batch = by_id[row['batch_id']]
            batch['counts'][row['status']] = row['count']
            batch['total'] += row['count']
            batch['total_bytes'] += row['total_bytes']

    def discovery_confirmation_sources(self, project_id, batch_id):
        """Read successful item receipts and their frozen document identities."""
        with self.repo._lock:
            return [dict(row) for row in self.db.execute(f'''
                SELECT DISTINCT r.document_id,r.document_version_id,r.id AS run_id
                FROM ingest_batch_items i JOIN ingest_runs r ON r.project_id=i.project_id
                  AND r.id=COALESCE(i.result_run_id,{_RESULT_RUN})
                  AND r.document_id=COALESCE(i.result_document_id,{_RESULT_DOCUMENT},i.document_id)
                JOIN record_versions v ON v.project_id=r.project_id AND v.id=r.document_id
                  AND v.version_id=r.document_version_id AND v.read_kind='document'
                  AND v.payload::jsonb#>>'{{metadata,batch_item_id}}'=i.id
                  AND v.payload::jsonb#>>'{{metadata,batch_id}}'=i.batch_id
                WHERE i.project_id=? AND i.batch_id=? AND i.status='succeeded'
                ORDER BY r.document_id,r.id
            ''', (project_id,batch_id)).fetchall()]

    def discovery_bound_relation_replays(self, project_id, run_ids, batch_ids):
        """Find pending edges whose two endpoints now have active formal IDs."""
        if not run_ids or not batch_ids:
            return []
        with self.repo._lock:
            return self.db.execute(f"""
                WITH scoped_runs AS MATERIALIZED (
                    SELECT DISTINCT run.project_id, run.id, run.document_id, run.document_version_id, item.batch_id
                    FROM ingest_batch_items item
                    JOIN ingest_runs run ON run.project_id=item.project_id
                     AND run.id=COALESCE(item.result_run_id,{_RESULT_RUN})
                     AND run.document_id=COALESCE(item.result_document_id,{_RESULT_DOCUMENT},item.document_id)
                    WHERE item.project_id=? AND item.batch_id=ANY(?::text[]) AND item.status='succeeded'
                      AND run.id=ANY(?::text[])
                )
                SELECT run.id AS run_id, run.batch_id,
                       md5(string_agg(jsonb_build_array(edge.id, edge.decision_version,
                           subject.decision_version, object.decision_version,
                           left_fact.version_id, right_fact.version_id)::text, ',' ORDER BY edge.id)) AS digest
                FROM scoped_runs run
                JOIN assertions edge ON edge.project_id=run.project_id AND edge.document_id=run.document_id
                 AND edge.document_version_id=run.document_version_id AND edge.kind='relation' AND edge.status='pending'
                JOIN assertions subject ON subject.project_id=edge.project_id
                 AND subject.id=edge.payload::jsonb->>'subject_id'
                 AND subject.document_version_id=edge.document_version_id AND subject.kind='entity' AND subject.status='accepted'
                JOIN assertions object ON object.project_id=edge.project_id
                 AND object.id=edge.payload::jsonb->>'object_id'
                 AND object.document_version_id=edge.document_version_id AND object.kind='entity' AND object.status='accepted'
                JOIN record_versions left_fact ON left_fact.project_id=edge.project_id
                 AND left_fact.id=subject.canonical_record_id AND left_fact.superseded_at IS NULL
                 AND left_fact.read_kind='entity'
                 AND left_fact.payload::jsonb#>>'{{metadata,_deleted}}' IS DISTINCT FROM 'true'
                JOIN record_versions right_fact ON right_fact.project_id=edge.project_id
                 AND right_fact.id=object.canonical_record_id AND right_fact.superseded_at IS NULL
                 AND right_fact.read_kind='entity'
                 AND right_fact.payload::jsonb#>>'{{metadata,_deleted}}' IS DISTINCT FROM 'true'
                WHERE subject.canonical_record_id<>object.canonical_record_id
                GROUP BY run.id, run.batch_id
                ORDER BY count(*) DESC, run.id
            """, (project_id, batch_ids, run_ids)).fetchall()

    def list_batches(self, project_id, limit=50, offset=0):
        limit, offset = self._page(limit, offset)
        with self.repo._transaction():
            total = self.db.execute('SELECT COUNT(*) FROM ingest_batches WHERE project_id=?', (project_id,)).fetchone()[0]
            batches = [_row(row) for row in self.db.execute(
                'SELECT * FROM ingest_batches WHERE project_id=? ORDER BY created_at DESC,id LIMIT ? OFFSET ?',
                (project_id, limit, offset))]
            if batches:
                self._add_batch_totals(batches)
        return {'items': batches, 'total': total, 'limit': limit, 'offset': offset}

    @staticmethod
    def _page(limit, offset):
        if int(limit) < 1 or int(offset) < 0:
            raise ValueError('invalid pagination')
        return min(int(limit),1000), int(offset)

    # 上传文件可直接带内容或引用已保存的源文件。按项目确认目标批次并锁住批次行，
    # 让同时上传的请求串行检查草稿状态及文件数量、总大小限额。
    def add_item(self, project_id, batch_id, filename, content, content_hash, idempotency_key, max_items, max_bytes, options=None, accounted_size=None, upload_object_id=None):
        content = bytes(content) if content is not None else None
        if content is None and upload_object_id is None:
            raise ValueError('Upload content or object reference required')
        size=(len(content) if content is not None else 0) if accounted_size is None else int(accounted_size)
        if size<0:raise ValueError('invalid accounted size')
        options = dict(options or {})
        with self.repo._transaction():
            # 引用已有文件时与源对象垃圾回收使用同一事务锁，避免建立引用的同时文件被回收。
            # 核对原文件的内容摘要，并在调用方未指定计费大小时采用存储对象大小。
            if upload_object_id is not None:
                self.db.execute('SELECT pg_advisory_xact_lock(hashtextextended(?,0))', ('source-object-gc',))
                obj = self.db.execute('SELECT sha256,size_bytes FROM source_objects WHERE id=?', (upload_object_id,)).fetchone()
                if obj is None or obj['sha256'] != content_hash:
                    raise ValueError('Upload object does not match content checksum')
                if accounted_size is None:
                    size = obj['size_bytes']
            batch = self.db.execute('SELECT status FROM ingest_batches WHERE project_id=? AND id=? FOR UPDATE', (project_id,batch_id)).fetchone()
            if batch is None:
                raise KeyError(batch_id)
            old = self.db.execute('SELECT * FROM ingest_batch_items WHERE batch_id=? AND idempotency_key=?', (batch_id,idempotency_key)).fetchone()
            # 幂等键标识同一次文件提交。重试时名称、内容摘要、内容和选项都匹配才返回已有任务。
            # 因而第一次响应丢失后可以安全重发。改动后的文件需要自己的提交键。
            if old:
                same_content = (bytes(old['content']) == content if old['content'] is not None and content is not None
                    else old['upload_object_id'] == upload_object_id if old['upload_object_id'] and upload_object_id
                    else hashlib.sha256(content).hexdigest() == old['file_sha256'] if content is not None
                    else hashlib.sha256(bytes(old['content'])).hexdigest() == content_hash
                        or options.get('metadata',{}).get('package_sha256') == content_hash)
                if old['file_sha256'] != content_hash or old['original_name'] != filename or not same_content or _json(_row(old)['options']) != _json(options):
                    raise ValueError('idempotency key conflicts with existing file')
                return self._items_with_results([old])[0]
            if batch['status'] != 'draft':
                raise ValueError('batch accepts files only while draft')
            totals = self.db.execute('SELECT COUNT(*),COALESCE(SUM(size_bytes),0) FROM ingest_batch_items WHERE batch_id=?', (batch_id,)).fetchone()
            if totals[0] >= max_items or totals[1]+size > max_bytes:
                raise ValueError('batch item or byte limit exceeded')
            return _row(self.db.execute('''INSERT INTO ingest_batch_items
                (id,batch_id,project_id,document_id,original_name,content,size_bytes,file_sha256,idempotency_key,options_json,upload_object_id)
                VALUES (?,?,?,?,?,?,?,?,?,?::jsonb,?) RETURNING *''', (uuid4().hex,batch_id,project_id,uuid4().hex,filename,content,size,content_hash,idempotency_key,_json(options),upload_object_id)).fetchone())

    def set_source(self, project_id, batch_id, item_id, version_id):
        with self.repo._transaction():
            self.db.execute('UPDATE ingest_batch_items SET source_version_id=? WHERE id=? AND batch_id=? AND project_id=?',(version_id,item_id,batch_id,project_id))

    def set_prepared_result(self, project_id, batch_id, item_id, version_id, result_json):
        with self.repo._transaction():
            self.db.execute('''UPDATE ingest_batch_items SET source_version_id=?,prepared_result=?::jsonb
                WHERE id=? AND batch_id=? AND project_id=?''', (version_id,result_json,item_id,batch_id,project_id))

    @contextmanager
    def document_reprocessing_guard(self, project_id, document_id):
        """Serialize new generations and retries of the same project document."""
        with self.repo._transaction():
            self.db.execute('SELECT pg_advisory_xact_lock(hashtextextended(?,0))',
                ('document-reprocess:'+project_id+':'+document_id,))
            yield

    @contextmanager
    def bulk_reprocessing_guard(self, receipt_id):
        with self.repo.unit_of_work():
            self.db.execute('SELECT pg_advisory_xact_lock(hashtextextended(?,0))', (receipt_id,))
            yield

    def bulk_reprocessing_inputs(self, project_id, document_ids):
        """Read selected registration metadata under the bulk transaction."""
        # Lock in the same order as batch retry, then read only registration data.
        lock_names = ['document-reprocess:'+project_id+':'+document_id for document_id in document_ids]
        self.db.execute('''SELECT pg_advisory_xact_lock(hashtextextended(name,0))
            FROM unnest(?::text[]) AS locks(name) ORDER BY name COLLATE "C"''', (lock_names,))
        rows = self.db.execute('''WITH inputs AS (
            SELECT r.project_id,r.id,r.version_id,body.metadata,body.valid_from,body.valid_until
            FROM record_versions r CROSS JOIN LATERAL jsonb_to_record(r.payload::jsonb)
                AS body(metadata jsonb,valid_from text,valid_until text)
            WHERE r.project_id=? AND r.id=ANY(?::text[])
              AND r.superseded_at IS NULL AND r.read_kind='document' AND NOT r.read_quarantined
        )
        SELECT d.id,d.version_id,d.metadata,d.valid_from,d.valid_until,
               src.id AS source_version_id,src.original_name,
               latest.document_generation AS latest_generation,latest.settings_json,latest.options_json,
               (EXISTS (SELECT 1 FROM ingest_batch_items active WHERE active.project_id=d.project_id
                 AND active.document_id=d.id AND active.status IN ('pending','running','retry_wait','interrupted'))
                OR (d.metadata->>'status'='processing' AND NOT EXISTS (
                    SELECT 1 FROM ingest_batch_items receipt WHERE receipt.project_id=d.project_id
                    AND receipt.document_id=d.id AND receipt.id=d.metadata->>'batch_item_id'))
                OR EXISTS (SELECT 1 FROM artifacts job WHERE job.project_id=d.project_id AND job.kind='job'
                    AND job.id=d.metadata->>'durable_task_id'
                    AND job.payload::jsonb->>'status' IN ('queued','running'))) AS active
        FROM inputs d LEFT JOIN source_document_versions src ON src.project_id=d.project_id
          AND src.document_id=d.id AND src.id=d.metadata->>'source_document_version_id'
        LEFT JOIN LATERAL (
            SELECT i.document_generation,i.options_json,b.settings_json FROM ingest_batch_items i
            JOIN ingest_batches b ON b.id=i.batch_id AND b.project_id=i.project_id
            WHERE i.project_id=d.project_id AND i.document_id=d.id
            ORDER BY i.document_generation DESC,i.created_at DESC,i.id DESC LIMIT 1
        ) latest ON TRUE''', (project_id, document_ids)).fetchall()
        return {row['id']: _row(row) for row in rows}

    def add_existing_sources(self, project_id, batch_id, inputs, idempotency_key):
        """Register a locked selection in one insert without reading source bytes."""
        batch = self.db.execute('SELECT status FROM ingest_batches WHERE project_id=? AND id=? FOR UPDATE',
                                (project_id, batch_id)).fetchone()
        if batch is None or batch['status'] != 'draft':
            raise ValueError('batch accepts files only while draft')
        rows = [{**entry, 'id': uuid4().hex} for entry in inputs]
        inserted = self.db.execute('''INSERT INTO ingest_batch_items
            (id,batch_id,project_id,document_id,source_document_id,source_version_id,
             document_generation,original_name,size_bytes,file_sha256,idempotency_key,options_json,upload_object_id)
            SELECT input.id,?,source.project_id,source.document_id,source.document_id,source.id,
                   input.generation,source.original_name,object.size_bytes,object.sha256,
                   'bulk-document-reprocess:' || ? || ':' || input.id,input.options,source.source_object_id
            FROM jsonb_to_recordset(?::jsonb) AS input(id text, document_id text,
                source_version_id text, generation integer, options jsonb)
            JOIN source_document_versions source ON source.project_id=?
                AND source.document_id=input.document_id AND source.id=input.source_version_id
            JOIN source_objects object ON object.id=source.source_object_id RETURNING id''',
            (batch_id, idempotency_key, _json(rows), project_id)).fetchall()
        if len(inserted) != len(rows):
            raise ValueError('部分原件已失效，请刷新资料库后重试')

    def reprocessing_operation(self, project_id, document_id, key):
        with self.repo._transaction():
            row = self.db.execute('''SELECT * FROM ingest_batch_items
                WHERE project_id=? AND document_id=? AND idempotency_key=?''',
                (project_id, document_id, 'document-reprocess:'+key)).fetchone()
            if row is None:
                return None
            item = self._items_with_results([row])[0]
            return {'batch': self.get_batch(project_id, item['batch_id']), 'item': item}

    def latest_document_settings(self, project_id, document_id):
        with self.repo._transaction():
            row = self.db.execute('''SELECT b.settings_json,i.options_json FROM ingest_batch_items i
                JOIN ingest_batches b ON b.id=i.batch_id AND b.project_id=i.project_id
                WHERE i.project_id=? AND i.document_id=?
                ORDER BY i.document_generation DESC,i.created_at DESC,i.id DESC LIMIT 1''',
                (project_id, document_id)).fetchone()
            if row is None:
                return {}
            row = _row(row)
            return {**row['settings'], **row['options']}

    def latest_document_status(self, project_id, document_id):
        with self.repo._lock:
            row = self.db.execute('''SELECT status,stage,created_at,updated_at,public_error
                FROM ingest_batch_items WHERE project_id=? AND document_id=?
                ORDER BY document_generation DESC,created_at DESC,id DESC LIMIT 1''',
                (project_id,document_id)).fetchone()
        return dict(row) if row else None

    def active_document_item(self, project_id, document_id):
        with self.repo._transaction():
            rows = self.db.execute('''SELECT * FROM ingest_batch_items
                WHERE project_id=? AND document_id=?
                AND status IN ('pending','running','retry_wait','interrupted')
                ORDER BY document_generation DESC,created_at DESC LIMIT 1''',
                (project_id, document_id)).fetchall()
            return next(iter(self._items_with_results(rows)), None)

    def document_item(self, project_id, document_id, item_id):
        with self.repo._transaction():
            rows = self.db.execute('''SELECT * FROM ingest_batch_items
                WHERE project_id=? AND document_id=? AND id=?''',
                (project_id, document_id, item_id)).fetchall()
            return next(iter(self._items_with_results(rows)), None)

    # 重新处理为已有文档登记新的任务代次，并指向同项目、同文档已经保存的源文件版本。
    # 按文档加锁后核对活动任务并分配新代次，避免两个操作为同一文档并行建立互相竞争的任务。
    def add_existing_source(self, project_id, batch_id, document_id, source_version_id,
                            idempotency_key, options=None, generation_floor=0):
        """Bind a new item to owned immutable source bytes, never a previous checkpoint."""
        with self.document_reprocessing_guard(project_id, document_id):
            batch = self.db.execute('''SELECT * FROM ingest_batches WHERE project_id=? AND id=?
                FOR UPDATE''', (project_id, batch_id)).fetchone()
            if batch is None:
                raise KeyError(batch_id)
            if batch['status'] != 'draft':
                raise ValueError('batch accepts files only while draft')
            source = self.db.execute('''SELECT v.*,o.sha256,o.size_bytes FROM source_document_versions v
                JOIN source_objects o ON o.id=v.source_object_id
                WHERE v.project_id=? AND v.document_id=? AND v.id=?''',
                (project_id, document_id, source_version_id)).fetchone()
            if source is None:
                raise KeyError('Source version not found')
            if self.active_document_item(project_id, document_id):
                raise ValueError('document already has an active processing item')
            maximum = self.db.execute('''SELECT COALESCE(MAX(document_generation),0)
                FROM ingest_batch_items WHERE project_id=? AND document_id=?''',
                (project_id, document_id)).fetchone()[0]
            generation = max(int(maximum), int(generation_floor)) + 1
            return _row(self.db.execute('''INSERT INTO ingest_batch_items
                (id,batch_id,project_id,document_id,source_document_id,source_version_id,
                 document_generation,original_name,size_bytes,file_sha256,idempotency_key,options_json,upload_object_id)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?::jsonb,?) RETURNING *''',
                (uuid4().hex,batch_id,project_id,document_id,document_id,source_version_id,
                 generation,source['original_name'],source['size_bytes'],source['sha256'],
                 'document-reprocess:'+idempotency_key,_json(options or {}),source['source_object_id'])).fetchone())

    def _items_with_results(self, rows):
        rows = list(rows)
        references = {row['id']: row['result_attempt'] for row in rows
                      if row['result_attempt'] is not None}
        results = {}
        if references:
            saved = self.db.execute('''SELECT a.item_id,a.result
                FROM unnest(?::text[],?::integer[]) AS ref(item_id,attempt)
                JOIN ingest_item_attempts a USING (item_id,attempt)''',
                (list(references), list(references.values()))).fetchall()
            results = {row['item_id']: row['result'] for row in saved}
        return [_row({**dict(row), 'result': results[row['id']]}) if row['id'] in references
                else _row(row) for row in rows]

    def list_items(self, project_id, batch_id, limit=50, offset=0, status=None, *,
                   item_id=None, include_batch=False, summary_only=False):
        limit,offset = self._page(limit,offset)
        with self.repo.read_snapshot():
            if include_batch:
                batch = self._read_batch(project_id, batch_id)
                if batch is None:
                    raise KeyError(batch_id)
            else:
                self.require_batch(project_id, batch_id)
            where='project_id=? AND batch_id=?'; values=[project_id,batch_id]
            if item_id:
                where+=' AND id=?';values.append(item_id)
            if status:
                where+=' AND status=?';values.append(status)
            if include_batch and not item_id and not status:
                total = batch['total']
            else:
                total = self.db.execute('SELECT COUNT(*) FROM ingest_batch_items WHERE '+where, values).fetchone()[0]
            if summary_only:
                # Older results may link to documents and discovery runs only inside the result JSON.
                columns = f"""id,batch_id,project_id,original_name,source_version_id,status,stage,progress,
                    auto_retry_count,next_retry_at,error_code,public_error,failed_chunk_ordinal,
                    options_json->>'extraction_mode' AS extraction_mode,
                    options_json->>'extraction_context' AS extraction_context,
                    COALESCE(NULLIF(document_id,''),result_document_id,{_RESULT_DOCUMENT}) AS document_id,
                    COALESCE(result_run_id,{_RESULT_RUN}) AS run_id"""
            else:
                columns = '''id,batch_id,project_id,document_id,source_document_id,source_version_id,source_restart_of,document_generation,original_name,size_bytes,file_sha256,
                status,stage,progress,attempt,auto_retry_count,next_retry_at,error_code,error_message,public_error,
                failed_chunk_ordinal,result,result_attempt,options_json,created_at,updated_at,completed_at'''
            rows = self.db.execute('SELECT '+columns+' FROM ingest_batch_items WHERE '+where
                                   +' ORDER BY created_at,id LIMIT ? OFFSET ?', (*values,limit,offset))
            items = [_row(row) for row in rows] if summary_only else self._items_with_results(rows)
            page = {'items': items, 'total':total,'limit':limit,'offset':offset}
            if include_batch:
                page['batch'] = batch
            return page

    # 开始、恢复、暂停和取消都先锁批次再验证状态，避免控制请求与后台领取读取不同的批次状态。
    # 批次行、受影响的文档任务和尝试记录在同一事务中更新，进度界面可以用同一套状态解释当前结果。
    def transition(self, project_id, batch_id, action, *, server_concurrency_limit=None, pin_llm=None):
        targets = {'start':'running','resume':'running','pause':'paused','cancel':'cancelled'}
        if action not in targets:
            raise ValueError('unknown batch action')
        with self.repo._transaction():
            batch = self.db.execute('SELECT * FROM ingest_batches WHERE project_id=? AND id=? FOR UPDATE', (project_id,batch_id)).fetchone()
            if batch is None:
                raise KeyError(batch_id)
            allowed = {'start':('draft','running'), 'resume':('paused','running'), 'pause':('running','paused'), 'cancel':('draft','running','paused','cancelled')}
            if batch['status'] not in allowed[action]:
                raise ValueError('invalid batch transition')
            if action=='start' and batch['status']=='draft' and pin_llm:
                settings = _row(batch)['settings']
                mode = settings.get('extraction_mode', 'ontology')
                if mode!='documents' or self.db.execute("""
                    SELECT 1 FROM ingest_batch_items WHERE batch_id=?
                     AND options_json->>'extraction_mode'<>'documents' LIMIT 1
                """, (batch_id,)).fetchone():
                    pin_llm(settings.get('llm_profile_id'))
            effective = batch['effective_concurrency']
            if server_concurrency_limit is not None and action in ('start', 'resume'):
                requested = batch['requested_concurrency']
                effective = (server_concurrency_limit if requested == 'auto'
                             else min(int(requested), server_concurrency_limit))
            self.db.execute('''UPDATE ingest_batches SET status=?,effective_concurrency=?,updated_at=clock_timestamp(),
                            started_at=CASE WHEN ?='running' THEN COALESCE(started_at,clock_timestamp()) ELSE started_at END
                            WHERE id=?''', (targets[action], effective, targets[action], batch_id))
            # 暂停把正在处理的任务放回待处理并保留短期租约，以便在途调用收尾时保存阶段凭据。
            # 取消会清空受影响任务的租约，已拿到令牌的执行者随后无法通过提交校验。
            if action in ('pause','cancel'):
                self.db.execute('''UPDATE ingest_item_attempts SET status=?,completed_at=clock_timestamp()
                    WHERE status='running' AND item_id IN (SELECT id FROM ingest_batch_items WHERE batch_id=?)''', ('paused' if action=='pause' else 'cancelled',batch_id))
                self.db.execute('''UPDATE ingest_batch_items SET status=?,lease_owner=CASE WHEN ?='pause' THEN lease_owner ELSE NULL END,
                    lease_token=CASE WHEN ?='pause' THEN lease_token ELSE NULL END,
                    lease_until=CASE WHEN ?='pause' THEN lease_until ELSE NULL END,
                    updated_at=clock_timestamp() WHERE batch_id=? AND
                    (status='running' OR (?='cancel' AND status IN ('pending','retry_wait')))''', ('cancelled' if action=='cancel' else 'pending',action,action,action,batch_id,action))
        return self.get_batch(project_id,batch_id)

    # 领取任务先检查批次为运行中，再将已运行及仍持有效租约的待处理任务计入并发上限。
    # 优先尝试按创建顺序领取可处理行，跳过别的事务锁住的任务，等重试时间到后才领取等待重试项。
    # 更新尝试次数、任务状态、令牌和截止时间，并在同一事务中记录本次尝试，便于后续定位结果。
    def claim(self, batch_id, owner, lease_seconds):
        if not owner or lease_seconds <= 0:
            raise ValueError('lease owner and positive duration required')
        with self.repo._transaction():
            batch = self.db.execute('SELECT * FROM ingest_batches WHERE id=? FOR UPDATE', (batch_id,)).fetchone()
            if batch is None or batch['status'] != 'running':
                return None
            running = self.db.execute("SELECT COUNT(*) FROM ingest_batch_items WHERE batch_id=? AND (status='running' OR (status='pending' AND lease_until>clock_timestamp() AND lease_owner IS NOT NULL))", (batch_id,)).fetchone()[0]
            if running >= batch['effective_concurrency']:
                return None
            item = self.db.execute(f'''SELECT * FROM ingest_batch_items WHERE batch_id=? AND {_CLAIMABLE}
                ORDER BY created_at,id LIMIT 1 FOR UPDATE SKIP LOCKED''', (batch_id,)).fetchone()
            if item is None:
                return None
            token = uuid4().hex
            row = self.db.execute('''UPDATE ingest_batch_items SET status='running',attempt=attempt+1,
                lease_owner=?,lease_token=?,lease_until=clock_timestamp()+(? * interval '1 second'),
                updated_at=clock_timestamp() WHERE id=? RETURNING *''', (owner,token,lease_seconds,item['id'])).fetchone()
            self.db.execute('INSERT INTO ingest_item_attempts(id,item_id,attempt,lease_owner,lease_token) VALUES (?,?,?,?,?)', (uuid4().hex,row['id'],row['attempt'],owner,token))
            return self._items_with_results([row])[0]

    def running_batches(self, limit=1000, *, small_batch_max=8):
        """Return eligible batches in FIFO order, with a separate limit per size group."""
        limit, _ = self._page(limit, 0)
        with self.repo._transaction():
            rows = self.db.execute(f'''WITH eligible AS (
                    SELECT b.id,b.created_at,NOT EXISTS (
                        SELECT 1 FROM ingest_batch_items WHERE batch_id=b.id LIMIT 1 OFFSET ?
                    ) AS small
                    FROM ingest_batches b WHERE b.status='running'
                      AND EXISTS (SELECT 1 FROM ingest_batch_items WHERE batch_id=b.id AND {_CLAIMABLE})
                ), ranked AS (
                    SELECT id,small,created_at,row_number() OVER (PARTITION BY small ORDER BY created_at,id) AS position
                    FROM eligible
                )
                SELECT b.id,b.settings_json,r.small FROM ranked r JOIN ingest_batches b ON b.id=r.id
                WHERE r.position<=? ORDER BY r.created_at,r.id''', (small_batch_max, limit)).fetchall()
            return [_row(row) for row in rows]

    def update_progress(self, item_id, owner, token, **fields):
        allowed={'stage','progress','source_document_id','source_version_id'}
        if set(fields)-allowed:
            raise ValueError('unknown progress fields')
        with self.commit_guard(item_id,owner,token):
            sets=','.join(key+'=?' for key in fields)
            self.db.execute('UPDATE ingest_batch_items SET '+sets+',updated_at=clock_timestamp() WHERE id=?',(*fields.values(),item_id))

    def recent_outcomes(self, batch_id, limit=20):
        with self.repo._lock:
            rows=self.db.execute('''SELECT error_code FROM ingest_item_attempts WHERE item_id IN
                (SELECT id FROM ingest_batch_items WHERE batch_id=?) AND completed_at IS NOT NULL
                ORDER BY completed_at DESC LIMIT ?''',(batch_id,limit)).fetchall()
            return [row['error_code'] for row in rows]

    def pause_for_error(self, project_id, batch_id, code):
        with self.repo._transaction():
            batch=self.get_batch(project_id,batch_id)
            if batch and batch['status']=='running':
                self.transition(project_id,batch_id,'pause')
                self.db.execute('UPDATE ingest_batches SET paused_reason=? WHERE id=?',(code,batch_id))

    def set_concurrency(self, batch_id, effective):
        effective = int(effective)
        if effective < 1:
            raise ValueError('positive concurrency required')
        with self.repo._transaction():
            row = self.db.execute('UPDATE ingest_batches SET effective_concurrency=?,updated_at=clock_timestamp() WHERE id=? RETURNING *', (effective,batch_id)).fetchone()
            if row is None:
                raise KeyError(batch_id)
            return _row(row)

    def configure_concurrency(self, project_id, batch_id, requested, effective):
        with self.repo._transaction():
            batch = _row(self.db.execute('''SELECT status,settings_json FROM ingest_batches
                WHERE project_id=? AND id=? FOR UPDATE''', (project_id, batch_id)).fetchone())
            if batch is None:
                raise KeyError(batch_id)
            if batch['status'] not in ('draft', 'running', 'paused'):
                raise ValueError('仅可调整待处理、运行中或已暂停批次的并发上限')
            settings = _json({**batch['settings'], 'requested_concurrency': requested})
            fingerprint = hashlib.sha256(settings.encode()).hexdigest()
            self.db.execute('''UPDATE ingest_batches SET requested_concurrency=?,effective_concurrency=?,
                settings_json=?::jsonb,settings_fingerprint=?,updated_at=clock_timestamp()
                WHERE project_id=? AND id=?''', (str(requested), effective, settings, fingerprint, project_id, batch_id))
            return self._read_batch(project_id, batch_id)

    # 检查点保存可用于恢复的阶段产物。暂停后已发出的模型请求仍可能返回，租约尚有效时允许保存该产物。
    # 任务要写入正式知识时使用更严格的 commit_guard，同时要求批次与任务处于运行中。
    @contextmanager
    def checkpoint_guard(self, item_id, owner, token):
        """Paused in-flight calls may publish raw receipts, never formal knowledge."""
        with self.repo._transaction():
            row=self.db.execute('''SELECT i.id FROM ingest_batch_items i JOIN ingest_batches b ON b.id=i.batch_id
                WHERE i.id=? AND i.lease_owner=? AND i.lease_token=? AND i.lease_until>clock_timestamp()
                AND ((b.status='running' AND i.status='running') OR (b.status IN ('running','paused') AND i.status='pending'))
                FOR UPDATE OF b,i''',(item_id,owner,token)).fetchone()
            if row is None:raise ValueError('stale checkpoint lease')
            yield

    def release_paused(self, item_id, owner, token):
        with self.repo._transaction():
            self.db.execute('''UPDATE ingest_batch_items SET lease_owner=NULL,lease_token=NULL,lease_until=NULL
                WHERE id=? AND status='pending' AND lease_owner=? AND lease_token=?''',(item_id,owner,token))

    def interrupt_owner(self, owner):
        with self.repo._transaction():
            self.db.execute('''UPDATE ingest_item_attempts SET status='interrupted',completed_at=clock_timestamp()
                WHERE status='running' AND lease_owner=?''',(owner,))
            self.db.execute('''UPDATE ingest_batch_items SET status='interrupted',stage='interrupted',lease_owner=NULL,
                lease_token=NULL,lease_until=NULL WHERE status='running' AND lease_owner=?''',(owner,))

    # 按批次、任务的顺序锁定两行，然后校验执行者、当前尝试的令牌和到期时间。
    # 借用同一事务执行正式写入，结束前再检查仍在运行的任务是否过期，避免旧执行者提交落后的结果。
    @contextmanager
    def commit_guard(self, item_id, owner, token):
        with self.repo._transaction():
            batch = self.db.execute('''SELECT b.* FROM ingest_batches b JOIN ingest_batch_items i ON i.batch_id=b.id WHERE i.id=? FOR UPDATE OF b''', (item_id,)).fetchone()
            row = self.db.execute('SELECT * FROM ingest_batch_items WHERE id=? FOR UPDATE', (item_id,)).fetchone()
            valid = batch is not None and batch['status']=='running' and row is not None and self.lease_valid(item_id,owner,token)
            if not valid:
                raise ValueError('stale ingest lease')
            yield _row(row)
            # A long extraction/write may outlive its lease even while row locks
            # block another claimant. Roll the whole write back in that case.
            current = self.db.execute('SELECT status,lease_token FROM ingest_batch_items WHERE id=?', (item_id,)).fetchone()
            if current['status'] == 'running' and not self.lease_valid(item_id,owner,token):
                raise ValueError('ingest lease expired before commit')

    def lease_valid(self, item_id, owner, token):
        with self.repo._lock:
            return bool(self.db.execute('''SELECT 1 FROM ingest_batch_items i JOIN ingest_batches b ON b.id=i.batch_id
                WHERE i.id=? AND i.status='running' AND b.status='running' AND i.lease_owner=? AND i.lease_token=?
                AND i.lease_until>clock_timestamp()''', (item_id,owner,token)).fetchone())

    # 长时间处理期间用心跳延长当前租约。刷新失败返回 false，调用方可停止依赖已丢失的租约继续写入。
    def heartbeat(self, item_id, owner, token, lease_seconds):
        if lease_seconds <= 0:
            raise ValueError('positive lease duration required')
        try:
            with self.checkpoint_guard(item_id,owner,token):
                self.db.execute("UPDATE ingest_batch_items SET lease_until=clock_timestamp()+(? * interval '1 second'),updated_at=clock_timestamp() WHERE id=?", (lease_seconds,item_id))
            return True
        except ValueError:
            return False

    # 只有当前租约持有者能结束这次尝试。任务的结果、尝试记录和批次是否完成在同一事务更新。
    # 等待重试的任务仍属于未完成，只有没有待处理、运行中、等待重试或中断任务时才完成批次。
    def finish(self, item_id, owner, token, status, **fields):
        if status not in ('succeeded','failed','retry_wait','cancelled'):
            raise ValueError('invalid item finish status')
        allowed = {'stage','progress','error_code','error_message','public_error','failed_chunk_ordinal','auto_retry_count','next_retry_at','result','source_document_id','source_version_id'}
        if set(fields)-allowed:
            raise ValueError('unknown item fields')
        if status == 'succeeded':
            fields.update(dict.fromkeys(ITEM_FAILURE_FIELDS))
        try:
            with self.commit_guard(item_id,owner,token) as item:
                # 显式设为 0 时保留内联写入，兼容滚动发布期间的旧读取端。
                reference = (status == 'succeeded' and fields.get('result') is not None
                             and os.getenv('KG_INGEST_RESULT_REFERENCES', '1') == '1')
                attempt_result = fields.get('result') if status == 'succeeded' else {
                    'document_generation': item['document_generation'], 'source_version_id': item['source_version_id'],
                    'failure': {key: fields.get(key) for key in ('stage','error_code','error_message',
                        'failed_chunk_ordinal','auto_retry_count','next_retry_at')}}
                returning = (f'{_RESULT_DOCUMENT} AS document_id, {_RESULT_RUN} AS run_id'
                             if reference else '1')
                attempt = self.db.execute(f'''UPDATE ingest_item_attempts
                    SET status=?,error_code=?,error_message=?,result=?::jsonb,completed_at=clock_timestamp()
                    WHERE item_id=? AND attempt=? AND lease_token=? AND status='running'
                    RETURNING {returning}''', (status, fields.get('error_code'), fields.get('error_message'),
                    _json(attempt_result), item_id, item['attempt'], token)).fetchone()
                if attempt is None:
                    raise ValueError('stale ingest attempt')

                sets = ["status=?","lease_owner=NULL","lease_token=NULL","lease_until=NULL","updated_at=clock_timestamp()","completed_at=CASE WHEN ?='retry_wait' THEN NULL ELSE clock_timestamp() END"]
                args = [status,status]
                if 'result' in fields:
                    sets.extend(name+'=?' for name in _RESULT_REFERENCE_FIELDS)
                    args.extend((item['attempt'], attempt['document_id'], attempt['run_id'])
                                if reference else (None, None, None))
                for key,value in fields.items():
                    sets.append(key+'=?'+('::jsonb' if key=='result' else ''))
                    args.append((None if reference else _json(value)) if key=='result' else value)
                self.db.execute('UPDATE ingest_batch_items SET '+','.join(sets)+' WHERE id=?', (*args,item_id))
                self.db.execute('''UPDATE ingest_batches SET status='completed',completed_at=clock_timestamp(),updated_at=clock_timestamp()
                    WHERE id=? AND status='running' AND NOT EXISTS (SELECT 1 FROM ingest_batch_items WHERE batch_id=? AND status IN ('pending','running','retry_wait','interrupted'))''', (item['batch_id'],item['batch_id']))
            return True
        except ValueError:
            return False

    # 定期检查无人续期的运行任务，记录对应尝试租约过期，并把任务改为可重新领取的 interrupted。
    # 清除旧令牌后，迟到的前一个执行者也无法更新新尝试的进度或结果。
    def recover_expired(self):
        recovered = 0
        with self.repo._transaction():
            batches = [row[0] for row in self.db.execute("SELECT DISTINCT batch_id FROM ingest_batch_items WHERE status='running' AND lease_until<=clock_timestamp()")]
            for batch_id in batches:
                self.db.execute('SELECT id FROM ingest_batches WHERE id=? FOR UPDATE', (batch_id,)).fetchone()
                rows = self.db.execute("SELECT id,lease_token FROM ingest_batch_items WHERE batch_id=? AND status='running' AND lease_until<=clock_timestamp() FOR UPDATE SKIP LOCKED", (batch_id,)).fetchall()
                for row in rows:
                    self.db.execute("UPDATE ingest_item_attempts SET status='lease_expired',completed_at=clock_timestamp() WHERE item_id=? AND lease_token=?", (row['id'],row['lease_token']))
                    self.db.execute("UPDATE ingest_batch_items SET status='interrupted',stage='interrupted',lease_owner=NULL,lease_token=NULL,lease_until=NULL,updated_at=clock_timestamp() WHERE id=?", (row['id'],))
                    recovered += 1
        return recovered

    # 重试可针对批次或单个失败任务，支持恢复检查点、处理失败分块和重新处理整个文档。
    # 先确认任务代次仍是最新。整文档重跑会推进代次、清除旧处理结果，避免复用旧阶段产物。
    def retry(self, project_id, batch_id, item_id=None, mode='resume_checkpoint'):
        if mode not in ('resume_checkpoint','retry_failed_chunks','restart_document'):
            raise ValueError('invalid retry mode')
        with self.repo._transaction():
            batch = self.db.execute('SELECT * FROM ingest_batches WHERE project_id=? AND id=? FOR UPDATE', (project_id,batch_id)).fetchone()
            if batch is None:
                raise KeyError(batch_id)
            query = "SELECT * FROM ingest_batch_items WHERE batch_id=? AND status IN ('failed','cancelled','interrupted','retry_wait')"
            args = [batch_id]
            if item_id is not None:
                query += ' AND id=?'
                args.append(item_id)
            rows = self.db.execute(query+' FOR UPDATE',args).fetchall()
            if item_id is not None and not rows:
                existing=self.db.execute('SELECT status,attempt,retry_mode FROM ingest_batch_items WHERE id=? AND batch_id=? FOR UPDATE',(item_id,batch_id)).fetchone()
                if (existing and existing['retry_mode']==mode and
                        ((existing['status']=='pending' and existing['attempt']>0) or
                         (existing['status']=='running' and existing['attempt']>1))):
                    return self.get_batch(project_id,batch_id)
                raise ValueError('item is not retryable')
            for row in sorted(rows, key=lambda row: row['document_id']):
                with self.document_reprocessing_guard(project_id, row['document_id']):
                    latest = self.db.execute('''SELECT MAX(document_generation) FROM ingest_batch_items
                        WHERE project_id=? AND document_id=?''', (project_id,row['document_id'])).fetchone()[0]
                    if latest is not None and latest > row['document_generation']:
                        raise ValueError('此处理任务已被更新的处理取代，请查看最新批次')
                if mode=='restart_document':
                    self.db.execute('UPDATE ingest_batch_items SET document_generation=document_generation+1,source_restart_of=source_version_id,source_version_id=NULL,prepared_result=NULL WHERE id=?',(row['id'],))
                self.db.execute("UPDATE ingest_batch_items SET status='pending',retry_mode=?,stage='queued',progress=0,error_code=NULL,error_message=NULL,public_error=NULL,auto_retry_count=0,next_retry_at=NULL,completed_at=NULL,updated_at=clock_timestamp() WHERE id=?",(mode,row['id']))
            if rows:
                self.db.execute("UPDATE ingest_batches SET status='running',completed_at=NULL,updated_at=clock_timestamp() WHERE id=?",(batch_id,))
        return self.get_batch(project_id,batch_id)
