import unittest
from scripts.history_semantic import classify, shortlist, bundle, ledger


class SemanticTests(unittest.TestCase):
    def test_distinguish_target_of_sanction_from_measure_and_payee_from_money(self):
        from scripts.history_semantic import risk, role_choices
        measures, actors = "采取处理措施", "平台可按规则处置指定主体"
        terms = {"a":(measures,"连接具体处罚或整改方式"),"b":(actors,"针对指定经营者采取处置措施")}
        base = dict(subject="平台", subject_type="平台", object="直播中断", object_type="违规处理",
                    quote="平台有权采取直播中断等干预措施。", relation=actors)
        self.assertEqual(risk(base,{}), "endpoint_role")
        choices = role_choices(base, {"A":dict(iri="b",label=actors)}, terms)
        self.assertEqual([t["label"] for t in choices.values()], [measures])
        self.assertFalse(risk(dict(base,relation=measures),{}))
        other = dict(base,object="商家",object_type="商户主体",quote="平台可对商家采取冻结措施。")
        self.assertFalse(risk(other,{}))
        self.assertEqual(risk(dict(other,relation=measures),{}),"endpoint_role")
        for label in ("缴纳保证金","扣收违约金","扣除交易服务费"):
            case = dict(base,subject="商家",subject_type="商户主体",object="小红书",object_type="平台",
                        relation=label,quote="商家向小红书缴纳保证金或支付违约金。")
            self.assertEqual(risk(case,{}),"endpoint_role")
        self.assertFalse(risk(dict(case,relation="缴纳保证金",object="保证金",object_type="保证金"),{}))
        for label, kind in (("依据","平台内经营者"), ("处罚依据","违规处理")):
            self.assertEqual(risk(dict(base, relation=label, object_type=kind),{}),"endpoint_role")
        self.assertIsNone(risk(dict(base,relation="依据",object_type="规则文档"),{}))
        self.assertEqual(risk(dict(base,relation="完成任务获得奖励",quote="用户有机会完成任务获得奖励，数量随机。"),{}),
                         "uncertain_reward")


    def test_replay_only_format_failures_and_real_new_choices(self):
        from scripts.history_semantic import retry_primary, retry_secondary, arrow_roles
        self.assertEqual(arrow_roles("通过渠道通知；表示平台→处置通知。"), [("平台","处置通知")])
        self.assertTrue(retry_primary(dict(action="hold", reason="invalid_evidence"), self.case, {}))
        for row in (dict(action="hold",reason="semantic_hold"), dict(action="reuse", iri="a")):
            self.assertFalse(retry_primary(row,self.case,{}))
        new = dict(action="new", name="提交经营资质")
        self.assertFalse(retry_primary(new, self.case, self.case["choices"]))
        self.assertFalse(retry_primary(new, self.case, {"B":{"iri":"b","label":"提交经营资质"}}))
        self.assertFalse(retry_secondary({"ok":True,"predicate":"提供"}))
        self.assertFalse(retry_secondary({"ok":False,"predicate":""}))
        self.assertFalse(retry_secondary({"ok":False,"predicate":"提供","reason":"verdict"}))
        self.assertTrue(retry_secondary({"ok":False,"predicate":"提供营业执照"}))

    def test_proposal_does_not_count_toward_release(self):
        from scripts.history_semantic import partition_reviews
        cache = {"i":{"action":"reuse"}, "n":{"action":"new"}, "bad":{"action":"new"},
                 "wait":{"action":"new"}, "r":{"action":"remap"}}
        receipts = {"i":{"ok":True},"n":{"ok":True},"r":{"ok":True},"bad":{"ok":False}}
        ready, suggestions = partition_reviews(cache,receipts)
        self.assertEqual(set(ready), {"i","r"})
        self.assertEqual(set(suggestions), {"n","bad","wait"})
        self.assertEqual([suggestions[k]["evidence"] for k in ("n","bad","wait")],
                         ["verified","hold","pending"])

    def test_use_whole_pinned_clause_only_for_exact_single_sentence(self):
        from scripts.history_semantic import REVIEW_SOURCE
        for src in (REVIEW_SOURCE, "应按规定提供有效营业执照", "商家应按规定提供有效 营业执照。"):
            self.assertEqual(classify(self.case, dict(self.item, source=src))["action"], "reuse")
        for text in ("商家应按规定提供资质。另一方持有营业执照。",
                     "商家应按规定提供资质\n乙方提供有效营业执照。",
                     "商家应按规定提供资质|有效营业执照"):
            case = dict(self.case, quote=text, context=text)
            self.assertEqual(classify(case, dict(self.item, source=REVIEW_SOURCE))["action"], "hold")
        self.assertEqual(classify(self.case, dict(self.item, source="商家应按规定提供虚假营业执照"))["action"], "hold")

    def test_exact_predicate_clipping_requires_five_checks_and_literal_action(self):
        from scripts.history_semantic import audit_outcome
        case = dict(subject="平台", object="普通防护口罩", quote="平台对普通防护口罩进行抽检。")
        item = dict(subject=case["subject"], object=case["object"], verdict="yes",
                    predicate="对普通防护口罩进行抽检", subject_role_ok=True,
                    object_role_ok=True, polarity_ok=True, asserted=True, conditions_preserved=True)
        self.assertEqual(audit_outcome(case, item)["predicate"], "进行抽检")
        self.assertTrue(audit_outcome(case, item)["ok"])
        for flag in ("subject_role_ok","object_role_ok","polarity_ok","asserted","conditions_preserved"):
            result = audit_outcome(case, dict(item, **{flag:False}))
            self.assertFalse(result["ok"])
            self.assertIn(flag, result["reason"])
        for pred in ("对普通防护口罩", "普通防护口罩", "检查普通防护口罩", "平台对普通防护口罩进行抽检。"):
            self.assertFalse(audit_outcome(case, dict(item,predicate=pred))["ok"])
        self.assertFalse(audit_outcome(dict(case,quote="平台不得对普通防护口罩进行抽检。"),
                                     dict(item,predicate="不得对普通防护口罩进行抽检"))["ok"])

    def test_recall_surfaces_alias_and_exact_predicate_without_binding_by_name(self):
        from scripts.history_semantic import evidence_choices
        case = dict(subject_type='平台', object_type='店铺', original='处罚', initial='old',
                    quote='平台有权暂停店铺服务。')
        terms = {'a':('限制经营','平台对店铺限制经营'), 'b':('暂停店铺服务','可暂停店铺服务'),
                 'c':('暂停店铺服务','反向角色'), 'old':('处罚','旧建议')}
        roles = {'a':({'平台'},{'店铺'}), 'b':({'平台'},{'店铺'}), 'c':({'店铺'},{'平台'})}
        previous = {'A':dict(iri='old',label='处罚',definition='旧建议')}
        choices = evidence_choices(case, previous, terms, roles, {'a':['处罚']}, ['a','b','c'])
        self.assertEqual({x['iri'] for x in choices.values()}, {'a','b','old'})
        self.assertEqual(previous['A']['iri'], 'old')
        self.assertEqual(len(previous), 1)

    def test_shortlist_uses_directed_types_and_keeps_previous_choice(self):
        from scripts.history_semantic import ranked_choices
        terms = {"a":("材料提交","向平台提交材料"), "b":("提交资质","接收方向商家提供资质"),
                 "c":("材料","说明"), "d":("其他","上一轮建议")}
        roles = {"a":({"商户主体"},{"经营资质"}), "b":({"经营资质"},{"商户主体"})}
        choices = ranked_choices(dict(self.case, original="提交资质", initial="d"), terms, roles, limit=2)
        self.assertEqual([v["iri"] for v in choices.values()], ["a","d"])

    def test_new_suggestion_can_be_audited_but_is_never_an_existing_mapping(self):
        from scripts.history_semantic import audit_case, review_target
        row = dict(action="new", name="提供资质", definition="商户主体向平台提供经营资质")
        self.assertIsNone(audit_case(self.case, row))
        self.assertEqual(review_target(self.case, row)["relation"], row["name"])
        self.assertIsNone(review_target(dict(self.case, quote="提供营业执照。"), row))

    def setUp(self):
        self.text = "商家应按规定提供有效营业执照。"
        self.case = dict(
            subject="商家",
            object="营业执照",
            subject_type="商户主体",
            object_type="经营资质",
            original="须提交经营资质",
            quote=self.text,
            context=self.text,
            title="入驻规范",
            choices={
                "A": {
                    "iri": "a",
                    "label": "提交经营资质",
                    "definition": "入驻时提交凭证",
                }
            },
        )
        self.item = dict(
            action="reuse",
            choice="A",
            subject="商家",
            object="营业执照",
            source=self.text,
            direction=True,
            endpoint_ok=True,
            equivalent=True,
            modality_ok=True,
            conditions="有效",
            reason="条文明确商家需提供该证件",
            name="",
            definition="",
        )

    def test_synonym_without_literal_predicate(self):
        self.assertEqual(classify(self.case, self.item)["iri"], "a")

    def test_wrong_direction_permission_and_invalid_choices(self):
        for changes in [
            dict(choice="B"),
            dict(direction=False),
            dict(modality_ok=False),
            dict(subject="甲"),
            dict(conditions="永久"),
            dict(source="商家可选择提交营业执照"),
            dict(endpoint_ok=1),
            dict(equivalent=False),
            dict(source=""),
            dict(action="reject"),
        ]:
            self.assertEqual(
                classify(self.case, dict(self.item, **changes))["action"], "hold"
            )

    def test_no_unsupported_anchor(self):
        other = dict(self.case, subject="甲方", object="品牌备案")
        self.assertEqual(
            classify(other, dict(self.item, subject="甲方", object="品牌备案"))[
                "action"
            ],
            "hold",
        )

    def test_definitions_never_created_by_bad_or_ambiguous_candidates(self):
        a = dict(
            self.item,
            action="new",
            name="提供资质证明",
            definition="商户主体按入驻要求提供经营资质证明",
            choice="",
            equivalent=False,
        )
        self.assertEqual(classify(self.case, a)["action"], "new")
        for changes in [
            dict(name=""),
            dict(name="提交经营资质"),
            dict(direction=False),
            dict(definition=""),
        ]:
            self.assertEqual(classify(self.case, dict(a, **changes))["action"], "hold")

    def test_ranking_and_disagreement(self):
        choices = shortlist(
            "须提交经营资质",
            "b",
            {"a": ("提交经营资质", "商家须提交经营资质"), "b": ("通报", "通知单位")},
        )
        self.assertEqual({x["iri"] for x in choices.values()}, {"a", "b"})
        self.assertEqual(
            ledger({"action": "reuse", "iri": "a"}, "b", "semantic_review"), "remap"
        )
        self.assertEqual(
            ledger({"action": "reuse", "iri": "a"}, "a", "semantic_review"), "reuse"
        )
        self.assertEqual(ledger({"action": "reuse", "iri": "a"}, "a", "new"), "remap")

    def test_new_definition_grouping_preserves_candidate_ids_and_types(self):
        cases = {
            "a": self.case,
            "b": self.case,
            "c": dict(self.case, object_type="另一类型"),
        }
        plans = bundle(
            cases,
            {
                i: dict(action="new", name="提供证明", definition="商家向平台提供资质")
                for i in cases
            },
        )
        self.assertEqual([v["ids"] for v in plans], [["a", "b"], ["c"]])

    def test_other_sentence_cannot_supply_missing_subject_for_auto_write(self):
        x = dict(
            self.case,
            quote="具体金额详见《平台保证金标准》。",
            context="商家应缴纳保证金。具体金额详见《平台保证金标准》。",
            object="《平台保证金标准》",
        )
        result = classify(
            x, dict(self.item, object=x["object"], source=x["quote"], conditions="")
        )
        self.assertEqual(result["action"], "hold")

    def test_type_direction_in_definition_must_not_be_overwritten(self):
        x = dict(
            self.case,
            choices={
                "A": dict(iri="x", label="发送处置通知", definition="平台→处置通知。")
            },
        )
        self.assertEqual(classify(x, self.item)["action"], "hold")

    def test_transient_write_error_reconciles_before_retry(self):
        from scripts.history_semantic import retry_transient

        attempts = []

        def task():
            attempts.append(1)
            if len(attempts) == 1:
                raise TimeoutError()
            return "verified"

        self.assertEqual(
            retry_transient(task, lambda _: None, lambda: False), "verified"
        )
        self.assertEqual(len(attempts), 2)
        with self.assertRaises(ValueError):
            retry_transient(lambda: int("invalid"), self.fail, lambda: False)

    def test_no_retry_after_pause(self):
        from scripts.history_semantic import retry_transient

        self.assertIsNone(retry_transient(self.fail, self.fail, lambda: True))

    def test_illustrations_or_scope_do_not_establish_behavior(self):
        from scripts.history_semantic import risk

        for subj, obj, q, rel in [
            (
                "A账号",
                "推广假冒商品",
                "某带货达人的A账号因推广假冒商品被处罚",
                "实施违规行为",
            ),
            ("商家", "石榴", "平台内经营：水果>石榴的所有商家；", "发布商品"),
            ("小红书", "小红书站内信", "通过小红书站内信告知", "公示方式"),
        ]:
            self.assertTrue(
                risk(
                    dict(
                        self.case,
                        subject=subj,
                        object=obj,
                        quote=q,
                        context=q,
                        relation=rel,
                    ),
                    {},
                )
            )
        self.assertFalse(risk(dict(self.case, relation="提交经营资质"), {}))

    def test_auditor_must_ground_the_actual_predicate(self):
        from scripts.history_semantic import audited

        good = {
            "verdict": "yes",
            "predicate": "提供",
            "subject_role_ok": True,
            "object_role_ok": True,
            "polarity_ok": True,
            "subject": "商家",
            "object": "营业执照",
            "asserted": True,
            "conditions_preserved": True,
        }
        self.assertTrue(audited(self.case, good))
        for change in [
            dict(predicate="办理"),
            dict(predicate="商家"),
            dict(predicate=""),
            dict(verdict="no"),
            dict(conditions_preserved=False),
            dict(object="其他"),
            dict(asserted=1),
        ]:
            self.assertFalse(audited(self.case, dict(good, **change)))

class ScopeTests(unittest.TestCase):
    def test_partial_exclusion_not_extended_to_entire_type(self):
        from scripts.history_semantic import risk
        case = dict(subject="平台券", object="足金饰品", quote="部分足金饰品不支持使用平台券", relation="排除情形")
        self.assertEqual(risk(case, {}), "partial_scope")

    def test_first_commit_reconciles_when_no_accepted_bucket_exists(self):
        from scripts.history_semantic import committed_status
        status = dict(counts={"hold": 1}, ready=["a", "b"])
        committed_status(status, ["a", "b"], 1)
        self.assertEqual(status["counts"]["accepted"], 2)
        self.assertFalse(status["ready"])
        self.assertEqual(status["entity_claims"], 1)
        with self.assertRaises(ValueError):
            committed_status(status, ["a", "b"], 1)
