"""Project sync checkpoints and index-delivered anchors."""
import json

from ..domain.search_projection import PROJECTION_SCHEMA_VERSIONS
from .projection_store import milvus_delivery_state


class RegulatorySyncStore:
    def __init__(self, repository):
        self.repo = repository
        self.db = repository._db

    def try_project_write(self, project):
        """Acquire the same transaction lock as formal writes without queuing."""
        if not self.db.in_transaction:
            raise RuntimeError('法规同步写锁必须在事务内获取')
        return self.db.execute(
            'SELECT pg_try_advisory_xact_lock(hashtextextended(?,0)) AS acquired',
            (project,)).fetchone()['acquired']

    def enable(self, project):
        # The first run scans existing regulator clauses. Later requests use
        # the outbox to find changes beyond this starting point.
        self.db.execute("""INSERT INTO regulatory_sync(project_id, processed_seq)
            SELECT project.id, COALESCE(sequence.projection_seq, 0) FROM projects project
            LEFT JOIN project_projection_sequences sequence ON sequence.project_id=project.id
            WHERE project.id=? ON CONFLICT (project_id) DO NOTHING""", (project,))

    def state(self, project, *, lock=False):
        row = self.db.execute("""SELECT sync.*, job.payload AS job_payload, cursor.status AS index_status,
                opt.id IS NOT NULL AS llm_review_enabled,
                COALESCE(sequence.projection_seq, 0) AS project_seq,
                CASE WHEN cursor.status='ready' AND cursor.active_destination IS NOT NULL
                     THEN cursor.applied_seq END AS index_seq
            FROM regulatory_sync sync
            LEFT JOIN artifacts opt ON opt.project_id=sync.project_id AND opt.kind='regulatory_llm_request'
                AND opt.id='regulatory-llm-request:' || sync.project_id || ':' || sync.requested_seq::text
            LEFT JOIN artifacts job ON job.id=sync.job_id AND job.kind='job' AND job.project_id=sync.project_id
            LEFT JOIN project_projection_sequences sequence ON sequence.project_id=sync.project_id
            LEFT JOIN projection_cursors cursor ON cursor.project_id=sync.project_id AND cursor.target='milvus'
            WHERE sync.project_id=?""" + (' FOR UPDATE OF sync' if lock else ''), (project,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        # A later incremental lease need not stall a delivered request. Never
        # count a claimed range, an expired lease or a generation under build.
        if result.pop('index_status') in ('applying', 'pending'):
            cursor = self.repo.projections.cursor(project, 'milvus')
            delivery = milvus_delivery_state(cursor, PROJECTION_SCHEMA_VERSIONS['milvus'])
            if (delivery in ('available', 'leased')
                    and cursor['status'] in ('ready', 'pending', 'applying')
                    and (cursor.get('rebuild_state') or {}).get('phase') == 'ready'):
                result['index_seq'] = cursor['applied_seq']
        result['job'] = json.loads(result.pop('job_payload') or 'null')
        return result

    def bind_job(self, project, job_id):
        self.db.execute('UPDATE regulatory_sync SET job_id=? WHERE project_id=?', (job_id, project))

    def request(self, project, watermark, *, llm_review=False):
        # The opt-in belongs to the frozen request, including its index wait and all later pages.
        if llm_review:
            self.repo.save_artifact('regulatory_llm_request', {
                'id': f'regulatory-llm-request:{project}:{watermark}', 'project_id': project,
                'watermark': watermark})
        self.db.execute('UPDATE regulatory_sync SET requested_seq=?,job_id=NULL WHERE project_id=?',
                        (watermark, project))

    def projects_to_schedule(self):
        return [row['project_id'] for row in self.db.execute("""SELECT sync.project_id FROM regulatory_sync sync
            JOIN projection_cursors cursor ON cursor.project_id=sync.project_id AND cursor.target='milvus'
            WHERE cursor.status IN ('ready','pending','applying') AND cursor.active_destination IS NOT NULL
              AND cursor.applied_seq >= sync.requested_seq
              AND (NOT sync.baseline_done OR sync.processed_seq < sync.requested_seq)
            ORDER BY sync.project_id""").fetchall()]

    def baseline(self, project, after, limit, *, watermark=None):
        bound = """AND COALESCE((SELECT min(event.seq) FROM projection_outbox event
                WHERE event.project_id=record_versions.project_id AND event.version_id=record_versions.version_id
                  AND event.operation='upsert'),0)<=?""" if watermark is not None else ''
        params = (project, after, watermark, limit) if watermark is not None else (project, after, limit)
        return self.db.execute("""SELECT version_id, 'regulation' AS side FROM record_versions
            WHERE project_id=? AND version_id>? AND superseded_at IS NULL AND read_visible AND read_kind='chunk'
              AND payload::jsonb#>>'{metadata,material_category}'='regulatory'
              AND EXISTS (SELECT 1 FROM record_versions doc WHERE doc.project_id=record_versions.project_id
                  AND doc.id=record_versions.payload::jsonb->>'source_id' AND doc.superseded_at IS NULL
                  AND doc.payload::jsonb#>>'{metadata,status}'='ready')
            """ + bound + " ORDER BY version_id LIMIT ?", params).fetchall()

    def changes(self, project, after, watermark, limit):
        with self.repo.independent_read_view() as reader:
            # Keep the lookup correlated so PostgreSQL can walk the ordered outbox
            # range and stop after a page of eligible events.
            return reader._db.execute("""SELECT event.seq AS event_seq, event.version_id, eligible.side
                FROM projection_outbox event
                JOIN LATERAL (
                    SELECT CASE WHEN material.category='regulatory' THEN 'regulation' ELSE 'rule' END AS side
                    FROM record_versions chunk
                    CROSS JOIN LATERAL (SELECT chunk.payload::jsonb#>>'{metadata,material_category}' AS category) material
                    JOIN record_versions doc ON doc.project_id=chunk.project_id AND doc.id=chunk.payload::jsonb->>'source_id'
                        AND doc.superseded_at IS NULL AND doc.read_kind='document'
                    WHERE chunk.project_id=event.project_id AND chunk.version_id=event.version_id
                      AND chunk.superseded_at IS NULL AND chunk.read_visible AND chunk.read_kind='chunk'
                      AND COALESCE(material.category, 'platform_rule') IN ('regulatory', 'platform_rule')
                      AND doc.payload::jsonb#>>'{metadata,status}'='ready'
                    OFFSET 0
                ) eligible ON true
                WHERE event.project_id=? AND event.seq>? AND event.seq<=? AND event.operation='upsert'
                ORDER BY event.seq LIMIT ?""", (project, after, watermark, limit)).fetchall()

    def advance(self, project, job_id, *, expected, next_position, baseline, count=None, end=False, checked=1):
        field = 'baseline_after' if baseline else 'processed_seq'
        row = self.db.execute(f"""UPDATE regulatory_sync SET {field}=?,
                baseline_done=baseline_done OR ?, checked_chunks=checked_chunks+?,
                created_candidates=created_candidates+?
            WHERE project_id=? AND job_id=? AND {field}=? AND baseline_done=? RETURNING project_id""",
            (next_position, baseline and end, checked if count is not None else 0, count or 0,
             project, job_id, expected, not baseline)).fetchone()
        if row is None:
            raise RuntimeError('同步任务检查点已更新，请刷新任务状态。')
