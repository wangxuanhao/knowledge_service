import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from rdflib import Graph, RDF, RDFS
from rdflib.namespace import DCTERMS, OWL
from rdflib import URIRef


class OntologyBuild(unittest.TestCase):
    def test_preserves_legacy_iri_and_registers_exact_source(self):
        from build_ontology import Term, build_graph

        with TemporaryDirectory() as name:
            root = Path(name)
            (root / "source.md").write_text("# 样例\n\n本协议所称测试活动。\n", encoding="utf-8")
            baseline = '@prefix ont: <urn:knowledge:ontology:2d1f9c59-ce80-473a-adc2-f62d538871fb:> .\nont:旧类型 a <http://www.w3.org/2002/07/owl#Class> .\n'
            baseline = "# 平台范围：旧范围。\n# 没有子类约束。\n" + baseline
            term = Term("app", "class", "测试活动", "rule:旧类型", "", "测试定义", "source.md", "本协议所称测试活动")
            rendered, evidence = build_graph(baseline, [term], root)
            original = Graph().parse(data=baseline, format="turtle")
            graph = Graph().parse(data=rendered, format="turtle")
            item = URIRef("urn:knowledge:platform-rules:app:测试活动")
            self.assertTrue(set(original) <= set(graph))
            self.assertIn((item, RDF.type, OWL.Class), graph)
            self.assertTrue(str(graph.value(item, DCTERMS.source)).startswith("urn:knowledge:platform-rules:data:file-"))
            self.assertTrue(graph.value(item, RDFS.subClassOf).endswith("旧类型"))
            self.assertEqual(evidence[0].line, 3)
            self.assertIn("@prefix rule:", rendered)
            self.assertNotIn("# 平台范围：旧范围", rendered)
            self.assertNotIn("# 没有子类约束", rendered)
            self.assertIn("实体类型 2、对象关系 0、数据属性 0", rendered)

    def test_rejects_evidence_absent_in_body(self):
        from build_ontology import Term, build_graph

        with TemporaryDirectory() as name:
            root = Path(name)
            (root / "source.md").write_text("# 只在标题\n\n无正文证据。", encoding="utf-8")
            term = Term("app", "class", "测试活动", "", "", "测试定义", "source.md", "只在标题")
            with self.assertRaisesRegex(ValueError, "正文证据"):
                build_graph("", [term], root)


if __name__ == "__main__":
    unittest.main()
