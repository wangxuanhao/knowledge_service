"""Adopt source-backed open discovery facts using the active published vocabulary."""

from collections import Counter, defaultdict
from copy import deepcopy
import re
from time import sleep

from ..domain.entity_identity import compatible_identity, source_boundary
from ..repository.core import FormalWriteConflict, OntologyPublicationConflict
from .discovery_term_groups import PublishedTermIndex, read_term_bindings
from .ontology import Ontology
from .ontology_discovery import _candidates, _materialize_candidates, _reuse_materialized_records
from .ontology_intake import materialization_context, materialized_records, prepare_intake_facts


_CONNECTORS = re.compile(r'[\s《》「」【】“”"：:，,]*')
_QUALIFIED = re.compile(r'不得|禁止|不适用|不应|除非|除外|仅限|拟|征求意见|公示期')


def _explicit_relation(row, subject, obj):
    evidence = row.get('evidence') or ''
    predicate = str(row.get('proposed_type') or '').strip()
    if not predicate or _QUALIFIED.search(evidence):
        return False
    s, o = subject['text'].strip('《》 '), obj['text'].strip('《》 ')
    if not s or not o or s == o:
        return False
    connector = _CONNECTORS.pattern
    return re.fullmatch(
        connector + re.escape(s) + connector + re.escape(predicate) + connector
        + re.escape(o) + connector + r'[。；;]?', evidence.strip()) is not None


def select_confirmable(candidates, verified, terms):
    """Require an unambiguous published mapping and a verbatim source span."""
    by_id = {row['id']: row for row in candidates}
    selected, held = {}, {}
    for row in candidates:
        cid, kind = row['id'], row['kind']
        if row.get('assertion_status') not in ('pending', 'accepted'):
            continue
        if kind == 'relation':
            continue
        if kind != 'entity':
            if row['assertion_status'] == 'pending':
                held[cid] = 'attribute_requires_review'
            continue
        term = terms.match(row)
        name = str(row.get('text') or '').strip()
        if cid not in verified:
            held[cid] = 'unverified_source'
        elif not term:
            held[cid] = 'unmapped_term'
        elif row['assertion_status'] != 'accepted' and (
                not name or name not in verified[cid] or name == row.get('proposed_type')
                or name in {'本平台', '该平台', '本规范', '本办法', '有关部门'}):
            held[cid] = 'ambiguous_entity'
        else:
            selected[cid] = term['target_iri']
    for row in candidates:
        cid = row['id']
        if row['kind'] != 'relation' or row.get('assertion_status') != 'pending':
            continue
        term = terms.match(row)
        left, right = (row.get(key) for key in ('subject_id', 'object_id'))
        if cid not in verified:
            held[cid] = 'unverified_source'
        elif not term:
            held[cid] = 'unmapped_term'
        elif left not in selected or right not in selected:
            held[cid] = 'unresolved_endpoint'
        elif not _explicit_relation(row, by_id[left], by_id[right]):
            held[cid] = 'unclear_relation_evidence'
        else:
            selected[cid] = term['target_iri']
    return selected, held


def _name(text):
    return str(text or '').strip().casefold()


def _merge_records(records, existing, ontology):
    """Use an identical name, published type and compatible scope for reuse."""
    names = defaultdict(dict)
    merged, targets = {}, {}
    def index(record):
        aliases = record.get('metadata', {}).get('aliases') or []
        for name in {_name(record['text']), *map(_name, aliases)} - {''}:
            names[record['type'], name][record['id']] = record

    for row in existing:
        if row['kind'] == 'entity':
            index(row)

    def attach(target, item):
        if target['id'] not in merged:
            merged[target['id']] = deepcopy(target)
        ids = merged[target['id']]['metadata'].setdefault('discovery_candidate_ids', [])
        ids[:] = list(dict.fromkeys([*ids, *item['metadata'].get('discovery_candidate_ids', [])]))

    for row in records:
        if row['kind'] != 'entity':
            continue
        matches = names[row['type'], _name(row['text'])]
        if row['id'] in matches:
            target = matches[row['id']]
        elif matches:
            compatible = [other for other in matches.values()
                          if source_boundary(other) == source_boundary(row)
                          and compatible_identity(other, row, ontology.identity_policy(row['type']))]
            if len(compatible) != 1:
                continue
            target = compatible[0]
        else:
            target = row
            index(row)
        attach(target, row)
        targets[row['id']] = target['id']
    for row in records:
        if row['kind'] != 'relation':
            continue
        s, o = (targets.get(row[key]) for key in ('subject_id', 'object_id'))
        if s and o and s != o:
            merged[row['id']] = {**row, 'subject_id': s, 'object_id': o}
    return list(merged.values())


def _selected_records(project, candidates, selected, existing, repo, ontology, release):
    maps = {'entity_types': {}, 'relation_types': {}}
    groups = {'entity': 'entity_types', 'relation': 'relation_types'}
    by_label = defaultdict(set)
    for row in candidates:
        if row['id'] in selected:
            by_label[row['kind'], row['proposed_type']].add(selected[row['id']])
    for (kind, label), values in by_label.items():
        if len(values) == 1:
            maps[groups[kind]][label] = next(iter(values))
    scoped = [row for row in candidates if row['id'] in selected
              and row['proposed_type'] in maps[groups[row['kind']]]]
    source = {'id': 'automatic-batch-confirmation', 'candidate_snapshot': scoped, 'mappings': maps}
    records, _ = _materialize_candidates(project, source, release, repository=repo)
    processed = {row['id'] for row in scoped if row['assertion_status'] == 'accepted'}
    records = _reuse_materialized_records(records, existing, processed)
    return _merge_records(records, existing, ontology)


