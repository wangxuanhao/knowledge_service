"""Group source-backed candidate terms against the active published vocabulary."""
from collections import defaultdict
from hashlib import sha256
import json

from ..domain.ontology_names import canonical_name
from .ontology import Ontology
from .ontology_vocabulary import alternative_labels, index_governed_vocabulary


_TERM_KINDS = {'entity': 'class', 'relation': 'relation', 'attribute': 'attribute'}
TERM_BINDINGS_ARTIFACT = 'candidate_term_bindings'


def term_bindings_id(project, ontology_id):
    return f'candidate-term-bindings:{project}:{ontology_id}'


def read_term_bindings(repository, project, ontology_id):
    if not ontology_id:
        return {}
    try:
        artifact = repository.get_artifact(TERM_BINDINGS_ARTIFACT, term_bindings_id(project, ontology_id))
    except KeyError:
        return {}
    if artifact.get('project_id') != project or artifact.get('ontology_id') != ontology_id:
        raise ValueError('候选术语映射的项目或本体版本不一致')
    return artifact['bindings']


class PublishedTermIndex:
    def __init__(self, turtle, bindings=None):
        graph = Ontology(turtle).graph
        self.labels, self.terms = defaultdict(set), {}
        self.bindings = bindings or {}
        for term in index_governed_vocabulary(graph):
            if not term.active or len(term.kinds) != 1:
                continue
            kind, = term.kinds
            title = next((str(value) for value in term.label_values
                          if (getattr(value, 'language', '') or '').lower().startswith('zh')),
                         next(iter(term.labels), term.local_name))
            self.terms[term.iri] = {'target_iri': term.iri, 'target_kind': kind, 'label': title}
            for value in (*term.labels, term.local_name, *alternative_labels(graph, term.node)):
                if name := canonical_name(value):
                    self.labels[kind, name].add(term.iri)

    def match(self, candidate):
        kind = _TERM_KINDS.get(candidate['kind'])
        if kind is None:
            return None
        name = canonical_name(candidate.get('proposed_type'))
        options = set(self.labels.get((kind, name), ()))
        iri = candidate.get('iri')
        if self.terms.get(iri, {}).get('target_kind') == kind:
            options.add(iri)
        binding = self.bindings.get(candidate['id'])
        if binding and candidate.get('assertion_id') == candidate['id']:
            version, target = binding
            if (version and version == candidate.get('assertion_document_version_id')
                    and candidate.get('assertion_document_id') == candidate.get('document_id')
                    and self.terms.get(target, {}).get('target_kind') == kind
                    and (not options or target in options)):
                return self.terms[target]
        return self.terms[next(iter(options))] if len(options) == 1 else None


def group_candidate_terms(candidates, states, turtle, *, bindings=None):
    vocabulary = PublishedTermIndex(turtle, bindings)

    groups = {}
    for candidate in candidates:
        kind = _TERM_KINDS.get(candidate['kind'])
        if (not kind or states.get(candidate['id']) != 'pending'
                or candidate.get('assertion_status') != 'pending'
                or not candidate.get('assertion_id')
                or candidate.get('assertion_document_id') != candidate.get('document_id')):
            continue
        label = str(candidate.get('proposed_type') or '').strip()
        match = vocabulary.match(candidate)
        key = (kind, 'published', match['target_iri']) if match else (kind, 'review', canonical_name(label))
        if key not in groups:
            groups[key] = {
                'id': sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest(),
                'kind': kind, 'state': key[1], 'target_iri': match['target_iri'] if match else None,
                'label': match['label'] if match else label,
                'labels': set(), 'documents': set(), 'candidates': [],
            }
        group = groups[key]
        group['labels'].add(label)
        group['documents'].add(candidate['document_id'])
        group['candidates'].append(candidate)

    for group in groups.values():
        group['labels'] = sorted(group['labels'])
        if group['state'] == 'review':
            group['label'] = group['labels'][0]
        group['candidate_count'] = len(group['candidates'])
        group['document_count'] = len(group.pop('documents'))
    return sorted(groups.values(), key=lambda row: (-row['candidate_count'], row['kind'], row['label'], row['id']))


def term_group_counts(groups):
    matched = [row for row in groups if row['state'] == 'published']
    return {'total': len(groups), 'published': len(matched), 'review': len(groups) - len(matched),
            'candidate_count': sum(row['candidate_count'] for row in groups),
            'published_candidate_count': sum(row['candidate_count'] for row in matched)}
