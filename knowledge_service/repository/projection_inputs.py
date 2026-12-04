"""One bounded authority collector for projection writes, builds and audits.

Every dependency for a batch is selected in one PostgreSQL statement, including
when called within a READ COMMITTED business transaction. Streaming builds use
one independent repeatable read view across all keyset batches. Payload numbers
are parsed from PostgreSQL text as Decimal before any native type conversion.
"""
# 构建、增量投递和核验从同一入口收集权威依赖，便于比较预期投影与实际行。
from __future__ import annotations
from dataclasses import replace

from ..domain.search_filter_catalog import parse_filter_json
from ..domain.search_projection import ProjectionInput
from .scoped_reads import _support_matches_record


_ENVELOPE = ('project_id', 'id', 'version', 'version_id', 'recorded_at', 'superseded_at')
MAX_BATCH_SIZE = 4096


def _bound(value, name):
    if type(value) is not int or not 1 <= value <= MAX_BATCH_SIZE:
        raise ValueError(f'{name} 必须为 1 到 {MAX_BATCH_SIZE} 的整数')
    return value


def _selection(values, limit):
    if values is None:
        return None
    if not isinstance(values, (list, tuple)) or any(
            not isinstance(value, str) or not value for value in values):
        raise ValueError('投影选择必须为非空 ID 的列表')
    # Duplicates are one selected identity; first occurrence defines order.
    selected = list(dict.fromkeys(values))
    if len(selected) > limit:
        raise ValueError('投影选择超过有界批次容量')
    return selected


def _statement(where):
    return f"""SELECT r.*, (o.id IS NOT NULL) AS ontology_known,
          owner.label AS owner_label, property.label AS property_label,
          doc.document_title AS document_title, doc.document_file AS document_file,
          COALESCE(support.contexts,'[]'::json) AS source_contexts
        FROM record_versions r
        LEFT JOIN ontologies o ON o.project_id=r.project_id AND o.id=r.payload::jsonb->>'ontology_id'
        LEFT JOIN LATERAL (SELECT e.payload::jsonb->>'text' AS label FROM record_versions e
            WHERE r.read_kind='attribute' AND e.project_id=r.project_id
              AND e.id=r.read_subject_id AND e.superseded_at IS NULL AND e.read_kind='entity' LIMIT 1) owner ON TRUE
        LEFT JOIN LATERAL (SELECT COALESCE(NULLIF(item->>'label_zh',''),NULLIF(item->>'label',''),item->>'name') AS label
            FROM jsonb_array_elements(COALESCE(o.summary::jsonb->'attributes','[]'::jsonb)) item
            WHERE r.read_kind='attribute' AND (item->>'id'=r.read_type OR item->>'name'=r.read_type) LIMIT 1) property ON TRUE
        LEFT JOIN LATERAL (SELECT d.payload::jsonb#>>'{{metadata,title}}' AS document_title,
                d.payload::jsonb#>>'{{metadata,source_file}}' AS document_file
            FROM record_versions d
            WHERE r.read_kind='chunk' AND d.project_id=r.project_id
              AND d.id=r.payload::jsonb->>'source_id'
              AND d.read_kind='document' AND d.superseded_at IS NULL
              AND d.read_visible AND NOT d.read_quarantined LIMIT 1) doc ON TRUE
        LEFT JOIN LATERAL (SELECT json_agg(c.context ORDER BY c.id) AS contexts FROM (
            SELECT s.id,json_build_object('id',s.id,'version',s.decision_version,
                'valid_from',s.valid_from,'valid_until',s.valid_until,
                'metadata',json_build_object('applicability',s.applicability::jsonb)) AS context
            FROM source_context_support s WHERE s.project_id=r.project_id AND s.record_id=r.id
              AND r.read_kind IN ('entity','relation','attribute')
              AND {_support_matches_record('r','s')}
              AND s.known_until IS NULL AND s.invalid_reason IS NULL ORDER BY s.id LIMIT 10001) c) support ON TRUE
        WHERE r.project_id=? AND {where}
        ORDER BY r.id,r.version_id LIMIT ?"""


def _record(row, prefix=''):
    if prefix and row[prefix + 'version_id'] is None:
        return None
    payload = row[prefix + 'payload']
    if not isinstance(payload, str):
        raise ValueError('投影收集必须读取 PostgreSQL 原始 payload 文本')
    value = parse_filter_json(payload)
    if not isinstance(value, dict):
        raise ValueError('投影 payload 必须为对象')
    return {**value, **{key: row[prefix + key] for key in _ENVELOPE}}


def _document_label(title, file):
    """Compose a bounded source heading so vector recall can also hit title/file."""
    from ..domain.search_projection import document_heading
    return document_heading(title, file)


