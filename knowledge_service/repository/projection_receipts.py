"""Bounded, generation-scoped PostgreSQL receipts for confirmed Milvus rows."""
# 确认写入 Milvus 的行按索引代际记账，完整性检查可以直接比较同一代际的回执。
from __future__ import annotations

from collections.abc import Mapping

from ..domain.search_projection import projection_fingerprint


class ReceiptManifest(Mapping):
    """A read-only receipt view; production validation reads bounded ID pages."""

    def __init__(self, receipts, project_id, index_version):
        self.receipts = receipts
        self.project_id, self.index_version = project_id, index_version

    def lookup(self, record_ids):
        return self.receipts.for_record_ids(self.project_id, self.index_version, record_ids)

    def lookup_vectors(self, vector_ids):
        return self.receipts.for_vector_ids(self.project_id,self.index_version,vector_ids)

    def __len__(self):
        return self.receipts.count(self.project_id, self.index_version)

    def __iter__(self):
        pages=self.receipts.pages if self.receipts.single_row_records(self.project_id,self.index_version) else self.receipts.vector_pages
        for page in pages(self.project_id, self.index_version):
            yield from page

    def __getitem__(self, record_id):
        values = self.lookup_vectors([record_id])
        if record_id not in values:values=self.lookup([record_id])
        if record_id not in values:
            raise KeyError(record_id)
        return values[record_id]


