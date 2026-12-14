"""Preview and publish a document's corrected applicability and material scope."""
from copy import deepcopy
from hashlib import sha256
import json

from psycopg.errors import DeadlockDetected, LockNotAvailable, SerializationFailure, UniqueViolation

from ..core.time import normalize_time
from ..domain.applicability import DIMENSIONS, comparison_scope_conflict, normalize_applicability
from ..repository.document_scope_correction import DocumentScopeStore


DATE_FIELDS = ('valid_from', 'valid_until')
MATERIAL_FIELDS = ('material_category', 'regulatory_type', 'regulatory_issuer', 'regulatory_number',
                   'regulatory_edition', 'regulatory_source_url')
MATERIAL_QUALIFIERS = ('material_category', 'regulatory_type', 'regulatory_issuer')
IMPACT_GROUPS = ('chunks', 'pinned_chunks', 'pending_assertions', 'entities', 'relations',
                 'attributes', 'related_documents', 'regulatory_comparisons', 'evidence')
FACT_GROUPS = {'entity': 'entities', 'relation': 'relations', 'attribute': 'attributes'}
EXAMPLE_LIMIT = 100
MAX_SCOPE_BATCH_DOCUMENTS = 8


class ScopeCorrectionError(ValueError):
    def __init__(self, code, message, status_code, **details):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.details = details


def _values(record):
    meta = record.get('metadata') or {}
    return {'applicability': normalize_applicability(meta.get('applicability')),
            **{key: record.get(key) for key in DATE_FIELDS},
            **{key: meta.get(key) for key in MATERIAL_FIELDS}}


def _corrected_values(before, changes):
    after = {**before, **changes}
    if 'applicability' in changes:
        after['applicability'] = normalize_applicability({**before['applicability'], **changes['applicability']})
    for key in DATE_FIELDS:
        after[key] = normalize_time(after[key])
    start, end = (after[key] for key in DATE_FIELDS)
    if start and end and start >= end:
        raise ValueError('失效时间必须晚于生效时间')
    return after


def _revision(record, values, changed):
    metadata = deepcopy(record.get('metadata') or {})
    result = {**record, 'metadata': metadata}
    for key in changed:
        if key in DATE_FIELDS:
            result[key] = values[key]
        elif values[key] is None:
            metadata.pop(key, None)
        else:
            metadata[key] = values[key]
    if 'valid_from' in changed:
        metadata['effective_time_source'] = 'explicit' if values['valid_from'] else 'unknown'
    temporal = metadata.get('document_temporal')
    if isinstance(temporal, dict) and isinstance(temporal.get('fields'), dict):
        for key in set(changed).intersection(DATE_FIELDS):
            previous = temporal['fields'].get(key) or {}
            temporal['fields'][key] = {**previous, 'value': values[key], 'status': 'manual'}
    return result


def _equal_scope_value(key, value, previous):
    if key == 'material_category':
        return (value or 'platform_rule') == (previous or 'platform_rule')
    return value == previous


def _chunk_change(chunk, before, after, changed):
    actual = _values(chunk)
    inherited, explicit = [], []
    for key in changed:
        if key == 'applicability':
            continue
        matches = _equal_scope_value(key, actual[key], before[key])
        (inherited if matches else explicit).append(key)
    if 'applicability' in changed:
        actual_scope = actual['applicability'].copy()
        for key in DIMENSIONS:
            if before['applicability'][key] == after['applicability'][key]:
                continue
            if actual_scope[key] == before['applicability'][key]:
                actual_scope[key] = after['applicability'][key]
                inherited.append(key)
            else:
                explicit.append(key)
        after = {**after, 'applicability': actual_scope}
    # An explicit bound may be incompatible with the new inherited bound.
    # Keep that chunk's date interval and send the discrepancy to review.
    start, end = (after[key] if key in inherited else actual[key] for key in DATE_FIELDS)
    if start and end and start >= end:
        explicit.extend(key for key in DATE_FIELDS if key in inherited)
        inherited = [key for key in inherited if key not in DATE_FIELDS]
    revised = [key for key in inherited if key not in DIMENSIONS]
    if any(key in inherited for key in DIMENSIONS):
        revised.append('applicability')
    return (_revision(chunk, after, revised) if revised else None), inherited, explicit


def _filled_descriptive_dimensions(before, after, changed):
    if changed != ['applicability']:
        return ()
    previous, current = before['applicability'], after['applicability']
    dimensions = tuple(name for name in DIMENSIONS if previous[name] != current[name])
    if all(name in {'businesses', 'audiences'} and previous[name]['mode'] == 'unknown'
           and current[name]['mode'] == 'specific' for name in dimensions):
        return dimensions
    return ()