def _input(row):
    contexts=row.get('source_contexts') or []
    if isinstance(contexts,str):
        import json
        contexts=json.loads(contexts)
    if len(contexts)>10000:raise ValueError('单条记录的来源上下文超过投影预算，请检查来源并分批维护')
    return ProjectionInput(record=_record(row), ontology_known=row['ontology_known'],
        owner_label=row.get('owner_label') or '',property_label=row.get('property_label') or '',
        document_label=_document_label(row.get('document_title'),row.get('document_file')),
        source_contexts=tuple(contexts))


class ProjectionInputs:
    def __init__(self, repository, *, material_incident_contexts=True):
        self.repository = repository
        self.material_incident_contexts = material_incident_contexts

    def _read(self, reader, project_id, where, params, limit, *, context_batch_size=1000):
        with reader._lock:
            rows = reader._db.execute(_statement(where), [project_id, *params, limit]).fetchall()
        from .projection_contexts import ProjectionContexts
        collector = ProjectionContexts(reader)
        values = tuple(_input(row) for row in rows)
        hydrated = []
        for start in range(0, len(values), context_batch_size):
            batch = values[start:start + context_batch_size]
            contexts = collector.collect(project_id, [value.record for value in batch],
                direct={value.record['id']: list(value.source_contexts) for value in batch},
                material_incident_contexts=self.material_incident_contexts)
            hydrated.extend(replace(value, source_contexts=tuple(contexts.get(value.record['id'], ())))
                            for value in batch)
        return tuple(hydrated)

    def collect(self, project_id, record_ids=None, *, version_ids=None, limit=256):
        """Collect exact versions or current IDs, in requested first-ID order.

        Missing identities are omitted. With no selection, return current rows
        in ID order, raising if the bound would truncate them. Use ``batches``
        for a project scan. A selection exceeding the bound always raises.
        """
        _bound(limit, 'limit')
        if record_ids is not None and version_ids is not None:
            raise ValueError('record_ids 与 version_ids 不能同时选择')
        records, versions = _selection(record_ids, limit), _selection(version_ids, limit)
        selected = versions if versions is not None else records
        if selected == []:
            return ()
        where, params = "r.superseded_at IS NULL AND r.read_visible AND NOT r.read_quarantined AND r.read_kind IN ('entity','relation','attribute','chunk')", []
        if versions is not None:
            where += ' AND r.version_id=ANY(?::text[])'
            params = [versions]
        elif records is not None:
            where += ' AND r.id=ANY(?::text[])'
            params = [records]
        with self.repository.independent_read_view() as reader:
            values = self._read(reader, project_id, where, params, limit + 1)
        if len(values) > limit:
            raise ValueError('投影读取超过有界批次容量；使用 batches')
        if selected is None:
            return values
        key = 'version_id' if versions is not None else 'id'
        by_id = {value.record[key]: value for value in values}
        return tuple(by_id[identity] for identity in selected if identity in by_id)

    def snapshot_versions(self, project_id, version_ids):
        """Hydrate an existing captured receipt, preserving its original body."""
        selected = _selection(version_ids, MAX_BATCH_SIZE)
        if not selected:
            return ()
        with self.repository.independent_read_view() as reader:
            # 历史版本可能属于同一记录。批量读取原文，按版本保留各自的来源上下文和查询预算。
            values = self._read(reader, project_id, 'r.version_id=ANY(?::text[])', [selected], len(selected),
                                context_batch_size=1)
        # Receipt versions were current when captured. Catchup events remove
        # versions superseded after that snapshot before validation/activation.
        from dataclasses import replace
        return tuple(replace(value,record={**value.record,'superseded_at':None}) for value in values)

    def batches(self, project_id, *, batch_size=64,after=None):
        """Yield bounded current-row tuples in one consistent project snapshot.

        Business transactions reuse their writer connection for read-own-writes
        and may be READ COMMITTED. They cannot host a project stream; callers
        must use bounded ``collect`` there or stream from an independent view.
        """
        _bound(batch_size, 'batch_size')
        transaction = getattr(self.repository, '_transaction_state', None)
        if (getattr(transaction, 'depth', 0) and
                not getattr(self.repository, '_is_read_view', False)):
            raise RuntimeError('projection batches cannot run inside a business transaction; '
                               'use collect or an independent read view')
        if after is not None and (not isinstance(after,str) or not after):raise ValueError('无效的投影游标')
        with self.repository.independent_read_view() as reader:
            while True:
                where, params = "r.superseded_at IS NULL AND r.read_visible AND NOT r.read_quarantined AND r.read_kind IN ('entity','relation','attribute','chunk')", []
                if after is not None:
                    where += ' AND r.id>?'
                    params.append(after)
                values = self._read(reader, project_id, where, params, batch_size)
                if not values:
                    return
                yield values
                after = values[-1].record['id']


__all__ = ['MAX_BATCH_SIZE', 'ProjectionInputs']
