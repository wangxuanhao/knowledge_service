"""Exercise the publication checkpoint without using the live service."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import httpx

from scripts.settle_discovery_batch import _approved_request, publish_reviewed_draft


class ReviewedDraftTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.draft = {'status': 'pending', 'submitted_at': 'time', 'revision': 3,
                      'base_ontology_id': 'base', 'validation_fingerprint': 'validation'}
        self.ready = {'ready': True, 'revision': 3, 'validation_fingerprint': 'validation',
                      'approval_counts': {'approved': 2, 'pending': 0, 'total': 2}, 'items': []}
        self.release = None
        self.saved = []
        self.checkpoint = {'draft_id': 'draft', 'intake_request': {'expected_ontology_id': 'base'}}
        self.client = httpx.Client(base_url='http://service.test', transport=httpx.MockTransport(self.handle))
        self.addCleanup(self.client.close)

    def handle(self, request):
        self.calls.append((request.method, request.url.path))
        path = request.url.path
        if '/publish-requests/' in path:
            result = {'status': 'unconfirmed'} if self.release is None else {'status': 'committed', 'ontology': self.release}
            return httpx.Response(200, json=result)
        if path.endswith('/publish-readiness'):
            return httpx.Response(200, json=self.ready)
        if path.endswith('/publish'):
            body = json.loads(request.content)
            self.assertEqual(self.saved[-1]['publish_request'], body)
            self.release = {'id': 'published', 'version': 18}
            raise httpx.ReadError('connection lost after the publication transaction')
        if path.endswith('/draft'):
            return httpx.Response(200, json=self.draft)
        self.fail(f'Unexpected request: {request.url}')

    def run_draft(self):
        def save():
            self.saved.append(json.loads(json.dumps(self.checkpoint)))
        return publish_reviewed_draft(self.client, '/api/projects/p', 'batch', self.checkpoint, save)

    def test_lost_publish_response_recovers_without_resubmitting(self):
        with self.assertRaises(httpx.ReadError):
            self.run_draft()
        self.assertEqual(self.run_draft(), {'id': 'published', 'version': 18})
        self.assertEqual(sum(path.endswith('/publish') for _, path in self.calls), 1)

    def test_draft_warning_keeps_batch_unsettled(self):
        self.ready['items'] = [{'code': 'review_warning', 'severity': 'warning'}]
        result = self.run_draft()
        self.assertEqual(result, {'status': 'needs_review', 'reason': 'draft_not_ready',
                                  'draft_id': 'draft', 'issues': ['review_warning']})
        self.assertFalse(any(path.endswith('/publish') for _, path in self.calls))

    def test_selected_fact_must_come_from_the_successful_version_in_this_batch(self):
        request = {'expected_ontology_id': 'base', 'preview_fingerprint': 'preview',
                   'source_fingerprint': 'source', 'candidate_ids': ['edge'],
                   'selected_suggestion_fingerprints': ['change'], 'create_new_draft': True}
        row = {'kind': 'relation', 'status': 'pending', 'document_id': 'd', 'document_version_id': 'prior'}
        repo = SimpleNamespace(get_assertions=lambda _project, _ids: {'edge': row})
        sources = [{'document_id': 'd', 'document_version_id': 'current'}]
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / 'batch.json'
            file.write_text(json.dumps({'project': 'p', 'batch': 'batch', 'request': request}), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, '固定来源'):
                _approved_request(file, 'p', 'batch', sources, repo)
            row['document_version_id'] = 'current'
            self.assertEqual(_approved_request(file, 'p', 'batch', sources, repo)['idempotency_key'],
                             'library-closure:batch:intake')
