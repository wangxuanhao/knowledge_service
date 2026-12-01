import subprocess
import sys
import unittest
from pathlib import Path


class BuildContract(unittest.TestCase):
    def test_full_meituan_url_distinguishes_rule_types(self):
        from build import source_url

        base = "https://rules-center.meituan.com/rule-detail/6/"
        self.assertNotEqual(source_url(base + "1"), source_url(base + "2"))

    def test_date_accepts_only_complete_date_values(self):
        from build import date_value

        self.assertEqual(date_value("2026年6月1日"), "2026-06-01")
        self.assertIsNone(date_value("2016-11-07（2026-01-01施行）"))
        self.assertIsNone(date_value("2026年8月1日—10月31日"))
        self.assertIsNone(date_value("2026-02-30"))

    def test_block_order_line_positions_and_table(self):
        from build import parse_text, blocks_from

        source = "# 样例\n\n发布日期：2026-01-01\n\n## 第一章 总则\n\n第一条 说明\n\n| A | B |\n| --- | --- |\n| 1 | 2 |"
        _, _, position = parse_text(source, "文件名")
        blocks = list(blocks_from(source, position))
        self.assertEqual([(b.kind, b.start, b.end) for b in blocks],
                         [("章节", 5, 5), ("条款", 7, 7), ("表格", 9, 11)])
        self.assertEqual(blocks[-1].text, "\n".join(source.splitlines()[8:]))

    def test_citation_requires_unique_named_target(self):
        from build import citation_occurrences

        matches = list(citation_occurrences("依照《甲法》第十条及《乙法》办理。",
                                            {"甲法": {"reg-1"}, "乙法": {"reg-2", "reg-3"}}))
        self.assertEqual(matches, [("reg-1", "《甲法》第十条", "第十条", 2)])

    def test_document_titles_fall_back_without_inventing_an_official_name(self):
        from build import document_titles

        self.assertEqual(document_titles("台账标题", "京东", "27", "0027_原文件"),
                         ("台账标题", "台账标题"))
        self.assertEqual(document_titles("", "京东", "27", "0027_原文件"), ("原文件", ""))
        self.assertEqual(document_titles("", "京东", "27", ""), ("京东规则记录（27）", ""))

    def test_cli_available(self):
        result = subprocess.run(
            [sys.executable, "-X", "utf8", str(Path(__file__).with_name("build.py")), "--help"],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
