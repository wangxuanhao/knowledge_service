"""Bounded authority reads and atomic writes for a document scope correction."""
import json
from uuid import uuid4

from psycopg.errors import LockNotAvailable

from .assertions_store import AssertionStore, SCOPE_REVIEW_PREFIX
from .scoped_reads import _support_matches_record


SYSTEM_FIELDS = {'project_id', 'version', 'version_id', 'recorded_at', 'superseded_at'}
COMPARISON_REVIEW_PREFIX = 'comparison-scope-review:'


class ScopeDocumentsBusy(LockNotAvailable):
    def __init__(self, document_ids):
        super().__init__('资料写锁正被占用')
        self.document_ids = tuple(document_ids)


class DocumentScopeStore:
    def __init__(self, repository):
        self.repo = repository
        self.db = repository._db

    def lock_write_dependencies(self, project_id):
        """Freeze formal records and related comparisons in the caller's transaction."""
        self.repo._lock_project_write(project_id)

    def active_task(self, project_id, document):
        item = self.db.execute("""SELECT id,batch_id,status FROM ingest_batch_items
            WHERE project_id=? AND document_id=?
              AND status IN ('pending','running','retry_wait','interrupted')
            ORDER BY document_generation DESC,created_at DESC,id DESC LIMIT 1""",
            (project_id, document['id'])).fetchone()
        if item:
            return {'batch_id': item['batch_id'], 'item_id': item['id'], 'status': item['status']}
        metadata = document.get('metadata') or {}
        task_id = metadata.get('durable_task_id')
        if task_id:
            row = self.db.execute("""SELECT payload::jsonb->>'status' AS status FROM artifacts
                WHERE project_id=? AND id=? AND kind='job'""", (project_id, task_id)).fetchone()
            if row and row['status'] in {'queued', 'running', 'retry_wait'}:
                return {'job_id': task_id, 'status': row['status']}
        if metadata.get('status') == 'processing':
            receipt = self.db.execute("""SELECT 1 FROM ingest_batch_items
                WHERE project_id=? AND document_id=? AND id=?""",
                (project_id, document['id'], metadata.get('batch_item_id'))).fetchone()
            if not receipt:
                return {'status': 'processing'}
        return None

    def assertions(self, project_id, document_id):
        rows = self.db.execute("""SELECT * FROM assertions
            WHERE project_id=? AND document_id=? AND status IN ('pending','contradicting','accepted')
              AND kind IN ('entity','relation','attribute','validation') ORDER BY id""",
            (project_id, document_id)).fetchall()
        return [AssertionStore._assertion(row) for row in rows]

    def facts(self, project_id, document_id, assertions):
        canonical_ids = sorted({row['canonical_record_id'] for row in assertions if row['canonical_record_id']})
        rows = self.db.execute("""WITH affected AS MATERIALIZED (
            SELECT id FROM record_versions WHERE project_id=? AND superseded_at IS NULL
              AND payload::jsonb->>'source_id'=?
            UNION SELECT unnest(?::text[])
            UNION SELECT record_id FROM record_version_assertions WHERE project_id=? AND assertion_id=ANY(?::text[])
        )
        SELECT r.id,r.version_id,r.read_kind AS kind,left(r.payload::jsonb->>'text',160) AS label,
               r.payload::jsonb#>>'{metadata,_manual_actor}' AS manual_actor
        FROM affected JOIN record_versions r ON r.project_id=? AND r.id=affected.id AND r.superseded_at IS NULL
        WHERE r.read_kind IN ('entity','relation','attribute')
          AND r.payload::jsonb#>>'{metadata,_deleted}' IS DISTINCT FROM 'true'
        ORDER BY r.id""", (project_id, document_id, canonical_ids, project_id,
            [row['id'] for row in assertions], project_id)).fetchall()
        return [dict(row) for row in rows]

    def other_support(self, project_id, document_id, fact_ids):
        if not fact_ids:
            return []
        rows = self.db.execute("""SELECT support.record_id,support.document_id,support.assertion_id,
                support.decision_version
            FROM source_context_support support
            JOIN record_versions target ON target.project_id=support.project_id AND target.id=support.record_id
                AND target.superseded_at IS NULL
            WHERE support.project_id=? AND support.record_id=ANY(?::text[])
              AND support.document_id IS DISTINCT FROM ? AND support.known_until IS NULL
              AND support.invalid_reason IS NULL AND """ + _support_matches_record('target') + """
            ORDER BY support.record_id,support.document_id,support.assertion_id""",
            (project_id, fact_ids, document_id)).fetchall()
        return [dict(row) for row in rows]

    def related_documents(self, project_id, document_ids):
        if not document_ids:
            return {}
        rows = self.db.execute("""SELECT id,version_id,
                payload::jsonb->>'valid_from' AS valid_from, payload::jsonb->>'valid_until' AS valid_until,
                payload::jsonb->'metadata' AS metadata
            FROM record_versions WHERE project_id=? AND id=ANY(?::text[]) AND read_kind='document'
              AND superseded_at IS NULL AND payload::jsonb#>>'{metadata,_deleted}' IS DISTINCT FROM 'true'
            ORDER BY id""", (project_id, sorted(document_ids))).fetchall()
        return {row['id']: {**dict(row), 'metadata': json.loads(row['metadata'])} for row in rows}

    def comparisons(self, project_id, document_id):
        rows = self.db.execute("""SELECT id,regulation_document_id,regulation_chunk_version,rule_document_id,
                   rule_chunk_version,platform,status,requirement,reviewed_at
            FROM regulatory_comparisons WHERE project_id=?
              AND (regulation_document_id=? OR rule_document_id=?) AND status<>'rejected' ORDER BY id""",
            (project_id, document_id, document_id)).fetchall()
        return [dict(row) for row in rows]

    def lock_scope_batch(self, project_id, document_ids):
        # Match the document-before-project order of single-document revisions.
        self.db.execute("SET LOCAL lock_timeout = '350ms'")
        attempts = self.db.execute('''
            SELECT id, pg_try_advisory_xact_lock(hashtextextended(? || id,0)) AS acquired
            FROM unnest(?::text[]) WITH ORDINALITY AS keys(id,ordinal) ORDER BY ordinal
            ''', ('document-reprocess:' + project_id + ':', sorted(document_ids))).fetchall()
        blocked = [attempt['id'] for attempt in attempts if not attempt['acquired']]
        if blocked:
            raise ScopeDocumentsBusy(blocked)
        if not self.db.execute('SELECT pg_try_advisory_xact_lock(hashtextextended(?,0)) AS acquired',
                               (project_id,)).fetchone()['acquired']:
            raise LockNotAvailable('项目写锁正被占用')

    def write_scope_batch(self, project_id, plans):
        revisions, chunk_versions = [], {}
        for plan in plans:
            operation = self.repo._reserve_record_operation(project_id)
            version = str(uuid4())
            revisions.append((plan['document'], self._record_payload(plan['revision']),
                              version, operation.recorded_at))
            for old, incoming in plan['chunk_updates']:
                chunk_version = str(uuid4())
                body = self._record_payload(incoming)
                body['metadata'] = {**body['metadata'], 'source_version_id': version}
                revisions.append((old, body, chunk_version, operation.recorded_at))
                chunk_versions[old['version_id']] = chunk_version
        records = self.repo._write_scope_record_revisions(project_id, revisions)
        self._copy_source_spans(project_id, chunk_versions)
        documents = {record['id']: record for record in records if record['kind'] == 'document'}
        return documents, [(revision[0], record) for revision, record in zip(revisions, records)]

    def write_revision(self, project_id, old, new, chunk_updates):
        operation = self.repo._reserve_record_operation(project_id)
        document = self.repo._put(project_id, self._record_payload(new), old['version'],
                                  operation=operation)
        chunk_versions = {}
        for original, incoming in chunk_updates:
            incoming['metadata']['source_version_id'] = document['version_id']
            saved = self.repo._put(project_id, self._record_payload(incoming), original['version'],
                                  operation=operation)
            chunk_versions[original['version_id']] = saved['version_id']
        self._copy_source_spans(project_id, chunk_versions)
        return document

    @staticmethod
    def _record_payload(row):
        return {key: value for key, value in row.items() if key not in SYSTEM_FIELDS}

    def _copy_source_spans(self, project_id, chunk_versions):
        if not chunk_versions:
            return
        # Reuse the immutable originals and offsets. Old row IDs and chunk pins stay readable.
        self.db.execute("""INSERT INTO chunk_source_spans
            (id,project_id,document_version_id,chunk_version_id,block_id,ocr_block_id,
             asr_segment_id,ordinal,chunk_start_char,chunk_end_char,block_start_char,block_end_char,payload)
            SELECT gen_random_uuid()::text,span.project_id,span.document_version_id,updated.new_version,
                   span.block_id,span.ocr_block_id,span.asr_segment_id,span.ordinal,span.chunk_start_char,
                   span.chunk_end_char,span.block_start_char,span.block_end_char,span.payload
            FROM unnest(?::text[],?::text[]) AS updated(old_version,new_version)
            JOIN chunk_source_spans span ON span.project_id=? AND span.chunk_version_id=updated.old_version""",
            (list(chunk_versions), list(chunk_versions.values()), project_id))

    def flag_comparisons(self, project_id, document, comparisons, reason, actor):
        for row in comparisons:
            if row['disposition'] != 'needs_review':
                continue
            self.repo.save_artifact('regulatory_comparison_scope_review', {
                'id': COMPARISON_REVIEW_PREFIX + project_id + ':' + row['id'],
                'project_id': project_id, 'comparison_id': row['id'],
                'document_id': document['id'], 'document_version_id': document['version_id'],
                'recorded_at': document['recorded_at'], 'status': 'needs_review',
                'actor': actor, 'reason': reason, 'basis': row['basis'],
            })

    def mark_assertions_for_review(self, project_id, document, assertion_ids, reason, actor):
        if not assertion_ids:
            return
        self.db.execute("""INSERT INTO artifacts (id,kind,project_id,payload)
            SELECT ? || identifier,'assertion_scope_review',?,
                   jsonb_build_object('assertion_id',identifier,'document_id',?::text,
                                      'document_version_id',?::text,'status','needs_review')::text
            FROM unnest(?::text[]) AS review(identifier) ON CONFLICT (id) DO NOTHING""",
            (SCOPE_REVIEW_PREFIX + project_id + ':', project_id, document['id'], document['version_id'],
             [row['id'] for row in assertion_ids]))
        record_ids = set()
        for row in assertion_ids:
            result = self.repo._transition_assertion(project_id, row['id'], row['decision_version'],
                'contradicting', reason, actor, recorded_at=document['recorded_at'])
            if result.get('canonical_record_id'):
                record_ids.add(result['canonical_record_id'])
        self.repo.projections.enqueue_source_context_changes(project_id, sorted(record_ids))
