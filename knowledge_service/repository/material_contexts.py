"""Exact record-version and source-context pairs for material-scoped ranking."""
import json
import re
from uuid import uuid4

from .pg_engine import translate
from .scoped_reads import ScopedReads, _snapshot_read, business_scope_snapshot


def context_key(hit):
    return (hit.get('version_id'), hit.get('support_context_id'), hit.get('support_context_version'))


class MaterialContexts:
    def __init__(self, repository):
        self.repo = repository

    @staticmethod
    def _statement(project, scope, kinds, *, proof, exact=True):
        reads = ScopedReads(None)
        target_guard, target_params = ('TRUE', [])
        if proof:
            target_guard, target_params = reads._qualified(project, scope, kinds=kinds, keyset=True)
        direct, direct_params = reads._material_support_where(scope, 'r', 's')
        keys = 'r.version_id AS target_version, s.id, s.decision_version'
        details = (', r.id AS target_record_id, s.assertion_id, s.document_id, s.document_version_id, s.record_version_id, '
                   's.valid_from, s.valid_until, s.applicability') if proof else ''
        matched = f'''SELECT {keys}{details}{', NULL::text AS support_fact_id, NULL::text AS support_fact_version_id' if proof else ''}
            FROM targets r JOIN source_context_support s ON s.project_id=r.project_id AND s.record_id=r.id
            WHERE {direct}'''
        params = [*target_params, *direct_params]
        if 'entity' in kinds:
            fact_scope = {key: value for key, value in scope.items() if key not in {'filters', '_type_iris'}}
            fact_scope['_qualifying_fact'] = True
            fact, fact_params = reads._qualified(project, fact_scope, kinds=['relation', 'attribute'])
            fact = re.sub(r'\br\.', 'f.', fact)
            support, support_params = reads._material_support_where(scope, 'f', 's')
            matched += f''' UNION ALL SELECT {keys}{details}{', f.id, f.version_id' if proof else ''}
                FROM targets r JOIN record_versions f ON f.project_id=r.project_id AND
                    (f.read_subject_id=r.id OR (f.read_kind='relation' AND f.read_object_id=r.id))
                JOIN source_context_support s ON s.project_id=f.project_id AND s.record_id=f.id
                WHERE r.read_kind='entity' AND {fact} AND {support}'''
            params.extend([*fact_params, *support_params])

        # No body or provenance leaves PostgreSQL during the candidate scan.
        statement = f'''WITH targets AS MATERIALIZED (
                SELECT r.project_id,r.id,r.version_id,r.read_kind,r.read_attribute_fingerprint
                FROM record_versions r WHERE r.project_id=? AND r.version_id=ANY(?::text[])
                  AND {target_guard}
            ), matched AS ({matched})'''
        if proof and exact:
            statement += ''' SELECT matched.* FROM matched
                JOIN unnest(?::text[],?::text[],?::integer[]) AS requested(target_version,id,decision_version)
                USING(target_version,id,decision_version)'''
        elif proof:
            statement += ''' SELECT DISTINCT ON (target_version) * FROM matched
                ORDER BY target_version, support_fact_id NULLS FIRST, id, decision_version'''
        else:
            statement += ' SELECT * FROM matched'
        return statement, params

    @staticmethod
    def _proof(row):
        return {**{name: row[name] for name in (
            'id', 'target_record_id', 'assertion_id', 'document_id', 'document_version_id', 'record_version_id',
            'support_fact_id', 'support_fact_version_id', 'valid_from', 'valid_until')},
            'version': row['decision_version'], 'metadata': {'applicability': json.loads(row['applicability'])}}

    @_snapshot_read
    def representatives(self, project, scope, kinds, versions):
        """Attach one qualified reference for records selected without a ranked source."""
        versions = list(dict.fromkeys(versions))
        if not versions:
            return {}
        sql, params = self._statement(project, scope, kinds, proof=True, exact=False)
        proofs = {}
        with business_scope_snapshot(self.repo, scope):
            for start in range(0, len(versions), 256):
                rows = self.repo._db.execute(sql, [project, versions[start:start + 256], *params]).fetchall()
                for row in rows:
                    proof = self._proof(row)
                    del proof['target_record_id']
                    proofs[row['target_version']] = proof
        return proofs

    @_snapshot_read
    def batches(self, project, scope, kinds, *, batch_size=128):
        """Stream bounded allowlists using the same snapshot as record eligibility."""
        readers = ScopedReads(self.repo)
        sql, params = self._statement(project, scope, kinds, proof=False)
        with business_scope_snapshot(self.repo, scope):
            for versions in readers.version_id_batches(project, scope, kinds=kinds, batch_size=256):
                with self.repo._db.raw.cursor(name=f'material_contexts_{uuid4().hex}') as cursor:
                    cursor.execute(translate(sql), [project, versions, *params])
                    while rows := cursor.fetchmany(batch_size):
                        yield list(dict.fromkeys((row['target_version'], row['id'], row['decision_version'])
                                                 for row in rows))

    @_snapshot_read
    def confirm(self, project, scope, kinds, keys):
        """Re-check exact returned contexts after ranking and hydrate their frozen evidence."""
        keys = list(dict.fromkeys(keys))
        if not keys:
            return {}
        sql, params = self._statement(project, scope, kinds, proof=True)
        proofs = {}
        with business_scope_snapshot(self.repo, scope):
            for start in range(0, len(keys), 256):
                versions, contexts, decisions = map(list, zip(*keys[start:start + 256]))
                rows = self.repo._db.execute(sql, [project, list(dict.fromkeys(versions)), *params,
                                                   versions, contexts, decisions]).fetchall()
                for row in rows:
                    key = (row['target_version'], row['id'], row['decision_version'])
                    proofs[key] = self._proof(row)
        return proofs
