import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from scripts.history_reuse import collect, conflicts, reconcile, choose


def vote(**change):
    return dict(dict(state='suggested', action='reuse', type_iri='rel', issues=[], endpoint_issues=[]), **change)


def edge(cid, a=None, b=None, scope=None):
    return dict(id=cid, subject_id='L', object_id='R', type='rel', valid_from=a, valid_until=b,
                metadata={'applicability':scope})


class ReuseTests(unittest.TestCase):
    def test_only_validated_votes_no_unrelated_drafts(self):
        q=Mock(pin={'project':'p','release':'v','model':'local'}, rows=list('abcdef'))
        q.scan.return_value=dict(a=vote(),b=vote(action='new'),c=vote(state='held'),
                                 d=vote(endpoint_issues=['wrong']),e=vote(type_iri=None))
        votes,held=collect([q])
        self.assertEqual(votes,{'a':'rel'})
        self.assertEqual(held,dict(b='new',c='held',d='held',e='held',f='missing'))
        with self.assertRaises(ValueError):
            collect([q,q])
        q2=Mock(pin={'project':'other','release':'v'}, rows=[])
        with self.assertRaises(ValueError):
            collect([q,q2])

    def test_batch_lookup_rejects_overlaps_and_exact_duplicates_only(self):
        db=Mock()
        db.execute.return_value=[dict(s='L',o='R',t='rel',lo='2024-01-01T00:00:00Z',hi='2025-01-01T00:00:00Z')]
        data={'a':edge('a',b='2023-12-31T19:00:00-05:00'),
              'b':edge('b',a='2025-01-01T00:00:00Z'),
              'c':edge('c',a='2025-04-01T00:00:00Z'),
              'd':edge('d'),'e':dict(edge('e'),object_id='other')}
        self.assertEqual(conflicts(db,'p',data),{'c','d'})
        db.execute.assert_called_once()
        self.assertEqual(conflicts(db,'p',{}),set())

    def test_priority_prefers_bound_then_shared_missing_end(self):
        pairs={'a':('A','B'),'b':('A','C'),'c':('A','D'),'d':('C','Z'),'e':('Z','C')}
        self.assertEqual(choose(pairs,{'B','C','Z'},3),['d','e','a'])

    def test_disconnect_after_commit_does_not_repeat(self):
        with TemporaryDirectory() as root:
            path=Path(root)/'progress.json'
            state={'x':'pending','y':'pending'}
            def submit(ids):
                state['x']='accepted'
                raise TimeoutError
            load=lambda ids: {i:state[i] for i in ids}
            with self.assertRaises(TimeoutError):
                reconcile(path,{'release':'v'},['x','y'],load,submit)
            def finish(ids):
                self.assertEqual(ids,['y'])
                state['y']='accepted'
            reconcile(path,{'release':'v'},['x','y'],load,finish)
            self.assertEqual(json.loads(path.read_text())['accepted'],['x','y'])
            reconcile(path,{'release':'v'},['x','y'],load,self.fail)
            with self.assertRaises(ValueError):
                reconcile(path,{'release':'changed'},['x','y'],load,self.fail)

    def test_no_false_commit_on_missing_rows_or_noop(self):
        with TemporaryDirectory() as root:
            path=Path(root)/'progress.json'
            for status in ({},{'x':'pending'},{'x':'rejected'}):
                with self.assertRaises(RuntimeError):
                    reconcile(path,{},['x'],lambda _:status,lambda _:None)

    def test_pause_after_read_does_not_commit(self):
        with TemporaryDirectory() as root:
            path=Path(root)/'progress.json'
            reconcile(path,{},['x'],lambda _:dict(x='pending'),self.fail,paused=lambda:True)
            self.assertEqual(json.loads(path.read_text())['state'],'paused')

