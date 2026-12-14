"""Exercise restart and lost-response cases without a live project or provider."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx


SCRIPT = Path(__file__).resolve().parents[2] / 'scripts' / 'reprocess_library.py'


class LibraryRunTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('reprocess_library', SCRIPT)
        self.script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.script)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'run.json'
        self.client = httpx.Client(base_url='http://local.test', transport=httpx.MockTransport(self.handle))
        self.addCleanup(self.client.close)
        self.sources = ['c', 'b', 'a']
        self.receipts = {}
        self.requests = []
        self.scopes = []
        self.statuses = {}
        self.disconnect_submit = False
        self.disconnect_poll = False

    def handle(self, request):
        path = request.url.path
        if path == '/api/ingest/capabilities':
            return httpx.Response(200, json={'max_batch_items': 2, 'server_concurrency_limit': 4,
                                             'concurrency_choices': ['auto', 1, 2, 4]})
        if path.endswith('/sources'):
            self.scopes.append(json.loads(request.content))
            second = request.url.params.get('cursor') == 'next'
            ids = self.sources[2:] if second else self.sources[:2]
            return httpx.Response(200, json={'documents': [{'id': item} for item in ids],
                                            'total': len(self.sources), 'next_cursor': None if second else 'next'})
        if path.endswith('/reprocess'):
            body = json.loads(request.content)
            self.requests.append(body)
            key = body['idempotency_key']
            if key not in self.receipts:
                ident = f'batch-{len(self.receipts) + 1}'
                self.receipts[key] = {'batch': {'id': ident}, 'skipped': [],
                                      'accepted_count': len(body['document_ids'])}
            if self.disconnect_submit:
                self.disconnect_submit = False
                raise httpx.ReadError('connection closed after commit')
            return httpx.Response(202, json=self.receipts[key])
        ident = path.rsplit('/', 1)[-1]
        if self.disconnect_poll:
            self.disconnect_poll = False
            raise httpx.ConnectError('service restarted')
        return httpx.Response(200, json={'id': ident, 'status': self.statuses.get(ident, 'completed')})

    def run_script(self, execute=False, **options):
        return self.script.run(self.client, self.path, 'project', execute=execute, batch_size=2,
                               poll_seconds=0, **options)

    def test_preview_freezes_ids_and_lost_submit_response_reuses_same_server_batch(self):
        self.assertEqual(self.run_script(), 0)
        self.assertFalse(self.requests)
        self.sources.append('added-later')
        self.disconnect_submit = True
        with self.assertRaises(httpx.ReadError):
            self.run_script(execute=True)
        self.assertEqual(self.run_script(execute=True), 0)
        self.assertEqual(self.requests[0], self.requests[1])
        self.assertEqual([item['document_ids'] for item in self.requests], [['a', 'b'], ['a', 'b'], ['c']])
        self.assertEqual(len(self.receipts), 2)
        self.assertFalse(self.requests[0]['extract_attributes'])
        self.assertEqual(self.requests[0]['extraction_context'], 'chunks')

    def test_attribute_extraction_is_an_explicit_frozen_opt_in(self):
        self.run_script(extract_attributes=True)
        with self.assertRaises(ValueError):
            self.run_script(execute=True, extract_attributes=False)
        self.assertEqual(self.run_script(execute=True), 0)
        self.assertTrue(all(item['extract_attributes'] for item in self.requests))

    def test_plan_submits_only_its_frozen_model_profile(self):
        self.run_script(llm_profile_id='fixture-flash')
        with self.assertRaises(ValueError):
            self.run_script(execute=True, llm_profile_id='fixture-dsv4')
        self.assertEqual(self.run_script(execute=True), 0)
        self.assertTrue(all(item['llm_profile_id'] == 'fixture-flash' for item in self.requests))

    def test_restart_during_poll_resumes_from_saved_receipt(self):
        self.run_script()
        self.disconnect_poll = True
        with self.assertRaises(httpx.ConnectError):
            self.run_script(execute=True)
        self.assertEqual(self.run_script(execute=True), 0)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.run_script(execute=True), 0)
        self.assertEqual(len(self.requests), 2)

    def test_explicit_script_confirmation_runs_after_extraction_and_resumes(self):
        self.run_script()
        confirmations = []

        def confirm(project, batch):
            confirmations.append((project, batch))
            if batch == 'batch-2' and len(confirmations) == 2:
                raise InterruptedError('stopped after writing')
            return {'status': 'completed', 'confirmed': 4, 'needs_review': 1}

        with self.assertRaises(InterruptedError):
            self.run_script(execute=True, confirm_batch=confirm)
        self.assertEqual(self.run_script(execute=True, confirm_batch=confirm), 0)
        self.assertEqual(confirmations, [('project', 'batch-1'), ('project', 'batch-2'),
                                         ('project', 'batch-2')])
        self.assertEqual(len(self.requests), 2)
        state = json.loads(self.path.read_text(encoding='utf-8'))
        self.assertEqual(state['batches']['2']['graph_confirmation']['confirmed'], 4)

    def test_paused_and_failed_batches_stop_new_work_until_resolved_or_allowed(self):
        self.run_script()
        self.statuses['batch-1'] = 'paused'
        self.assertEqual(self.run_script(execute=True), 2)
        self.assertEqual(len(self.requests), 1)
        self.statuses['batch-1'] = 'completed_with_errors'
        self.assertEqual(self.run_script(execute=True), 2)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.run_script(execute=True, continue_on_errors=True), 2)
        self.assertEqual(len(self.requests), 2)
        self.statuses['batch-1'] = 'completed'
        self.assertEqual(self.run_script(execute=True), 0)
        self.assertEqual(len(self.requests), 2)

    def test_execute_rejects_missing_preview(self):
        with self.assertRaisesRegex(ValueError, '预览'):
            self.run_script(execute=True)
        self.assertFalse(self.requests)

    def test_short_disconnect_is_retried_using_the_same_run(self):
        self.run_script()
        self.disconnect_submit = True
        with patch.object(self.script.time, 'sleep'):
            self.assertEqual(self.script.run_with_retries(lambda: self.run_script(execute=True)), 0)
        self.assertEqual(self.requests[0], self.requests[1])
        self.assertEqual(len(self.receipts), 2)

    def test_batch_settlement_blocks_next_submission_even_with_continue_on_errors(self):
        self.run_script()
        calls = []

        def settle(project, batch, checkpoint, save):
            calls.append(batch)
            if not checkpoint.get('draft_id'):
                checkpoint['draft_id'] = 'reviewed-draft'
                save()
                return {'status': 'needs_review'}
            return {'status': 'completed', 'ontology_id': 'published-release'}

        self.assertEqual(self.run_script(execute=True, settle_batch=settle,
                                         continue_on_errors=True), 2)
        self.assertEqual(len(self.requests), 1)
        with self.assertRaisesRegex(ValueError, '审核发布'):
            self.run_script(execute=True)

        self.assertEqual(self.run_script(execute=True, settle_batch=settle, max_batches=1), 0)
        self.assertEqual(calls, ['batch-1', 'batch-1'])
        self.assertEqual(len(self.requests), 1)
        state = json.loads(self.path.read_text(encoding='utf-8'))
        self.assertEqual(state['batches']['1']['settlement']['result']['ontology_id'], 'published-release')

    def test_in_progress_queued_batch_is_polled_before_settlement(self):
        self.run_script()
        self.statuses['batch-1'] = 'queued'
        settled = []

        def ready(_seconds):
            self.statuses['batch-1'] = 'completed'

        def settle(_project, batch, _checkpoint, _save):
            settled.append(batch)
            return {'status': 'completed'}

        with patch.object(self.script.time, 'sleep', side_effect=ready):
            self.assertEqual(self.run_script(execute=True, settle_batch=settle), 0)
        self.assertEqual(settled, ['batch-1', 'batch-2'])

    def test_preview_freezes_material_filter_and_adaptive_mode(self):
        self.run_script(material='regulatory', extraction_context='adaptive', window_tokens=8000)
        expected = {'filters': {'field': 'metadata.material_category', 'op': 'eq', 'value': 'regulatory'}}
        self.assertEqual(self.scopes, [expected, expected])
        with self.assertRaisesRegex(ValueError, '资料类别'):
            self.run_script(execute=True, material='platform_rule')
        self.assertEqual(self.run_script(execute=True), 0)
        self.assertTrue(all(row['extraction_context'] == 'adaptive' for row in self.requests))
        self.assertTrue(all(row['extraction_window_tokens'] == 8000 for row in self.requests))

    def test_pilot_and_continuation_share_one_plan_and_explicit_concurrency(self):
        self.assertEqual(self.run_script(first_batch_size=1, concurrency=2, material='platform_rule'), 0)
        self.assertEqual(self.scopes[0]['filters']['or'][1],
                         {'field': 'metadata.material_category', 'op': 'exists', 'value': False})
        self.assertEqual(self.run_script(execute=True, max_batches=1), 0)
        self.assertEqual([row['document_ids'] for row in self.requests], [['a']])
        self.assertEqual(self.run_script(execute=True), 0)
        self.assertEqual([row['document_ids'] for row in self.requests], [['a'], ['b', 'c']])
        self.assertTrue(all(row['requested_concurrency'] == 2 for row in self.requests))

    def test_login_can_renew_an_expired_session_without_changing_the_request(self):
        calls = []

        def handle(request):
            calls.append((request.url.path, request.headers.get('Authorization'), request.content))
            if request.url.path == '/api/auth/login':
                return httpx.Response(200, json={'access_token': f'token-{len(calls)}'})
            return httpx.Response(401 if len(calls) == 2 else 202)

        with httpx.Client(base_url='http://local.test', transport=httpx.MockTransport(handle),
                          auth=self.script.LibraryLogin('tester', 'dummy-password')) as client:
            assert client.post('/reprocess', json={'idempotency_key': 'same'}).status_code == 202
        self.assertEqual([call[0] for call in calls], ['/api/auth/login', '/reprocess',
                                                      '/api/auth/login', '/reprocess'])
        self.assertEqual(calls[1][2], calls[3][2])
        self.assertNotEqual(calls[1][1], calls[3][1])

    def test_frozen_id_inventory_avoids_directory_pagination(self):
        self.assertEqual(self.run_script(document_ids=['b', 'a', 'c'], first_batch_size=1), 0)
        self.assertFalse(self.scopes)
        self.assertEqual(self.run_script(execute=True, max_batches=1), 0)
        self.assertEqual(self.requests[0]['document_ids'], ['b'])
