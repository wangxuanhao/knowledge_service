import unittest
from scripts import history_semantic as sem


class RunnerLimits(unittest.TestCase):
    def test_review_preflight_uses_a_transaction_local_deadline(self):
        from contextlib import contextmanager
        from types import SimpleNamespace
        calls = []
        @contextmanager
        def snapshot(*, disable_jit):
            calls.append(('begin', disable_jit))
            try:
                yield
            finally:
                calls.append('end')
        repo = SimpleNamespace(read_snapshot=snapshot, _db=SimpleNamespace(execute=calls.append))
        with sem.preflight_snapshot(repo):
            calls.append('check')
        self.assertEqual(calls, [('begin', True),
            "SET LOCAL idle_in_transaction_session_timeout='15min'", 'check', 'end'])

    def test_idle_disconnect_restarts_from_checkpoint_without_ignoring_other_errors(self):
        import psycopg
        calls = []
        def job():
            calls.append('run')
            if len(calls) == 1:
                raise psycopg.errors.IdleInTransactionSessionTimeout('idle')
            return 'ok'
        self.assertEqual(sem.retry_transient(job, calls.append, lambda: False), 'ok')
        self.assertEqual(calls, ['run', 5, 'run'])
        with self.assertRaises(psycopg.errors.InFailedSqlTransaction):
            sem.retry_transient(lambda: (_ for _ in ()).throw(
                psycopg.errors.InFailedSqlTransaction('bad query')), calls.append, lambda: False)

    def test_only_object_property_constraint_removal_can_share_model_inputs(self):
        from rdflib import Graph, RDF, RDFS, OWL, URIRef, Literal
        rel, cls = URIRef('urn:rel'), URIRef('urn:type')
        original = Graph()
        original.add((rel, RDF.type, OWL.ObjectProperty))
        original.add((rel, RDFS.domain, cls))
        current = Graph()
        current.add((rel, RDF.type, OWL.ObjectProperty))
        self.assertTrue(sem.only_relation_constraints_removed(original, current))
        self.assertFalse(sem.only_relation_constraints_removed(current, original))
        self.assertFalse(sem.only_relation_constraints_removed(current, current))
        original.add((cls, RDFS.range, cls))
        self.assertFalse(sem.only_relation_constraints_removed(original, current))
        original.remove((cls, RDFS.range, cls))
        current.add((rel, RDFS.label, Literal('different')))
        self.assertFalse(sem.only_relation_constraints_removed(original, current))

    def test_constraint_review_pins_preserve_hash_and_require_identical_inputs(self):
        import hashlib, json
        def digest(x):
            return hashlib.sha256(json.dumps(x,sort_keys=True).encode()).hexdigest()
        def pins(old, quote='quote', choices='choices', prompt='prompt'):
            keys = sem.ReviewPins(digest, 'p', 'v35', old, ['model', quote])
            keys.advance('predicate-reuse-v4', prompt, choices)
            return keys
        a = pins('v34')
        self.assertEqual(a.current, digest(['predicate-reuse-v4',
            digest(['direct-evidence-v2', 'p', 'v35', 'model', 'quote']), 'prompt', 'choices']))
        self.assertEqual(a.parent, digest(['predicate-reuse-v4',
            digest(['direct-evidence-v2', 'p', 'v34', 'model', 'quote']), 'prompt', 'choices']))
        self.assertIsNone(pins(None).parent)
        for changed in (pins('v34','other'),pins('v34',choices='other'),pins('v34',prompt='other')):
            self.assertNotEqual(a.parent, changed.parent)
        self.assertIsNone(a.inherit({a.current: {'action':'hold'}, a.parent: {'action':'new'}}.get))
        self.assertIsNone(a.inherit({}.get))
        self.assertEqual(a.inherit({a.parent:{'action':'new'}}.get), a.parent)

    def test_scope_overflow_uses_largest_verified_subset_without_changing_threshold(self):
        attempts = []
        def plan(ids):
            attempts.append(len(ids))
            if len(ids) > 518:
                raise ValueError('适用范围校验需要16560个上下文')
            return list(ids)
        keys = list(range(620))
        result = sem.bounded_scope_plan(keys, plan)
        self.assertTrue(500 <= len(result) <= 518)
        self.assertEqual(result, keys[:len(result)])
        self.assertLessEqual(len(attempts), 7)
        with self.assertRaisesRegex(ValueError, 'identity_changed'):
            sem.bounded_scope_plan(keys, lambda ids: (_ for _ in ()).throw(ValueError('identity_changed')))
        self.assertIsNone(sem.bounded_scope_plan(keys, lambda ids: (_ for _ in ()).throw(
            ValueError('适用范围校验需要16560个上下文'))))

    def test_history_workers_use_sixteen_within_profile_capacity(self):
        self.assertEqual(sem.REVIEW_WORKERS,16)
        self.assertEqual(len(sem.request_groups(list(range(64)),16,16)),16)
        for workers,limit in ((16,8),(17,32),(0,16)):
            with self.assertRaises(ValueError):
                sem.request_groups(list(range(64)), workers,limit)

    def test_review_cache_only_survives_concurrency_only_change(self):
        old = dict(family_id="family",kind="llm",model="dsv4",base_url="local",protocol="chat",
                   api_key_encrypted="test",settings='{"extraction_concurrency":8,"max_input_tokens":123}')
        new = dict(old,settings='{"extraction_concurrency":16,"max_input_tokens":123}')
        self.assertTrue(sem.same_review_profile(old,new))
        for patch in (dict(family_id="other"),dict(base_url="elsewhere"),dict(model="other"),
                      dict(api_key_encrypted="different"),dict(settings='{"max_input_tokens":234}')):
            self.assertFalse(sem.same_review_profile(old,dict(new,**patch)))

    def test_isolate_changed_role_identities_before_replanning(self):
        def scope(name):
            return {"platforms":{"mode":"specific","values":[name]}}
        def record(name,date=1):
            return dict(text="平台",type="platform",metadata={"applicability":scope(name)},
                        valid_from=date,valid_until=None)
        g = {"scope":scope("快手"),"doc":record("抖音电商")}
        self.assertTrue(sem.matches_reviewed_entity(g,"平台","platform",record("快手")))
        self.assertFalse(sem.matches_reviewed_entity(g,"平台","platform",record("抖音电商")))
        self.assertFalse(sem.matches_reviewed_entity(g,"平台","platform",record("快手",2)))
        self.assertFalse(sem.matches_reviewed_entity(g,"平台","platform",None))
        self.assertFalse(sem.matches_reviewed_entity(g,"平台","platform",dict(record("快手"),text="其他平台")))
        self.assertFalse(sem.matches_reviewed_entity(g,"平台","platform",dict(record("快手"),type="store")))

    def test_historical_platform_role_needs_one_scope_and_explicit_actor(self):
        from knowledge_service.services.discovery_auto_confirmation import _reviewed_roles
        rows = {"r":dict(kind="relation", subject_id="s", object_id="o", assertion_document_version_id="v"),
                "s":dict(kind="entity", text="平台", proposed_type="平台", assertion_document_version_id="v")}
        def authorize(text, values, mode="specific", role="s"):
            proof = dict(predicate_quote="采取", reviewed_role_ids=[role],
                         adjudicated_applicability={"platforms":dict(mode=mode,values=values)},
                         reviewed_against_document_version_id="current", scope_basis=text)
            decision = dict(subject_id="s",object_id="o",document_version_id="v",source_proof=proof)
            return _reviewed_roles(rows, {"s":"平台", "r":text}, {"r":decision})
        q = "若存在违规行为，平台有权采取直播中断措施。"
        self.assertEqual(authorize(q,["抖音电商"]), {"s"})
        for args in [(q,[]), (q,["快手","抖音电商"]), (q,["快手"],"unknown"),
                     ("第三方平台有权采取处理措施。",["快手"]), ("平台内经营者可采取措施。",["快手"]),
                     ("平台有权要求商家采取措施。",["快手"]), (q,["快手"],"specific","o")]:
            self.assertFalse(authorize(*args))

    def test_predicate_requires_the_actual_rule_or_action_as_target(self):
        for relation, kind, target, quote in (
            ("主体须遵守指定规范","商品","阳澄湖大闸蟹","商家应当遵守阳澄湖大闸蟹协会发布的规定。"),
            ("签署合同协议","服务商","第三方服务商","商家应与第三方服务商签署软件许可协议。"),
            ("主体不得实施指定行为","数据指标","店铺经营力","商家不得以不正当方式达成店铺经营力要求。"),
            ("销售商品","商品","盗版商品","商家明确承认销售盗版商品，且无法提供相反证据的"),
        ):
            self.assertTrue(sem.risk(dict(subject="商家",object=target,object_type=kind,
                                           relation=relation,quote=quote),{}))
        self.assertIsNone(sem.risk(dict(subject="商家",object="发货规范",object_type="规则文档",
                                        relation="主体须遵守指定规范",quote="商家须遵守《发货规范》。"),{}))
    def test_preflight_continues_while_the_remaining_set_shrinks(self):
        entries = {"doc":{"relations":dict.fromkeys("abcdef")}}
        seen = []
        for batch in sem.shrinking_batches(entries):
            remaining = batch[0]["relations"]
            seen.append(len(remaining))
            remaining.popitem()
        self.assertEqual(seen, [6,5,4,3,2,1])
        entries["doc"]["relations"] = {"stale":{}}
        with self.assertRaisesRegex(RuntimeError, "preflight_no_progress"):
            list(sem.shrinking_batches(entries))

    def test_historical_scope_can_fill_blanks_but_not_change_a_known_platform(self):
        base = {"platforms":{"mode":"specific","values":["京东"]},
                "businesses":{"mode":"unknown","values":[]}}
        now = {**base,"businesses":{"mode":"specific","values":["电商"]}}
        self.assertTrue(sem.compatible_scope(base, now, corrected=True))
        self.assertFalse(sem.compatible_scope(base, now, corrected=False))
        self.assertTrue(sem.compatible_scope(now, now, corrected=False))
        self.assertFalse(sem.compatible_scope(now, base, corrected=True))
        self.assertFalse(sem.compatible_scope(now, {**now,"platforms":{"mode":"specific","values":["快手"]}}, corrected=True))
    def test_expansion_is_project_scoped_and_never_replaces_older_pins(self):
        package = dict(project="p", release="v", versions={"old":"current"},
                       ids={"edge":["old",1,0]})
        rows = sem.expansion_rows(package, "p", ["v"], {"original"})
        self.assertEqual(rows["edge"]["current"], "current")
        self.assertTrue(rows["edge"]["isolated"])
        for changes in (dict(project="wrong"), dict(release="future"), dict(versions={}),
                        dict(ids={"original":["old",1,1]})):
            with self.assertRaises(ValueError):
                sem.expansion_rows({**package,**changes}, "p", ["v"], {"original"})

    def test_only_passed_second_reviews_can_trigger_large_preflight(self):
        self.assertFalse(sem.needs_preflight(499, 0))
        self.assertTrue(sem.needs_preflight(500, 0))
        self.assertFalse(sem.needs_preflight(501, 499))
        self.assertTrue(sem.needs_preflight(501, 498, final=True))

    def test_minimum_is_distinct_new_edges_not_claims_or_entities(self):
        def edge(i):
            return dict(id=str(i), subject_id="s", object_id="o"+str(i), type="t")
        edges = {str(i):edge(i) for i in range(499)}
        edges["duplicate"] = edge(0)
        self.assertEqual(sem.publication_progress(edges)["remaining"], 1)
        self.assertFalse(sem.publication_progress(edges)["can_write"])
        edges["next"] = edge(499)
        self.assertTrue(sem.publication_progress(edges)["can_write"])
        self.assertFalse(sem.publication_progress(edges, {"0"})["can_write"])
        self.assertFalse(sem.publication_progress({})["can_write"])

    def test_ontology_requires_a_verified_five_hundred_edge_batch_for_the_same_base(self):
        pin = dict(project="p",release="v",minimum_edges=500,
                   edges={str(i):[str(i),"a",str(i)+"x","t"] for i in range(500)})
        receipt = dict(state="verified",pin=pin,ids=list(pin["edges"]),accepted=list(pin["edges"]))
        self.assertTrue(sem.qualifying_receipt(receipt,"p","v"))
        for patch in (dict(state="submitting"),dict(accepted=[]),dict(pin=dict(pin,release="other")),
                      dict(pin=dict(pin,project="q")),dict(pin=dict(pin,minimum_edges=None))):
            self.assertFalse(sem.qualifying_receipt({**receipt,**patch},"p","v"))
        pin["edges"]["1"]=pin["edges"]["2"]
        self.assertFalse(sem.qualifying_receipt(receipt,"p","v"))

    def test_business_role_mismatch_cannot_be_approved_by_remapping_predicate(self):
        case = dict(subject="互联网医院", subject_type="住宿服务供应商", object="执业注册证",
                    relation="主体须提交指定材料", quote="互联网医院主要负责人的执业注册证复印件。")
        self.assertEqual(sem.risk(case, {}), "endpoint_type")
        self.assertEqual(sem.risk(dict(case, subject="易货交易", subject_type="交易导流",
                                        relation="参照执行", object="买卖合同",
                                        quote="易货交易参照适用买卖合同的规定。"), {}), "endpoint_type")
        self.assertIsNone(sem.risk(dict(case, subject_type="医疗机构"), {}))

    def test_reviewed_role_requires_real_predicate_and_matching_document(self):
        from knowledge_service.services.discovery_auto_confirmation import select_confirmable
        from types import SimpleNamespace
        terms = SimpleNamespace(terms={"p":{"target_kind":"relation"}},
                                match=lambda row: {"target_iri":row["proposed_type"]} if row["kind"]=="entity" else None)
        def row(i, kind, **kw):
            return dict(id=i,kind=kind,assertion_status="pending", assertion_document_version_id="v",**kw)
        rows = [row("s","entity",text="直播间运营者",proposed_type="直播间运营者"),
                row("o","entity",text="商户",proposed_type="商户主体"),
                row("r","relation",subject_id="s",object_id="o")]
        decision = dict(subject_id="s",object_id="o",document_version_id="v",relation_iri="p",
                        source_proof=dict(predicate_quote="核验",reviewed_role_ids=["s"]))
        quotes = {"s":"直播间运营者","o":"商户","r":"直播间运营者核验商户信息"}
        for reviewed in [None, {"r":dict(decision, document_version_id="bad")},
                         {"r":dict(decision, source_proof={})}]:
            self.assertNotIn("s",select_confirmable(rows, quotes, terms, reviewed_relations=reviewed)[0])
        self.assertEqual(set(select_confirmable(rows, quotes, terms, reviewed_relations={"r":decision})[0]),{"s","o","r"})
        self.assertNotIn("s",select_confirmable(rows, {**quotes,"r":"平台核验商户"}, terms,
                                                reviewed_relations={"r":decision})[0])

    def test_existing_record_is_not_a_missing_write_for_the_rest_of_the_batch(self):
        from scripts.history_reuse import existing_targets
        actions = [dict(kind="record_put", record={"kind":"relation", "id":"e1"})]
        for cid,rid in [("a","e1"),("b","e2"),("entity","s")]:
            actions.append(dict(kind="assertion_accept", assertion={"id":cid},canonical_record_id=rid))
        self.assertEqual(existing_targets(actions, {"a","b"}), {"b"})
    def test_remap_can_be_audited_against_the_selected_definition(self):
        case = dict(origin="semantic_review", initial="old", choices={
            "A": dict(iri="old", label="规定", definition="旧定义"),
            "B": dict(iri="new", label="须报送", definition="新定义")})
        decision = dict(action="remap", iri="new")
        self.assertEqual(sem.audit_case(case, decision)["definition"], "新定义")
        self.assertIsNone(sem.audit_case(case, dict(decision, iri="missing")))
        self.assertIsNone(sem.audit_case(case, dict(decision, action="reuse")))

    def test_two_claims_can_share_one_edge_only_for_identical_evidence(self):
        from scripts.history_reuse import validate_actions, conflicts
        from unittest.mock import Mock
        edge = dict(id="record", kind="relation", subject_id="s", object_id="o", type="rel",
                    metadata=dict(discovery_candidate_id="a", applicability={},
                                  reviewed_source_context=dict(document_version_id="v")))
        actions = [dict(kind="record_put", record=edge)] + [
            dict(kind="assertion_accept", assertion=dict(id=i), canonical_record_id="record") for i in "ab"]
        selected = dict(relations={i:["s", "o"] for i in "ab"}, entity_assertions={})
        proof = dict(rule_span=[3,24], adjudicated_applicability={}, validity={"valid_from":None,"valid_until":None})
        decision = dict(subject_id="x", object_id="y", relation_iri="rel", document_version_id="v",source_proof=proof)
        result = validate_actions(actions, selected, {"a":decision,"b":decision})
        db = Mock()
        db.execute.return_value = []
        self.assertEqual(conflicts(db, "p", result), set())
        self.assertEqual(len(result),2)
        for change in (dict(rule_span=[3,25]), dict(adjudicated_applicability={"other":True}),
                       dict(validity={"valid_from":"2026-01-01"})):
            with self.assertRaises(ValueError):
                validate_actions(actions, selected, {"a":decision,"b":dict(decision,source_proof={**proof,**change})})
        with self.assertRaises(ValueError):
            validate_actions(actions, selected, {"a":decision,"b":dict(decision,object_id="z")})
    def test_role_and_modality_conflicts_remain_available_for_review(self):
        for relation, subject_type, object_type, quote, reason in (
            ("退还保证金", "平台账号", "商户主体", "账号缴纳的保证金将退给商户。", "endpoint_role"),
            ("抽检商品", "平台", "商品", "采用购买快手小店商品的方式。", "review_sampling"),
            ("扣收违约金", "平台", "商户主体", "平台扣除商户应付的赔偿款。", "review_penalty"),
            ("发布商品", "商户主体", "商品", "商家可在本类目发布充值商品。", "permission_review"),
            ("发布商品", "商户主体", "商品", "商家已发布充值商品。", None),
        ):
            case = dict(relation=relation, subject_type=subject_type, object_type=object_type,
                        subject="经营者", object="服务", quote=quote)
            self.assertEqual(sem.risk(case, {}), reason)

    def test_service_nonperformance_is_not_service_provision(self):
        case = dict(subject="卖家", object="买家", relation="提供服务",
                    quote="卖家未按预订订单为买家提供产品或服务，被买家投诉的，赔付上限为订单金额的20%。")
        self.assertEqual(sem.risk(case, {}), "negated_action")
        self.assertIsNone(sem.risk(dict(case, quote="卖家应为买家提供服务，未按期履约需退款。"), {}))
        self.assertIsNone(sem.risk(dict(case, relation="未提供服务须赔付"), {}))

    def test_review_roles_distinguish_people_from_rule_objects(self):
        case = dict(subject="推广者", object="平台方", subject_type="电商创作者",
                    object_type="平台", quote="推广者应向平台方提交营业执照。")
        for label in ("主体须提交指定材料", "处罚依据", "内容块列明免责情形",
                      "个人信息处理者开展处理活动", "展示商品信息"):
            self.assertEqual(sem.risk(dict(case, relation=label), {}), "endpoint_role")
        self.assertIsNone(sem.risk(dict(case, relation="主体须提交指定材料",
                                         object="营业执照", object_type="经营资质"), {}))

    def test_audit_must_confirm_both_definition_roles_and_polarity(self):
        case = dict(quote="用户可拒收问题商品", subject="用户", object="问题商品", relation="拒绝签收商品")
        vote = dict(subject="用户", object="问题商品", predicate="拒收", verdict="yes",
                    asserted=True, conditions_preserved=True, subject_role_ok=True,
                    object_role_ok=True, polarity_ok=True)
        self.assertTrue(sem.audited(case, vote))
        for flag in ("subject_role_ok", "object_role_ok", "polarity_ok"):
            self.assertFalse(sem.audited(case, dict(vote, **{flag:False})))
            self.assertFalse(sem.audited(case, {k:v for k,v in vote.items() if k != flag}))

    def test_joint_reuse_audits_the_actual_mapping_and_rejects_stale_choice(self):
        case = dict(origin="joint", initial=None, relation="", choices={
            "A": dict(iri="a", label="包含", definition="组成部分")})
        x = sem.audit_case(case, {"action":"reuse", "iri":"a"})
        self.assertEqual((x["relation"], x["definition"]), ("包含", "组成部分"))
        self.assertEqual(case["relation"], "")
        self.assertIsNone(sem.audit_case(case, {"action":"reuse","iri":"b"}))
        self.assertIsNone(sem.audit_case(case, {"action":"remap","iri":"a"}))

    def test_only_pinned_history_draft_may_publish(self):
        item = dict(project="p", release="v", candidate_ids=["1"], draft_id="d",
                    revision=3, validation_fingerprint="fp")
        sem.check_release(item, "p", "v", {"1"})
        for changes in ({"project":"q"}, {"release":"other"}, {"candidate_ids":["2"]},
                        {"candidate_ids":[]}, {"candidate_ids":["1","1"]}, {"revision":None}):
            with self.assertRaises(ValueError):
                sem.check_release({**item, **changes}, "p", "v", {"1"})

    def test_split_failed_subset_never_includes_an_ambiguous_row(self):
        def prepare(keys):
            if "bad" in keys:
                raise ValueError("identity_changed")
            return keys
        self.assertEqual(sem.isolate_failed(["ok","bad","also"], prepare), ["ok","also"])
        with self.assertRaisesRegex(ValueError, "other"):
            sem.isolate_failed(["ok"], lambda keys: (_ for _ in ()).throw(ValueError("other")))

    def test_scope_is_local_and_restored_after_failure(self):
        from knowledge_service.domain import validation_scope as vs
        old = vs.MAX_SCOPE_CONTEXTS
        with self.assertRaisesRegex(ValueError, "bad input"):
            with sem.scope_budget(9120):
                self.assertGreaterEqual(vs.MAX_SCOPE_CONTEXTS, 9120)
                raise ValueError("bad input")
        self.assertEqual(old, vs.MAX_SCOPE_CONTEXTS)

    def test_large_estimate_does_not_disable_hard_bound(self):
        from knowledge_service.domain import validation_scope as vs
        with sem.scope_budget(10**9):
            self.assertLessEqual(vs.MAX_SCOPE_CONTEXTS, 16384)

    def test_request_count_respects_worker_and_model_limits(self):
        self.assertEqual(sem.request_groups(list(range(16)), 4, 8), [list(range(i,i+4)) for i in range(0,16,4)])
        with self.assertRaises(ValueError):
            sem.request_groups([1, 2], 5, 4)
        self.assertEqual(sem.request_groups([1,2,3], 4, 8), [[1],[2],[3]])

    def test_old_pin_requires_proven_lineage(self):
        self.assertEqual(sem.approved_lineage("p", "v1", [{"project":"p","base":"v1","release":"v2"}]), ["v1","v2"])
        for project, base in (("q","v1"),("p","other")):
            with self.assertRaises(ValueError):
                sem.approved_lineage("p", "v1", [{"project":project,"base":base,"release":"v2"}])
