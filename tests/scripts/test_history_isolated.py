import unittest
from scripts import history_isolated as iso


def claim(i, name, start, record=None):
    return dict(id=i, document_id='d', document_version_id='v', kind='entity',
                payload=dict(text=name, proposed_type='类型'), quote=name, source_hash='h',
                start_char=start, end_char=start+len(name), chunk_id='chunk',
                canonical_record_id=record, status='accepted' if record else 'pending')


class Isolated(unittest.TestCase):
    def setUp(self):
        self.doc = dict(id='d', version_id='v', text='甲要求乙。丙禁止丁。', metadata={'title':'规则'})
        self.rows = [claim('a','甲',0,'e1'),claim('b','乙',3,'e2'),claim('c','丙',5),claim('d','丁',8)]
        self.edge = {'s':1,'o':2,'name':'要求','quote':'甲要求乙。'}

    def test_exact_quote_pinned_candidate_and_dedup(self):
        result = iso.candidates(self.doc,self.rows,{'a'},0,10,[self.edge,self.edge],set())
        self.assertEqual(len(result),1)
        row=result[0]
        self.assertEqual((row['start_char'],row['end_char'],row['document_version_id']),(0,5,'v'))
        self.assertEqual(row['payload']['subject_id'],'a')
        self.assertEqual(row['actor'],iso.ACTOR)
        self.assertNotIn('status',row)
        self.assertEqual(result,iso.candidates(self.doc,self.rows,{'a'},0,10,[self.edge],set()))
        self.assertFalse(iso.candidates(self.doc,self.rows,{'a'},0,10,[self.edge],{('a','b','要求')}))

    def test_no_fabrication_wrong_offsets_or_unrelated_pairs(self):
        for patch in [dict(s=0),dict(o=True),dict(o=1),dict(o=3),dict(o=9),
                      dict(quote='甲要求丙'),dict(name='相关'),dict(s=3,o=4,quote='丙禁止丁。')]:
            self.assertFalse(iso.candidates(self.doc,self.rows,{'a'},0,10,[{**self.edge,**patch}],set()))
        self.rows[1]['canonical_record_id']='e1'
        self.assertFalse(iso.candidates(self.doc,self.rows,{'a'},0,10,[self.edge],set()))

    def test_windows_cover_anchors_even_on_long_documents(self):
        rows=[claim(str(i),'甲',i*1000,'e'+str(i)) for i in range(35)]
        tasks=list(iso.windows(rows, {r['id'] for r in rows}, 35000))
        self.assertEqual({r['id'] for _,_,items,targets in tasks for r in items if r['id'] in targets},
                         {r['id'] for r in rows})
        self.assertTrue(all(end-start<=10000 and len(items)<=80 for start,end,items,_ in tasks))

    def test_already_reviewed_and_changed_targets_are_skipped(self):
        self.assertEqual(iso.target_ids(self.rows,[('a','e1'),('b','wrong')],{'e2'}),{'a'})
        self.assertFalse(iso.target_ids(self.rows,[('a','e1')],{'e1'}))

    def test_priority_batch_preserves_previous_work_and_skips_overlap(self):
        scope={'x':dict(isolated=True),'y':dict(current='c',version='v',exact=True)}
        for i in range(950):
            scope[str(i)]=dict(direct=True,isolated=True,version='v',current='c',exact=True)
        pages=iso.pages(scope)
        self.assertIn('x',pages[0])
        self.assertIn('0',pages[0])
        self.assertLessEqual(len(pages[0]),501)
        self.assertCountEqual([cid for page in pages for cid in page],list(scope))
        self.assertEqual(len(pages[-1]),1)

    def test_additional_relation_is_visible_only_in_explicit_historical_review(self):
        from knowledge_service.services.discovery_auto_confirmation import _with_reviewed_supplements
        doc={'id':'d','version_id':'cur','metadata':{'discovery_candidates':[{'id':'old'}]}}
        cid=iso.PREFIX+'1'
        row=dict(id=cid,kind='relation',actor=iso.ACTOR,status='pending',document_id='d',
                 document_version_id='v',payload=dict(id=cid,kind='relation',
                 metadata={'extraction_method':iso.ACTOR,'review_current':'cur'}))
        decision={cid:{'document_version_id':'v'}}
        for changes in [dict(actor='other'),dict(document_id='x'),dict(document_version_id='changed'),dict(status='rejected')]:
            self.assertIs(_with_reviewed_supplements(doc,[{**row,**changes}],decision),doc)
        self.assertIs(_with_reviewed_supplements(doc,[row],None),doc)
        projected=_with_reviewed_supplements(doc,[row],decision)
        self.assertEqual(len(projected['metadata']['discovery_candidates']),2)
        self.assertEqual(len(doc['metadata']['discovery_candidates']),1)

    def test_no_parallel_list_links_and_no_sentence_as_type(self):
        doc=dict(self.doc,text='适用于：甲、乙。')
        rows=[claim('a','甲',4,'e1'),claim('b','乙',6,'e2')]
        edge=dict(self.edge,name='适用于',quote=doc['text'],predicate='适用于')
        self.assertFalse(iso.candidates(doc,rows,{'a'},0,len(doc['text']),[edge],set()))
        edge=dict(self.edge,name='甲要求乙')
        self.assertFalse(iso.candidates(self.doc,self.rows,{'a'},0,10,[edge],set()))

    def test_explicit_obligation_and_quoted_predicate(self):
        doc=dict(self.doc,text='甲的业务仅限乙。')
        rows=[claim('a','甲',0,'e1'),claim('b','乙',6,'e2')]
        edge=dict(self.edge,name='适用于',quote=doc['text'],predicate='仅限')
        self.assertTrue(iso.candidates(doc,rows,{'a'},0,len(doc['text']),[edge],set()))
        self.assertFalse(iso.candidates(doc,rows,{'a'},0,len(doc['text']),[dict(edge,predicate='只卖给')],set()))
