import unittest
from scripts.history_joint import choose_definitions, joint_ids, used_definitions, confirm_joint


class JointTests(unittest.TestCase):
    def test_open_vocabulary_never_turns_example_roles_into_constraints(self):
        from types import SimpleNamespace
        from scripts.history_joint import vocabulary
        from knowledge_service.services.ontology import Ontology
        from rdflib import RDF, OWL, RDFS
        class CheckedOntology(Ontology):
            def resolve(self, name, allowed=None):
                calls.append((name, len(self.graph)))
                return super().resolve(name, allowed)
        calls = []
        pub = SimpleNamespace(Ontology=CheckedOntology, generated_term_iri=lambda p,n:'urn:r:'+n,
                              additive_review_ontology=lambda a,b:True)
        ttl = '@prefix owl: <http://www.w3.org/2002/07/owl#> . <urn:test:A> a owl:Class . <urn:test:B> a owl:Class .'
        turtle, batch = vocabulary(pub, 'p', {'turtle':ttl},
                                   {str(i):('A','B','说明') for i in range(5)}, 'note')
        self.assertEqual(sorted(calls), [('A',2), ('B',2)])
        graph = Ontology(turtle).graph
        self.assertEqual(len(list(graph.subjects(RDF.type, OWL.ObjectProperty))), 5)
        self.assertFalse(list(graph.triples((None, RDFS.domain, None))))
        self.assertFalse(list(graph.triples((None, RDFS.range, None))))
        self.assertEqual(len(batch['commands']), 15)
        self.assertEqual({c['action'] for c in batch['commands']}, {'create_term','add_annotation'})

    def test_turtle_impact_queries_only_changed_terms_and_keeps_linked_records(self):
        from knowledge_service.services.ontology_drafts_commands import _TurtleRecordImpacts
        from unittest.mock import Mock
        repo = Mock()
        records = [dict(kind="entity",id="s",type="urn:test:平台"),
                   dict(kind="relation",id="r",subject_id="s",object_id="o"),
                   dict(kind="document",id="d",metadata={"discovery_candidates":[
                       dict(status="pending",id="n",proposed_type="平台")]})]
        repo.ontology_impact_records.return_value=records
        ops=[dict(target_iri="urn:test:平台")]*2
        index = _TurtleRecordImpacts.for_operations(repo,"project",ops)
        repo.current_records.assert_not_called()
        repo.ontology_impact_records.assert_called_once_with("project",["urn:test:平台"],["urn:test:平台","平台"])
        self.assertEqual(index.for_term("urn:test:平台"),_TurtleRecordImpacts(records).for_term("urn:test:平台"))
        self.assertEqual(set(index.for_term("urn:test:平台")[0]),{"s","r"})
        self.assertEqual(set(index.for_term("urn:test:平台")[1]),{"n"})

    def test_joint_compiles_only_additions_owned_by_this_draft(self):
        from scripts.history_joint import additive_commands
        commands=[dict(action="create_term",kind="relation",target_iri=str(i)) for i in range(101)]
        command=dict(action="batch",reason="checked",commands=commands)
        owned = {str(i) for i in range(101)}
        self.assertEqual(len(additive_commands(command,owned)),101)
        for other in (dict(action="add_domain", target_iri="external"),
                      dict(action="add_domain",target_iri="1"),
                      dict(action="add_range",target_iri="1"),
                      dict(action="add_annotation",target_iri="1",predicate="http://www.w3.org/2000/01/rdf-schema#domain"),
                      dict(action="retire_term",target_iri="1"),
                      dict(action="create_term",kind="class",target_iri="1")):
            with self.assertRaises(ValueError):
                additive_commands(dict(command,commands=[*commands,other]),owned)


    def test_single_release_exception_bound_to_queue_and_base(self):
        from scripts.history_joint import batch_minimum
        frozen = dict(project="p",release="v31",ids=["a","b"])
        self.assertEqual(batch_minimum("p","v31",{"a"},None),500)
        self.assertEqual(batch_minimum("p","v31",{"a"},frozen),1)
        for p, v, ids in [("x","v31",{"a"}),("p","v32",{"a"}),("p","v31",{"c"}),("p","v31",set())]:
            with self.assertRaises(ValueError):
                batch_minimum(p,v,ids,frozen)

    def test_ambiguous_endpoint_isolated_before_vocabulary_build(self):
        from scripts.history_joint import resolvable_classes
        from knowledge_service.services.ontology import Ontology
        o = Ontology("""@prefix owl: <http://www.w3.org/2002/07/owl#> .
            @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
            <urn:one:规则内容块> a owl:Class ; rdfs:label "规则内容块" .
            <urn:two:规则内容块> a owl:Class ; rdfs:label "规则内容块" .
            <urn:three:平台> a owl:Class ; rdfs:label "平台" .""")
        self.assertEqual(resolvable_classes(o), {"平台"})

    def test_same_fee_and_survey_roles_share_reviewed_definitions(self):
        rows = {"base": self.row, "night": dict(self.row, definition="配送费用由夜间配送费等组成。")}
        defs, selected = choose_definitions(rows, set())
        self.assertEqual(len(defs),1)
        self.assertEqual(set(selected), {"base","night"})
        self.assertNotIn("夜间", defs["配送费用组成"][2])
        self.assertEqual(choose_definitions(rows, {"配送费用组成"}), ({},{}))

    def test_naming_variations_do_not_create_parallel_definitions(self):
        rows = {"a":dict(self.row,name="消费者开票申请",left="消费者",right="发票"),
                "b":dict(self.row,name="用户申请开票",left="消费者",right="发票")}
        self.assertEqual(choose_definitions(rows,set()), ({},{}))
        self.assertEqual(choose_definitions({"a":rows["a"]},{"申请开票"}), ({},{}))

    def setUp(self):
        self.row = dict(name="配送费用组成", definition="配送费用由各项具体费用组成。",
                        left="资费标准", right="资费标准", evidence="verified")

    def test_only_evidence_checked_definitions_are_counted_once(self):
        staged = {"a":self.row,"b":dict(self.row,evidence="hold"),"c":dict(self.row,evidence="pending")}
        self.assertEqual(joint_ids({"a","r"}, staged), {"a","r"})

    def test_keep_proposals_separate_from_existing_types_and_duplicates(self):
        rows = {"a":self.row,"b":self.row,"c":dict(self.row,name="已发布关系"),
                "d":dict(self.row,evidence="hold"),"e":dict(self.row,name="已有别名")}
        terms, ids = choose_definitions(rows, {"已发布关系","已有别名"})
        self.assertEqual(set(terms), {"配送费用组成"})
        self.assertEqual(ids, {"a":"配送费用组成","b":"配送费用组成"})
        self.assertEqual(used_definitions(terms,ids,{"r"}),{})
        self.assertEqual(used_definitions(terms,ids,{"b","r"}),terms)

    def test_conflicting_meanings_or_roles_must_not_merge(self):
        for patch in (dict(left="商家"),dict(definition="商家有权收费。")):
            self.assertEqual(choose_definitions({"a":self.row,"b":dict(self.row,**patch)},set()), ({},{}))

    def test_count_actual_edges_across_both_channels_never_definitions(self):
        edges={str(i):[str(i),"s",str(i),"type"] for i in range(999)}
        edges["copy"]=edges["1"]
        with self.assertRaises(ValueError):
            confirm_joint(edges,edges,1000)
        edges["new"]=["1000","s","o","new-type"]
        confirm_joint(edges,dict(edges),1000)
        with self.assertRaises(ValueError):
            confirm_joint(edges,dict(edges,new=["1000","o","s","new-type"]),1000)


    def test_cosmetic_final_stop_does_not_hold_every_fact_for_one_definition(self):
        first = dict(self.row, name='要求上传标识', left='监管机构', right='商品',
                     definition='监管机构要求特定商品上传标识')
        other = dict(first,definition=first['definition']+'。')
        defs, selected = choose_definitions({'a':first,'b':other},set())
        self.assertEqual(len(defs),1)
        self.assertEqual(set(selected),{'a','b'})
        for conflict in (dict(first,definition='监管机构允许特定商品上传标识。'),
                         dict(first,left='平台'),dict(first,definition=first['definition']+'？')):
            self.assertEqual(choose_definitions({'a':first,'b':conflict},set()),({},{}))
