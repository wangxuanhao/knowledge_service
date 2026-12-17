"""Bounded, authoritative scoped reads shared by retrieval and graph sessions."""
# 检索与图谱共享 PostgreSQL 的权威范围查询，页面读取对返回规模施加明确限制。
from __future__ import annotations

import base64
import hashlib
import json
import re
from contextlib import nullcontext
from copy import copy
from datetime import datetime
from decimal import Decimal
from functools import wraps
from inspect import isgeneratorfunction
from uuid import uuid4

from ..core.time import normalize_time
from ..domain.applicability import (
    QUERY_MODES_WITH_UNFILLED, QUERY_MODES_WITH_VALUES, normalize_applicability,
)
from ..utils.filters import encode_filter_json, source_id_exclusions, validate_filter
from .pg_engine import translate
from .source_directory_fields import source_directory_from, source_metadata
from .business_status import source_status, status_clause


KINDS = {'document', 'entity', 'relation', 'attribute', 'chunk'}
FIELDS = 'project_id,id,version,version_id,recorded_at,superseded_at,payload'
GRAPH_FIELDS = ('r.id,r.version,r.version_id,r.read_kind AS kind,'
                'r.read_type AS type,r.read_text AS text,'
                'r.read_subject_id AS subject_id,r.read_object_id AS object_id')

# Use the run index to find incomplete versions before scanning chunks.
EXCLUDED_INGEST_CHUNKS = """excluded_chunks AS MATERIALIZED (
    SELECT chunk.id,chunk.version FROM ingest_runs ingest
    CROSS JOIN LATERAL (
        SELECT c.id,c.version FROM record_versions c
        WHERE c.project_id=ingest.project_id AND c.read_kind='chunk'
          AND (c.payload::jsonb#>>'{metadata,run_id}')=ingest.id
        OFFSET 0
    ) chunk
    WHERE ingest.project_id=? AND ingest.status<>'completed'
)"""

_SOURCE_FILE_FORMATS = {
    'pdf': ('pdf',), 'word': ('doc', 'docx'), 'markdown': ('md', 'markdown'),
    'text': ('txt', 'text'), 'html': ('html', 'htm'),
    'image': ('png', 'jpg', 'jpeg', 'webp', 'image_pages'), 'video': ('mp4', 'webm'),
}
_SOURCE_FORMAT_ALIASES = [extension for formats in _SOURCE_FILE_FORMATS.values() for extension in formats]


def _source_file_type_sql(file_type, alias, source_fields=None):
    # ZIP describes the original upload, even when the parser records the inner file's format.
    body = f"{alias}.payload::jsonb->'metadata'"
    missing = f'{source_fields}.version_id IS NULL' if source_fields else None
    metadata = f'CASE WHEN {missing} THEN {body} END' if missing else body

    def field(name):
        legacy = f"file.metadata->'{name}'"
        return f'CASE WHEN {missing} THEN {legacy} ELSE {source_fields}.{name} END' if missing else legacy

    filename = f"({field('source_file')})#>>'{{}}'"
    extension = f"coalesce(substring(lower({filename}), '[.]([a-z0-9]+)$'), '')"
    source_format = f"lower(btrim(coalesce(({field('source_format')})#>>'{{}}', '')))"
    archive_name = f"({field('original_zip_name')})#>>'{{}}'"
    package_marker = field('package_single_document')
    is_zip = (f"({extension}='zip' OR {source_format}~'^zip($|-)' "
              f"OR right(lower(btrim(coalesce({archive_name}, ''))),4)='.zip' "
              f"OR coalesce({package_marker}='true'::jsonb, false))")
    predicate, params = is_zip, []
    if file_type != 'zip':
        formats = _SOURCE_FILE_FORMATS.get(file_type)
        if formats is None:
            raise ValueError('不支持的资料文件类型')
        # Match the directory's icon and fall back to the stored format.
        preferred = f'CASE WHEN {extension}=ANY(?::text[]) THEN {extension} ELSE {source_format} END'
        predicate = f'NOT {is_zip} AND ({preferred})=ANY(?::text[])'
        params = [_SOURCE_FORMAT_ALIASES, list(formats)]
    # Keep PostgreSQL from inlining the cast and parsing the entire body for each metadata field.
    return f'EXISTS (SELECT 1 FROM (SELECT {metadata} AS metadata OFFSET 0) file WHERE {predicate})', params


def applicability_predicates(value, alias=''):
    clauses, params = [], []
    scope = normalize_applicability(value, query=True)
    column = f'{alias}.' if alias else ''
    for dimension, prefix in (('platforms', 'platform'), ('businesses', 'business'), ('audiences', 'audience')):
        selection = scope[dimension]
        mode = selection['mode']
        modes = f'{column}{prefix}_mode'
        choices = []
        if mode in QUERY_MODES_WITH_VALUES:
            choices.extend([f"{modes}='all'",
                            f"({modes}='specific' AND {column}{prefix}_values && ?::text[])"])
            params.append(selection['values'])
        if mode in QUERY_MODES_WITH_UNFILLED:
            choices.append(f"{modes}='unknown'")
        if choices:
            clauses.append('(' + ' OR '.join(choices) + ')')
    return clauses, params


def uses_fact_scope(scope):
    return (scope.get('valid_at') is not None and not scope.get('_reference_mode')
            or scope.get('_platform_match') is not None
            or bool(scope.get('source_material'))
            or any(value['mode'] not in {'unknown', 'all'}
                   for value in normalize_applicability(scope.get('applicability'), query=True).values()))


def business_scope_snapshot(repository, scope):
    """Keep LLVM compilation off for the extra fact-qualification subqueries."""
    return repository.read_snapshot(disable_jit=True) if uses_fact_scope(scope) else nullcontext()


def _snapshot_read(operation):
    """Use one isolated repository view for an entire bounded operation."""
    def context(reads):
        factory = getattr(reads.repo, 'independent_read_view', None)
        return factory() if factory is not None else nullcontext(reads.repo)

    def on_repository(reads, repository):
        if repository is reads.repo:
            return reads
        isolated = copy(reads)
        isolated.repo = repository
        return isolated

    if isgeneratorfunction(operation):
        @wraps(operation)
        def stream(self, *args, **kwargs):
            with context(self) as repository:
                yield from operation(on_repository(self, repository), *args, **kwargs)
        return stream

    @wraps(operation)
    def read(self, *args, **kwargs):
        with context(self) as repository:
            return operation(on_repository(self, repository), *args, **kwargs)
    return read


def _json(value):
    return encode_filter_json(value)


def _support_matches_record(alias,support='support'):
    """An accepted occurrence of an old literal cannot support a new value.

    Names, scopes and ontology/identity remaps may revise a fact's presentation;
    its native value and datatype still require their own accepted evidence.
    """
    return (f"({alias}.read_kind<>'attribute' OR ({support}.kind='attribute' AND EXISTS("
        f'SELECT 1 FROM record_versions evidence_value WHERE evidence_value.project_id={alias}.project_id '
        f'AND evidence_value.version_id={support}.record_version_id AND evidence_value.read_kind=\'attribute\' '
        f'AND evidence_value.read_attribute_fingerprint={alias}.read_attribute_fingerprint)))')