def _scope_contains(container, source, *, filled_dimensions=()):
    for dimension in filled_dimensions or DIMENSIONS:
        proposed = container['applicability'][dimension]
        original = source['applicability'][dimension]
        # Filling a missing document tag leaves unknown evidence on its original pin.
        if proposed['mode'] == 'all' or proposed == original or (filled_dimensions and original['mode'] == 'unknown'):
            continue
        if (proposed['mode'] != 'specific' or original['mode'] != 'specific' or
                not set(original['values']).issubset(proposed['values'])):
            return False
    if filled_dimensions:
        return True
    start, end = container['valid_from'], container['valid_until']
    return (not start or (source['valid_from'] is not None and start <= source['valid_from'])) and (
        not end or (source['valid_until'] is not None and end >= source['valid_until']))


def _pinned_scope(assertion, before):
    payload = assertion['payload']
    metadata = payload.get('metadata') or {}
    applicability = payload.get('applicability') or metadata.get('applicability')
    return {'applicability': normalize_applicability(applicability) if applicability is not None else before['applicability'],
            **{key: normalize_time(payload[key]) if key in payload else before[key] for key in DATE_FIELDS}}


def _support_within_scope(assertion, before, after, filled_dimensions):
    try:
        return _scope_contains(after, _pinned_scope(assertion, before), filled_dimensions=filled_dimensions)
    except ValueError:
        # A malformed legacy occurrence is insufficient to certify changed scope.
        return False


def _comparison_basis(comparison, regulation, rule):
    if regulation is None or (regulation.get('material_category') != 'regulatory'):
        return 'regulatory_category'
    if comparison['rule_document_id'] and (rule is None or rule.get('material_category') not in (None, 'platform_rule')):
        return 'platform_rule_category'
    platform = comparison['platform']
    for record in (regulation, rule):
        if record and platform:
            scope = record['applicability']['platforms']
            if scope['mode'] == 'specific' and platform not in scope['values']:
                return 'platform'
    if rule is None:
        return None
    return comparison_scope_conflict(regulation, rule, regulation['applicability']['platforms'],
                                     rule['applicability']['platforms'])


