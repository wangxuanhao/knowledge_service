import json
import tempfile
import unittest
from unittest.mock import Mock
from pathlib import Path

import httpx
from scripts.history_review import Queue, exclusive, save, release_approved, finalize, advance


class QueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.rows = ['a', 'b', 'c', 'd', 'e']
        self.spec = dict(project='p', release='v', model='dsv4', profile_id='internal')
        save(self.root/'queue.json', dict(project='p', release='v', rows=self.rows))
        self.q = self.open()

    def open(self):
        return Queue(self.root/'queue.json', self.root/'results', self.spec)

    def receipt(self, keys, **changes):
        payload = dict(self.spec, ids={k:k for k in keys},
                       validated={k:dict(state='held', action='hold', issues=[]) for k in keys})
        return {**payload, **changes}

    def test_reconcile_mixed_result_skip_semantic_holds(self):
        data = self.receipt('ab')
        data['validated']['b'] = dict(state='held', issues=['missing_decision'])
        save(self.root/'results/part.json', data)
        self.assertEqual(self.q.scan(), {'a':data['validated']['a']})
        self.assertEqual(self.q.due(0, excluded={'c'}), ['b','d','e'])

    def test_busy_worker_and_pause_prevent_retry(self):
        self.q.scan()
        for flag in ['busy','paused']:
            self.assertFalse(self.q.retry(0, self.fail, **{flag:True}))
        self.assertEqual(self.open().due(0), self.rows)

    def test_timeout_splits_and_survives_restart(self):
        self.q.scan()
        def fail(keys):
            raise TimeoutError()
        self.q.retry(0, fail)
        q = self.open()
        q.scan()
        self.assertEqual(q.due(1), [])
        sizes = []
        def review(keys):
            sizes.append(len(keys))
            return self.receipt(keys)
        q.retry(100, review)
        self.assertEqual(sizes, [2])
        q = self.open()
        self.assertEqual(set(q.scan()), {'a','b'})
        self.assertEqual(q.due(200), ['c','d','e'])

    def test_repeat_failures_capped(self):
        def fail(keys):
            raise httpx.ReadError('broken')
        for n in range(30):
            q = self.open()
            q.scan()
            q.retry(n*10000, fail)
        self.assertEqual(q.due(999999), [])
        self.assertEqual(set(q.exhausted()), set(self.rows))

    def test_pinned_profile_version_and_unique_ids(self):
        for key in self.spec:
            save(self.root/'results/x.json', self.receipt('a', **{key:'other'}))
            with self.assertRaises(ValueError):
                self.q.scan()
        save(self.root/'results/x.json', self.receipt('a'))
        save(self.root/'results/y.json', self.receipt('a'))
        with self.assertRaises(ValueError):
            self.q.scan()

    def test_replaced_queue_rejected(self):
        self.q.scan()
        self.q.retry(1, self.receipt)
        save(self.root/'queue.json', dict(project='p', release='v', rows=['x']))
        with self.assertRaises(ValueError):
            self.open()

    def test_second_writer_blocked_and_lock_released(self):
        with exclusive(self.root):
            with self.assertRaises(OSError):
                with exclusive(self.root):
                    self.fail()
        with exclusive(self.root):
            pass

    def test_no_authorized_draft_means_no_publication(self):
        self.assertEqual(finalize(self.root, [self.q], self.fail), {'status':'no_draft'})

    def test_collect_ready_facts_before_last_worker_and_do_not_publish_early(self):
        collect=Mock(return_value={'verified':6})
        result=advance(self.root,[self.q],lambda:{'state':'running'},collect,self.fail)
        self.assertEqual(result['facts'],{'verified':6})
        self.assertNotIn('publication',result)
        result=advance(self.root,[self.q],lambda:{'state':'accounted'},collect,self.fail)
        self.assertEqual(result['publication'],{'status':'no_draft'})
        self.assertEqual(collect.call_count,2)

    def test_paused_never_writes_and_uncertain_publish_recovers_before_new_review(self):
        self.assertEqual(advance(self.root,[self.q],lambda:{'state':'paused'},self.fail,self.fail),
                         {'state':'paused'})
        save(self.root/'release-checkpoint.json',{'request':{'idempotency_key':'test'}})
        with self.assertRaises(ValueError):
            advance(self.root,[self.q],self.fail,self.fail,self.fail)

    def test_only_verified_new_definitions_and_matching_queue(self):
        intent = dict(project='p', release='v', draft_id='d', revision=1,
                      validation_fingerprint='fp', candidate_ids=['a'], queues=[self.q.pin])
        save(self.root/'approved-release.json',intent)
        save(self.root/'results/x.json', self.receipt('a'))
        with self.assertRaises(ValueError):
            finalize(self.root,[self.q],self.fail)
        decision = dict(state='suggested',action='new',issues=[],new_type={'label':'新定义'})
        save(self.root/'results/x.json',self.receipt('a',validated={'a':decision}))
        client=Mock()
        client.get.return_value.raise_for_status.return_value.json.return_value={'status':'accepted'}
        self.assertEqual(finalize(self.root,[self.q],lambda:client),{'status':'needs_review'})
        client.post.assert_not_called()
        for change in [dict(project='other'),dict(release='other'),dict(queues=[]),dict(candidate_ids=['b'])]:
            save(self.root/'approved-release.json',{**intent,**change})
            with self.assertRaises(ValueError):
                finalize(self.root,[self.q],self.fail)


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.ready = dict(ready=True, revision=3, validation_fingerprint='fp', items=[],
                          approval_counts=dict(total=2, approved=2, pending=0))
        self.draft = dict(status='pending', submitted_at='now', base_ontology_id='v',
                          revision=3, validation_fingerprint='fp')
        self.intent = dict(project='p', release='v', draft_id='d', revision=3, validation_fingerprint='fp')
        self.posts = 0
        self.state = {}
        self.saved = {}
        self.client = httpx.Client(base_url='http://test', transport=httpx.MockTransport(self.handle))
        self.addCleanup(self.client.close)

    def handle(self, req):
        if req.method == 'POST':
            self.assertTrue(req.url.path.endswith('/publish'))
            self.assertEqual(self.saved['request'], json.loads(req.content))
            self.posts += 1
            raise httpx.ReadError('lost reply')
        if '/publish-requests/' in req.url.path:
            return httpx.Response(200, json=dict(status='committed', ontology=dict(id='v2',version=2)))
        return httpx.Response(200, json=self.ready if req.url.path.endswith('readiness') else self.draft)

    def run_release(self):
        return release_approved(self.client, self.intent, self.state,
                                lambda: self.saved.update(json.loads(json.dumps(self.state))))

    def test_response_lost_then_lookup_only(self):
        with self.assertRaises(httpx.ReadError):
            self.run_release()
        self.state = self.saved.copy()
        self.assertEqual(self.run_release()['id'], 'v2')
        self.assertEqual(self.run_release()['id'], 'v2')
        self.assertEqual(self.posts, 1)

    def test_pending_changed_or_warning_never_auto_approved(self):
        for key,value in [('revision',4),('base_ontology_id','other'),('validation_fingerprint','changed')]:
            old=self.draft[key]
            self.draft[key]=value
            self.assertIsNone(self.run_release())
            self.draft[key]=old
        self.ready['approval_counts']['pending']=1
        self.assertIsNone(self.run_release())
        self.ready['approval_counts']['pending']=0
        self.ready['items']=[dict(severity='warning')]
        self.assertIsNone(self.run_release())
        self.assertEqual(self.posts,0)
