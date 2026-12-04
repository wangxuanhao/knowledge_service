"""Pending Milvus records that could not be encoded in a specific generation."""
import hashlib
import json

from ..domain.search_projection import projection_fingerprint
from ..utils.diagnostics import redact


class ProjectionEncodingFailures:
    def __init__(self, projections):
        self._db = projections._db

    @staticmethod
    def _kind(generation):
        return f'milvus_encoding_failure:{generation}'

    @staticmethod
    def _id(project_id, generation, vector_id):
        scope = json.dumps([project_id, generation, vector_id], separators=(',', ':'))
        return 'encoding_failure_' + hashlib.sha256(scope.encode()).hexdigest()

    def record(self, project_id, generation, failures):
        values = []
        for row, error in failures:
            vector_id = row['vector_id']
            payload = {
                'record_id': row['record_id'], 'version_id': row['version_id'],
                'vector_id': vector_id, 'fingerprint': projection_fingerprint(row),
                'error': redact(error)[:1200],
            }
            values.append((self._id(project_id, generation, vector_id), self._kind(generation),
                           project_id, json.dumps(payload)))
        if values:
            self._db.executemany('''INSERT INTO artifacts (id,kind,project_id,payload) VALUES (?,?,?,?)
                ON CONFLICT (id) DO UPDATE SET payload=excluded.payload''', values)

    def clear_records(self, project_id, generation, record_ids):
        if record_ids:
            self._db.execute('''DELETE FROM artifacts WHERE project_id=? AND kind=?
                AND payload::jsonb->>'record_id'=ANY(?::text[])''',
                (project_id, self._kind(generation), list(record_ids)))

    def clear_generation(self, project_id, generation):
        self._db.execute('DELETE FROM artifacts WHERE project_id=? AND kind=?',
                         (project_id, self._kind(generation)))

    def versions(self, project_id, generation, vector_ids):
        if not vector_ids:
            return {}
        ids = [self._id(project_id, generation, vector_id) for vector_id in vector_ids]
        rows = self._db.execute('''SELECT payload::jsonb->>'vector_id' AS id,
            payload::jsonb->>'version_id' AS version_id,payload::jsonb->>'fingerprint' AS fingerprint
            FROM artifacts WHERE project_id=? AND kind=? AND id=ANY(?::text[])''',
            (project_id, self._kind(generation), ids)).fetchall()
        return {row['id']: {'version_id': row['version_id'], 'fingerprint': row['fingerprint']} for row in rows}

    def vector_count(self, project_id, generation):
        return int(self._db.execute('SELECT count(*) FROM artifacts WHERE project_id=? AND kind=?',
                                    (project_id, self._kind(generation))).fetchone()[0])

    def summary(self, project_id, generation, *, limit=20):
        rows = self._db.execute('''SELECT payload::jsonb->>'record_id' AS record_id,
            min(payload::jsonb->>'version_id') AS version_id,min(payload::jsonb->>'error') AS error,
            count(*) AS missing,count(*) OVER () AS total
            FROM artifacts WHERE project_id=? AND kind=?
            GROUP BY 1 ORDER BY max(seq) DESC LIMIT ?''', (project_id, self._kind(generation), limit)).fetchall()
        return (int(rows[0]['total']) if rows else 0,
                [{key: row[key] for key in ('record_id', 'version_id', 'error', 'missing')} for row in rows])