class ProjectionReceipts:
    def __init__(self, projections):
        self.projections = projections
        self.repository = projections.repository
        self._db = projections._db

    @staticmethod
    def _scope(project_id, index_version):
        if not isinstance(project_id, str) or not project_id:
            raise ValueError('receipt project is required')
        if type(index_version) is not int or not 1 <= index_version < 2**63:
            raise ValueError('receipt generation must be positive INT64')

    def _claimed_scope(self, claimed, cursor=None):
        from .projection_store import ProjectionLeaseLost
        if not self._db.in_transaction:
            raise RuntimeError('receipt writes require the claim transaction')
        cursor = self.projections._locked_claim(claimed) if cursor is None else cursor
        generation = (cursor.get('rebuild_state') or {}).get('index_version')
        if (claimed.target != 'milvus' or generation != claimed.index_version
                or int(cursor['schema_version']) != claimed.schema_version):
            raise ProjectionLeaseLost('receipt generation or schema changed')
        self._scope(claimed.project_id, generation)
        return generation

    def apply_events(self, claimed, events, *, cursor=None, rejected_vectors=None):
        generation = self._claimed_scope(claimed, cursor)
        scope = (claimed.project_id, generation)
        record_deletes, vector_deletes, upserts = [], [], []
        touched = set()
        latest_failures = {}
        isolated = rejected_vectors or {}

        def flush():
            if record_deletes:
                self._db.execute('DELETE FROM milvus_projection_receipts '
                    'WHERE project_id=? AND index_version=? AND record_id=ANY(?::text[])',
                    (*scope, record_deletes))
            if vector_deletes:
                self._db.execute('DELETE FROM milvus_vector_receipts '
                    'WHERE project_id=? AND index_version=? AND record_id=ANY(?::text[])',
                    (*scope, vector_deletes))
            if upserts:
                self._upsert(*scope, upserts)
            record_deletes.clear()
            vector_deletes.clear()
            upserts.clear()
            touched.clear()

        for event in events:
            envelope = (event.get('payload') or {}).get('_milvus_projection')
            if envelope is None or envelope.get('index_version') != generation:
                raise ValueError('receipt event is missing its frozen generation')
            tombstone = event['operation'] == 'tombstone'
            rows = envelope.get('rows')
            if tombstone:
                record_id, rows = envelope['record_id'], ()
            elif rows is None:
                # 旧版单行投影只增加回执，新版数组投影可以替换整个记录的向量。
                row = envelope.get('row')
                record_id, rows = None, (row,) if row is not None else ()
            else:
                record_id = envelope.get('record_id')
            affected = {row['record_id'] for row in rows}
            if record_id is not None:
                affected.add(record_id)
            # 不同记录的操作可以合并。同一记录的删除和替换必须按事件顺序执行。
            if touched & affected:
                flush()
            touched.update(affected)
            for affected_id in affected:
                latest_failures[affected_id] = []
            rejected = isolated.get(int(event['seq']))
            if rejected is not None:
                rejected_ids = {row['vector_id'] for row, _ in rejected}
                for row, error in rejected:
                    latest_failures[row['record_id']].append((row, error))
                record_deletes.extend(affected)
                vector_deletes.extend(affected)
                upserts.extend(row for row in rows if row['vector_id'] not in rejected_ids)
                continue
            if tombstone:
                record_deletes.append(record_id)
            if tombstone or record_id:
                vector_deletes.append(record_id)
            upserts.extend(rows)
        flush()
        failures = self.projections.encoding_failures
        failures.clear_records(*scope, latest_failures)
        failures.record(*scope, (item for items in latest_failures.values() for item in items))

    def _upsert(self, project_id, index_version, rows):
        values = [];vectors=[]
        for row in rows:
            if row['project_id'] != project_id or row['index_version'] != index_version:
                raise ValueError('receipt row does not match the claim scope')
            fingerprint = projection_fingerprint(row)
            values.append((project_id, index_version, row['record_id'], row['version_id'],
                           fingerprint))
            if row.get('vector_id'):
                vectors.append((project_id,index_version,row['vector_id'],row['record_id'],row['version_id'],fingerprint))
        if values:
            self._db.executemany('''INSERT INTO milvus_projection_receipts
                (project_id,index_version,record_id,version_id,fingerprint) VALUES (?,?,?,?,?)
                ON CONFLICT(project_id,index_version,record_id) DO UPDATE SET
                version_id=excluded.version_id,fingerprint=excluded.fingerprint''', values)
        if vectors:
            self._db.executemany('''INSERT INTO milvus_vector_receipts
                (project_id,index_version,vector_id,record_id,version_id,fingerprint) VALUES (?,?,?,?,?,?)
                ON CONFLICT(project_id,index_version,vector_id) DO UPDATE SET
                record_id=excluded.record_id,version_id=excluded.version_id,fingerprint=excluded.fingerprint''',vectors)

    def replace_page(self, claimed, rows, failures=()):
        if not isinstance(rows, (list, tuple)) or len(rows) + len(failures) > 512:
            raise ValueError('receipt page must contain at most 512 rows')
        with self.repository._transaction():
            generation = self._claimed_scope(claimed)
            self._upsert(claimed.project_id, generation, rows)
            self.projections.encoding_failures.record(claimed.project_id, generation, failures)

    def reset(self, claimed):
        with self.repository._transaction():
            generation = self._claimed_scope(claimed)
            self._db.execute('DELETE FROM milvus_projection_receipts '
                'WHERE project_id=? AND index_version=?', (claimed.project_id, generation))
            self._db.execute('DELETE FROM milvus_vector_receipts WHERE project_id=? AND index_version=?',
                (claimed.project_id,generation))
            self.projections.encoding_failures.clear_generation(claimed.project_id, generation)

    def for_vector_ids(self,project_id,index_version,vector_ids):
        self._scope(project_id,index_version)
        if not isinstance(vector_ids,(list,tuple)) or len(vector_ids)>1000 or any(not isinstance(value,str) or not value for value in vector_ids):
            raise ValueError('vector receipt lookup requires at most 1000 nonempty IDs')
        if not vector_ids:return {}
        with self.repository._lock:
            rows=self._db.execute('''SELECT vector_id,version_id,fingerprint FROM milvus_vector_receipts
                WHERE project_id=? AND index_version=? AND vector_id=ANY(?::text[])''',
                (project_id,index_version,list(vector_ids))).fetchall()
        return {row['vector_id']:{'version_id':row['version_id'],'fingerprint':row['fingerprint']} for row in rows}

    def for_record_ids(self, project_id, index_version, record_ids):
        self._scope(project_id, index_version)
        if (not isinstance(record_ids, (list, tuple)) or len(record_ids) > 1000
                or any(not isinstance(value, str) or not value for value in record_ids)):
            raise ValueError('receipt lookup requires at most 1000 nonempty record IDs')
        if not record_ids:
            return {}
        with self.repository._lock:
            rows = self._db.execute('''SELECT record_id,version_id,fingerprint
                FROM milvus_projection_receipts WHERE project_id=? AND index_version=?
                AND record_id=ANY(?::text[])''', (project_id, index_version, list(record_ids))).fetchall()
        return {row['record_id']: {'version_id': row['version_id'], 'fingerprint': row['fingerprint']}
                for row in rows}

    def vectors_for_records(self, project_id, index_version, record_ids, *, include_record_id=False):
        self._scope(project_id, index_version)
        if not record_ids:
            return {}
        with self.repository._lock:
            rows = self._db.execute(
                '''SELECT vector_id,record_id,version_id,fingerprint FROM milvus_vector_receipts
                   WHERE project_id=? AND index_version=? AND record_id=ANY(?::text[])''',
                (project_id, index_version, list(record_ids))).fetchall()
        fields = ('record_id', 'version_id', 'fingerprint') if include_record_id else ('version_id', 'fingerprint')
        return {row['vector_id']: {field: row[field] for field in fields}
                for row in rows}

    def count(self, project_id, index_version):
        self._scope(project_id, index_version)
        with self.repository._lock:
            vectors=int(self._db.execute('SELECT count(*) FROM milvus_vector_receipts WHERE project_id=? AND index_version=?',
                (project_id,index_version)).fetchone()[0])
            if vectors:return vectors
            return int(self._db.execute('SELECT count(*) AS receipt_count '
                'FROM milvus_projection_receipts WHERE project_id=? AND index_version=?',
                (project_id, index_version)).fetchone()['receipt_count'])

    def single_row_records(self,project_id,index_version):
        with self.repository._lock:
            row=self._db.execute('''SELECT count(*) total,count(DISTINCT record_id) records
                FROM milvus_vector_receipts WHERE project_id=? AND index_version=?''',(project_id,index_version)).fetchone()
        return row['total']==row['records']

    def pages(self, project_id, index_version, *, batch_size=512):
        self._scope(project_id, index_version)
        if type(batch_size) is not int or not 1 <= batch_size <= 512:
            raise ValueError('receipt page size must be 1..512')
        with self.repository.independent_read_view() as reader:
            after = ''
            while True:
                rows = reader._db.execute('''SELECT record_id,version_id,fingerprint
                    FROM milvus_projection_receipts WHERE project_id=? AND index_version=?
                    AND record_id>? ORDER BY record_id LIMIT ?''',
                    (project_id, index_version, after, batch_size)).fetchall()
                if not rows:
                    return
                yield {row['record_id']: {'version_id': row['version_id'], 'fingerprint': row['fingerprint']}
                       for row in rows}
                after = rows[-1]['record_id']

    def vector_pages(self,project_id,index_version,*,batch_size=512):
        self._scope(project_id,index_version)
        if type(batch_size) is not int or not 1<=batch_size<=512:raise ValueError('receipt page size must be 1..512')
        any_vectors=False
        with self.repository.independent_read_view() as reader:
            after=''
            while True:
                rows=reader._db.execute('''SELECT vector_id,version_id,fingerprint FROM milvus_vector_receipts
                    WHERE project_id=? AND index_version=? AND vector_id>? ORDER BY vector_id LIMIT ?''',
                    (project_id,index_version,after,batch_size)).fetchall()
                if not rows:break
                any_vectors=True
                yield {row['vector_id']:{'version_id':row['version_id'],'fingerprint':row['fingerprint']} for row in rows}
                after=rows[-1]['vector_id']
        if not any_vectors:yield from self.pages(project_id,index_version,batch_size=batch_size)

    def manifest(self, project_id, index_version):
        self._scope(project_id, index_version)
        return ReceiptManifest(self, project_id, index_version)