class DocumentScopeCorrection:
    def __init__(self, repository):
        self.repo = repository

    def preview(self, project_id, document_id, expected_version, changes):
        with self.repo.independent_read_view() as reader, reader.read_snapshot(disable_jit=True):
            return self._plan(reader, project_id, document_id, expected_version, changes)['preview']

    def apply(self, project_id, document_id, expected_version, changes, fingerprint, reason, actor):
        try:
            with self.repo.ingest_batches.document_reprocessing_guard(project_id, document_id):
                store = DocumentScopeStore(self.repo)
                store.lock_write_dependencies(project_id)
                plan = self._checked_plan(project_id, document_id, expected_version, changes, fingerprint)
                document = store.write_revision(project_id, plan['document'], plan['revision'], plan['chunk_updates'])
                return self._save_revision(store, project_id, document, plan, reason, actor)
        except (DeadlockDetected, LockNotAvailable, SerializationFailure, UniqueViolation) as exc:
            raise ScopeCorrectionError('scope_correction_preview_changed',
                '资料或关联信息已发生变化，请重新预览。', 409) from exc

    def apply_batch(self, project_id, requests, *, actor):
        """Commit a bounded group of reviewed, additive applicability revisions."""
        requests = list(requests)
        ids = [request['document_id'] for request in requests]
        if not 1 <= len(ids) <= MAX_SCOPE_BATCH_DOCUMENTS or len(set(ids)) != len(ids):
            raise ValueError('范围更正小批次必须包含 1 至 8 份不同资料')
        if any(set(request['changes']) != {'applicability'} for request in requests):
            raise ValueError('小批次仅接受适用范围补齐')
        store = DocumentScopeStore(self.repo)
        with self.repo._transaction(require_outermost=True):
            store.lock_scope_batch(project_id, ids)
            plans = [self._checked_plan(project_id, request['document_id'], request['expected_version'],
                                         request['changes'], request['fingerprint']) for request in requests]
            selected = set(ids)
            for plan in plans:
                before, after = plan['preview']['before'], plan['preview']['after']
                if (plan['assertions_to_review']
                        or not _filled_descriptive_dimensions(before, after, ['applicability'])):
                    raise ScopeCorrectionError('scope_batch_requires_single', '资料需要单份范围更正', 409)
                if selected.intersection(item['id'] for item in plan['items']['related_documents']):
                    raise ScopeCorrectionError('scope_batch_requires_single', '同批资料存在关联，请缩小批次', 409)
            if len(plans) > 1 and sum(len(plan['chunk_updates']) for plan in plans) > 128:
                raise ScopeCorrectionError('scope_batch_requires_single', '同批片段较多，请缩小批次', 409)
            documents, revisions = store.write_scope_batch(project_id, plans)
            receipts = [self._save_revision(store, project_id, documents[request['document_id']], plan,
                                            request['reason'], actor)
                        for request, plan in zip(requests, plans)]
            self.repo.projections.enqueue_scope_revisions(project_id, revisions)
            return receipts

    def _checked_plan(self, project_id, document_id, expected_version, changes, fingerprint):
        plan = self._plan(self.repo, project_id, document_id, expected_version, changes)
        preview = plan['preview']
        if preview['active_task']:
            raise ScopeCorrectionError('scope_correction_active_task',
                '资料存在未结束的处理任务，请完成或取消任务后重新预览。', 409,
                active_task=preview['active_task'])
        if preview['preview_fingerprint'] != fingerprint:
            raise ScopeCorrectionError('scope_correction_preview_changed',
                '影响范围已发生变化，请重新预览。', 409)
        return plan

    def _save_revision(self, store, project_id, document, plan, reason, actor):
        store.mark_assertions_for_review(project_id, document, plan['assertions_to_review'], reason, actor)
        store.flag_comparisons(project_id, document, plan['comparisons'], reason, actor)
        preview = plan['preview']
        self.repo.save_artifact('document_scope_correction', {
            'id': plan['audit_id'], 'project_id': project_id, 'document_id': document['id'],
            'previous_version_id': plan['document']['version_id'], 'document_version_id': document['version_id'],
            'recorded_at': document['recorded_at'], 'actor': actor, 'reason': reason,
            'before': preview['before'], 'after': preview['after'], 'impact': preview['impact'],
            'reviews': {key: [item['id'] for item in items if item.get('disposition') == 'needs_review']
                        for key, items in plan['items'].items()},
        })
        return {'document': document, 'impact': preview['impact']}

    def _plan(self, reader, project_id, document_id, expected_version, changes):
        document = reader.get_record(project_id, document_id)
        if document['kind'] != 'document' or (document.get('metadata') or {}).get('_deleted'):
            raise KeyError(document_id)
        if document['version'] != expected_version:
            raise ScopeCorrectionError('scope_correction_version_changed', '资料版本已更新，请刷新后重新预览。', 409)
        before = _values(document)
        after = _corrected_values(before, changes)
        changed = [key for key in after if before[key] != after[key]]
        if not changed:
            raise ValueError('没有需要保存的范围更正。')
        store = DocumentScopeStore(reader)
        active_task = store.active_task(project_id, document)
        revision = _revision(document, after, changed)
        items = {key: [] for key in IMPACT_GROUPS}
        chunk_updates = []
        for chunk in reader.document_chunks(project_id, document_id):
            update, inherited, explicit = _chunk_change(chunk, before, after, changed)
            meta = chunk.get('metadata') or {}
            reference = {'id': chunk['id'], 'version_id': chunk['version_id'],
                         'label': str(meta.get('article_number') or chunk['text'][:80] or chunk['id']),
                         'source_version_id': meta.get('source_document_version_id')}
            if update is not None:
                chunk_updates.append((chunk, update))
                items['chunks'].append({**reference, 'fields': inherited, 'disposition': 'revise'})
            if explicit:
                items['pinned_chunks'].append({**reference, 'fields': explicit, 'disposition': 'needs_review'})
            if reference['source_version_id']:
                items['evidence'].append({**reference, 'disposition': 'preserve_pin', 'kind': 'chunk'})
        assertions_to_review, comparisons, support = self._linked_impact(
            store, project_id, document_id, before, after, changed, items,
            {chunk['version_id'] for chunk, _ in chunk_updates})
        payload = {'document_id': document_id, 'document_version_id': document['version_id'], 'after': after,
                   'items': items, 'other_support': support}
        fingerprint = sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()
        audit_id = 'document-scope-correction:' + fingerprint
        previous = document.get('metadata', {}).get('scope_correction')
        previous_override = previous.get('date_overrides') if isinstance(previous, dict) else None
        previous_override = previous_override if isinstance(previous_override, dict) else {}
        revision['metadata']['scope_correction'] = {'id': audit_id,
            'previous_document_version_id': document['version_id'],
            'date_overrides': {**previous_override, **{key: after[key] for key in DATE_FIELDS if key in changed}}}
        preview = {'expected_version': expected_version, 'before': before, 'after': after, 'active_task': active_task,
                   'impact': {key: {'count': len(values), 'items': values[:EXAMPLE_LIMIT]} for key, values in items.items()},
                   'preview_fingerprint': fingerprint}
        return {'document': document, 'revision': revision, 'chunk_updates': chunk_updates, 'items': items,
                'assertions_to_review': assertions_to_review, 'comparisons': comparisons, 'preview': preview,
                'audit_id': audit_id}

    @staticmethod
    def _linked_impact(store, project_id, document_id, before, after, changed, items, revised_chunks):
        assertions = store.assertions(project_id, document_id)
        facts = store.facts(project_id, document_id, assertions)
        support = store.other_support(project_id, document_id, [fact['id'] for fact in facts])
        related_ids = {row['document_id'] for row in support if row['document_id']}
        support_by_fact = {}
        for row in support:
            support_by_fact.setdefault(row['record_id'], set()).add(row['document_id'])
        scope_changed = bool(set(changed).intersection({'applicability', *DATE_FIELDS}))
        material_changed = any(not _equal_scope_value(key, before[key], after[key]) for key in MATERIAL_QUALIFIERS)
        review_links = scope_changed or material_changed
        filled_dimensions = _filled_descriptive_dimensions(before, after, changed)
        assertions_to_review = []
        for assertion in assertions:
            label = str(assertion['payload'].get('name') or assertion.get('quote') or assertion['id'])[:160]
            pinned = {'id': assertion['id'], 'kind': assertion['kind'], 'label': label,
                      'document_version_id': assertion['document_version_id'], 'chunk_id': assertion['chunk_id'],
                      'decision_version': assertion['decision_version'], 'status': assertion['status']}
            if assertion['document_version_id']:
                items['evidence'].append({**pinned, 'disposition': 'preserve_pin'})
            needs_review = (assertion['kind'] in FACT_GROUPS and assertion['status'] in {'pending', 'accepted'}
                            and (material_changed or (scope_changed and
                                 not _support_within_scope(assertion, before, after, filled_dimensions))))
            if needs_review:
                assertions_to_review.append(assertion)
            if assertion['status'] in {'pending', 'contradicting'}:
                review_pending = review_links and (not filled_dimensions or needs_review
                                                   or assertion['status'] == 'contradicting')
                items['pending_assertions'].append({
                    **pinned, 'disposition': 'needs_review' if review_pending else 'preserve_pin'})
        reviewed_fact_ids = {row['canonical_record_id'] for row in assertions_to_review}
        for fact in facts:
            others = support_by_fact.get(fact['id'], set())
            review_fact = review_links and (not filled_dimensions or fact['id'] in reviewed_fact_ids)
            items[FACT_GROUPS[fact['kind']]].append({
                'id': fact['id'], 'version_id': fact['version_id'], 'label': fact['label'],
                'disposition': 'needs_review' if review_fact else 'preserve_pin',
                'manual_scope': bool(fact['manual_actor']),
                'other_support_count': len(others), 'other_document_ids': sorted(item for item in others if item),
            })
        comparisons = store.comparisons(project_id, document_id)
        for comparison in comparisons:
            related_ids.update(item for item in (comparison['regulation_document_id'], comparison['rule_document_id'])
                               if item and item != document_id)
        related = store.related_documents(project_id, related_ids)
        for comparison in comparisons:
            document_ids = [comparison['regulation_document_id'], comparison['rule_document_id']]
            counterparts = [_values(related[key]) if key in related else None for key in document_ids]
            previous = [before if key == document_id else counterpart for key, counterpart in zip(document_ids, counterparts)]
            corrected = [after if key == document_id else counterpart for key, counterpart in zip(document_ids, counterparts)]
            before_basis = _comparison_basis(comparison, *previous)
            after_basis = _comparison_basis(comparison, *corrected)
            basis = after_basis if after_basis != before_basis else None
            if not basis and comparison['status'] == 'pending' and revised_chunks.intersection(
                    (comparison['regulation_chunk_version'], comparison['rule_chunk_version'])):
                basis = 'source_revision'
            items['regulatory_comparisons'].append({**comparison, 'label': comparison['requirement'] or comparison['platform'],
                'basis': basis, 'disposition': 'needs_review' if basis else 'preserve_pin'})
        for key, record in related.items():
            items['related_documents'].append({'id': key, 'version_id': record['version_id'],
                                               'label': record['metadata'].get('title') or key,
                                               'disposition': 'needs_review' if review_links else 'preserve_pin'})
        return assertions_to_review, items['regulatory_comparisons'], support
