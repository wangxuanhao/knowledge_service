"""Persistence for versioned regulatory comparisons."""
# 对照结果和裁决定稿按版本保存，便于之后复核原始对照和审核结论。
from contextlib import contextmanager
import json
from uuid import uuid4

from ..core.time import utc_now
from .document_scope_correction import COMPARISON_REVIEW_PREFIX


class RegulatoryComparisonStore:
    def __init__(self, repository):
        self.repository = repository
        self.db = repository._db

    @contextmanager
    def _comparison_write(self):
        # Scope correction holds the same table between dependency checks and
        # revision. Acquire it before checking or locking any chunk versions.
        with self.repository.unit_of_work():
            self.db.execute('LOCK TABLE regulatory_comparisons IN ROW EXCLUSIVE MODE')
            yield

    def _current_versions(self, project, versions):
        versions = set(versions)
        rows = self.db.execute("""SELECT version_id FROM record_versions
            WHERE project_id=? AND version_id=ANY(?::text[]) AND superseded_at IS NULL
              AND payload::jsonb#>>'{metadata,_deleted}' IS DISTINCT FROM 'true'
            ORDER BY version_id FOR SHARE""", (project, sorted(versions))).fetchall()
        return len(rows) == len(versions)

    def add(self, project, regulation, platform, requirement, rules, complete):
        match_id = str(uuid4())
        rules = list(rules)
        with self._comparison_write():
            if not self._current_versions(project, [regulation['version_id'], *(rule['version_id'] for rule in rules)]):
                return None
            self.db.execute(
                """INSERT INTO regulatory_match_runs
                   (project_id, id, regulation_chunk_version, platform, requirement, retrieval_complete, candidate_count)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (project, match_id, regulation['version_id'], platform, requirement, complete, len(rules)),
            )
            if rules:
                self.db.executemany(
                    """INSERT INTO regulatory_comparisons
                       (project_id, id, regulation_document_id, regulation_chunk_version,
                        rule_document_id, rule_chunk_version, platform, requirement, match_id)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""",
                    [(project, str(uuid4()), regulation['source_id'], regulation['version_id'],
                      rule['source_id'], rule['version_id'], platform, requirement, match_id) for rule in rules],
                )
        return match_id

    def add_reverse(self, project, rule, platform, requirement, regulations, complete):
        regulations = list(regulations)
        with self._comparison_write():
            if not self._current_versions(project, [rule['version_id'], *(row['version_id'] for row in regulations)]):
                return False
            for regulation in regulations:
                self.add(project, regulation, platform, requirement, [rule], complete)
        return True

    def link(self, project, regulation, rule, platform, reason, actor):
        versions = (regulation['version_id'], rule['version_id'])
        with self._comparison_write():
            if versions[0] == versions[1] or not self._current_versions(project, versions):
                return False
            saved = self.db.execute(
                """INSERT INTO regulatory_comparisons AS comparison
                   (project_id, id, regulation_document_id, regulation_chunk_version,
                    rule_document_id, rule_chunk_version, platform, requirement,
                    status, reason, reviewed_by, reviewed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, '', 'confirmed', ?, ?, now())
                   ON CONFLICT (project_id, regulation_chunk_version, platform,
                                md5(requirement), (COALESCE(rule_chunk_version, '')))
                   DO UPDATE SET status=EXCLUDED.status, reason=EXCLUDED.reason,
                                 reviewed_by=EXCLUDED.reviewed_by, reviewed_at=EXCLUDED.reviewed_at
                   WHERE comparison.status='pending'
                   RETURNING id""",
                (project, str(uuid4()), regulation['source_id'], versions[0],
                 rule['source_id'], versions[1], platform, reason, actor),
            ).fetchone()
            if saved:
                return True
            return self.db.execute(
                """SELECT 1 FROM regulatory_comparisons WHERE project_id=?
                   AND regulation_chunk_version=? AND rule_chunk_version=?
                   AND platform=? AND requirement='' AND status='confirmed'""",
                (project, *versions, platform),
            ).fetchone() is not None

    def mark_not_found(self, project, regulation, platform, requirement, match_id, reason, actor):
        row = self.db.execute(
            """INSERT INTO regulatory_comparisons
               (project_id, id, regulation_document_id, regulation_chunk_version,
                platform, requirement, status, reason, reviewed_by, reviewed_at, match_id)
               SELECT run.project_id, ?, ?, run.regulation_chunk_version, run.platform, run.requirement,
                      'not_found', ?, ?, now(), run.id
               FROM regulatory_match_runs run
               JOIN record_versions regulation ON regulation.project_id=run.project_id
                    AND regulation.version_id=run.regulation_chunk_version AND regulation.superseded_at IS NULL
               WHERE run.project_id=? AND run.id=? AND run.regulation_chunk_version=?
                 AND run.platform=? AND run.requirement=? AND run.retrieval_complete
                 AND NOT EXISTS (
                    SELECT 1 FROM regulatory_comparisons other
                    JOIN record_versions rule ON rule.project_id=other.project_id
                         AND rule.version_id=other.rule_chunk_version AND rule.superseded_at IS NULL
                    WHERE other.project_id=run.project_id AND other.regulation_chunk_version=run.regulation_chunk_version
                      AND other.platform=run.platform AND other.requirement=run.requirement
                      AND other.status IN ('pending','confirmed'))
               ON CONFLICT DO NOTHING
               RETURNING id""",
            (str(uuid4()), regulation['source_id'], reason, actor, project, match_id,
             regulation['version_id'], platform, requirement),
        ).fetchone()
        return row is not None

    def listing(self, project, *, document=None, status=None, source_version=None, offset=0, limit=50,
                regulation_chunk_version=None, rule_chunk_version=None, platform=None, requirement=None):
        filters = ['comparison.project_id=?']
        params = [project]
        if document is not None:
            filters.append('(regulation_document_id=? OR rule_document_id=?)')
            params.extend((document, document))
        for field, value in (('regulation_chunk_version', regulation_chunk_version),
                             ('rule_chunk_version', rule_chunk_version),
                             ('platform', platform), ('requirement', requirement)):
            if value is not None:
                filters.append(f'comparison.{field}=?')
                params.append(value)
        if source_version is not None:
            filters.append("""EXISTS (SELECT 1 FROM record_versions version
                WHERE version.project_id=comparison.project_id AND version.version_id IN
                    (comparison.regulation_chunk_version, comparison.rule_chunk_version)
                AND version.payload::jsonb#>>'{metadata,source_document_version_id}'=?)""")
            params.append(source_version)
        if status == 'pending':
            filters.append("""((comparison.status='pending' AND scope_review.id IS NULL)
                OR scope_review.payload::jsonb->>'status'='needs_review')""")
        elif status is not None:
            filters.append('comparison.status=?')
            params.append(status)
        else:
            filters.append("comparison.status IN ('confirmed', 'not_found')")
            filters.append("""(comparison.status <> 'not_found' OR NOT EXISTS (
                SELECT 1 FROM regulatory_comparisons other
                JOIN record_versions rule ON rule.project_id=other.project_id
                     AND rule.version_id=other.rule_chunk_version AND rule.superseded_at IS NULL
                WHERE other.project_id=comparison.project_id
                  AND other.regulation_chunk_version=comparison.regulation_chunk_version
                  AND other.platform=comparison.platform AND other.requirement=comparison.requirement
                  AND other.status='confirmed'))""")
        rows = self.db.execute(
            """SELECT comparison.*,scope_review.payload AS scope_review
               FROM regulatory_comparisons comparison
               LEFT JOIN artifacts scope_review ON scope_review.id=? || comparison.project_id || ':' || comparison.id
                 AND scope_review.project_id=comparison.project_id
                 AND scope_review.kind='regulatory_comparison_scope_review'
               WHERE """
            + ' AND '.join(filters)
            + ' ORDER BY comparison.created_at DESC, comparison.id DESC LIMIT ? OFFSET ?',
            (COMPARISON_REVIEW_PREFIX, *params, limit, offset),
        ).fetchall()
        return [{**dict(row), 'scope_review': json.loads(row['scope_review']) if row['scope_review'] else None}
                for row in rows]

    def finish_scope_review(self, project, identifier, expected_document_version_id, reason, actor):
        review_id = COMPARISON_REVIEW_PREFIX + project + ':' + identifier
        with self.repository.unit_of_work():
            row = self.db.execute("""UPDATE artifacts SET payload=(payload::jsonb || jsonb_build_object(
                'status','reviewed', 'reviewed_at',?::text, 'reviewed_by',?::text, 'review_reason',?::text))::text
                WHERE project_id=? AND kind='regulatory_comparison_scope_review' AND id=?
                  AND payload::jsonb->>'status'='needs_review'
                  AND payload::jsonb->>'document_version_id'=?
                RETURNING payload""",
                (utc_now(), actor, reason, project, review_id, expected_document_version_id)).fetchone()
        return json.loads(row['payload']) if row else None

    def decide(self, project, identifier, status, reason, actor):
        row = self.db.execute(
            """UPDATE regulatory_comparisons comparison
               SET status=?, reason=?, reviewed_by=?, reviewed_at=now()
               WHERE comparison.project_id=? AND comparison.id=? AND comparison.status='pending'
                 AND (?='rejected' OR (EXISTS (SELECT 1 FROM record_versions version
                             WHERE version.project_id=comparison.project_id
                               AND version.version_id=comparison.regulation_chunk_version
                               AND version.superseded_at IS NULL)
                 AND EXISTS (SELECT 1 FROM record_versions version
                             WHERE version.project_id=comparison.project_id
                               AND version.version_id=comparison.rule_chunk_version
                               AND version.superseded_at IS NULL)))
               RETURNING id""",
            (status, reason, actor, project, identifier, status),
        ).fetchone()
        return row is not None
