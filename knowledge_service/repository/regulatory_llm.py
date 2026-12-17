"""Durable per-candidate suggestions. These writes never update a comparison."""
import json
from uuid import uuid4

from ..core.time import utc_now
from .document_scope_correction import COMPARISON_REVIEW_PREFIX
from .source_directory_fields import source_metadata

JOB_KIND = 'regulatory_llm_review'
KIND = 'regulatory_llm_suggestion'
JOB_SIZE = 16


def _key(project, candidate):
    return f'regulatory-llm:{project}:{candidate}'


class RegulatoryReviewStore:
    def __init__(self, repo):
        self.repo = repo
        self.db = repo._db

    def enqueue(self, project, inserted):
        """Called in the same transaction as INSERT RETURNING and sync.advance."""
        if not self.db.in_transaction:
            raise RuntimeError('复核任务必须随候选提交')
        for start in range(0, len(inserted), JOB_SIZE):
            batch = inserted[start:start + JOB_SIZE]
            job = str(uuid4())
            self.repo.save_artifact('job', dict(
                id=job, kind=JOB_KIND, project_id=project, payload={'ids': [r[0] for r in batch]},
                status='queued', progress=0, attempts=0, created_at=utc_now(), logs=['增量法规复核已排队']))
            self.db.executemany('INSERT INTO artifacts(id,kind,project_id,payload) VALUES (?,?,?,?)', [
                (_key(project, key), KIND, project, json.dumps(dict(
                    candidate=key, job=job, law=law, rule=rule, status='queued')))
                for key, law, rule in batch])

    def attach(self, project, rows):
        """Join the visible review page only. Do not expose task payloads or internal keys."""
        targets = {r['id']: r for r in rows if r['status'] == 'pending'
                   and not r.get('scope_review') and not r.get('unready_sources')}
        if not targets:
            return
        results = self.db.execute("""SELECT s.payload, j.payload::jsonb->>'status' AS job_status
            FROM artifacts s LEFT JOIN artifacts j ON j.id=s.payload::jsonb->>'job'
              AND j.kind='job' AND j.project_id=s.project_id
            WHERE s.project_id=? AND s.kind=? AND s.id=ANY(?::text[])""",
            (project, KIND, [_key(project, key) for key in targets])).fetchall()
        for result in results:
            data = json.loads(result['payload'])
            row = targets.get(data['candidate'])
            if not row or (data['law'], data['rule']) != (
                    row['regulation_chunk_version'], row['rule_chunk_version']):
                continue
            if data['status'] == 'completed':
                row['llm_review'] = data['suggestion']
            else:
                state = result['job_status']
                if data['status'] != 'queued' or state not in ('queued', 'running', 'retry_wait'):
                    state = 'unavailable'
                row['llm_review'] = {'status': 'queued' if state == 'retry_wait' else state}

    def _eligible(self, project, ids, job, token, *, lock=False):
        # Read the original text only for these IDs. Recheck the same constraints under
        # row locks on save, including the job fence and the current parent versions.
        ready_law = source_metadata('ld', 'status', 'lf')
        ready_rule = source_metadata('rd', 'status', 'rf')
        return self.db.execute(f"""
            SELECT c.id,c.platform,l.payload AS law,r.payload AS rule,
                   ld.version_id AS law_parent,rd.version_id AS rule_parent
            FROM regulatory_comparisons c
            JOIN artifacts s ON s.id='regulatory-llm:'||c.project_id||':'||c.id
              AND s.project_id=c.project_id AND s.kind=?
            JOIN artifacts j ON j.id=? AND j.project_id=c.project_id AND j.kind='job'
            JOIN record_versions l ON l.project_id=c.project_id AND l.version_id=c.regulation_chunk_version
            JOIN record_versions r ON r.project_id=c.project_id AND r.version_id=c.rule_chunk_version
            JOIN record_versions ld ON ld.project_id=c.project_id AND ld.id=c.regulation_document_id
            JOIN record_versions rd ON rd.project_id=c.project_id AND rd.id=c.rule_document_id
            LEFT JOIN source_directory_fields lf ON lf.project_id=c.project_id AND lf.version_id=ld.version_id
            LEFT JOIN source_directory_fields rf ON rf.project_id=c.project_id AND rf.version_id=rd.version_id
            WHERE c.project_id=? AND c.id=ANY(?::text[]) AND c.status='pending' AND c.requirement=''
              AND s.payload::jsonb->>'job'=j.id AND s.payload::jsonb->>'status'='queued'
              AND s.payload::jsonb->>'law'=l.version_id AND s.payload::jsonb->>'rule'=r.version_id
              AND j.payload::jsonb->>'kind'=? AND j.payload::jsonb->>'status'='running'
              AND j.payload::jsonb->>'lease_token'=? AND j.payload::jsonb->>'lease_until'>?
              AND NOT EXISTS (SELECT 1 FROM artifacts a WHERE a.id=?||c.project_id||':'||c.id
                   AND a.project_id=c.project_id AND a.kind='regulatory_comparison_scope_review')
              AND l.read_kind='chunk' AND r.read_kind='chunk'
              AND l.payload::jsonb->>'source_id'=ld.id AND r.payload::jsonb->>'source_id'=rd.id
              AND ld.read_kind='document' AND rd.read_kind='document'
              AND ({ready_law})='"ready"'::jsonb AND ({ready_rule})='"ready"'::jsonb
              AND l.superseded_at IS NULL AND r.superseded_at IS NULL
              AND ld.superseded_at IS NULL AND rd.superseded_at IS NULL
              AND l.read_visible AND r.read_visible AND ld.read_visible AND rd.read_visible
              AND NOT (l.read_quarantined OR r.read_quarantined OR ld.read_quarantined OR rd.read_quarantined)
            ORDER BY c.id
            """ + (' FOR UPDATE OF s FOR SHARE OF c,l,r,ld,rd,j' if lock else ''),
            (KIND, job, project, ids, JOB_KIND, token, utc_now(), COMPARISON_REVIEW_PREFIX)).fetchall()

    def inputs(self, project, ids, job, token):
        with self.repo.independent_read_view() as reader:
            rows = RegulatoryReviewStore(reader)._eligible(project, ids, job, token)
        return {r['id']: dict(r) for r in rows}

    def finish(self, project, original, job, token, outcomes):
        saved = 0
        with self.repo.unit_of_work():
            rows = self._eligible(project, list(outcomes), job, token, lock=True)
            for row in rows:
                key = row['id']
                if dict(row) != original[key]:
                    continue
                result = outcomes[key]
                change = {'status': 'completed', 'suggestion': result} if result else {'status': 'unavailable'}
                self.db.execute("""UPDATE artifacts SET payload=(payload::jsonb || ?::jsonb)::text
                    WHERE project_id=? AND kind=? AND id=?""",
                    (json.dumps(change, ensure_ascii=False), project, KIND, _key(project, key)))
                saved += 1
        return saved
