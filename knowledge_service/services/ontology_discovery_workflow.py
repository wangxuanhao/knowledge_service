"""Current candidate read views; writes belong to selected ontology intake."""
# 本模块提供当前候选的读取视图，加入草案或确认复用由本体接收流程完成。
from ..repository.discovery_run_store import discovery_result_kind
from ..repository.page_reads import PageReads
from ..domain.ontology_names import canonical_name
from .discovery_term_groups import group_candidate_terms, read_term_bindings, term_group_counts
from .discovery_vocabulary import audit_formal_vocabulary
from .ontology_discovery import (
    NORMAL_CANDIDATE_KINDS, _candidates, _candidate_lifecycle, _candidate_mindmap,
    _candidate_source_reference, _quality_warnings, _summary,
)


def _term_group_member(row):
    kind = row['kind']
    label = row.get('text')
    if kind == 'relation':
        label = ' → '.join(str(row.get(field) or '待确认')
                           for field in ('subject', 'proposed_type', 'object'))
    elif kind == 'attribute':
        label = f"{row.get('subject') or '待确认'} · {row.get('proposed_type') or '属性'} = {row.get('value')}"
    return {**_candidate_source_reference(row), 'candidate_kind': kind,
            'candidate_label': str(label or '未命名候选').strip()[:240]}


class OntologyDiscoveryWorkflow:
    def __init__(self, service):
        self.service = service

    @staticmethod
    def _runs(repository, project):
        return repository.list_intake_runs(project)

    def overview(self, p, *, compact=False):
        with self.service.repository.independent_read_view() as repository:
            return self._overview_from(repository, p, compact=compact)

    def _overview_from(self, repository, p, *, compact=False):
        if compact:
            candidates, materialized = PageReads(repository).discovery_directory(p)
            summary = {'candidate_count': len(candidates)}
        else:
            inputs = PageReads(repository).discovery_inputs(p)
            candidates = _candidates(inputs['documents'], inputs['assertions'])
            materialized = inputs['materialized']
            summary = {**_summary(candidates), 'quality_warnings': _quality_warnings(candidates)}
        runs = self._runs(repository, p)
        states, counts = _candidate_lifecycle(candidates, runs, materialized)
        ontologies = repository.list_ontologies(p)
        ontology = ontologies[-1] if ontologies else None
        groups = self._term_groups(repository, p, candidates, states, ontology)
        latest = next(iter(runs), None)
        return {**summary,
            'relation_constraint_policy': 'open_no_domain_range',
            'published': bool(ontologies),
            'ontology_id': ontologies[-1]['id'] if ontologies else None,
            'candidate_status_counts': counts,
            'term_group_counts': term_group_counts(groups),
            'pending_document_count': len({item['document_id'] for item in candidates
                if item.get('kind') in NORMAL_CANDIDATE_KINDS
                and states.get(item['id']) == 'pending' and item.get('document_id')}),
            'latest_run': ({'id': latest['id'], 'status': latest['status'],
                'result_kind': discovery_result_kind(latest),
                'unified_draft_id': latest.get('unified_draft_id'),
                'diagnostics': latest.get('diagnostics') or {},
                'created_at': latest.get('created_at'),
                'updated_at': latest.get('updated_at')} if latest else None),
            'unpublished_candidate_count': counts['pending'] + counts['included_in_draft'],
            'requires_candidate_review': bool(counts['pending'] + counts['included_in_draft'] + counts['approved'])}

    def term_groups(self, p, *, state=None, query='', group_id=None, offset=0, limit=30):
        with self.service.repository.independent_read_view() as repository:
            reads = PageReads(repository)
            candidates, materialized = reads.discovery_directory(p)
            states, _ = _candidate_lifecycle(candidates, self._runs(repository, p), materialized)
            versions = repository.list_ontologies(p)
            latest = versions[-1] if versions else None
            groups = self._term_groups(repository, p, candidates, states, latest)
            if group_id:
                group = next((row for row in groups if row['id'] == group_id), None)
                if group is None:
                    raise KeyError(group_id)
                members = sorted(group['candidates'], key=lambda row: (row['document_id'], row['id']))
                page = members[offset:offset + limit]
                details = reads.discovery_inputs(p, document_ids={row['document_id'] for row in page})
                indexed = {(row['document_id'],row['id']):row for row in
                           _candidates(details['documents'],details['assertions'])}
                return {'items': [_term_group_member(indexed[row['document_id'],row['id']]) for row in page],
                        'total': len(members), 'offset': offset, 'limit': limit,
                        'ontology_id': latest['id'] if latest else None}

        name = canonical_name(query)
        matches = [row for row in groups if (state is None or row['state'] == state)
            and (not name or any(name in canonical_name(label) for label in [row['label'], *row['labels']]))]
        return {'items': [{key: value for key, value in row.items() if key != 'candidates'}
                          for row in matches[offset:offset + limit]],
                'total': len(matches), 'counts': term_group_counts(groups), 'offset': offset,
                'limit': limit, 'ontology_id': latest['id'] if latest else None}

    @staticmethod
    def _term_groups(repository, project, candidates, states, ontology):
        if ontology is None:
            return group_candidate_terms(candidates, states, '')
        bindings = read_term_bindings(repository, project, ontology['id'])
        return group_candidate_terms(candidates, states, ontology['turtle'], bindings=bindings)

    def list_runs(self, p):
        with self.service.repository.independent_read_view() as repository:
            repository.get_project(p)
            items = self._runs(repository, p)
            return {'items': items, 'total': len(items)}

    def get_run(self, p, run_id):
        with self.service.repository.independent_read_view() as repository:
            repository.get_project(p)
            run = repository.get_discovery_run(p, run_id)
            if not run.get('intake_request_hash'):
                raise KeyError(run_id)
            return run

    def audit(self, p):
        with self.service.repository.independent_read_view() as repository:
            repository.get_project(p)
            versions = repository.list_ontologies(p)
            return audit_formal_vocabulary(versions[-1]['turtle'] if versions else '')

    def candidate_mindmap(self, p, limit=500):
        with self.service.repository.independent_read_view() as repository:
            # The map uses assertion provenance and state. Evidence previews
            # come from the candidate projection already stored on the document.
            inputs = PageReads(repository).discovery_inputs(p, include_assertion_payload=False)
            candidates = _candidates(inputs['documents'], inputs['assertions'])
            runs = self._runs(repository, p)
            states, _ = _candidate_lifecycle(candidates, runs, inputs['materialized'])
            return _candidate_mindmap(candidates, states, limit)
