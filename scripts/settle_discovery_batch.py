"""Close a CLI discovery batch through the native intake and publication workflow."""
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sys
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _release_receipt(ontology):
    return {'id': ontology['id'], 'version': ontology['version']}


def _review_guard(draft):
    return {'expected_revision': draft['revision'],
            'expected_ontology_id': draft['base_ontology_id'],
            'validation_fingerprint': draft['validation_fingerprint'],
            'acknowledged_warning_codes': []}


def publish_reviewed_draft(client, project_path, batch, checkpoint, save):
    draft_id = checkpoint['draft_id']
    path = f'{project_path}/ontology-drafts/{quote(draft_id, safe="")}'

    def read(route=''):
        return client.get(path + route, timeout=240).raise_for_status().json()

    def write(route, payload):
        return client.post(path + route, json=payload, timeout=240).raise_for_status().json()

    def hold(reason, issues=()):
        return {'status': 'needs_review', 'reason': reason, 'draft_id': draft_id, 'issues': list(issues)}

    if request := checkpoint.get('publish_request'):
        key = quote(request['idempotency_key'], safe='')
        receipt = read(f'/publish-requests/{key}')
        if receipt['status'] == 'committed':
            return _release_receipt(receipt['ontology'])
        if receipt.get('draft_status') == 'accepted':
            return hold('publication_receipt_mismatch')
        if receipt.get('revision', request['expected_revision']) == request['expected_revision']:
            return _release_receipt(write('/publish', request))
        # A newer draft may have been reviewed after a rejected or uncommitted request.
        # Re-read readiness before preparing a new request for the new revision.

    draft = read()
    if draft['status'] != 'pending' or draft['base_ontology_id'] != checkpoint['intake_request']['expected_ontology_id']:
        return hold('draft_changed')
    if not draft.get('submitted_at'):
        if not draft.get('validation_fingerprint'):
            draft = write('/validate', {'expected_revision': draft['revision']})
        report = draft.get('validation_report') or {}
        if report.get('errors') or report.get('warnings'):
            return hold('draft_validation',
                        (item.get('code', 'validation_issue')
                         for item in (*report.get('errors', []), *report.get('warnings', []))))
        draft = write('/submit', {'expected_revision': draft['revision']})

    readiness = read('/publish-readiness')
    if readiness['approval_counts']['pending'] and not any(
            item['severity'] == 'warning' for item in readiness['items']):
        write('/decisions/batch-approve?view=receipt', _review_guard(draft))
        draft = read()
        readiness = read('/publish-readiness')
    issues = [item['code'] for item in readiness['items'] if item['severity'] in {'error', 'warning'}]
    counts = readiness['approval_counts']
    if (not readiness['ready'] or issues or not counts['total'] or counts['approved'] != counts['total']
            or readiness['revision'] != draft['revision']
            or readiness['validation_fingerprint'] != draft['validation_fingerprint']):
        return hold('draft_not_ready', issues)
    request = {**_review_guard(draft),
               'idempotency_key': f'library-closure:{batch}:{draft_id}:{draft["revision"]}',
               'note': f'批次 {batch} 实体、关系及新增本体定义审核'}
    checkpoint['publish_request'] = request
    save()
    return _release_receipt(write('/publish', request))


def _approved_request(file, project, batch, sources, repo):
    review = json.loads(file.read_text(encoding='utf-8-sig'))
    if not isinstance(review, dict) or (review.get('project'), review.get('batch')) != (project, batch):
        raise ValueError('发布清单与当前项目或抽取批次不一致')
    request = review.get('request')
    if not isinstance(request, dict):
        raise ValueError('发布清单缺少草案确认请求')
    fields = ('expected_ontology_id', 'preview_fingerprint', 'source_fingerprint')
    ids = request.get('candidate_ids')
    fingerprints = request.get('selected_suggestion_fingerprints')
    if (not all(isinstance(request.get(key), str) and request[key] for key in fields)
            or not isinstance(ids, list) or not 1 <= len(ids) <= 10000
            or not all(isinstance(i, str) and i for i in ids) or len(set(ids)) != len(ids)
            or not isinstance(fingerprints, list) or not fingerprints
            or not all(isinstance(i, str) and i for i in fingerprints)
            or request.get('create_new_draft') is not True or request.get('target_draft_id')):
        raise ValueError('发布清单需要新草案预演指纹、明确勾选的结构操作和本批候选 ID')
    selected = repo.get_assertions(project, ids)
    allowed = {(row['document_id'], row['document_version_id']) for row in sources}
    if set(selected) != set(ids) or any(
            row['kind'] not in {'entity', 'relation'} or row['status'] not in {'accepted', 'pending'}
            or (row['document_id'], row['document_version_id']) not in allowed
            for row in selected.values()):
        raise ValueError('发布清单只允许本批成功抽取的实体、关系及其固定来源')
    return {**request, 'idempotency_key': f'library-closure:{batch}:intake'}