def _filter_sql(filters, alias, source_fields=None):
    """Compile the public typed predicate language, including missing vs null."""
    validate_filter(filters)
    if filters is None:
        return 'TRUE', []
    for group in ('and', 'or'):
        if group in filters:
            excluded = source_id_exclusions(filters[group]) if group == 'and' else []
            if excluded:
                # One JSON extraction per row. A missing field stays excluded;
                # an explicit JSON null remains unequal to any string ID.
                return (f"coalesce({alias}.payload::jsonb->'source_id' <> ALL(?::jsonb[]), false)",
                        [[_json(value) for value in excluded]])
            children = [_filter_sql(child, alias, source_fields) for child in filters[group]]
            return '(' + f' {group.upper()} '.join(sql for sql, _ in children) + ')', [
                value for _, params in children for value in params]
    field, op, target = (filters[key] for key in ('field', 'op', 'value'))
    times = {'valid_from', 'valid_until', 'recorded_at'}
    if field == 'recorded_at':
        expr = f'''to_jsonb(to_char({alias}.recorded_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))'''
    elif field == 'id':
        expr = f'to_jsonb({alias}.{field})'
    elif field in {'kind', 'type', 'source_id', 'valid_from', 'valid_until'}:
        expr = f"{alias}.payload::jsonb->'{field}'"
    else:
        parts = field.split('.')
        if parts[0] != 'metadata':
            parts.insert(0, 'metadata')
        # validate_filter restricts each path part to identifiers (no quotes).
        expr = (source_metadata(alias, parts[1], source_fields) if len(parts) == 2
                else f"{alias}.payload::jsonb#>'{{{','.join(parts)}}}'")
    if op == 'exists':
        return f'({expr} IS {"NOT " if target else ""}NULL)', []
    if field in times:
        target = ([normalize_time(value) for value in target] if op == 'in'
                  else normalize_time(target))
    if op in {'eq', 'ne'}:
        return f'({expr} IS NOT NULL AND {expr} {"=" if op == "eq" else "<>"} ?::jsonb)', [_json(target)]
    if op == 'in':
        if not target:
            return 'FALSE', []
        if field == 'source_id':
            # Extract once even for hundreds of regulation IDs. JSON null
            # remains distinct from a missing field and from the string "null".
            return f'({expr} = ANY(?::jsonb[]))', [[_json(value) for value in target]]
        return '(' + ' OR '.join(f'{expr} = ?::jsonb' for _ in target) + ')', [_json(value) for value in target]
    if op == 'contains':
        sql = (f"(CASE jsonb_typeof({expr}) WHEN 'array' THEN EXISTS ("
               f'SELECT 1 FROM jsonb_array_elements({expr}) value WHERE value = ?::jsonb) '
               f"WHEN 'string' THEN ")
        if isinstance(target, str):
            return sql + f"strpos({expr}#>>'{{}}', ?) > 0 ELSE FALSE END)", [_json(target), target]
        return sql + 'FALSE ELSE FALSE END)', [_json(target)]
    comparator = {'gt': '>', 'gte': '>=', 'lt': '<', 'lte': '<='}[op]
    category = 'number' if isinstance(target, (int, float, Decimal)) and not isinstance(target, bool) else 'string'
    scalar = f"({expr}#>>'{{}}')"
    placeholder, parameter = '?', target
    if category == 'number':
        scalar += '::numeric'
        # Binding float8 here would coerce the exact jsonb number to double.
        placeholder, parameter = '?::numeric', _json(target)
    return (f"(CASE WHEN jsonb_typeof({expr})='{category}' THEN {scalar} {comparator} {placeholder} ELSE FALSE END)", [parameter])


