"""Scope-preserving page directories, discovery inputs and batched lineage."""
# 工作台列表、发现输入和版本沿袭都在既定项目与范围下读取，避免按行反复补齐依赖。
import json
import logging
from uuid import uuid4

from ..core.logging import log_operation
from ..core.time import normalize_time
from .assertions_store import AssertionStore
from .pg_engine import translate
from .scoped_reads import EXCLUDED_INGEST_CHUNKS, ScopedReads, _snapshot_read, business_scope_snapshot
from .source_directory_fields import source_directory_from, source_metadata


LOG = logging.getLogger(__name__)

_DEFAULT_DASHBOARD_SCOPE = {
    'applicability': None, 'filters': None, 'valid_at': None, 'known_at': None,
    'include_unknown': True, 'kinds': None, 'ontology_scope': 'all',
    'ontology_ids': None, 'source_material': None,
}


class PageReads:
    def __init__(self, repository):
        self.repo = repository

    @_snapshot_read
    def dashboard(self, project, scope):
        """Aggregate qualified counts without loading or annotating record bodies."""
        self.repo.get_project(project)
        scope = scope or {}
        reads = ScopedReads(self.repo)
        selected = scope.get('kinds')
        # Validate even an empty kind selection before returning an empty result.
        reads._qualified(project, scope, kinds=selected)
        kinds = [kind for kind in ('document', 'entity', 'relation', 'attribute', 'chunk')
                 if selected is None or kind in selected]
        result = {'counts': {'document': 0, 'total_documents': 0, 'chunk': 0,
                             'entity': 0, 'relation': 0},
                  'types': {}, 'predicates': {}, 'unknown_validity': 0}
        if not kinds:
            return result
        branches, ctes, params = [], [], []
        if 'chunk' in kinds:
            ctes.append(EXCLUDED_INGEST_CHUNKS)
            params.append(project)
        entity_source = None
        if set(kinds) & {'relation', 'attribute'}:
            entity_source = 'dashboard_entities'
            entities, values = reads._base(project, {**scope, '_read_kinds': ['entity']})
            ctes.append("dashboard_entities AS MATERIALIZED (SELECT r.id FROM record_versions r "
                        "WHERE r.read_kind='entity' AND " + entities + ')')
            params.extend(values)
        # The unfiltered document branch uses the same qualified rows for both
        # counts. Other scopes can qualify the parsed proof differently.
        combined = all(key in _DEFAULT_DASHBOARD_SCOPE and value == _DEFAULT_DASHBOARD_SCOPE[key]
                       for key, value in scope.items())
        if combined:
            proof, proof_params, proof_ctes, proof_cte_params = self._parsed_document_proof(
                project, scope, kinds, 'r')
            ctes.extend(proof_ctes)
            params.extend(proof_cte_params)
        for kind in kinds:
            chunk_run_predicate = None
            if kind == 'chunk':
                chunk_run_predicate = """NOT EXISTS (SELECT 1 FROM excluded_chunks excluded
                    WHERE excluded.id=r.id AND excluded.version=r.version)"""
            qualified, values = reads._qualified(
                project, scope, kinds=[kind], entity_source=entity_source,
                chunk_run_predicate=chunk_run_predicate)
            typed = kind in ('entity', 'relation')
            group = "COALESCE(r.read_type,'')" if typed else 'NULL::text'
            parsed = '0::bigint'
            if combined and kind == 'document':
                parsed = f'count(*) FILTER (WHERE {proof})'
                params.extend(proof_params)
            branches.append(f"""SELECT '{kind}' AS kind,{group} AS type,
                count(*) AS total,count(*) FILTER (WHERE NOT r.valid_from_known) AS unknown,
                {parsed} AS parsed
                FROM record_versions r WHERE {qualified}""" + (' GROUP BY 2' if typed else ''))
            params.extend(values)
        prefix = 'WITH ' + ', '.join(ctes) + ' ' if ctes else ''
        operation = '项目概览分类及已解析资料统计' if combined else '项目概览分类统计'
        with self.repo.read_snapshot(disable_jit=True), log_operation(LOG, operation):
            rows = self.repo._db.execute(prefix + ' UNION ALL '.join(branches), params).fetchall()
        for row in rows:
            kind, total = row['kind'], row['total']
            key = 'total_documents' if kind == 'document' else kind
            if key in result['counts']:
                result['counts'][key] += total
            if kind in ('entity', 'relation'):
                result['types' if kind == 'entity' else 'predicates'][row['type']] = total
            if combined and kind == 'document':
                result['counts']['document'] = row['parsed']
            result['unknown_validity'] += row['unknown']
        if not combined and result['counts']['total_documents']:
            with log_operation(LOG, '项目概览已解析资料统计'):
                result['counts']['document'] = self._parsed_document_count(project, scope, kinds)
        return result

    def _parsed_document_count(self, project, scope, kinds):
        """Match visible documents to chunks or accepted assertion provenance."""
        reads = ScopedReads(self.repo)
        documents, params = reads._base(project, {**scope, '_read_kinds': ['document']}, 'd')
        proof, proof_params, ctes, cte_params = self._parsed_document_proof(project, scope, kinds, 'd')
        if not proof:
            return 0
        if 'chunk' in kinds:
            ctes.insert(0, EXCLUDED_INGEST_CHUNKS)
            cte_params.insert(0, project)
        prefix = 'WITH ' + ', '.join(ctes) + ' ' if ctes else ''
        with self.repo.read_snapshot(disable_jit=bool(prefix)):
            return self.repo._db.execute(f"{prefix}SELECT count(*) FROM record_versions d "
                f"WHERE d.read_kind='document' AND {documents} AND {proof}",
                [*cte_params, *params, *proof_params]).fetchone()[0]

    def _parsed_document_proof(self, project, scope, kinds, document_alias):
        reads = ScopedReads(self.repo)
        ctes, cte_params, params = [], [], []
        chunk_proof = fact_proof = ''
        facts = [kind for kind in ('entity', 'relation', 'attribute') if kind in kinds]
        if 'chunk' in kinds:
            # Skip payload inspection when there are no excluded versions. Under
            # low work_mem a large NOT IN subplan can rescan the exclusions for
            # every document. A primary-key probe bounds each check to one run.
            chunks, values = reads._base(project, {**scope, '_read_kinds': ['chunk']}, 'c',
                chunk_run_predicate="""CASE WHEN EXISTS (SELECT 1 FROM excluded_chunks) THEN NOT EXISTS (
                    SELECT 1 FROM ingest_runs pending WHERE pending.id=c.payload::jsonb#>>'{metadata,run_id}'
                    AND pending.project_id=c.project_id AND pending.status<>'completed'
                ) ELSE TRUE END""")
            # Keep the combined proof on the per-document source index.
            fence = ' OFFSET 0' if facts else ''
            chunk_proof = f"""EXISTS (SELECT 1 FROM record_versions c
                WHERE c.read_kind='chunk' AND c.payload::jsonb->>'source_id'={document_alias}.id AND {chunks}{fence})"""
            params.extend(values)
        if facts:
            qualified, values = reads._qualified(project, scope, kinds=facts)
            known = normalize_time(scope.get('known_at'))
            assertion_params = []
            if known is None:
                join, state, canonical = '', 'a.status', 'a.canonical_record_id'
            else:
                join = '''CROSS JOIN LATERAL (
                    SELECT e.to_status,e.canonical_record_id FROM assertion_events e
                    WHERE e.project_id=a.project_id AND e.assertion_id=a.id AND e.created_at<=?
                    ORDER BY e.decision_version DESC LIMIT 1) event'''
                state, canonical = 'event.to_status', 'event.canonical_record_id'
                assertion_params.append(known)
            assertions = f"""FROM assertions a {join}
                WHERE a.project_id=? AND {state}='accepted'
                  AND EXISTS (SELECT 1 FROM record_versions r
                    WHERE r.id={canonical} AND {qualified})"""
            assertion_params.extend([project, *values])
            if chunk_proof:
                ctes.append(f'asserted_docs AS MATERIALIZED (SELECT DISTINCT a.document_id {assertions})')
                cte_params.extend(assertion_params)
                fact_proof = f'CASE WHEN {document_alias}.id IN (SELECT document_id FROM asserted_docs) THEN TRUE ELSE {chunk_proof} END'
            else:
                fact_proof = f'EXISTS (SELECT 1 {assertions} AND a.document_id={document_alias}.id)'
                params.extend(assertion_params)
        return fact_proof or chunk_proof, params, ctes, cte_params

    @_snapshot_read
    def reclassify_inputs(self, project, scope, current_ontology_id, *, sample_limit=20):
        """Count every qualified knowledge group and transfer bounded samples.

        Rank only compact identities in PostgreSQL. Sample text scalars are
        fetched after the per-group bound, never with full record payloads.
        """
        if type(sample_limit) is not int or not 1 <= sample_limit <= 100:
            raise ValueError('重分类分组样本上限必须在 1 到 100 之间')
        self.repo.get_project(project)
        scope = scope or {}
        reads = ScopedReads(self.repo)
        kinds = ['entity', 'relation', 'attribute']
        if scope.get('kinds') is not None:
            kinds = [kind for kind in kinds if kind in scope['kinds']]
        if not kinds:
            return {'total_records': 0, 'groups': []}
        branches, params = [], []
        for kind in kinds:
            # A complete grouping benefits from ordinary endpoint semi-joins;
            # unlike keyset pages it must not fence each endpoint with OFFSET.
            qualified, values = reads._qualified(project, scope, kinds=[kind])
            branches.append('''SELECT r.id,r.version,r.version_id,r.read_kind AS kind,
                    r.read_type AS type,NULLIF(r.read_type,'') AS group_type,
                    NULLIF(r.payload::jsonb->>'ontology_id','') AS ontology_id
                FROM record_versions r WHERE ''' + qualified)
            params.extend(values)
        rows = self.repo._db.execute('''WITH qualified AS (
            ''' + ' UNION ALL '.join(branches) + '''
        ), ranked AS (
            SELECT q.*,row_number() OVER (
                PARTITION BY ontology_id,kind,group_type ORDER BY id,version) AS position
            FROM qualified q
        ) SELECT ontology_id,kind,
            max(type) FILTER (WHERE position=1) AS type,count(*) AS record_count,
            array_agg(version_id ORDER BY id,version) FILTER (
                WHERE ontology_id IS DISTINCT FROM ? AND position<=?) AS sample_version_ids
          FROM ranked GROUP BY ontology_id,kind,group_type
          ORDER BY ontology_id NULLS FIRST,kind,group_type NULLS FIRST''',
            [*params, current_ontology_id, sample_limit]).fetchall()
        groups = [dict(row) for row in rows]
        version_ids = [version for group in groups for version in (group['sample_version_ids'] or [])]
        samples = {}
        if version_ids:
            samples = {row['version_id']: {'id': row['id'], 'version': row['version'], 'text': row['text']}
                for row in self.repo._db.execute('''SELECT version_id,id,version,payload::jsonb->>'text' AS text
                    FROM record_versions WHERE project_id=? AND version_id=ANY(?::text[])''',
                    (project, version_ids)).fetchall()}
        for group in groups:
            group['records'] = [samples[version] for version in group.pop('sample_version_ids') or []]
        return {'total_records': sum(group['record_count'] for group in groups), 'groups': groups}

    @_snapshot_read
    def metadata_groups(self, project, scope):
        """Stream metadata alone, weighting equal objects by their record count."""
        self.repo.get_project(project)
        with business_scope_snapshot(self.repo, scope):
            sql, params = ScopedReads(self.repo)._qualified(
                project, {**scope, 'filters': None})
            query = '''SELECT (r.payload::jsonb->'metadata')::text AS metadata,
                    count(*) AS records FROM record_versions r WHERE ''' + sql + '''
                GROUP BY r.payload::jsonb->'metadata' ORDER BY min(r.id),min(r.version)'''
            with self.repo._db.raw.cursor(name='metadata_facets_' + uuid4().hex) as cursor:
                cursor.itersize = 200
                cursor.execute(translate(query), params)
                for row in cursor:
                    yield json.loads(row['metadata']) if row['metadata'] else {}, row['records']

    @_snapshot_read
    def regulatory_issuer_options(self, project, known_at, query):
        self.repo.get_project(project)
        field = source_metadata('r', 'regulatory_issuer', 'directory')
        issuer = "value.raw#>>'{}'"
        category = {'field': 'metadata.material_category', 'op': 'eq', 'value': 'regulatory'}
        sql, params = ScopedReads(self.repo)._qualified(
            project, {'known_at': known_at, 'filters': category}, kinds=['document'], source_fields='directory')
        # With compact fields, query compilation can cost more than the scan.
        with self.repo.read_snapshot(disable_jit=True):
            rows = self.repo._db.execute(f"""SELECT {issuer} AS issuer
                FROM {source_directory_from()}
                CROSS JOIN LATERAL (SELECT {field} AS raw OFFSET 0) value
                WHERE {sql} AND jsonb_typeof(value.raw)='string' AND btrim({issuer})<>''
                  AND strpos(lower({issuer}),lower(?))>0
                GROUP BY {issuer} ORDER BY {issuer} LIMIT 51""", [*params, query]).fetchall()
        return {'values': [row['issuer'] for row in rows[:50]], 'has_more': len(rows) > 50}

    @_snapshot_read
    def discovery_directory(self, project, *, dependencies=False):
        """Read current candidate identities and states without loading evidence."""
        self.repo.get_project(project)
        extra = ',i.subject_id,i.object_id,i.entity_id,d.title AS document_title' if dependencies else ''
        fields = ',subject_id text, object_id text, entity_id text' if dependencies else ''
        sql = """
            WITH docs AS NOT MATERIALIZED (
                SELECT r.id, m.title, m.discovery_candidates AS items
                FROM record_versions r
                CROSS JOIN LATERAL jsonb_to_record(r.payload::jsonb->'metadata')
                    AS m(discovery_candidates jsonb, title text, _deleted boolean)
                WHERE r.project_id=? AND r.read_kind='document' AND r.read_visible
                    AND r.superseded_at IS NULL AND m._deleted IS NOT TRUE
            )
            SELECT i.id,i.kind,i.proposed_type,i.iri,d.id AS document_id,
                a.id AS assertion_id,a.status AS assertion_status,a.document_id AS assertion_document_id,
                a.document_version_id AS assertion_document_version_id,
                (rv.id IS NOT NULL) AS materialized """ + extra + """
            FROM docs d CROSS JOIN LATERAL jsonb_to_recordset(
                CASE WHEN jsonb_typeof(d.items)='array' THEN d.items ELSE '[]'::jsonb END)
                AS i(id text, kind text, proposed_type text, iri text """ + fields + """)
            LEFT JOIN assertions a ON a.project_id=? AND a.id=i.id
            LEFT JOIN record_versions rv ON a.status='accepted' AND rv.project_id=?
                AND rv.id=a.canonical_record_id AND rv.superseded_at IS NULL AND rv.read_visible
            WHERE i.kind IN ('entity','attribute','relation')
        """
        # A server cursor bounds each FETCH and its wire buffer while retaining
        # the same read-only snapshot for lifecycle counts and page details.
        with self.repo._db.raw.cursor(name='discovery_directory_' + uuid4().hex) as cursor:
            cursor.itersize = 8192
            cursor.execute(translate(sql), (project, project, project))
            rows = list(cursor)
        return rows, [{'metadata': {'discovery_candidate_ids': [
            row['id'] for row in rows if row['materialized']]}}]

    @_snapshot_read
    def discovery_inputs(self, project, *, include_assertion_payload=True,
                         document_id=None, run_id=None, batch_id=None, document_ids=None):
        """Read candidate-bearing documents and only their materialized facts."""
        self.repo.get_project(project)
        filters, params = [], [project]
        if document_ids is not None:
            filters.append('id=ANY(?::text[])')
            params.append(list(document_ids))
        elif document_id is not None:
            filters.append('id=?')
            params.append(document_id)
        elif run_id is not None:
            filters.append('id IN (SELECT document_id FROM ingest_runs WHERE project_id=? AND id=?)')
            params.extend((project, run_id))
        elif batch_id is not None:
            filters.append("""id IN (SELECT COALESCE(result_document_id,document_id)
                FROM ingest_batch_items WHERE project_id=? AND batch_id=? AND status='succeeded')""")
            params.extend((project, batch_id))
        scope = ' AND '.join(filters) or 'TRUE'
        rows = self.repo._db.execute('''WITH documents AS MATERIALIZED (
            SELECT project_id,id,version,version_id,recorded_at,superseded_at,payload::jsonb AS body
            FROM record_versions WHERE project_id=? AND superseded_at IS NULL
              AND read_kind='document' AND read_visible
              AND ''' + scope + '''
              AND strpos(payload::text, '"discovery_candidates"')>0
        ) SELECT project_id,id,version,version_id,
            recorded_at,superseded_at,
            jsonb_build_object('id',id,'kind','document',
                'valid_from',body->'valid_from',
                'valid_until',body->'valid_until',
                'metadata',jsonb_build_object('title',COALESCE(body#>>'{metadata,title}',id),
                    'effective_time_source',body#>'{metadata,effective_time_source}',
                    'discovery_candidates',body#>'{metadata,discovery_candidates}'))::text AS payload
            FROM documents WHERE jsonb_typeof(body#>'{metadata,discovery_candidates}')='array'
            ORDER BY id''', params).fetchall()
        return self._discovery_candidate_inputs(
            project, rows, include_assertion_payload=include_assertion_payload)

    @_snapshot_read
    def discovery_selection_inputs(self, project, candidate_ids):
        """Project only selected candidates and their referenced endpoints."""
        rows = self.repo._db.execute('''WITH documents AS MATERIALIZED (
            SELECT id,project_id,version,version_id,recorded_at,superseded_at,
                   payload::jsonb AS body
              FROM record_versions WHERE project_id=? AND superseded_at IS NULL
                AND read_kind='document' AND read_visible
        ), items AS MATERIALIZED (
            SELECT documents.id AS document_id, item, position
              FROM documents CROSS JOIN LATERAL jsonb_array_elements(
                  CASE WHEN jsonb_typeof(body#>'{metadata,discovery_candidates}')='array'
                       THEN body#>'{metadata,discovery_candidates}' ELSE '[]'::jsonb END
              ) WITH ORDINALITY AS candidate(item,position)
        ), selected AS (SELECT unnest(?::text[]) AS id),
        wanted AS (
            SELECT id FROM selected UNION
            SELECT endpoint.id FROM items JOIN selected ON selected.id=items.item->>'id'
            CROSS JOIN LATERAL (VALUES (item->>'subject_id'),(item->>'object_id'),
                                       (item->>'entity_id')) AS endpoint(id)
            WHERE endpoint.id IS NOT NULL
        ), picked AS (
            SELECT document_id, jsonb_agg(item ORDER BY position) AS candidates
            FROM items JOIN wanted ON wanted.id=item->>'id' GROUP BY document_id
        ) SELECT project_id,id,version,version_id,recorded_at,superseded_at,
            jsonb_build_object('id',id,'kind','document',
                'valid_from',body->'valid_from','valid_until',body->'valid_until',
                'metadata',jsonb_build_object('title',COALESCE(body#>>'{metadata,title}',id),
                    'effective_time_source',body#>'{metadata,effective_time_source}',
                    'discovery_candidates',picked.candidates))::text AS payload
          FROM documents JOIN picked ON picked.document_id=documents.id ORDER BY id
        ''', (project, list(candidate_ids))).fetchall()
        return self._discovery_candidate_inputs(project, rows)

    def _discovery_candidate_inputs(self, project, rows, *, include_assertion_payload=True):
        documents = [self.repo._record(row) for row in rows]
        ids = list(dict.fromkeys(item['id'] for doc in documents
            for item in doc['metadata']['discovery_candidates']
            if item.get('kind') in {'entity','relation','attribute'} and item.get('id')))
        if not ids:
            return {'documents': documents, 'assertions': [], 'materialized': []}
        columns = '*' if include_assertion_payload else (
            'id, kind, document_id, document_version_id, chunk_id, start_char, end_char, '
            'status, canonical_record_id')
        decode = AssertionStore._assertion if include_assertion_payload else dict
        assertions = [decode(row) for row in self.repo._db.execute(
            f'SELECT {columns} FROM assertions WHERE project_id=? AND id=ANY(?::text[])',
            (project, ids)).fetchall()]
        visible = {row['id'] for row in self.repo._db.execute('''SELECT id FROM record_versions
            WHERE project_id=? AND superseded_at IS NULL AND read_visible
              AND id=ANY(?::text[])''', (project, list({x['canonical_record_id'] for x in assertions
                  if x['status']=='accepted' and x.get('canonical_record_id')}))).fetchall()}
        materialized = [{'kind':x['kind'],'metadata':{'discovery_candidate_ids':[x['id']]}}
            for x in assertions if x['status']=='accepted' and x.get('canonical_record_id') in visible]
        return {'documents':documents,'assertions':assertions,'materialized':materialized}

    @_snapshot_read
    def intake_dependency_signature(self, project, draft_id):
        """Fingerprint the row versions that can change a reusable intake plan.

        The caller owns a PostgreSQL snapshot. Row transaction IDs cover updates
        to payloads and decisions without transferring those payloads to Python.
        Current record versions include both source scope and formal fact context.
        """
        row = self.repo._db.execute('''
            WITH scope AS (SELECT ?::text AS p, ?::text AS d), dependencies AS (
                SELECT jsonb_build_array('project', id, xmin::text) AS token
                  FROM projects, scope WHERE id=p
                UNION ALL
                SELECT jsonb_build_array('current-record', version_id, xmin::text)
                  FROM record_versions, scope WHERE project_id=p AND superseded_at IS NULL
                UNION ALL
                SELECT jsonb_build_array('assertion', id, xmin::text, decision_version)
                  FROM assertions, scope WHERE project_id=p
                UNION ALL
                SELECT jsonb_build_array('run', id, xmin::text)
                  FROM artifacts, scope WHERE project_id=p
                    AND kind IN ('ontology_discovery_run','candidate_term_bindings')
                UNION ALL
                SELECT jsonb_build_array('ontology', id, revision)
                  FROM (SELECT id, xmin::text AS revision FROM ontologies, scope
                        WHERE project_id=p ORDER BY seq DESC LIMIT 1) latest
                UNION ALL
                SELECT jsonb_build_array('draft', id, xmin::text, revision)
                  FROM ontology_drafts, scope WHERE project_id=p AND id=d
                UNION ALL
                SELECT jsonb_build_array('operation', id, xmin::text)
                  FROM ontology_operations, scope WHERE project_id=p AND draft_id=d
            )
            SELECT encode(sha256(convert_to(
                coalesce(jsonb_agg(token ORDER BY token)::text, '[]'), 'UTF8')), 'hex') AS signature
            FROM dependencies
            ''', (project, draft_id)).fetchone()
        return row['signature']

    @_snapshot_read
    def discovery_candidate_ids(self, project, candidate_ids, *, batch_id=None, run_id=None):
        """Verify current candidates against immutable extraction anchors in one query.

        Assertions pin the ingestion receipt and a chunk identity, not a chunk
        version. As in provenance tracing, only a unique historical chunk for
        that receipt proves the originating run. Neither a current chunk nor
        the final document version can substitute for this source chain.
        """
        self.repo.get_project(project)
        if not candidate_ids:
            return set()
        rows = self.repo._db.execute('''WITH anchored AS MATERIALIZED (
            SELECT a.id,a.document_id,a.document_version_id,
                c.payload::jsonb AS chunk,
                count(*) OVER (PARTITION BY a.id) AS chunk_versions
            FROM assertions a JOIN record_versions c
              ON c.project_id=a.project_id AND c.id=a.chunk_id AND c.read_kind='chunk'
             AND c.payload::jsonb#>>'{metadata,source_version_id}'=a.document_version_id
            WHERE a.project_id=? AND a.id=ANY(?::text[])
        ) SELECT a.id FROM anchored a
          JOIN record_versions current_doc ON current_doc.project_id=?
            AND current_doc.id=a.document_id AND current_doc.superseded_at IS NULL
            AND current_doc.read_kind='document' AND current_doc.read_visible
          JOIN ingest_runs r ON r.project_id=current_doc.project_id
            AND r.id=current_doc.payload::jsonb#>>'{metadata,run_id}'
            AND r.document_id=a.document_id AND r.document_version_id=a.document_version_id
          JOIN record_versions receipt ON receipt.project_id=r.project_id
            AND receipt.id=r.document_id AND receipt.version_id=r.document_version_id
            AND receipt.read_kind='document'
          WHERE a.chunk_versions=1 AND a.chunk->>'source_id'=a.document_id
            AND (r.id=a.chunk#>>'{metadata,run_id}' OR (
                r.status='completed'
                AND current_doc.payload::jsonb#>>'{metadata,discovery_import,source_version_id}'=receipt.version_id
                AND receipt.payload::jsonb#>>'{metadata,run_id}'=a.chunk#>>'{metadata,run_id}'
                AND EXISTS (SELECT 1 FROM ingest_runs original WHERE original.project_id=r.project_id
                    AND original.document_id=r.document_id AND original.id=a.chunk#>>'{metadata,run_id}')
            ))
            AND (?::text IS NULL OR r.id=?)
            AND (?::text IS NULL OR EXISTS (
                SELECT 1 FROM ingest_batch_items i JOIN ingest_batches b
                  ON b.project_id=i.project_id AND b.id=i.batch_id
                WHERE i.project_id=r.project_id AND COALESCE(i.result_document_id,i.document_id)=r.document_id
                  AND i.batch_id=? AND i.status='succeeded'
                  AND receipt.payload::jsonb#>>'{metadata,batch_id}'=i.batch_id
                  AND receipt.payload::jsonb#>>'{metadata,batch_item_id}'=i.id
                  AND COALESCE(i.result_run_id,NULLIF(i.result->>'run_id',''),
                      i.result#>>'{document,metadata,run_id}')=r.id
            ))''', (project, list(dict.fromkeys(candidate_ids)), project,
                    run_id, run_id, batch_id, batch_id)).fetchall()
        return {row['id'] for row in rows}

    @staticmethod
    def _state_scope(scope, state):
        if state not in {'all','ready','processing','failed'}:
            raise ValueError('无效的资料处理状态')
        result = dict(scope or {})
        if state == 'all':
            return result
        field = 'metadata.status'
        predicate = ({'field':field,'op':'eq','value':state} if state != 'ready' else
            {'or':[{'field':field,'op':'exists','value':False},
                   {'and':[{'field':field,'op':'ne','value':'failed'},
                           {'field':field,'op':'ne','value':'processing'}]}]})
        result['filters'] = {'and':[result['filters'],predicate]} if result.get('filters') else predicate
        return result

    @_snapshot_read
    def sources(self, project, scope, *, limit=50, cursor=None, summary_only=False,
                state='all', document_id=None, query=''):
        if not isinstance(query,str) or len(query)>2000:
            raise ValueError('资料搜索词必须是最多 2000 字符的字符串')
        query=query.strip()
        scope=scope or {}
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError('资料目录分页上限必须在 1 到 200 之间')
        if document_id is not None and (not isinstance(document_id,str) or not document_id or len(document_id)>1000):
            raise ValueError('无效的资料 ID')
        reads=ScopedReads(self.repo)
        self.repo.get_project(project)
        if scope.get('kinds') is not None and 'document' not in scope['kinds']:
            return {'documents':[],'total':0,'next_cursor':None,
                    'counts':{'all':0,'ready':0,'processing':0,'failed':0}}
        base,params=reads._qualified(project,scope,kinds=['document'],query=query,source_fields='directory')
        status = source_metadata('r', 'status', 'directory')
        with self.repo.read_snapshot(disable_jit=True):
            states=self.repo._db.execute(f'''SELECT CASE ({status})#>>'{{}}'
                    WHEN 'failed' THEN 'failed' WHEN 'processing' THEN 'processing' ELSE 'ready' END AS state,
                    count(*) AS count FROM {source_directory_from()} WHERE {base} GROUP BY 1''',params).fetchall()
        counts={'all':0,'ready':0,'processing':0,'failed':0}
        for row in states:
            counts[row['state']]=row['count'];counts['all']+=row['count']
        selected=self._state_scope(scope,state)
        if document_id is not None:
            if cursor is not None:
                raise ValueError('单份资料定位不能携带分页游标')
            previous=selected.get('filters');point={'field':'id','op':'eq','value':document_id}
            selected['filters']={'and':[previous,point]} if previous else point
        # Directory state counts already cover the selected state in this snapshot.
        # Only an exact document lookup additionally narrows the result by ID.
        include_total=document_id is not None
        # Let the shared compiler validate and bind cursor identity/visibility.
        # This reads at most one bounded page; summary payload projection below
        # avoids transferring source bodies and extraction metadata.
        if not summary_only:
            page=reads.page(project,selected,kinds=['document'],after=cursor,limit=limit,
                            query=query,include_total=include_total,source_directory=True)
        else:
            page=self._source_metadata_page(reads,project,selected,cursor,limit,query=query,
                                            include_total=include_total)
        docs=page['records']
        if query and not summary_only:
            from ..domain.search_match import explain_match
            for doc in docs:
                doc['match']=explain_match(doc,query,text=doc.get('text') or '',channels=['keyword'])
        self._source_derivatives(project,scope or {},docs)
        self._source_processing_tasks(project,scope,docs)
        total=page['total'] if include_total else counts[state]
        return {'documents':docs,'total':total,'next_cursor':page['next_cursor'],'counts':counts}

    @_snapshot_read
    def source_summaries(self, project, scope, document_ids, *, headers_only=False,
                         qualified_versions=None):
        """Hydrate at most 100 qualified parent summaries without source bodies."""
        ids=list(dict.fromkeys(document_ids))
        if len(ids)>100:
            raise ValueError('资料摘要批次最多 100 份')
        if not ids:
            return []
        self.repo.get_project(project)
        table=source_directory_from()
        if qualified_versions is not None and self.repo._is_read_view and not headers_only:
            # These versions were qualified on this read view before pagination.
            table='record_versions r'
            sql="r.project_id=? AND r.read_kind='document' AND r.version_id=ANY(?::text[])"
            params=[project,qualified_versions]
        else:
            sql,params=ScopedReads(self.repo)._qualified(project,scope,kinds=['document'],source_fields='directory')
        if headers_only:
            status = source_metadata('r', 'status', 'directory')
            rows = self.repo._db.execute(f'''SELECT r.id,r.version_id,CASE ({status})#>>'{{}}'
                WHEN 'failed' THEN 'failed' WHEN 'processing' THEN 'processing' ELSE 'ready' END AS state
                FROM {table} WHERE {sql} AND r.id=ANY(?::text[])''', [*params,ids]).fetchall()
            return [dict(row) for row in rows]
        fields=('title','source_file','source_format','source_size_bytes','document_parser',
                'original_zip_name','package_single_document',
                'page_count','source_document_version_id','status','applicability',
                'batch_id','batch_item_id','active_stage','durable_task_id','extraction_mode',
                'material_category','regulatory_type','regulatory_issuer','regulatory_number','regulatory_edition','regulatory_source_url')
        metadata=','.join("'"+key+"',r.body#>'{metadata,"+key+"}'" for key in fields)
        rows=self.repo._db.execute('''WITH documents AS MATERIALIZED (
            SELECT r.project_id,r.id,r.version,r.version_id,r.recorded_at,r.superseded_at,
                r.payload::jsonb AS body FROM '''+table+''' WHERE '''+sql+'''
                AND r.id=ANY(?::text[])
        ) SELECT r.project_id,r.id,r.version,r.version_id,r.recorded_at,r.superseded_at,
            jsonb_build_object('id',r.id,'kind','document','valid_from',r.body->'valid_from',
            'valid_until',r.body->'valid_until','metadata',jsonb_strip_nulls(jsonb_build_object('''+
            metadata+''')))::text AS payload FROM documents r''',[*params,ids]).fetchall()
        docs=[self.repo._record(row) for row in rows]
        self._source_processing_tasks(project,scope,docs)
        return docs

    @_snapshot_read
    def chunk_texts(self, project, version_ids):
        """Read text for the already qualified source matches in this snapshot."""
        ids = list(dict.fromkeys(version_ids))
        if len(ids) > 100:
            raise ValueError('资料命中正文批次最多 100 条')
        if not ids:
            return {}
        rows = self.repo._db.execute('''SELECT version_id,COALESCE(payload::jsonb->>'text','') AS chunk_text
            FROM record_versions WHERE project_id=? AND read_kind='chunk' AND version_id=ANY(?::text[])''',
            (project,ids)).fetchall()
        return {row['version_id']: row['chunk_text'] for row in rows}

    def _source_processing_tasks(self, project, scope, docs):
        # An in-flight or failed generation can coexist with the saved document.
        if not docs or (scope or {}).get('known_at'):
            return
        rows=self.repo._db.execute('''SELECT DISTINCT ON (document_id)
                i.document_id,i.batch_id,i.id AS batch_item_id,i.status,i.stage,i.public_error,
                COALESCE(i.options_json::jsonb->>'extraction_mode',b.settings_json::jsonb->>'extraction_mode') AS extraction_mode
            FROM ingest_batch_items i JOIN ingest_batches b ON b.project_id=i.project_id AND b.id=i.batch_id
            WHERE i.project_id=? AND i.document_id=ANY(?::text[])
            ORDER BY i.document_id,i.document_generation DESC,i.created_at DESC,i.id DESC''',
            (project,[doc['id'] for doc in docs])).fetchall()
        tasks={row['document_id']:dict(row) for row in rows}
        for doc in docs:
            task=tasks.get(doc['id'])
            if task and task['status'] in ('pending','running','retry_wait','interrupted','failed'):
                doc['processing_task']=task

    def _source_metadata_page(self, reads, project, scope, cursor, limit, *, query, include_total):
        # Reuse the keyset validation without reading the authoritative bodies.
        page=reads.page(project,scope,kinds=['document'],after=cursor,limit=limit,compact_graph=True,
                        query=query,include_total=include_total,source_directory=True)
        ids=[row['version_id'] for row in page['records']]
        if not ids:
            page['records']=[]
            return page
        fields=('title','source_file','source_format','source_size_bytes','document_parser',
                'original_zip_name','package_single_document',
                'page_count','source_document_version_id','status','applicability',
                'batch_id','batch_item_id','active_stage','durable_task_id','extraction_mode',
                'material_category','regulatory_type','regulatory_issuer','regulatory_number','regulatory_edition','regulatory_source_url')
        metadata=','.join("'"+key+"',r.body#>'{metadata,"+key+"}'" for key in fields)
        # MATERIALIZED fences expression inlining: parse/decompress each large
        # document once, rather than once per projected metadata field.
        rows=self.repo._db.execute('''WITH documents AS MATERIALIZED (
            SELECT project_id,id,version,version_id,recorded_at,superseded_at,payload::jsonb AS body
            FROM record_versions WHERE project_id=? AND version_id=ANY(?::text[])
        ) SELECT r.project_id,r.id,r.version,r.version_id,
            r.recorded_at,r.superseded_at,jsonb_build_object('id',r.id,'kind','document',
                'valid_from',r.body->'valid_from','valid_until',r.body->'valid_until',
                'metadata',jsonb_strip_nulls(jsonb_build_object('''+metadata+''')))::text AS payload,
                CASE WHEN needle.q<>'' AND strpos(lower(COALESCE(r.body->>'text','')),lower(needle.q))>0
                    THEN substring(r.body->>'text' FROM greatest(1,strpos(lower(r.body->>'text'),lower(needle.q))-60) FOR 260)
                    ELSE '' END AS match_body,
                EXISTS(SELECT 1 FROM jsonb_array_elements_text(CASE WHEN jsonb_typeof(r.body#>'{metadata,aliases}')='array'
                    THEN r.body#>'{metadata,aliases}' ELSE '[]'::jsonb END) a
                    WHERE needle.q<>'' AND strpos(lower(a),lower(needle.q))>0) AS match_alias
            FROM documents r CROSS JOIN (SELECT ?::text AS q) needle''',
            (project,ids,query)).fetchall()
        from ..domain.search_match import explain_match
        by_id={}
        for row in rows:
            doc=self.repo._record(row)
            if query:doc['match']=explain_match(doc,query,text=row['match_body'],channels=['keyword'],
                extra_fields=(['body'] if row['match_body'] else [])+(['aliases'] if row['match_alias'] else []))
            by_id[row['version_id']]=doc
        page['records']=[by_id[id] for id in ids]
        return page

    def _source_derivatives(self, project, scope, docs):
        for doc in docs:
            doc.update(derived_count=0,derived_breakdown={kind:0 for kind in ('entity','relation','attribute','chunk')},
                       derived_entities=[],derived_relations=[],derived_chunks=[])
        kinds=['entity','relation','attribute','chunk']
        if scope.get('kinds') is not None:
            kinds=[kind for kind in kinds if kind in scope['kinds']]
        if not docs or not kinds:
            return
        # Directory conditions qualify the parent documents already selected.
        # Derived records retain their own public scope qualification.
        derivative_scope={key:value for key,value in scope.items()
            if key not in {'_source_keyword_queries','_source_document_ids','_source_file_type'}}
        derivative_scope['_source_page_derivatives']=True
        sql,params=ScopedReads(self.repo)._qualified(project,derivative_scope,kinds=kinds,keyset=True)
        ids=[doc['id'] for doc in docs]
        known=normalize_time(scope.get('known_at'))
        if known is None:
            associations='''SELECT a.document_id,a.canonical_record_id FROM assertions a
                WHERE a.project_id=? AND a.document_id=ANY(?::text[])
                  AND a.status='accepted' AND a.canonical_record_id IS NOT NULL'''
            association_params=[project,ids]
        else:
            associations='''SELECT a.document_id,event.canonical_record_id FROM assertions a
                CROSS JOIN LATERAL (
                    SELECT e.to_status,e.canonical_record_id FROM assertion_events e
                    WHERE e.project_id=a.project_id AND e.assertion_id=a.id AND e.created_at<=?
                    ORDER BY e.decision_version DESC LIMIT 1
                ) event WHERE a.project_id=? AND a.document_id=ANY(?::text[])
                    AND event.to_status='accepted' AND event.canonical_record_id IS NOT NULL'''
            association_params=[known,project,ids]
        # Resolve chunks by source, then qualify only the linked versions.
        # Fence both lookups so a broad tag index is not rescanned per result.
        # LLVM compilation of the scoped predicates can dominate this bounded read.
        with self.repo.read_snapshot(disable_jit=True):
            rows=self.repo._db.execute('''WITH associations AS ('''+associations+'''), linked AS MATERIALIZED (
                SELECT a.document_id,r.id,r.version FROM associations a
                  JOIN record_versions r ON r.project_id=? AND r.id=a.canonical_record_id
                UNION
                SELECT requested.document_id,c.id,c.version
                FROM unnest(?::text[]) AS requested(document_id)
                CROSS JOIN LATERAL (
                    SELECT id,version FROM record_versions
                    WHERE project_id=? AND read_kind='chunk'
                      AND payload::jsonb->>'source_id'=requested.document_id
                    OFFSET 0
                ) c
            ), matches AS (
                SELECT l.document_id,r.read_kind AS kind,r.id,r.read_type AS type,r.read_text AS text,
                    count(*) OVER (PARTITION BY l.document_id,r.read_kind) AS total,
                    row_number() OVER (PARTITION BY l.document_id,r.read_kind ORDER BY r.id,r.version) AS position
                FROM linked l CROSS JOIN LATERAL (
                    SELECT v.* FROM record_versions v
                    WHERE v.project_id=? AND v.id=l.id AND v.version=l.version
                    OFFSET 0
                ) r
                WHERE '''+sql+'''
            ) SELECT document_id,kind,id,type,text,total FROM matches
              WHERE position<=CASE kind WHEN 'chunk' THEN 10 WHEN 'attribute' THEN 1 ELSE 20 END
              ORDER BY document_id,kind,position''', [*association_params,project,ids,project,project,*params]).fetchall()
        by_id={doc['id']:doc for doc in docs}
        for row in rows:
            doc=by_id[row['document_id']];kind=row['kind']
            doc['derived_breakdown'][kind]=row['total']
            if kind in ('entity','relation'):
                doc['derived_entities' if kind=='entity' else 'derived_relations'].append({'text':row['text'],'type':row['type']})
            elif kind=='chunk':
                doc['derived_chunks'].append({'id':row['id'],'text':row['text']})
        for doc in docs:
            doc['derived_count']=sum(doc['derived_breakdown'].values())

    @_snapshot_read
    def assertions_batch(self, project, record_ids, *, per_record_limit=200):
        if (not isinstance(record_ids,(list,tuple)) or not 1<=len(record_ids)<=100
                or any(not isinstance(id,str) or not id or len(id)>1000 for id in record_ids)):
            raise ValueError('批量来源查询需要 1 到 100 个有效记录 ID')
        if type(per_record_limit) is not int or not 1<=per_record_limit<=200:
            raise ValueError('无效的单条来源上限')
        ids=list(dict.fromkeys(record_ids));self.repo.get_project(project)
        rows=self.repo._db.execute('''SELECT requested.id AS requested_record,a.*
            FROM unnest(?::text[]) requested(id) CROSS JOIN LATERAL (
                SELECT id,status,canonical_record_id,created_at,count(*) OVER () AS matching_total
                FROM assertions WHERE project_id=? AND canonical_record_id=requested.id
                ORDER BY created_at,id LIMIT ?
            ) a ORDER BY requested.id,a.created_at,a.id''',
            (ids,project,per_record_limit)).fetchall()
        result={id:[] for id in ids};totals={id:0 for id in ids}
        for row in rows:
            id=row['requested_record']
            result[id].append({key:row[key] for key in ('id','status','canonical_record_id')})
            totals[id]=row['matching_total']
        return {'assertions_by_record':result,'total':sum(totals.values()),
                'truncated_record_ids':[id for id in ids if totals[id]>per_record_limit],
                'per_record_limit':per_record_limit}