class BatchSettlement:
    def __init__(self, client, review_directory=None):
        self.client = client
        self.review_directory = review_directory

    def __call__(self, project, batch, checkpoint, save):
        from knowledge_service.core.config import load_environment
        from knowledge_service.repository import Repository
        from knowledge_service.repository.connection import resolve_dsn
        from knowledge_service.services.discovery_auto_confirmation import confirm_batch_discovery

        load_environment()
        project_path = f'/api/projects/{quote(project, safe="")}'
        if '/' in batch or '\\' in batch or batch in {'.', '..'}:
            raise ValueError('批次 ID 格式不正确')
        file = self.review_directory / f'{batch}.json' if self.review_directory else None
        with closing(Repository(resolve_dsn(), bootstrap=False)) as repo:
            sources = repo.ingest_batches.discovery_confirmation_sources(project, batch)
            header = repo.ingest_batches.get_batch(project, batch)
            if (not header or header['status'] != 'completed'
                    or header['settings'].get('extraction_mode') != 'discovery'):
                return {'status': 'needs_review', 'reason': 'batch_not_completed'}
            if len(sources) != header['counts'].get('succeeded', 0):
                return {'status': 'needs_review', 'reason': 'missing_source_receipts'}

            if not checkpoint.get('intake_request') and file and file.is_file():
                checkpoint['intake_request'] = _approved_request(file, project, batch, sources, repo)
                save()
            if checkpoint.get('intake_request') and not checkpoint.get('release'):
                if not checkpoint.get('draft_id'):
                    receipt = self.client.post(f'{project_path}/ontology-discovery/add-selection',
                        params={'view': 'receipt'}, json=checkpoint['intake_request'],
                        timeout=240).raise_for_status().json()
                    checkpoint['draft_id'] = receipt['draft']['id']
                    save()
                released = publish_reviewed_draft(self.client, project_path, batch, checkpoint, save)
                if released.get('status') == 'needs_review':
                    return released
                checkpoint['release'] = released
                save()

            if intake := checkpoint.get('intake_request'):
                kept = repo.get_assertions(project, intake['candidate_ids'])
                if set(kept) != set(intake['candidate_ids']) or any(
                        row['status'] != 'accepted' or not row.get('canonical_record_id') for row in kept.values()):
                    return {'status': 'needs_review', 'reason': 'published_facts_unconfirmed',
                            'ontology_id': checkpoint['release']['id']}

            ontology = repo.get_ontology(project)
            if checkpoint.get('review_ontology_id') != ontology['id']:
                checkpoint.update(review_ontology_id=ontology['id'], reviewed_runs=[], review_reasons={}, counts={})
                save()
            reviewed = set(checkpoint['reviewed_runs'])
            reasons, counts = Counter(checkpoint['review_reasons']), Counter(checkpoint['counts'])
            todo = sorted({row['run_id'] for row in sources} - reviewed)
            for offset in range(0, len(todo), 8):
                group = set(todo[offset:offset + 8])
                result = confirm_batch_discovery(repo, project, batch, include_attributes=False, apply=True,
                    allow_additive_upgrade=True, group_sources=True, source_run_ids=group)
                if result.get('review_ontology_id') != ontology['id'] or result.get('reason'):
                    return {'status': 'needs_review', 'reason': result.get('reason', 'ontology_changed')}
                done = group.intersection(result.get('reviewed_run_ids', ()))
                reviewed.update(done)
                reasons.update(result.get('review_reasons', {}))
                for key in ('confirmed', 'confirmed_relations', 'already_confirmed', 'skipped_documents'):
                    counts[key] += result.get(key, 0)
                checkpoint.update(reviewed_runs=sorted(reviewed), review_reasons=dict(reasons), counts=dict(counts))
                save()
                if done != group or result.get('status') != 'completed':
                    return {'status': 'needs_review', 'reason': 'batch_review_deferred'}
            if repo.current_ontology_id(project) != ontology['id']:
                return {'status': 'needs_review', 'reason': 'ontology_changed'}
            if counts['skipped_documents']:
                return {'status': 'needs_review', 'reason': 'batch_source_superseded',
                        'skipped_documents': counts['skipped_documents']}
            return {'status': 'completed', 'ontology_id': ontology['id'], 'ontology_version': ontology['version'],
                    'publication': checkpoint.get('release'), 'reviewed_documents': len(sources),
                    'confirmed_entities': counts['confirmed'] - counts['confirmed_relations'],
                    'needs_review': sum(reasons.values()), **counts}
