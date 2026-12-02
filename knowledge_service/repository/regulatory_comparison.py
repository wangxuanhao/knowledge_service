"""Persistence for versioned regulatory comparisons."""
# 对照结果和裁决定稿按版本保存，便于之后复核原始对照和审核结论。
from uuid import uuid4


class RegulatoryComparisonStore:
    def __init__(self, repository):
        self.db = repository._db

    def add(self, project, regulation, platform, requirement, rules, complete):
        match_id = str(uuid4())
        with self.db.transaction_scope():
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
                regulation_chunk_version=None, platform=None, requirement=None):
        filters = ['comparison.project_id=?']
        params = [project]
        if document is not None:
            filters.append('(regulation_document_id=? OR rule_document_id=?)')
            params.extend((document, document))
        for field, value in (('regulation_chunk_version', regulation_chunk_version),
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
        if status is not None:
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
        return [dict(row) for row in self.db.execute(
            """SELECT comparison.* FROM regulatory_comparisons comparison WHERE """
            + ' AND '.join(filters)
            + ' ORDER BY comparison.created_at DESC, comparison.id DESC LIMIT ? OFFSET ?',
            (*params, limit, offset),
        ).fetchall()]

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