class ScopedReads:
    def __init__(self, repository):
        self.repo = repository

    @staticmethod
    def _scope_predicates(scope, alias):
        clauses, params = [], []
        valid = normalize_time(scope.get('valid_at'))
        if valid and not scope.get('_reference_mode'):
            epoch = int(datetime.fromisoformat(valid.replace('Z', '+00:00')).timestamp() * 1000)
            clauses.extend([
                (f'(NOT {alias}.valid_from_known OR {alias}.valid_from_epoch_ms<=?)'
                 if scope.get('include_unknown', True) else
                 f'({alias}.valid_from_known AND {alias}.valid_from_epoch_ms<=?)'),
                f'(NOT {alias}.valid_until_known OR {alias}.valid_until_epoch_ms>?)'])
            params.extend([epoch, epoch])
        applicability, values = applicability_predicates(scope.get('applicability'), alias)
        clauses.extend(applicability)
        params.extend(values)
        match = scope.get('_platform_match')
        if match:
            modes = {'all_only': 'all', 'unknown_only': 'unknown', 'specific_only': 'specific'}
            if match not in modes:
                raise ValueError('无效的平台组范围')
            clauses.append(f'{alias}.platform_mode=?')
            params.append(modes[match])
        return ' AND '.join(clauses) or 'TRUE', params

    @staticmethod
    def _support_known(scope, alias='support'):
        known = normalize_time(scope.get('known_at'))
        if known is None:
            return f'{alias}.known_until IS NULL', []
        return (f'{alias}.known_from<=? AND ({alias}.known_until IS NULL OR {alias}.known_until>?)',
                [known, known])

    @staticmethod
    def _material_document_filter(material, alias, source_fields=None):
        category = {'field': 'metadata.material_category', 'op': 'eq', 'value': material['category']}
        if material['category'] == 'platform_rule':
            category = {'or': [category, {'field': category['field'], 'op': 'exists', 'value': False}]}
        filters = [category]
        for key, field in [('types', 'regulatory_type'), ('issuers', 'regulatory_issuer')]:
            if material.get(key):
                filters.append({'field': 'metadata.' + field, 'op': 'in', 'value': material[key]})
        return _filter_sql({'and': filters}, alias, source_fields)

    def _material_support_where(self, scope, alias, support='support'):
        document_source = source_directory_from('material_document', 'material_fields')
        document, document_params = self._material_document_filter(
            scope['source_material'], 'material_document', 'material_fields')
        known, known_params = self._support_known(scope, support)
        if scope.get('valid_at') and not scope.get('_reference_mode'):
            known += ' AND ' + source_status(support, alias, scope['valid_at'], scope.get('known_at'))
        business, business_params = self._scope_predicates(scope, support)
        return (f"""{support}.project_id={alias}.project_id AND {support}.record_id={alias}.id
            AND {support}.invalid_reason IS NULL AND {known} AND {business}
            AND {_support_matches_record(alias, support)}
            AND EXISTS (SELECT 1 FROM {document_source}
                WHERE material_document.project_id={support}.project_id
                AND material_document.id={support}.document_id
                AND material_document.version_id={support}.document_version_id
                AND material_document.read_kind='document'
                AND NOT material_document.read_quarantined AND {document})""",
            [*known_params, *business_params, *document_params])

    def _material_source_qualification(self, project, scope, alias, own, own_params):
        support, support_params = self._material_support_where(scope, alias)
        direct = f'EXISTS (SELECT 1 FROM source_context_support support WHERE {support})'
        if (scope.get('_read_kinds') and 'entity' not in scope['_read_kinds']) or scope.get('_qualifying_fact'):
            return f'({own} AND {direct})', [*own_params, *support_params]
        # A qualifying edge brings both visible endpoints into scope, even
        # when the endpoints were declared separately or have other sources.
        fact_scope = {**scope, '_qualifying_fact': True}
        fact_scope.pop('filters', None)
        fact_scope.pop('_type_iris', None)
        fact, fact_params = self._qualified(project, fact_scope, kinds=['relation', 'attribute'])
        fact = re.sub(r'\br\.', 'material_fact.', fact)
        endpoints = f"""EXISTS (SELECT 1 FROM record_versions material_fact WHERE {fact}
            AND ({alias}.id=material_fact.read_subject_id OR
                (material_fact.read_kind='relation' AND {alias}.id=material_fact.read_object_id)))"""
        entity = f"{alias}.read_kind='entity'"
        reference = (f"({alias}.payload::jsonb#>>'{{metadata,identity_policy}}'='reference' "
                     f"OR {alias}.payload::jsonb#>'{{metadata,identity_source_qualified}}'='true'::jsonb)")
        return (f'((({own}) OR ({entity} AND {reference})) AND ({direct} OR ({entity} AND {endpoints})))',
                [*own_params, *support_params, *fact_params])

    @_snapshot_read
    def material_assertion_decisions(self, project, scope, record):
        where, params = self._material_support_where(scope, 'target')
        rows = self.repo._db.execute(f"""SELECT support.assertion_id, event.decision_version,
                event.reason AS decision_reason, event.actor, event.created_at AS decided_at
            FROM record_versions target
            JOIN source_context_support support ON support.project_id=target.project_id
                AND support.record_id=target.id
            JOIN assertion_events event ON event.project_id=support.project_id AND event.id=support.id
            WHERE target.project_id=? AND target.version_id=? AND {where}
            ORDER BY support.assertion_id,event.decision_version""",
            [project, record['version_id'], *params]).fetchall()
        return {row['assertion_id']: {key: row[key] for key in ('decision_version', 'decision_reason', 'actor', 'decided_at')}
                for row in rows}

    def _source_qualification(self, project, scope, alias, source_fields=None):
        own, own_params = self._scope_predicates(scope, alias)
        if scope.get('_identity_read'):
            return own, own_params
        if (material := scope.get('source_material')) and not scope.get('_endpoint_identity'):
            kinds = set(scope.get('_read_kinds') or KINDS)
            branches = []
            if 'document' in kinds:
                document, document_params = self._material_document_filter(material, alias, source_fields)
                branches.append((f"{alias}.read_kind='document' AND {own} AND {document}",
                                 [*own_params, *document_params]))
            if 'chunk' in kinds:
                parent, parent_params = self._chunk_parent_filter(project, {
                    'known_at': scope.get('known_at'), 'source_material': material}, alias)
                branches.append((f'{own} AND {parent}', [*own_params, *parent_params]))
            fact_kinds = kinds - {'document', 'chunk'}
            if fact_kinds and not branches:
                return self._material_source_qualification(project, scope, alias, own, own_params)
            if fact_kinds:
                fact, fact_params = self._material_source_qualification(
                    project, {**scope, '_read_kinds': fact_kinds}, alias, own, own_params)
                branches.append((f"{alias}.read_kind NOT IN ('document','chunk') AND {fact}", fact_params))
            predicates = ' OR '.join(f'({sql})' for sql, _ in branches)
            return f'({predicates})', [value for _, values in branches for value in values]
        # A source-less old row retains its conservative direct declaration.
        # Once mapped, support is mandatory even after withdrawal or a partial
        # rebuild. Missing projection rows can never reactivate a declaration.
        at = normalize_time(scope.get('known_at'))
        mapping_cutoff = ' AND origin.created_at<=?' if at else ''
        event_cutoff = ' AND accepted_origin.created_at<=?' if at else ''
        legacy_params = [at, at] if at else []
        legacy = (f'NOT EXISTS(SELECT 1 FROM record_version_assertions origin '
                  f'WHERE origin.project_id={alias}.project_id AND origin.record_id={alias}.id{mapping_cutoff}) '
                  f'AND NOT EXISTS(SELECT 1 FROM assertion_events accepted_origin '
                  f'WHERE accepted_origin.project_id={alias}.project_id '
                  f"AND accepted_origin.canonical_record_id={alias}.id AND accepted_origin.to_status='accepted'{event_cutoff})")
        legacy = '(' + legacy + ')'
        known, known_params = self._support_known(scope)
        if scope.get('valid_at') and not scope.get('_reference_mode'):
            known += ' AND ' + source_status('support', alias, scope['valid_at'], at)
        supported_scope, scope_params = self._scope_predicates(scope, 'support')
        reference = (f"({alias}.read_kind='entity' AND ({alias}.payload::jsonb#>>'{{metadata,identity_policy}}'='reference' "
                     f"OR {alias}.payload::jsonb#>'{{metadata,identity_source_qualified}}'='true'::jsonb))")
        accepted = (f'EXISTS(SELECT 1 FROM source_context_support support WHERE support.project_id={alias}.project_id '
                    f'AND support.record_id={alias}.id AND support.invalid_reason IS NULL AND {known} AND {_support_matches_record(alias)})')
        if scope.get('_read_kinds') and 'entity' not in scope['_read_kinds']:
            return f'({own} AND ({legacy} OR {accepted}))', [*own_params, *legacy_params, *known_params]
        qualified = (f'EXISTS(SELECT 1 FROM source_context_support support WHERE support.project_id={alias}.project_id '
                     f'AND support.record_id={alias}.id AND support.invalid_reason IS NULL AND {known} AND {supported_scope} AND {_support_matches_record(alias)})')
        if scope.get('_endpoint_identity'):
            return f'(({reference} AND {accepted}) OR (NOT coalesce({reference},false) AND {own} AND ({legacy} OR {accepted})))', [
                *known_params, *own_params, *legacy_params, *known_params]
        entity_scope = qualified
        entity_params = [*known_params, *scope_params]
        if not scope.get('_qualifying_fact') and uses_fact_scope(scope):
            fact_scope = {**scope, '_qualifying_fact': True}
            # These predicates select the requested entity; its supporting
            # business fact need only match the time, ontology and applicability.
            fact_scope.pop('filters',None)
            fact_scope.pop('_type_iris',None)
            fact_sql, fact_params = self._qualified(project, fact_scope, kinds=['relation','attribute'])
            fact_sql = re.sub(r'\br\.', 'support_fact.', fact_sql)
            fact_from = 'record_versions'
            if scope.get('_source_page_derivatives') and at is None and not scope.get('_source_artifact'):
                # Match the current subject/object expression indexes before
                # testing scope. Otherwise each page entity can scan every
                # relation. Keep the exact kind and endpoint checks below.
                fact_from = (f"(SELECT f.* FROM record_versions f WHERE f.project_id={alias}.project_id "
                             f"AND f.superseded_at IS NULL AND (f.payload::jsonb->>'subject_id'={alias}.id "
                             f"OR f.payload::jsonb->>'object_id'={alias}.id) OFFSET 0)")
            endpoint = (f"EXISTS(SELECT 1 FROM {fact_from} support_fact WHERE {fact_sql} "
                        f"AND ((support_fact.read_kind='relation' AND ({alias}.id=support_fact.read_subject_id "
                        f"OR {alias}.id=support_fact.read_object_id)) OR (support_fact.read_kind='attribute' "
                        f"AND {alias}.id=support_fact.read_subject_id)))")
            entity_scope = f'({qualified} OR ({accepted} AND {endpoint}))'
            entity_params.extend([*known_params, *fact_params])
        # Missing identity metadata yields SQL NULL. CASE keeps the correlated
        # incident-fact search exclusive to declared reference entities.
        return (f'(CASE WHEN {reference} THEN {entity_scope} ELSE ({own} '
                f'AND ({legacy} OR {accepted})) END)'), [*entity_params, *own_params, *legacy_params, *known_params]

    def _chunk_parent_scope(self, project, scope):
        scoped_fields = (scope.get('source_material') or scope.get('filters') or scope.get('_source_file_type')
                         or scope.get('_source_keyword_queries'))
        fields = 'parent_fields' if scoped_fields else None
        parent_from = (source_directory_from('source_document', fields) if fields
                       else 'record_versions source_document')
        parent, values = self._base(project, {**scope, '_read_kinds': ['document']},
                                    'source_document', source_fields=fields)
        return parent_from, "source_document.read_kind='document' AND " + parent, values

    def _chunk_parent_filter(self, project, scope, alias):
        if scope.get('kinds') is not None and 'document' not in scope['kinds']:
            return 'FALSE', []
        parent_from, parent, values = self._chunk_parent_scope(project, scope)
        return (f"{alias}.read_kind='chunk' AND EXISTS (SELECT 1 FROM {parent_from} "
                f"WHERE source_document.project_id={alias}.project_id "
                f"AND source_document.id={alias}.payload::jsonb->>'source_id' "
                f"AND {parent})", values)

    def _base(self, project, scope, alias='r', *, source_fields=None, chunk_run_predicate=None,
              index_document_keywords=True, keyword_query=''):
        scope = scope or {}
        clauses, params = [f'{alias}.project_id=?', f'NOT {alias}.read_quarantined'], [project]
        kinds = scope.get('_read_kinds')
        if chunk_run_predicate is not None:
            # The dashboard's chunk-only queries can use versioned exclusions
            # materialized in the same statement from incomplete project runs.
            clauses.append(chunk_run_predicate)
        elif kinds is None or 'chunk' in kinds:
            # Older ingest workers could persist chunks before an interrupted run finished.
            clauses.append(f"""({alias}.read_kind<>'chunk' OR NOT EXISTS (
                SELECT 1 FROM ingest_runs ingest
                WHERE ingest.project_id={alias}.project_id AND ingest.status<>'completed'
                  AND ingest.id={alias}.payload::jsonb#>>'{{metadata,run_id}}'
            ))""")
        known = normalize_time(scope.get('known_at'))
        if scope.get('_source_artifact'):
            if known is not None:
                clauses.append(f'{alias}.recorded_at<=?')
                params.append(known)
        elif known is None:
            clauses.append(f'{alias}.superseded_at IS NULL')
        else:
            clauses.extend([f'{alias}.recorded_at<=?', f'({alias}.superseded_at IS NULL OR {alias}.superseded_at>?)'])
            params.extend([known, known])
        qualification, qualification_params = self._source_qualification(project, scope, alias, source_fields)
        if scope.get('valid_at') and not scope.get('_reference_mode'):
            status, extra = status_clause(alias, known, scope['valid_at'], direct=scope.get('_identity_read'), kinds=kinds)
            clauses.append(status)
            params.extend(extra)
        clauses.append(qualification)
        params.extend(qualification_params)
        if not scope.get('_identity_read'):
            clauses.append(f'{alias}.read_visible')
        ontology = scope.get('ontology_scope') or 'all'
        if ontology == 'ids':
            clauses.append(f"{alias}.payload::jsonb->>'ontology_id' = ANY(?::text[])")
            params.append(list(scope.get('ontology_ids') or []))
        elif ontology == 'unknown':
            clauses.append(f"NOT EXISTS (SELECT 1 FROM ontologies o WHERE o.project_id={alias}.project_id AND o.id={alias}.payload::jsonb->>'ontology_id')")
        elif ontology != 'all':
            raise ValueError('无效的本体范围')
        filtered, filter_params = _filter_sql(scope.get('filters'), alias, source_fields)
        clauses.append(filtered)
        params.extend(filter_params)
        if (file_type := scope.get('_source_file_type')) is not None:
            predicate, values = _source_file_type_sql(file_type, alias, source_fields)
            clauses.append(predicate)
            params.extend(values)
        # Private progressive predicates constrain authoritative parent rows;
        # no result page or full document-ID enumeration is involved.
        queries = list(scope.get('_source_keyword_queries', []))
        if keyword_query:
            queries.append(keyword_query)
        queries = list(dict.fromkeys(queries))
        indexed = [term for term in queries if len(term) >= 2] if (
            index_document_keywords and kinds and set(kinds) == {'document'}) else []
        if indexed:
            predicate, values = self._indexed_document_keywords(project, alias, indexed)
            clauses.append(predicate)
            params.extend(values)
        for query in queries:
            predicate, values = self._keyword_sql(query, alias, source_fields)
            if query in indexed:
                # A single adjacent pair is the whole two-character substring.
                predicate = f'(CASE WHEN char_length(lower(?))=2 THEN TRUE ELSE {predicate} END)'
                values.insert(0, query)
            clauses.append(predicate)
            params.extend(values)
        if '_source_document_ids' in scope:
            clauses.append(f'{alias}.id=ANY(?::text[])')
            params.append(scope['_source_document_ids'])
        parent_scope = scope.get('_source_document_scope')
        if parent_scope is not None:
            parent, values = self._chunk_parent_filter(project, parent_scope, alias)
            clauses.append(parent)
            params.extend(values)
        return ' AND '.join(clauses), params

    @staticmethod
    def _keyword_sql(query, alias, source_fields=None):
        title = source_metadata(alias, 'title', source_fields)
        filename = source_metadata(alias, 'source_file', source_fields)
        sql = ("(strpos(lower(COALESCE(r.payload::jsonb->>'text','')),lower(?))>0 "
                    "OR strpos(lower(r.id),lower(?))>0 OR EXISTS (SELECT 1 FROM jsonb_array_elements_text("
                    "CASE WHEN jsonb_typeof(r.payload::jsonb#>'{metadata,aliases}')='array' "
                    "THEN r.payload::jsonb#>'{metadata,aliases}' ELSE '[]'::jsonb END) alias "
                    "WHERE strpos(lower(alias),lower(?))>0) "
                    "OR (r.read_kind='attribute' AND (strpos(lower(COALESCE(r.payload::jsonb->>'value','')),lower(?))>0 "
                    "OR strpos(lower(r.read_type),lower(?))>0)) OR (r.read_kind='document' AND (")
        names = (f"strpos(lower(COALESCE(({title})#>>'{{}}','')),lower(?))>0 "
                 f"OR strpos(lower(COALESCE(({filename})#>>'{{}}','')),lower(?))>0)))")
        return sql.replace('r.', alias + '.') + names, [query] * 7

    @staticmethod
    def _indexed_document_keywords(project, alias, terms):
        grams = 'qa_text_bigrams(lower(?))'
        body = "qa_text_bigrams(lower(COALESCE(keyword_doc.payload::jsonb->>'text','')))"
        names = 'source_directory_name_bigrams(keyword_doc.id,keyword_doc.payload::jsonb)'
        branch = (f'SELECT keyword_doc.version_id FROM record_versions keyword_doc '
                  f"WHERE keyword_doc.project_id=? AND keyword_doc.read_kind='document' "
                  f'AND ({body} @> {grams} OR {names} @> {grams})')
        # Materialize the intersection so a nested loop cannot rescan either
        # the individual GIN branches or the whole set operation per row.
        matches = ' INTERSECT '.join([branch] * len(terms))
        predicate = (f'{alias}.version_id IN (WITH keyword_matches AS MATERIALIZED ({matches}) '
                     'SELECT version_id FROM keyword_matches)')
        return predicate, [value for term in terms for value in (project, term, term)]

    def _qualified(self, project, scope, *, kinds=None, query='', keyset=False, entity_source=None,
                   source_fields=None, chunk_run_predicate=None):
        kinds = scope.get('kinds') if kinds is None else kinds
        if kinds is not None and (not isinstance(kinds, (list, tuple, set)) or any(kind not in KINDS for kind in kinds)):
            raise ValueError('无效的记录类型')
        if query and not isinstance(query, str):
            raise ValueError('搜索词必须是字符串')
        # Keep ordered early-stop scans for a single common bigram. Longer
        # directory searches can intersect multiple bigrams before reading bodies.
        index_keywords = not keyset or (source_fields is not None and len(query or '') > 2)
        sql, params = self._base(project, {**scope, '_read_kinds': kinds}, source_fields=source_fields,
                                 chunk_run_predicate=chunk_run_predicate,
                                 index_document_keywords=index_keywords, keyword_query=query)
        if kinds is not None and len(kinds) == 1:
            # Scalar equality lets the (project,kind,id,version) keyset index
            # supply ordering directly. ANY(singleton) caused a full sort of
            # the remaining corpus on every graph page at 150k scale.
            sql += " AND r.read_kind = ?"
            params.append(next(iter(kinds)))
        elif kinds is not None:
            sql += " AND r.read_kind = ANY(?::text[])"
            params.append(list(kinds))
        if scope.get('_type_iris') is not None:
            types = scope['_type_iris']
            if not isinstance(types, (list, tuple)) or any(not isinstance(value, str) or not value for value in types):
                raise ValueError('类型通道需要非空类型 IRI 字符串')
            sql += ' AND r.read_type=ANY(?::text[])'
            params.append(list(types))
        # Endpoint qualification is independent of the requested output kinds.
        if not scope.get('_identity_read') and (kinds is None or set(kinds) & {'relation', 'attribute'}):
            endpoints = []
            only_kind = next(iter(kinds)) if kinds is not None and len(kinds) == 1 else None
            columns = [('s', 'subject_id')] if only_kind == 'attribute' else [('s', 'subject_id'), ('t', 'object_id')]
            for alias, field in columns:
                if entity_source is not None:
                    # Full aggregations share a scope-qualified entity-ID CTE.
                    # It has no per-row index lookup, allowing hash semi-joins
                    # for both endpoints instead of hundreds of thousands of probes.
                    endpoints.append(f'EXISTS (SELECT 1 FROM {entity_source} {alias} WHERE {alias}.id=r.read_{field})')
                    continue
                eligible, values = self._base(project, {**scope, '_endpoint_identity': True,
                                                       '_read_kinds': ['entity']}, alias)
                # A page must stop on its ordered outer keyset. Flattening an
                # endpoint EXISTS into a semi-join can scan/sort the entire
                # relation corpus before LIMIT, even with accurate statistics.
                # OFFSET 0 keeps this exact existence check correlated and lets
                # the current visible entity index answer each bounded lookup.
                fence = ' OFFSET 0' if keyset else ''
                endpoints.append(f"EXISTS (SELECT 1 FROM record_versions {alias} WHERE {alias}.id=r.read_{field} AND {alias}.read_kind='entity' AND {eligible}{fence})")
                params.extend(values)
            if only_kind in {'relation', 'attribute'}:
                # A known kind needs no OR guard. Direct EXISTS predicates let
                # PostgreSQL plan semi-joins for complete relation counts.
                sql += ' AND ' + ' AND '.join(endpoints)
            else:
                sql += (f" AND (r.read_kind NOT IN ('relation','attribute') OR ({endpoints[0]} AND "
                        f"(r.read_kind='attribute' OR {endpoints[1]})))")
        return sql, params

    @staticmethod
    def _identity(project, scope, kinds, query):
        return hashlib.sha256(_json([project, scope, sorted(kinds) if kinds is not None else None, query]).encode()).hexdigest()

    @_snapshot_read
    def count(self, project, scope, *, kinds=None, query='', source_directory=False):
        scope = scope or {}
        selected = scope.get('kinds') if kinds is None else kinds
        if not source_directory and (selected is None or
                isinstance(selected, (list, tuple, set)) and 'chunk' in selected):
            return sum(self.counts_by_kind(project, scope, kinds=selected, query=query).values())
        self.repo.get_project(project)
        table = source_directory_from() if source_directory else 'record_versions r'
        sql, params = self._qualified(project, scope, kinds=kinds, query=query,
                                      source_fields='directory' if source_directory else None)
        with self.repo._lock:
            return self.repo._db.execute(f'SELECT count(*) FROM {table} WHERE {sql}', params).fetchone()[0]

    @_snapshot_read
    def counts_by_kind(self, project, scope, *, kinds=None, query=''):
        self.repo.get_project(project)
        if kinds is not None and (not isinstance(kinds, (list, tuple, set)) or any(kind not in KINDS for kind in kinds)):
            raise ValueError('无效的记录类型')
        if query and not isinstance(query, str):
            raise ValueError('搜索词必须是字符串')
        kinds = sorted(KINDS) if kinds is None else list(dict.fromkeys(kinds))
        if not kinds:
            return {}
        # Preserve the single-kind predicate and index plan for each count.
        include_chunks = 'chunk' in kinds
        prefix = 'WITH ' + EXCLUDED_INGEST_CHUNKS + ' ' if include_chunks else ''
        selects, params = [], [project] if include_chunks else []
        for kind in kinds:
            excluded = None
            if kind == 'chunk':
                excluded = ('NOT EXISTS (SELECT 1 FROM excluded_chunks excluded '
                            'WHERE excluded.id=r.id AND excluded.version=r.version)')
            sql, values = self._qualified(project, scope, kinds=[kind], query=query, chunk_run_predicate=excluded)
            selects.append('SELECT ?::text AS kind, count(*) AS total FROM record_versions r WHERE ' + sql)
            params.extend([kind, *values])
        with (self.repo.read_snapshot(disable_jit=True) if include_chunks else self.repo._lock):
            rows = self.repo._db.execute(prefix + ' UNION ALL '.join(selects), params).fetchall()
        return {row['kind']: row['total'] for row in rows}

    @_snapshot_read
    def mentioned_entities(self, project, scope, query, *, limit=8):
        """Find full entity names/aliases inside a question before bounded decode.

        Reverse containment is separate from ordinary record search: a question
        must contain the name, rather than be contained in an entity's text.
        ASCII word edges prevent ``Acme`` from matching ``AcmeCorp``. Chinese
        names retain substring matching, with deterministic longest preference.
        """
        if not isinstance(query, str):
            raise ValueError('实体命中查询必须是字符串')
        if type(limit) is not int or not 1 <= limit <= 8:
            raise ValueError('实体命中上限必须在1到8之间')
        needle = query.strip().lower()
        if not needle:
            return []
        self.repo.get_project(project)
        sql, params = self._qualified(project, scope or {}, kinds=['entity'])
        fields = ','.join('r.' + field for field in FIELDS.split(','))
        statement = f"""WITH question AS (SELECT ?::text AS text), candidates AS (
            SELECT r.id,r.version,r.version_id,names.matched_name,names.match_kind,pos AS start_pos
            FROM record_versions r CROSS JOIN question q
            CROSS JOIN LATERAL (
              SELECT btrim(COALESCE(r.payload::jsonb->>'text','')) AS matched_name, 'name' AS match_kind
              UNION ALL
              SELECT btrim(alias.value#>>'{{}}'), 'alias'
              FROM jsonb_array_elements(CASE
                  WHEN jsonb_typeof(r.payload::jsonb#>'{{metadata,aliases}}')='array'
                  THEN r.payload::jsonb#>'{{metadata,aliases}}' ELSE '[]'::jsonb END) alias(value)
              WHERE jsonb_typeof(alias.value)='string'
            ) names
            CROSS JOIN LATERAL generate_series(1,char_length(q.text)-char_length(names.matched_name)+1) pos
            WHERE {sql} AND char_length(names.matched_name)>=2
              AND strpos(q.text,lower(names.matched_name))>0
              AND substr(q.text,pos,char_length(names.matched_name))=lower(names.matched_name)
              AND (left(names.matched_name,1) !~ '[A-Za-z0-9_]'
                   OR pos=1 OR substr(q.text,pos-1,1) !~ '[A-Za-z0-9_]')
              AND (right(names.matched_name,1) !~ '[A-Za-z0-9_]'
                   OR substr(q.text,pos+char_length(names.matched_name),1) !~ '[A-Za-z0-9_]')
          ), mentions AS (
            SELECT DISTINCT ON (m.version_id) m.* FROM candidates m
            WHERE NOT EXISTS (
              SELECT 1 FROM candidates longer
              WHERE char_length(longer.matched_name)>char_length(m.matched_name)
                AND longer.start_pos<=m.start_pos
                AND longer.start_pos+char_length(longer.matched_name)>=m.start_pos+char_length(m.matched_name))
            ORDER BY m.version_id,char_length(m.matched_name) DESC,m.matched_name,
                     (m.match_kind='name') DESC,m.start_pos
          ), selected AS (
            SELECT * FROM mentions ORDER BY char_length(matched_name) DESC,matched_name,id,version LIMIT ?
          ) SELECT {fields},s.matched_name,s.match_kind FROM selected s
          JOIN record_versions r ON r.project_id=? AND r.version_id=s.version_id
          ORDER BY char_length(s.matched_name) DESC,s.matched_name,s.id,s.version"""
        with self.repo._lock:
            rows = self.repo._db.execute(statement, [needle, *params, limit, project]).fetchall()
        return [{**self.repo._record(row), 'matched_name': row['matched_name'],
                 'match_kind': row['match_kind']} for row in rows]

    @_snapshot_read
    def version_manifest(self, project, scope):
        """Compact identities of fixed inputs, without decoding corpus payloads."""
        self.repo.get_project(project)
        scope = scope or {}
        sql, params = self._qualified(project, scope)
        with business_scope_snapshot(self.repo, scope), self.repo._lock:
            rows = self.repo._db.execute("SELECT r.read_kind AS kind, count(*) AS total, "
                "md5(string_agg(r.version_id, ',' ORDER BY r.id,r.version)) AS version_digest "
                'FROM record_versions r WHERE ' + sql + ' GROUP BY kind ORDER BY kind', params).fetchall()
        return [dict(row) for row in rows]

    @_snapshot_read
    def version_id_batches(self, project, scope, *, kinds=None, ids=None, batch_size=1000,
                           source_headers=False):
        """Stream exact qualified vector identities without loading corpus text.

        Every page is ranked by Milvus; page boundaries never limit recall.
        The caller retains only its small per-channel ranking budget.
        """
        if type(batch_size) is not int or not 1 <= batch_size <= 5000:
            raise ValueError('向量候选批次必须在 1 到 5000 之间')
        self.repo.get_project(project)
        scope = scope or {}
        parents = scope.get('_source_document_scope')
        source_chunks = parents is not None and set(kinds or scope.get('kinds') or ()) == {'chunk'}
        if source_headers and not source_chunks:
            raise ValueError('切片摘要仅支持父资料限定的候选范围')
        candidate_scope = {key: value for key, value in scope.items() if key != '_source_document_scope'} if source_chunks else scope
        # The directory excludes incomplete versions once, after qualification.
        run_predicate = 'TRUE' if source_chunks else None
        sql, params = self._qualified(project, candidate_scope, kinds=kinds, keyset=True,
                                      chunk_run_predicate=run_predicate)
        if ids is not None:
            if not isinstance(ids, (list, tuple, set)) or any(not isinstance(id, str) or not id for id in ids):
                raise ValueError('候选 ID 必须是非空字符串列表')
            if not ids:
                return
            sql += ' AND r.id=ANY(?::text[])'
            params.append(list(ids))
        if source_chunks:
            if parents.get('kinds') is not None and 'document' not in parents['kinds']:
                return
            parent_from, parent_sql, parent_params = self._chunk_parent_scope(project, parents)
            # Fence the source lookup from the tag predicates. Otherwise PostgreSQL
            # can repeat a project-wide GIN scan for every eligible document.
            # Only narrow keys cross the materialization boundary, never text.
            fields = ("chunk.version_id,chunk.id,chunk.source_id,'chunk' AS kind"
                      if source_headers else 'chunk.version_id')
            statement = f'''WITH {EXCLUDED_INGEST_CHUNKS}, eligible_documents AS MATERIALIZED (
                SELECT DISTINCT source_document.id FROM {parent_from} WHERE {parent_sql}
            ), qualified_chunks AS MATERIALIZED (
                SELECT r.version_id,r.id,r.version,document.id AS source_id
                FROM eligible_documents document
                CROSS JOIN LATERAL (
                    SELECT c.* FROM record_versions c
                    WHERE c.project_id=? AND c.payload::jsonb->>'source_id'=document.id
                    OFFSET 0
                ) r WHERE {sql}
            ) SELECT {fields} FROM qualified_chunks chunk
              WHERE NOT EXISTS (SELECT 1 FROM excluded_chunks e
                                WHERE e.id=chunk.id AND e.version=chunk.version)
              ORDER BY chunk.id,chunk.version'''
            with self.repo.read_snapshot(disable_jit=True), self.repo._db.raw.cursor(name=f'source_versions_{uuid4().hex}') as cursor:
                cursor.execute(translate(statement), [project, *parent_params, project, *params])
                while rows := cursor.fetchmany(batch_size):
                    yield rows if source_headers else [row['version_id'] for row in rows]
            return
        after = None
        while True:
            page_sql, page_params = sql, list(params)
            if after is not None:
                page_sql += ' AND (r.id,r.version)>(?,?)'
                page_params.extend(after)
            with self.repo._lock:
                rows = self.repo._db.execute('SELECT r.id,r.version,r.version_id FROM record_versions r WHERE '
                    + page_sql + ' ORDER BY r.id,r.version LIMIT ?', [*page_params, batch_size]).fetchall()
            if not rows:
                return
            yield [row['version_id'] for row in rows]
            after = (rows[-1]['id'], rows[-1]['version'])
            if len(rows) < batch_size:
                return

    @_snapshot_read
    def page(self, project, scope, *, kinds=None, after=None, limit=1000, query='', include_total=True,
             compact_graph=False, source_directory=False):
        if type(limit) is not int or not 1 <= limit <= 10000:
            raise ValueError('分页上限必须在 1 到 10000 之间')
        scope = dict(scope or {})
        self.repo.get_project(project)
        table = source_directory_from() if source_directory else 'record_versions r'
        sql, params = self._qualified(project, scope, kinds=kinds, query=query, keyset=True,
                                      source_fields='directory' if source_directory else None)
        identity = self._identity(project, scope, kinds, query)
        total = (self.count(project, scope, kinds=kinds, query=query, source_directory=source_directory)
                 if include_total else None)
        if after is not None:
            try:
                if not isinstance(after, str) or len(after) > 10000:
                    raise ValueError()
                cursor = json.loads(base64.urlsafe_b64decode(after.encode()))
                if not isinstance(cursor, list) or len(cursor) != 3 or cursor[0] != identity or not isinstance(cursor[1], str) or type(cursor[2]) is not int:
                    raise ValueError()
            except (ValueError, TypeError, AttributeError, UnicodeError) as exc:
                raise ValueError('无效或范围不匹配的分页 cursor 游标') from exc
            sql += ' AND (r.id,r.version)>(?,?)'
            params.extend(cursor[1:])
        fields = GRAPH_FIELDS if compact_graph else ','.join('r.' + field for field in FIELDS.split(','))
        with self.repo._lock:
            rows = self.repo._db.execute(f'SELECT {fields} FROM {table} WHERE {sql} ORDER BY r.id,r.version LIMIT ?', [*params, limit + 1]).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        cursor = (base64.urlsafe_b64encode(_json([identity, rows[-1]['id'], rows[-1]['version']]).encode()).decode() if has_more else None)
        return {'records': [dict(row) if compact_graph else self.repo._record(row) for row in rows], 'next_cursor': cursor, 'total': total}

    @_snapshot_read
    def evaluation_facts(self, project, scope, *, kind):
        """Stream qualified metric fields without materializing record payloads."""
        self.repo.get_project(project)
        qualified, params = self._qualified(project, scope, kinds=[kind])
        if kind == 'entity':
            # The generated graph caption is capped at 160 characters.
            fields = "r.id,r.payload::jsonb->>'text' AS text"
        else:
            fields = 'r.read_subject_id AS subject_id,r.read_type AS type,r.read_object_id AS object_id'
        query = f'SELECT {fields} FROM record_versions r WHERE {qualified} ORDER BY r.id,r.version'
        # A complete evaluation reads every qualified row. Keeping a single
        # cursor avoids replanning the authority joins for each batch.
        with self.repo._db.raw.cursor(name='evaluation_' + uuid4().hex) as cursor:
            cursor.itersize = 1000
            cursor.execute(translate(query), params)
            yield from cursor

    @_snapshot_read
    def ranked_keyword(self, project, scope, query, *, kinds, limit):
        """Historical keywords are filtered/ranked/limited in SQL before decode."""
        if not isinstance(query, str) or not query.strip():
            raise ValueError('历史关键词不能为空')
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('历史关键词结果上限必须在1到100之间')
        self.repo.get_project(project)
        needle = query.casefold().strip()
        tokens = list(dict.fromkeys(re.findall(r'\w+', needle)))[:32]
        fragments = sorted({part[index:index + 2]
            for part in re.findall(r'[\u4e00-\u9fff]+', needle)
            for index in range(len(part) - 1)} - {'什么', '哪些', '如何', '是否', '怎么', '多少'})[:64]
        weights = [(needle, 10), *((token, 1) for token in tokens),
                   *((fragment, 1 / (len(fragments) + 1)) for fragment in fragments)]
        predicates, params = self._qualified(project, scope, kinds=kinds)
        score_terms, score_params = [], []
        for term, weight in weights:
            score_terms.append('(CASE WHEN strpos(haystack,?)>0 THEN ?::double precision ELSE 0 END)')
            score_params.extend((term, weight))
        score = ' + '.join(score_terms)
        fields = ','.join('r.' + field for field in FIELDS.split(','))
        known=normalize_time(scope.get('known_at'))
        owner_known=('e.superseded_at IS NULL' if known is None else
            'e.recorded_at<=? AND (e.superseded_at IS NULL OR e.superseded_at>?)')
        owner_params=[] if known is None else [known,known]
        statement = f'''WITH qualified AS (
            SELECT {fields},owner.label owner_label,property.label property_label,
                lower(COALESCE(r.payload::jsonb->>'text','') || ' ' ||
                COALESCE(r.payload::jsonb#>>'{{metadata,aliases}}','') || ' ' ||
                CASE WHEN r.read_kind='attribute' THEN COALESCE(r.payload::jsonb->>'value','') || ' ' || r.read_type || ' ' ||
                    COALESCE(owner.label,'') || ' ' || COALESCE(property.label,'') ELSE '' END) AS haystack
            FROM record_versions r
            LEFT JOIN ontologies o ON o.project_id=r.project_id AND o.id=r.payload::jsonb->>'ontology_id'
            LEFT JOIN LATERAL (SELECT left(e.payload::jsonb->>'text',2000) label FROM record_versions e
                WHERE r.read_kind='attribute' AND e.project_id=r.project_id AND e.id=r.read_subject_id
                AND e.read_kind='entity' AND e.read_visible AND NOT e.read_quarantined AND {owner_known} LIMIT 1) owner ON TRUE
            LEFT JOIN LATERAL (SELECT COALESCE(NULLIF(item->>'label_zh',''),NULLIF(item->>'label',''),item->>'name') label
                FROM jsonb_array_elements(COALESCE(o.summary::jsonb->'attributes','[]'::jsonb)) item
                WHERE r.read_kind='attribute' AND (item->>'id'=r.read_type OR item->>'name'=r.read_type) LIMIT 1) property ON TRUE
            WHERE {predicates}
          ), ranked AS (SELECT qualified.*, ({score}) AS keyword_score FROM qualified)
          SELECT * FROM ranked WHERE keyword_score>0
          ORDER BY keyword_score DESC,id,version LIMIT ?'''
        with self.repo._lock:
            rows = self.repo._db.execute(statement, [*owner_params,*params, *score_params, limit]).fetchall()
        result=[{**self.repo._record(row), 'keyword_score': float(row['keyword_score']),
                 'score': float(row['keyword_score']),
                 **({'owner_label':row['owner_label'],'property_label':row['property_label']} if row.get('owner_label') else {})} for row in rows]
        # Return a bounded passage around a literal match, retaining full value
        # access through the version-checked property reader.
        for row in result:
            if row.get('kind')=='attribute':
                actual=row.get('value');row.update(owner_id=row.get('subject_id'),property_id=row.get('type'))
                if isinstance(actual,str):
                    positions=[actual.casefold().find(term) for term,_ in weights if term]
                    position=min((offset for offset in positions if offset>=0),default=0)
                    start=max(0,position-200);end=min(len(actual),start+6000)
                    row.update(value=actual[start:end],matched_value=actual[start:end],value_length=len(actual),
                        value_truncated=start>0 or end<len(actual),window_start=start,window_end=end,text=actual[start:end])
                else:row['matched_value']=actual
        return result

    @_snapshot_read
    def by_ids(self, project, scope, ids, *, kinds=None, compact_graph=False):
        if not isinstance(ids, (list, tuple, set)) or len(ids) > 5000 or any(not isinstance(id, str) or not id for id in ids):
            raise ValueError('精确 ID 读取需要最多 5000 个字符串 ID')
        self.repo.get_project(project)
        if not ids:
            return []
        sql, params = self._qualified(project, scope or {}, kinds=kinds)
        fields = GRAPH_FIELDS if compact_graph else ','.join('r.' + field for field in FIELDS.split(','))
        with self.repo._lock:
            rows = self.repo._db.execute(f'SELECT {fields} FROM record_versions r WHERE {sql} AND r.id = ANY(?::text[]) ORDER BY r.id,r.version', [*params, list(ids)]).fetchall()
        return [dict(row) if compact_graph else self.repo._record(row) for row in rows]

    @_snapshot_read
    def entity_attributes(self, project, scope, entity_ids, *, limit=200):
        """Read a bounded attribute slice for already-qualified entity IDs."""
        if not isinstance(entity_ids, (list, tuple, set)) or len(entity_ids) > 10000 or any(not isinstance(id, str) or not id for id in entity_ids):
            raise ValueError('属性读取需要最多 10000 个实体 ID')
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('属性读取上限必须在 1 到 1000 之间')
        if not entity_ids:
            return {'records': [], 'truncated': False}
        self.repo.get_project(project)
        sql, params = self._qualified(project, scope or {}, kinds=['attribute'])
        fields = ','.join('r.' + field for field in FIELDS.split(','))
        with self.repo._lock:
            rows = self.repo._db.execute(f'SELECT {fields} FROM record_versions r WHERE {sql}'
                " AND r.payload::jsonb->>'subject_id'=ANY(?::text[])"
                " ORDER BY array_position(?::text[],r.payload::jsonb->>'subject_id'),r.id,r.version LIMIT ?",
                [*params, list(entity_ids), list(entity_ids), limit + 1]).fetchall()
        return {'records': [self.repo._record(row) for row in rows[:limit]], 'truncated': len(rows) > limit}

    @_snapshot_read
    def neighbors(self, project, scope, seeds, *, hops=1, max_nodes=500, max_edges=1000,
                  direction='forward', entity_type=None, predicate=None, relationship_types=None):
        if type(hops) is not int or not 0 <= hops <= 20:
            raise ValueError('邻域跳数必须是 0 到 20 之间的整数')
        if type(max_nodes) is not int or not 1 <= max_nodes <= 10000 or type(max_edges) is not int or not 1 <= max_edges <= 10000:
            raise ValueError('无效的邻域预算')
        if direction not in {'forward', 'backward', 'both'}:
            raise ValueError('无效的邻域方向')
        if any(value is not None and (not isinstance(value, str) or not value)
               for value in (entity_type, predicate)):
            raise ValueError('图谱实体类型和关系谓词必须是非空字符串')
        entity_scope = {**scope, '_type_iris': [entity_type]} if entity_type else scope
        relation_types = [predicate] if predicate else relationship_types
        relation_scope = {**scope, '_type_iris': relation_types} if relation_types else scope
        def entities(ids):
            ids = list(ids)
            return [row for offset in range(0, len(ids), 5000)
                    for row in self.by_ids(project, entity_scope, ids[offset:offset + 5000], kinds=['entity'])]
        nodes = {row['id']: row for row in entities(seeds)}
        truncated = len(nodes) > max_nodes
        nodes = dict(list(nodes.items())[:max_nodes])
        frontier, edges, paths = set(nodes), {}, {}
        starts = set(nodes)
        fields = ','.join('r.' + field for field in FIELDS.split(','))
        for _ in range(hops):
            if not frontier:
                break
            sql, params = self._qualified(project, relation_scope or {}, kinds=['relation'], keyset=True)
            columns = (['subject_id', 'object_id'] if direction == 'both' else
                       ['subject_id' if direction == 'forward' else 'object_id'])
            adjacency = ' OR '.join(f"r.payload::jsonb->>'{column}'=ANY(?::text[])" for column in columns)
            if edges:
                # Revisiting a previously loaded edge cannot extend the frontier.
                # Exclude it before applying the remaining edge budget.
                sql += ' AND NOT (r.id=ANY(?::text[]))'
                params.append(list(edges))
            # Keep the ordered LIMIT outside adjacency selection: a generic
            # prepared plan otherwise scans every relation in key order rather
            # than using the subject/object indexes for this small frontier.
            # OFFSET 0 preserves that boundary without a materialized payload CTE.
            with self.repo._lock:
                rows = self.repo._db.execute(f"SELECT * FROM (SELECT {fields} FROM record_versions r WHERE {sql} AND ({adjacency}) OFFSET 0) adjacent ORDER BY id,version LIMIT ?", [*params, *[sorted(frontier) for _ in columns], max_edges - len(edges) + 1]).fetchall()
            if len(rows) > max_edges - len(edges):
                truncated = True
            found = [self.repo._record(row) for row in rows[:max_edges - len(edges)]]
            endpoints = {row[key] for row in found for key in ('subject_id', 'object_id')} - set(nodes)
            new = entities(sorted(endpoints))
            if len(new) > max_nodes - len(nodes):
                truncated = True
            nodes.update({row['id']: row for row in new[:max_nodes - len(nodes)]})
            next_nodes = set()
            for edge in found:
                start, end = edge['subject_id'], edge['object_id']
                backward = end in frontier and start not in frontier
                if direction == 'backward' or (direction == 'both' and backward):
                    start, end = end, start
                if start not in nodes or end not in nodes:
                    truncated = True
                    continue
                edges[edge['id']] = edge
                if end not in starts and end not in paths:
                    step = {'from': start, 'to': end, 'relation_id': edge['id'], 'relation': edge.get('type') or edge['text'],
                            'direction': 'forward' if start == edge['subject_id'] else 'backward',
                            'subject_id': edge['subject_id'], 'object_id': edge['object_id'],
                            'relation_version_id': edge['version_id'], 'from_version_id': nodes[start]['version_id'], 'to_version_id': nodes[end]['version_id']}
                    paths[end] = [*paths.get(start, []), step]
                    next_nodes.add(end)
            frontier = next_nodes
        reasoning = [{'start': steps[0]['from'], 'end': steps[-1]['to'], 'steps': steps,
                      'start_label': nodes[steps[0]['from']]['text'], 'end_label': nodes[steps[-1]['to']]['text']}
                     for steps in paths.values()]
        return {'records': [*nodes.values(), *edges.values()], 'reasoning_paths': reasoning,
                'truncated': truncated,
                'continuation': ({'seeds': sorted(starts), 'hops': hops, 'direction': direction,
                                  'max_nodes': max_nodes, 'max_edges': max_edges,
                                  'reason': 'budget_exhausted'} if truncated else None)}

    @_snapshot_read
    def source_context(self, project, scope, hits, *, radius=1, max_total=12):
        from ..domain.evidence_scope import source_scope
        groups = {}
        for row in hits:
            selected = source_scope(scope, row)
            key = _json(selected.get('filters'))
            groups.setdefault(key, (selected, []))[1].append(row)
        sources, neighbors, seen, headings = [], [], set(), {}
        for selected, selected_hits in groups.values():
            result = self._source_context(project, selected, selected_hits,
                                          radius=radius, max_total=max_total)
            headings.update(result.get('_document_headings', {}))
            for row in result['source_chunks']:
                if row['version_id'] not in seen and len(sources) < 200:
                    sources.append(row)
                    seen.add(row['version_id'])
            for row in result['context_chunks']:
                if row['version_id'] not in seen and len(neighbors) < max_total:
                    neighbors.append(row)
                    seen.add(row['version_id'])
        result = {'source_chunks': sources, 'context_chunks': neighbors}
        if headings:
            result['_document_headings'] = headings
        return result

    def _source_context(self, project, scope, hits, *, radius=1, max_total=12):
        """Batch source anchors and same-document-revision nearest neighbors."""
        if not hits:
            return {'source_chunks': [], 'context_chunks': []}
        version_ids = [row['version_id'] for row in hits if row.get('version_id')]
        version_links={version:{version} for version in version_ids}
        from ..domain.entity_identity import source_qualified
        qualified_entities=[row for row in hits if row.get('kind')=='entity' and source_qualified(row)]
        if qualified_entities:
            from .projection_contexts import ProjectionContexts
            from ..domain.applicability import build_scope_predicate
            contexts=ProjectionContexts(self.repo).collect(project,qualified_entities,known_at=scope.get('known_at'))
            predicate=build_scope_predicate(scope.get('applicability'),scope.get('valid_at'),scope.get('include_unknown',True))
            for hit in qualified_entities:
                for context in contexts.get(hit['id'],[]):
                    if context.get('record_version_id') and predicate.matches(context):
                        version_links.setdefault(context['record_version_id'],set()).add(hit['version_id'])
            version_ids=sorted(version_links)
        anchor_ids = {row['id'] for row in hits if row.get('kind') == 'chunk'}
        anchors = self.by_ids(project, scope, sorted(anchor_ids), kinds=['chunk'])
        anchor_versions = {row['version_id']: {row['version_id']} for row in anchors}
        # Both mapped anchors and neighboring artifacts are chunk reads.
        artifact_scope = {**scope, '_source_artifact': True, '_read_kinds': ['chunk']}
        qualified, params = self._base(project, artifact_scope, 'r')
        # Formal facts retain source identity in assertion mappings, rather
        # than a mutable top-level source_id or a guessed ID prefix.
        statement = f"""SELECT DISTINCT {','.join('r.' + field for field in FIELDS.split(','))},
                m.record_version_id AS anchor_record_version_id
            FROM record_versions r JOIN assertions a
              ON a.project_id=r.project_id AND a.chunk_id=r.id
              AND a.document_id=r.payload::jsonb->>'source_id'
              AND a.document_version_id=r.payload::jsonb#>>'{{metadata,source_version_id}}'
            JOIN record_version_assertions m ON m.project_id=a.project_id AND m.assertion_id=a.id
            JOIN assertion_events e ON e.id=m.assertion_event_id AND e.assertion_id=a.id
            JOIN source_context_support support ON support.project_id=e.project_id AND support.id=e.id
            WHERE {qualified} AND r.payload::jsonb->>'kind'='chunk'
              AND support.invalid_reason IS NULL AND m.record_version_id=ANY(?::text[])"""
        values = [*params, version_ids]
        support_known,support_params=self._support_known(scope,'support')
        statement+=' AND '+support_known;values.extend(support_params)
        if scope.get('known_at'):
            statement += ' AND m.created_at<=? AND a.created_at<=? AND e.created_at<=?'
            values.extend([normalize_time(scope['known_at'])] * 3)
        with self.repo._lock:
            mapped = self.repo._db.execute(statement + ' LIMIT 200', values).fetchall()
        for row in mapped:
            anchor_versions.setdefault(row['version_id'], set()).update(version_links.get(row['anchor_record_version_id'],{row['anchor_record_version_id']}))
        anchors = list({row['version_id']: row for row in [*anchors, *[self.repo._record(row) for row in mapped]]}.values())
        # The source authority must still qualify; frozen old source text alone
        # cannot authorize a withdrawn or out-of-scope document.
        document_ids = {row.get('source_id') for row in anchors} - {None, ''}
        documents = {row['id']: row for row in self.by_ids(project, scope, sorted(document_ids), kinds=['document'])}
        anchors = [row for row in anchors if row.get('source_id') in documents
                   and (row.get('metadata') or {}).get('source_version_id')]
        headings = {}
        for hit in hits:
            if hit.get('kind') == 'chunk' and hit.get('version_id') and hit.get('source_id') in documents:
                metadata = documents[hit['source_id']].get('metadata') or {}
                headings[hit['version_id']] = {key: metadata.get(key) for key in ('title', 'source_file')}
        if not anchors:
            return {'source_chunks': [], 'context_chunks': [], '_document_headings': headings}
        direct_versions = {row.get('version_id') for row in hits}
        source_chunks = [{**row, '_source_anchor_versions': sorted(anchor_versions.get(row['version_id'], set()))}
                         for row in anchors if row['version_id'] not in direct_versions]
        fields = ','.join('c.' + field for field in FIELDS.split(','))
        eligible, eligible_params = self._base(project, artifact_scope, 'c')
        same = (f"{eligible} AND c.payload::jsonb->>'kind'='chunk' AND "
                "c.payload::jsonb->>'source_id'=a.payload::jsonb->>'source_id' AND "
                "c.payload::jsonb#>>'{metadata,source_version_id}'=a.payload::jsonb#>>'{metadata,source_version_id}' AND "
                'c.scope_identity=a.scope_identity')
        order_c = "(COALESCE((c.payload::jsonb#>>'{metadata,start_char}')::bigint,0),c.id)"
        order_a = "(COALESCE((a.payload::jsonb#>>'{metadata,start_char}')::bigint,0),a.id)"
        statement = f"""SELECT neighbors.*, a.id AS anchor_chunk_id, a.version_id AS anchor_chunk_version_id
            FROM record_versions a CROSS JOIN LATERAL (
              (SELECT {fields} FROM record_versions c WHERE {same} AND {order_c}<{order_a}
               ORDER BY {order_c} DESC LIMIT ?)
              UNION ALL
              (SELECT {fields} FROM record_versions c WHERE {same} AND {order_c}>{order_a}
               ORDER BY {order_c} LIMIT ?)
            ) neighbors WHERE a.project_id=? AND a.version_id=ANY(?::text[])
            ORDER BY a.id,neighbors.id LIMIT ?"""
        with self.repo._lock:
            rows = self.repo._db.execute(statement, [*eligible_params, radius, *eligible_params, radius,
                project, [row['version_id'] for row in anchors], max_total + len(hits)]).fetchall()
        seen = direct_versions | {row['version_id'] for row in source_chunks}
        versions_by_id = {}
        for row in anchors:
            versions_by_id.setdefault(row['id'], []).append(row['version_id'])
        context = []
        for row in rows:
            if row['version_id'] not in seen:
                anchor_version = row.get('anchor_chunk_version_id')
                # Older read adapters may omit the version column. Only a
                # unique exact anchor version can supply the same binding.
                if anchor_version is None and len(versions_by_id.get(row['anchor_chunk_id'], [])) == 1:
                    anchor_version = versions_by_id[row['anchor_chunk_id']][0]
                context.append({**self.repo._record(row), 'context_reason': 'adjacent_chunk',
                                'anchor_chunk_id': row['anchor_chunk_id'],
                                '_source_anchor_versions': sorted(anchor_versions.get(anchor_version, set()))})
                seen.add(row['version_id'])
            if len(context) >= max_total:
                break
        return {'source_chunks': source_chunks, 'context_chunks': context, '_document_headings': headings}