def confirm_batch_discovery(repo, project, batch, progress=lambda *_: None, *, apply=True):
    """Resume by reading the persisted assertion decisions of each finished source."""
    header = repo.ingest_batches.get_batch(project, batch)
    if not header or header['status'] != 'completed' or header['settings'].get('extraction_mode') != 'discovery':
        raise ValueError('自动确认只处理已结束的开放发现批次')
    active = repo.get_ontology(project)
    release = active['id']
    expected = header['settings'].get('ontology_id')
    if expected and release != expected:
        return {'batch_id': batch, 'status': 'needs_review', 'reason': 'ontology_changed'}
    ontology = Ontology(active['turtle'])
    terms = PublishedTermIndex(active['turtle'], read_term_bindings(repo, project, release))
    sources = repo.ingest_batches.discovery_confirmation_sources(project, batch)
    totals, reasons = Counter(), Counter()
    for index, source in enumerate(sources):
        progress(f'核对本批知识 {index + 1}/{len(sources)}', 5 + 90 * index // len(sources))
        for attempt in range(4):
            try:
                with repo.intake_transaction():
                    if repo.current_ontology_id(project) != release:
                        return {'batch_id': batch, 'status': 'needs_review', 'reason': 'ontology_changed',
                                **totals, 'review_reasons': dict(reasons)}
                    counts, held = _confirm_source(repo, project, source, ontology, terms, release, apply)
                totals.update(counts)
                reasons.update(held)
                break
            except (FormalWriteConflict, OntologyPublicationConflict) as exc:
                if not getattr(exc, 'retryable', False) or attempt == 3:
                    raise
                sleep(attempt + 1)
    return {'batch_id': batch, 'status': 'completed', 'documents': len(sources),
            'unverified_documents': header['counts'].get('succeeded', 0) - len(sources), **totals,
            'needs_review': sum(reasons.values()), 'review_reasons': dict(reasons)}


def _confirm_source(repo, project, source, ontology, terms, release, apply):
    document = repo.get_record(project, source['document_id'])
    if document['metadata'].get('run_id') != source['run_id'] or document['metadata'].get('_deleted'):
        return Counter(skipped_documents=1), Counter()
    version = source['document_version_id']
    frozen = repo.get_record_version(project, version)
    if frozen['id'] != document['id']:
        raise ValueError('本批资料与固定原文版本不一致')
    assertions = [row for row in repo.list_assertions(project, document_id=document['id'])
                  if row['document_version_id'] == version]
    candidates = [row for row in _candidates([document], assertions)
                  if row.get('assertion_id') and row['kind'] in ('entity', 'relation', 'attribute')]
    selected_assertions = {row['id']: row for row in assertions}
    text = frozen.get('text') or ''
    verified = {}
    for row in candidates:
        assertion = selected_assertions[row['id']]
        start, end, quote = (assertion.get(key) for key in ('start_char', 'end_char', 'quote'))
        if (type(start) is int and type(end) is int and 0 <= start < end <= len(text)
                and quote == text[start:end] == row.get('evidence')):
            verified[row['id']] = quote
    selected, held = select_confirmable(candidates, verified, terms)
    pending = {row['id'] for row in candidates if row['assertion_status'] == 'pending'}
    counts = Counter(already_confirmed=sum(row['assertion_status']=='accepted' for row in candidates))
    if not selected.keys() & pending:
        return counts, Counter(held.values())
    for linked in repo.overlapping_intake_bindings(project, list(selected)):
        for cid in selected.keys() & set(linked.get('accepted_candidate_ids') or ()):
            if cid in pending:
                held[cid] = 'already_in_draft'
    if any(cid in held for cid in selected):
        selected = {cid: iri for cid, iri in selected.items() if cid not in held}
    scope_ids = {document['id'], *(
        row['assertion_chunk_id'] for row in candidates if row['id'] in selected and row['assertion_chunk_id'])}
    snapshot = repo.discovery_write_snapshot(project, sorted(scope_ids))
    existing = materialized_records(repo, project, snapshot=snapshot)
    records = _selected_records(project, candidates, selected, existing, repo, ontology, release)
    adopted = {cid for row in records for cid in row['metadata'].get('discovery_candidate_ids', ())} & pending
    if adopted and not ontology.validate_timeline(materialization_context(records, existing))['conforms']:
        held.update(dict.fromkeys(adopted, 'ontology_validation_failed'))
        adopted = set()
    if adopted:
        try:
            plan = prepare_intake_facts(repo, project, records, candidates, snapshot=snapshot)
        except ValueError:
            held.update(dict.fromkeys(adopted, 'formal_constraints'))
            return counts, Counter(held.get(cid, 'unresolved_identity_or_endpoint') for cid in pending)
        if apply:
            repo.execute_formal_write(plan)
        counts['confirmed'] = len(adopted)
    held.update({cid: 'unresolved_identity_or_endpoint' for cid in pending-adopted-held.keys()})
    return counts, Counter(held.values())
