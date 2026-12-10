"""Application operations for scoped graph views and paged knowledge records."""
from contextlib import nullcontext
from functools import wraps
import logging

from ..core.logging import project_operation
from ..repository.scoped_reads import ScopedReads, business_scope_snapshot
from .graph_sessions import GraphSessions
from .graph_neighborhood import present_neighborhood
from .graph_progressive_search import progressive_search
from .service import public

LOG = logging.getLogger(__name__)


def _snapshot_operation(operation):
    @wraps(operation)
    def read(self, *args, **kwargs):
        factory = getattr(self.service, 'independent_read_view', None)
        with factory() if factory is not None else nullcontext(self.service) as service:
            workspace = self if service is self.service else GraphWorkspace(service)
            return operation(workspace, *args, **kwargs)
    return read


class GraphWorkspace:
    def __init__(self, service):
        self.service = service
        self.reads = ScopedReads(service.repository)
        self.sessions = GraphSessions(service.repository)

    @_snapshot_operation
    @project_operation(LOG, '读取图谱邻域')
    def neighborhood(self, project, values):
        values = dict(values)
        options = {key: values.pop(key) for key in ('seeds', 'hops', 'direction', 'max_nodes', 'max_edges')}
        result = self.reads.neighbors(project, values, **options)
        return present_neighborhood(self.service, self.reads, project, values, result, options['seeds'])

    @_snapshot_operation
    @project_operation(LOG, '检索图谱邻域')
    def neighborhood_search(self, project, values):
        scope = dict(values)
        options = {key: scope.pop(key) for key in (
            'seeds', 'hops', 'direction', 'max_nodes', 'max_edges', 'relationship_types', 'filter_steps')}
        result = progressive_search(self.reads, project, scope, self.service.ontology_labels(project), **options)
        return present_neighborhood(self.service, self.reads, project, scope, result, options['seeds'])

    @_snapshot_operation
    def records_page(self, project, values):
        values = dict(values)
        query, cursor, limit, include_total, record_ids = (
            values.pop(key) for key in ('query', 'cursor', 'limit', 'include_total', 'record_ids'))
        kinds = values.get('kinds')
        can_read_entities = kinds is None or not {'entity', 'relation', 'attribute'}.isdisjoint(kinds)
        snapshot = business_scope_snapshot(self.service.repository, values) if can_read_entities else nullcontext()
        with snapshot:
            if record_ids is not None:
                if cursor is not None or query:
                    raise ValueError('精确记录定位不能同时提供分页游标或关键词')
                records = self.reads.by_ids(project, values, record_ids)
                result = {'records': records, 'total': len(records) if include_total else None, 'next_cursor': None}
            else:
                result = self.reads.page(project, values, query=query, after=cursor,
                                         limit=limit, include_total=include_total)
            endpoint_ids = {record.get(key) for record in result['records']
                            for key in ('subject_id', 'object_id') if record.get(key)}
            endpoints = self.reads.by_ids(project, values, sorted(endpoint_ids), kinds=['entity']) if endpoint_ids else []
            if kinds == ['relation']:
                names = {row['id']:row['text'] for row in endpoints if not (row.get('metadata') or {}).get('_deleted')}
                missing = endpoint_ids - names.keys()
                if missing:
                    # A source filter can exclude an endpoint's own evidence while keeping the relation visible.
                    # Resolve only those display names using the same temporal scope as the ledger's old lookup.
                    temporal = {'known_at': values.get('known_at'), 'valid_at': values.get('valid_at'),
                                'include_unknown': True}
                    labels = self.reads.by_ids(project, temporal, sorted(missing), kinds=['entity'])
                    names.update({row['id']:row['text'] for row in labels if not (row.get('metadata') or {}).get('_deleted')})
                result['endpoint_names'] = names
        self.service.annotate_structure_pending(project, [*result['records'], *endpoints])
        return {**result, 'records': [public(record) for record in result['records']]}

    @_snapshot_operation
    def record_counts(self, project, values):
        scope = dict(values)
        query = scope.pop('query')
        kinds = scope.pop('kinds')
        snapshot = (business_scope_snapshot(self.service.repository, scope)
                    if kinds is None or 'entity' in kinds else nullcontext())
        with snapshot:
            return {'counts': self.reads.counts_by_kind(project, scope, kinds=kinds, query=query)}
