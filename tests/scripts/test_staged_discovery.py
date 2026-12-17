import hashlib
import threading
import unittest
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor

from scripts.staged_discovery import prepare_candidates, rolling, import_result


class Tests(unittest.TestCase):
    def setUp(self):
        text = '平台禁止虚假交易'
        sha = hashlib.sha256(text.encode()).hexdigest()
        self.doc = dict(id='d', project_id='p', version_id='v', text=text, kind='document',
                        metadata=dict(status='ready', extraction_mode='documents', applicability={}))
        self.chunks = [dict(id='c', source_id='d', text=text, metadata=dict(start_char=0, end_char=len(text)))]
        common = dict(chunk_id='c', source_version_id='v', source_hash=sha,
                      status='pending', applicability={}, proposed_type='类型')
        self.data = dict(project='p', document_id='d', document_version_id='v', source_hash=sha,
            ontology='o', profile_id='m', candidates=[
                dict(common, id='a', kind='entity', text='平台', evidence='平台', start_char=0, end_char=2),
                dict(common, id='b', kind='entity', text='虚假交易', evidence='虚假交易', start_char=4, end_char=8),
                dict(common, id='r', kind='relation', subject_id='a', object_id='b',
                     subject='平台', object='虚假交易', evidence=text, start_char=0, end_char=8),
                dict(common, id='x', kind='exception', reason_code='no_match')])

    def test_only_pending_facts_keep_exception_for_review(self):
        candidates, rows = prepare_candidates(self.data,self.doc,self.chunks)
        self.assertEqual(len(candidates),4)
        self.assertEqual([x['id'] for x in rows], ['a','b','r'])
        self.assertEqual(rows[-1]['quote'],self.doc['text'])
        self.assertTrue(all(x['document_version_id']=='v' for x in rows))

    def test_reject_edited_source_or_wrong_project(self):
        for change in [dict(version_id='v2'),dict(project_id='q'),dict(text='变更')]:
            with self.assertRaises(ValueError):
                prepare_candidates(self.data,{**self.doc,**change},self.chunks)

    def test_reject_unbound_wrong_evidence_and_duplicates(self):
        for change in [dict(object_id='absent'),dict(start_char=1),dict(chunk_id='other'),
                       dict(status='accepted'),dict(kind='attribute'),dict(id='a'),
                       dict(subject='其他'),dict(source_hash='old')]:
            data=deepcopy(self.data)
            data['candidates'][2].update(change)
            with self.assertRaises(ValueError):
                prepare_candidates(data,self.doc,self.chunks)

    def test_existing_receipt_checks_assertions_no_rewrite(self):
        from unittest.mock import Mock
        repo=Mock()
        repo.get_record.return_value=self.doc
        self.doc['metadata'].update(extraction_mode='discovery', discovery_import={'digest':'hash'})
        repo.get_assertions.return_value={k:dict(document_id='d',document_version_id='v') for k in 'abr'}
        self.assertEqual(import_result(repo,'p',self.data,'hash')['status'],'existing')
        repo.execute_formal_write.assert_not_called()
        repo.get_assertions.return_value={}
        with self.assertRaises(ValueError):
            import_result(repo,'p',self.data,'hash')

    def test_retries_only_transaction_conflicts(self):
        from knowledge_service.repository.core import FormalWriteConflict
        from unittest.mock import patch
        from scripts.staged_discovery import import_with_retry
        conflict = FormalWriteConflict('stale_snapshot', 'retry')
        with patch('scripts.staged_discovery.import_result', side_effect=[conflict, 'ok']) as write:
            self.assertEqual(import_with_retry(None, 'p', {}, 'hash', sleep=lambda _: None), 'ok')
            self.assertEqual(write.call_count, 2)
        with patch('scripts.staged_discovery.import_result', side_effect=ValueError('stale_source')) as write:
            with self.assertRaisesRegex(ValueError,'stale_source'):
                import_with_retry(None, 'p', {}, 'hash', sleep=lambda _: None)
            self.assertEqual(write.call_count, 1)

    def test_rolling_fills_free_slot_while_first_is_busy(self):
        gate=threading.Event()
        def job(i):
            if i==0:
                if not gate.wait(3):raise AssertionError('queue blocked on first task')
            if i==2:gate.set()
            return i
        with ThreadPoolExecutor(max_workers=2) as pool:
            result=list(rolling(pool,range(4),job,2))
        self.assertEqual(sorted(result),[(i,i) for i in range(4)])