class EvidenceTests(unittest.TestCase):
    def test_require_exact_proof_direction_and_independent_agreement(self):
        from scripts.history_reuse import proof
        case=dict(quote='甲应遵守《乙》。',context='依据原文，甲应遵守《乙》。',subject='甲',object='《乙》')
        result=dict(id='1',verdict='same',source='甲应遵守《乙》。',subject='甲',object='《乙》',
                    reason='明确要求遵守',conditions='应',endpoint_ok=True)
        self.assertTrue(proof(case,result))
        for change in [dict(source='甲应当遵守《乙》。'),dict(source='甲'),dict(subject='乙'),
                       dict(endpoint_ok=False),dict(verdict='hold'),dict(conditions='可选')]:
            self.assertFalse(proof(case,{**result,**change}))

    def test_no_mixed_or_duplicate_ids(self):
        from scripts.history_reuse import decisions
        self.assertEqual(decisions(['x','y'],[{'id':'x'},{'id':'x'}]),{})
        self.assertEqual(decisions(['x','y'],[{'id':'x'}]),{'x':{'id':'x'}})
        with self.assertRaises(ValueError):
            decisions(['x'],[{'id':'other'}])

    def test_auto_rules_require_both_mentions_and_preserve_modality(self):
        from scripts.history_reuse import supported
        case=dict(subject='甲',object='乙',quote='甲包含乙和丙。',original='包括',relation='包含',
                  context='甲包含乙和丙。',title='套餐规则')
        self.assertTrue(supported(case))
        for quote in ('甲不包含乙。','乙包含甲。','甲包含丙，不包括乙。','甲可包含乙。','甲包含丙。'):
            self.assertFalse(supported({**case,'quote':quote,'context':quote}))
        self.assertFalse(supported({**case,'original':'有权暂停结算'}))

    def test_batch_plan_never_writes_unrelated_claims(self):
        from scripts.history_reuse import validate_actions
        a=dict(kind='assertion_accept',assertion={'id':'r'},canonical_record_id='record')
        d=dict(relation_iri='rel',subject_id='s',object_id='o',document_version_id='v',
               source_proof=dict(validity={'valid_from':None,'valid_until':None},adjudicated_applicability={}))
        rec=dict(id='record',kind='relation',subject_id='self',object_id='other',type='rel',
                 metadata=dict(applicability={},discovery_candidate_id='r',reviewed_source_context={'document_version_id':'v'}))
        actions=[a,dict(kind='record_put',record=rec)]
        selected=dict(relations={'r':['self','other']},entity_assertions={})
        self.assertEqual(validate_actions(actions,selected,{'r':d})['r'],rec)
        with self.assertRaises(ValueError):
            validate_actions(actions+[dict(a,assertion={'id':'extra'})],selected,{'r':d})
        with self.assertRaises(ValueError):
            validate_actions(actions,selected,{'r':dict(d,relation_iri='wrong')})

    def test_changed_document_or_unreviewed_scope_blocks_automation(self):
        from scripts.history_reuse import source_decision
        doc=dict(id='d',version_id='v',text='甲包含乙。',metadata=dict(title='条款',applicability={}))
        cur=dict(doc,version_id='now',metadata=dict(doc['metadata'],run_id='r'))
        g=dict(doc=doc,current='now',scope={})
        x=dict(id='i',document_version_id='v',document_id='d',run_id='r',subject_id='s',object_id='o',
               subject='甲',object='乙',quote=doc['text'],start_char=0,end_char=5,proposed_type='包含')
        self.assertIsNotNone(source_decision(g,x,'rel',cur,'同一句原文'))
        for change in [dict(version_id='other'),dict(text='甲不包含乙。'),dict(valid_until='2025-01-02'),
                       dict(metadata=dict(cur['metadata'],applicability={'changed':True}))]:
            self.assertIsNone(source_decision(g,x,'rel',{**cur,**change},'同一句原文'))

    def test_category_access_is_not_evidence_of_actual_promotion(self):
        from scripts.history_reuse import supported
        case=dict(subject='黄芪',object='电商创作者',subject_type='行业类目',object_type='电商创作者',
                  title='《限制推广商品创作者准入规则》',quote='创作者可推广黄芪类目的商品',
                  original='创作者可推广类目商品',relation='类目限定推广主体')
        self.assertTrue(supported(case))
        self.assertFalse(supported(dict(case,relation='创作者推广商品')))
        self.assertFalse(supported(dict(case,quote='创作者不可推广黄芪类目的商品')))
        self.assertFalse(supported(dict(case,subject='党参')))

    def test_deleted_entire_table_even_if_markup_far_outside_context(self):
        from scripts.history_reuse import deleted_span
        for opener,closer in [('~~','~~'),('<del>','</del>'),('<s>','</s>'),('<strike>','</strike>')]:
            t='正常段落'+opener+'开头\n'*250+'甲包含乙'+'\n结尾'*150+closer+'保留段落'
            start=t.index('甲')
            self.assertTrue(deleted_span(t,start,start+4))
            self.assertFalse(deleted_span(t,0,4))
            self.assertFalse(deleted_span(t,len(t)-4,len(t)))
        self.assertTrue(deleted_span('~~本表已删',2,6))
        self.assertTrue(deleted_span('原文~~删除~~结束',0,10))

    def test_retries_only_missing_then_flushes_verified_and_leaves_unresolved(self):
        from scripts.history_reuse import drain
        done={'old'}
        groups=[]
        published=[]
        def review(ids):
            groups.append(ids)
            done.update(i for i in ids if i not in ('bad','offline') or (i=='bad' and len(ids)==1))
        missing=drain(['old','a','bad','offline','b'],lambda i:i in done,review,
                      lambda:published.append(set(done)),batch_size=2,pause=lambda:False)
        self.assertEqual(missing,['offline'])
        self.assertEqual(published[-1],{'old','a','b','bad'})
        self.assertEqual(sum('a' in g for g in groups),1)
        self.assertEqual(sum('old' in g for g in groups),0)
        self.assertLessEqual(sum('offline' in g for g in groups),3)

    def test_recover_ready_without_model_and_respect_pause(self):
        from scripts.history_reuse import drain
        flush=Mock()
        self.assertEqual(drain(['x'],lambda _:True,self.fail,flush),[])
        flush.assert_called_once()
        drain(['x'],lambda _:False,self.fail,self.fail,pause=lambda:True)

    def test_grouping_separates_directions_and_new_definitions(self):
        from scripts.history_reuse import review_groups
        a=dict(subject_type='平台',object_type='商家',proposed_type='通知')
        cases={i:dict(payload=a) for i in 'abcde'}
        cases['c']=dict(payload=dict(a,subject_type='商家',object_type='平台'))
        pending=review_groups(dict(a='semantic_review',b='semantic_review',c='semantic_review',
                                   d='new',e='accepted'),cases,dict(a='R',b='R',c='R'),dict(d='送达'))
        self.assertEqual([g['ids'] for g in pending],[['a','b'],['c'],['d']])
        self.assertEqual(pending[-1]['target'],'送达')
