"""Persistence for versioned regulatory comparisons."""
# 对照结果和裁决定稿按版本保存，便于之后复核原始对照和审核结论。
import json
from uuid import uuid4

from ..core.time import utc_now
from .document_scope_correction import COMPARISON_REVIEW_PREFIX
from .source_directory_fields import source_directory_from, source_metadata


class RegulatoryComparisonStore:
    def __init__(self, repository):
        self.repository = repository
        self.db = repository._db

    def _current_versions(self, project, versions):
        versions = set(versions)
        return self._current_ids(project, versions) == versions

    def _current_ids(self, project, versions, *, watermark=None):
        bound = """AND COALESCE((SELECT min(event.seq) FROM projection_outbox event
                WHERE event.project_id=record.project_id AND event.version_id=record.version_id
                  AND event.operation='upsert'),0)<=?""" if watermark is not None else ''
        params = (project, sorted(versions))
        if watermark is not None:
            params += (watermark,)
        rows = self.db.execute("""SELECT version_id FROM record_versions record
            WHERE project_id=? AND version_id=ANY(?::text[]) AND superseded_at IS NULL
              AND payload::jsonb#>>'{metadata,_deleted}' IS DISTINCT FROM 'true'
            """ + bound + " ORDER BY version_id FOR SHARE", params).fetchall()
        return {row['version_id'] for row in rows}

    def has_numbered_articles(self, project, document):
        return self.db.execute("""SELECT 1 FROM record_versions
            WHERE project_id=? AND payload::jsonb->>'source_id'=? AND superseded_at IS NULL
              AND read_kind='chunk' AND read_visible AND payload::jsonb#>>'{metadata,article_number}' <> ''
            LIMIT 1""", (project, document)).fetchone() is not None

    def regulatory_document_ids(self, project, limit=1000):
        category = source_metadata('r', 'material_category', 'directory')
        rows = self.db.execute(f"""SELECT r.id FROM {source_directory_from()}
            WHERE r.project_id=? AND r.read_kind='document' AND r.read_visible AND r.superseded_at IS NULL
              AND ({category})='"regulatory"'::jsonb
            ORDER BY r.id LIMIT ?""", (project, limit + 1)).fetchall()
        return [row['id'] for row in rows] if len(rows) <= limit else None

    def add_synchronized(self, project, pairs, *, watermark=None, inserted=None):
        if not pairs:
            return 0
        with self.repository._project_write_transaction(project):
            versions = {row['version_id'] for law, rule, _ in pairs for row in (law, rule)}
            current = self._current_ids(project, versions, watermark=watermark)
            count = 0
            for law, rule, platform in pairs:
                law_version, rule_version = law['version_id'], rule['version_id']
                if law_version not in current or rule_version not in current:
                    continue
                # Discovery can add a pending candidate. Reviews and manual
                # corrections remain in the existing versioned records.
                saved = self.db.execute("""INSERT INTO regulatory_comparisons
                    (project_id, id, regulation_document_id, regulation_chunk_version,
                     rule_document_id, rule_chunk_version, platform, requirement)
                    SELECT ?,?,?,?,?,?,?,'' WHERE NOT EXISTS (
                        SELECT 1 FROM regulatory_comparisons existing
                        WHERE project_id=? AND regulation_chunk_version=? AND rule_chunk_version=?
                          AND (existing.platform=? OR existing.platform='')
                          AND (existing.status IN ('confirmed','rejected') OR existing.requirement=''))
                    ON CONFLICT DO NOTHING RETURNING id""",
                    (project, str(uuid4()), law['source_id'], law_version, rule['source_id'], rule_version,
                     platform, project, law_version, rule_version, platform)).fetchone()
                count += int(saved is not None)
                if saved is not None and inserted is not None:
                    inserted.append((saved['id'], law_version, rule_version))
            return count

    def add(self, project, regulation, platform, requirement, rules, complete):
        match_id = str(uuid4())
        rules = list(rules)
        with self.repository._project_write_transaction(project):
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
        with self.repository._project_write_transaction(project):
            if not self._current_versions(project, [rule['version_id'], *(row['version_id'] for row in regulations)]):
                return False
            for regulation in regulations:
                self.add(project, regulation, platform, requirement, [rule], complete)
        return True

    def _manual_platform(self, project, versions, platform, inferred_platform):
        if platform or not inferred_platform:
            return platform
        existing = self.db.execute("""SELECT 1 FROM regulatory_comparisons
            WHERE project_id=? AND regulation_chunk_version=? AND rule_chunk_version=?
              AND platform='' AND requirement=''""", (project, *versions)).fetchone()
        return '' if existing else inferred_platform

    def link(self, project, regulation, rule, platform, reason, actor, *, inferred_platform=''):
        versions = (regulation['version_id'], rule['version_id'])
        with self.repository._project_write_transaction(project):
            if versions[0] == versions[1] or not self._current_versions(project, versions):
                return False
            platform = self._manual_platform(project, versions, platform, inferred_platform)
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
        with self.repository._project_write_transaction(project):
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

    def _unready_documents(self, project, comparisons):
        # Check each distinct parent once. Legacy chunk-only records have no
        # directory entry and keep their original review behaviour.
        documents = {row[field] for row in comparisons
                     for field in ('regulation_document_id', 'rule_document_id') if row[field]}
        if not documents:
            return set()
        status = source_metadata('r', 'status', 'directory')
        rows = self.db.execute(f"""SELECT r.id FROM {source_directory_from()}
            WHERE r.project_id=? AND r.id=ANY(?::text[]) AND r.read_kind='document'
              AND r.superseded_at IS NULL AND (NOT r.read_visible OR r.read_quarantined
                  OR ({status}) IS DISTINCT FROM '"ready"'::jsonb)""",
            (project, sorted(documents))).fetchall()
        return {row['id'] for row in rows}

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
            filters.append("""((comparison.status='pending' AND scope_review.id IS NULL
                AND EXISTS (SELECT 1 FROM record_versions law WHERE law.project_id=comparison.project_id
                     AND law.version_id=comparison.regulation_chunk_version AND law.superseded_at IS NULL AND law.read_visible)
                AND EXISTS (SELECT 1 FROM record_versions rule WHERE rule.project_id=comparison.project_id
                     AND rule.version_id=comparison.rule_chunk_version AND rule.superseded_at IS NULL AND rule.read_visible))
                OR (comparison.status<>'rejected' AND scope_review.payload::jsonb->>'status'='needs_review'))""")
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
        result = [{**dict(row), 'scope_review': json.loads(row['scope_review']) if row['scope_review'] else None}
                  for row in rows]
        pending = [row for row in result if row['status'] == 'pending']
        unavailable = self._unready_documents(project, pending)
        for row in pending:
            blocked = [side for side in ('regulation', 'rule') if row[side + '_document_id'] in unavailable]
            if blocked:
                row['unready_sources'] = blocked
        return result

    def finish_scope_review(self, project, identifier, expected_document_version_id, reason, actor):
        review_id = COMPARISON_REVIEW_PREFIX + project + ':' + identifier
        with self.repository._project_write_transaction(project):
            row = self.db.execute("""UPDATE artifacts SET payload=(payload::jsonb || jsonb_build_object(
                'status','reviewed', 'reviewed_at',?::text, 'reviewed_by',?::text, 'review_reason',?::text))::text
                WHERE project_id=? AND kind='regulatory_comparison_scope_review' AND id=?
                  AND payload::jsonb->>'status'='needs_review'
                  AND payload::jsonb->>'document_version_id'=?
                RETURNING payload""",
                (utc_now(), actor, reason, project, review_id, expected_document_version_id)).fetchone()
        return json.loads(row['payload']) if row else None

    def decide(self, project, identifier, status, reason, actor):
        with self.repository._project_write_transaction(project):
            if status == 'confirmed':
                pair = self.db.execute("""SELECT regulation_document_id, rule_document_id
                    FROM regulatory_comparisons WHERE project_id=? AND id=? AND status='pending'
                    FOR UPDATE""", (project, identifier)).fetchone()
                if not pair or self._unready_documents(project, [pair]):
                    return False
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

    def confirm_selected(self, project, identifiers, actor):
        with self.repository._project_write_transaction(project):
            rows = self.db.execute("""SELECT comparison.id, comparison.regulation_chunk_version,
                    comparison.rule_chunk_version, comparison.regulation_document_id, comparison.rule_document_id
                FROM regulatory_comparisons comparison
                JOIN record_versions law ON law.project_id=comparison.project_id
                    AND law.version_id=comparison.regulation_chunk_version AND law.read_visible
                JOIN record_versions rule ON rule.project_id=comparison.project_id
                    AND rule.version_id=comparison.rule_chunk_version AND rule.read_visible
                WHERE comparison.project_id=? AND comparison.id=ANY(?::text[]) AND comparison.status='pending'
                  AND NOT EXISTS (SELECT 1 FROM artifacts review
                      WHERE review.project_id=comparison.project_id AND review.kind='regulatory_comparison_scope_review'
                        AND review.id=? || comparison.project_id || ':' || comparison.id)
                ORDER BY comparison.id FOR UPDATE OF comparison""",
                (project, identifiers, COMPARISON_REVIEW_PREFIX)).fetchall()
            if not rows:
                return set()
            fields = ('regulation_chunk_version', 'rule_chunk_version')
            current = self._current_ids(project, {row[field] for row in rows for field in fields})
            unavailable = self._unready_documents(project, rows)
            eligible = [row['id'] for row in rows if all(row[field] in current for field in fields)
                        and row['regulation_document_id'] not in unavailable
                        and row['rule_document_id'] not in unavailable]
            if not eligible:
                return set()
            confirmed = self.db.execute("""UPDATE regulatory_comparisons
                SET status='confirmed', reason='批量确认关联', reviewed_by=?, reviewed_at=now()
                WHERE project_id=? AND id=ANY(?::text[]) RETURNING id""",
                (actor, project, eligible)).fetchall()
            return {row['id'] for row in confirmed}

    def revoke(self, project, identifier, reason, actor):
        with self.repository._project_write_transaction(project):
            row = self.db.execute("""SELECT reason,reviewed_by,reviewed_at FROM regulatory_comparisons
                WHERE project_id=? AND id=? AND status='confirmed' FOR UPDATE""", (project, identifier)).fetchone()
            if row is None:
                return False
            updated = self.db.execute("""UPDATE regulatory_comparisons
                SET status='rejected', reason=?, reviewed_by=?, reviewed_at=now()
                WHERE project_id=? AND id=? RETURNING reviewed_at""", (reason, actor, project, identifier)).fetchone()
            self.repository.save_artifact('regulatory_comparison_revocation', {
                'id': 'comparison-revocation:' + identifier, 'project_id': project, 'comparison_id': identifier,
                'previous': dict(row), 'reason': reason, 'actor': actor, 'recorded_at': updated['reviewed_at'],
            })
            return True

    def replace(self, project, identifier, regulation, rule, platform, reason, actor, *, inferred_platform=''):
        versions = regulation['version_id'], rule['version_id']
        with self.repository._project_write_transaction(project):
            platform = self._manual_platform(project, versions, platform, inferred_platform)
            rows = self.db.execute("""SELECT id, status, regulation_chunk_version, rule_chunk_version
                FROM regulatory_comparisons WHERE project_id=? AND (id=? OR (
                    regulation_chunk_version=? AND rule_chunk_version=? AND platform=? AND requirement=''))
                ORDER BY id FOR UPDATE""", (project, identifier, *versions, platform)).fetchall()
            original = next((row for row in rows if row['id'] == identifier), None)
            if (original is None or original['status'] != 'confirmed' or
                    (original['regulation_chunk_version'], original['rule_chunk_version']) == versions):
                return False
            if not self.link(project, regulation, rule, platform, reason, actor):
                return False
            if not self.revoke(project, identifier, reason, actor):
                raise RuntimeError('原关联状态已变化，更正未保存。')
            return True
