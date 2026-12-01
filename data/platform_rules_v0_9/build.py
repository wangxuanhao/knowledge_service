"""Build the versioned RDF snapshot from local ledgers and extracted source text."""
import argparse
import csv
import json
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from schema import HEADER, write_schema
from sources import (
    APP, ECON, REG, LIBRARIES, PLATFORMS, UNAVAILABLE, date_value, digest, identity,
    known, load_sources, parse_text, read_text, source_url, title_key,
)

SCHEMA_NAME = "platform_rules_ontology_v0_9.ttl"
FILE_GROUPS = {REG: "regulatory", ECON: "platform-economy", APP: "platform-app"}
CLASS_FOR = {REG: "监管依据文档", ECON: "平台经济规则文档", APP: "平台APP规则文档"}
NORMATIVE_LEVELS = {"法律", "行政法规", "地方性法规", "部门规章", "司法解释"}
CITABLE_LEVELS = NORMATIVE_LEVELS | {"司法解释/司法文件", "强制性国家标准", "推荐性国家标准",
                                     "规范性文件/政策文件", "地方规范性文件", "政策文件"}
CITATION = re.compile(r"《([^《》\n]{2,180})》(?:[ \t]*(第[零〇一二三四五六七八九十百千万两0-9]+条(?:之[零〇一二三四五六七八九十百千万两0-9]+)?))?")
ARTICLE = re.compile(r"^(第[零〇一二三四五六七八九十百千万两0-9]+条(?:之[零〇一二三四五六七八九十百千万两0-9]+)?)")
CHAPTER = re.compile(r"^第[零〇一二三四五六七八九十百千万两0-9]+([编章节])(?:[\s　、：:.-]|$)")
HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
LIST = re.compile(r"^\s*(?:[-+*]\s+|\d+[.)、]\s*|[（(][一二三四五六七八九十0-9]+[)）])")
TABLE = re.compile(r"^\s*\|.*\|\s*$")
FENCE = re.compile(r"^\s{0,3}([~]{3,}|[\\x60]{3,})".replace("\\x60", "\x60"))
NOTICE = re.compile(r"^(?:(?:内容不存在|无权限查看|采集失败|链接无文字|链接内容不符|抓取失败|未找到正文|正文为空)"
                    r"(?:[：:].*)?|[-=]{3,})$")
MAX_BLOCK_CHARS = 3800


@dataclass(frozen=True)
class Block:
    kind: str
    start: int
    end: int
    text: str
    title: str = ""
    article: str = ""
    level: int = 0


def blocks_from(text, position):
    """Keep original text and line ranges. Split large runs only at line boundaries."""
    lines = text.splitlines()
    index = position
    while index < len(lines):
        start = index
        raw = lines[index]
        line = raw.strip()
        index += 1
        if not line:
            continue
        title = ""
        article = ""
        level = 0
        heading = HEADING.match(raw)
        plain = (heading[2] if heading else line).removeprefix("**").removesuffix("**").strip()
        if matched := ARTICLE.match(plain):
            kind = "条款"
            article = matched[1]
            title = article
        elif heading or CHAPTER.match(plain):
            kind = "章节"
            chapter = CHAPTER.match(plain)
            level = {"编": 1, "章": 2, "节": 3}[chapter[1]] if chapter else len(heading[1])
            title = plain
        elif fence := FENCE.match(line):
            kind = "代码块"
            while index < len(lines):
                close = lines[index].strip()
                index += 1
                if close.startswith(fence[1]) and len(set(close)) == 1:
                    break
        else:
            kind = ("表格" if TABLE.match(line) else "列表" if LIST.match(line) else
                    "图像引用" if line.startswith(("![", "[![", "<img")) else "正文")
            size = len(raw)
            while index < len(lines):
                following = lines[index]
                stripped = following.strip()
                if not stripped or size + len(following) > MAX_BLOCK_CHARS:
                    break
                if (HEADING.match(following) or ARTICLE.match(stripped.removeprefix("**"))
                        or CHAPTER.match(stripped.removeprefix("**")) or FENCE.match(stripped)):
                    break
                if bool(TABLE.match(stripped)) != (kind == "表格"):
                    break
                size += len(following) + 1
                index += 1
        yield Block(kind, start + 1, index, "\n".join(lines[start:index]), title, article, level)


def citation_occurrences(text, aliases):
    for match in CITATION.finditer(text):
        targets = aliases.get(title_key(match[1]), ())
        if len(targets) == 1:
            yield next(iter(targets)), match[0], match[2] or "", match.start()


def regulatory_aliases(document, registry):
    levels = {row.get("效力层级") for row in document.rows}
    if not levels & CITABLE_LEVELS:
        return
    name = title_key(document.title)
    names = {name}
    # Drop only catalog annotations such as document numbers or revision metadata.
    match = re.search(r"[(]([^()]*(?:第[0-9]+号|[0-9]{4}年(?:修[订正]|实施)|法释〔|国务院令|主席令|[,，]含)[^()]*)[)]$", name)
    if match:
        names.add(name[:match.start()])
    if "法律" in levels:
        names |= {name.removeprefix("中华人民共和国") for name in names if name.startswith("中华人民共和国")}
    for alias in names - {""}:
        registry[alias].add(document.identifier)


def literal(value, datatype="", *, lang=""):
    suffix = f"^^xsd:{datatype}" if datatype else f"@{lang}" if lang else ""
    return json.dumps(value, ensure_ascii=False) + suffix


def text_fields(fields):
    return literal(json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


class Turtle:
    def __init__(self, handle):
        self.handle = handle
        self.count = 0
        handle.write(HEADER)

    def node(self, subject, predicates):
        predicates = list(dict.fromkeys((predicate, value) for predicate, value in predicates if value))
        if predicates:
            self.count += len(predicates)
            self.handle.write(subject + " " + " ;\n    ".join(f"{p} {v}" for p, v in predicates) + " .\n\n")


def local(value):
    return f"res:{value}"


def nullable(value):
    return literal(value) if value else ""


def dates_and_status(fields):
    properties = (
        ("来源标注发布日期", ("发布日期", "发布时间")),
        ("来源标注更新日期", ("更新日期", "更新时间")),
        ("来源标注生效日期", ("生效日期", "生效时间")),
    )
    for name, keys in properties:
        for day in sorted({date_value(fields.get(k, "")) for k in keys} - {None}):
            yield f"kg:{name}", literal(day, "date")
    for key in ("是否生效", "是否为空", "采集状态", "提取状态"):
        status = known(fields.get(key, ""))
        if status and status not in {"是", "否"}:
            yield "kg:来源标注状态", literal(status)
    if version := known(fields.get("版本", "")):
        yield "kg:来源版本标签", literal(version)


def row_evidence(row, out):
    node = local(identity("row", row.path, row.sheet, str(row.number)))
    predicates = [
        ("a", "kg:清单记录证据"),
        ("ont:来源文件路径", literal(row.path)),
        ("kg:清单工作表", nullable(row.sheet)),
        ("kg:清单数据行", literal(str(row.number), "positiveInteger")),
        ("kg:原始来源字段", text_fields(row.values)),
        ("ont:来源链接", nullable(row.url)),
        ("kg:发现路径", nullable(row.get("步骤"))),
        ("kg:时效说明原文", nullable(known(row.get("规则起止时间", "时间", "日期")))),
        ("kg:识别方式状态", nullable(row.get("识别状态", "采集状态"))),
    ]
    out.node(node, [*predicates, *dates_and_status(row.values)])
    return node


def document_form(document, level):
    if document.library == REG:
        return level or "监管资料"
    for pattern, form in (("征求意见|意见征集", "征求意见"), ("解读", "解读"),
                          ("公告|通知|公示", "公告通知"), ("协议|合同", "协议"),
                          ("活动", "活动规则")):
        if re.search(pattern, document.title):
            return form
    return "规则"


def document_titles(title, platform, number, file_stem):
    if title:
        return title, title
    if file_stem:
        return re.sub(r"^\d+_", "", file_stem), ""
    return f"{platform}规则记录（{number or '未编号'}）", ""


def columns(document, out, written):
    paths = set()
    keys = ("一级分类", "二级分类（业务线）", "三级分类（子模块）", "四级分类（细分类）")
    for row in document.rows:
        path = tuple(known(row.get(key)) for key in keys)
        path = tuple(part for part in path if part)
        if app_category := known(row.get("规则分类")):
            path = (app_category,)
        if path:
            paths.add(path)
    if not paths and document.library == ECON and document.files:
        stem = document.files[0][0].stem
        if "_" in stem:
            paths.add((stem.split("_", 1)[0],))
    leaves = []
    for path in sorted(paths):
        parent = ""
        for count, name in enumerate(path, 1):
            node = local(identity("category", document.library, document.shard, *path[:count]))
            if node not in written:
                out.node(node, [("a", "kg:规则栏目"), ("rdfs:label", literal(name, lang="zh")),
                                ("kg:栏目上级", parent)])
                written.add(node)
            parent = node
        leaves.append(parent)
    return leaves


def citation_nodes(out, block, block_node, document, aliases, article_index, counts):
    for target, quote, article, offset in citation_occurrences(block.text, aliases):
        if target == document.identifier:
            continue
        evidence = local(identity("cite", block_node, quote, str(offset)))
        matched = article_index.get((target, title_key(article)), ())
        out.node(evidence, [
            ("a", "kg:监管引用证据"), ("kg:引用原文", literal(quote, lang="zh")),
            ("kg:引用条款号", nullable(article)),
            ("kg:引用起始行", literal(str(block.start + block.text.count("\n", 0, offset)), "positiveInteger")),
            ("kg:引用所指监管依据", local(target)),
            ("kg:引用所指条款", next(iter(matched)) if len(matched) == 1 else ""),
        ])
        counts["引用证据"] += 1
        counts["引用定位到唯一条款"] += len(matched) == 1
        yield "kg:正文引用监管依据", local(target)
        yield "kg:正文有引用证据", evidence


def is_placeholder(lines, fields):
    if any(value in UNAVAILABLE for value in fields.values()):
        return True
    first = next((line.strip() for line in lines if line.strip()), "")
    return bool(NOTICE.fullmatch(first) and first.strip("-="))


def file_content(document, path, relative, out, top_order, aliases, articles, counts, issue):
    data = path.read_bytes()
    file_node = local(identity("file", relative, digest(data)))
    try:
        text, encoding = read_text(data)
    except UnicodeError:
        issue("无法解码正文", relative, "")
        text, encoding = "", ""
    _, fields, position = parse_text(text, document.title)
    url = source_url(next((fields[k] for k in ("来源", "来源链接", "规则链接", "原文链接") if k in fields), ""))
    source_link = next((fields[k] for k in ("来源", "来源链接", "规则链接", "原文链接") if k in fields), "")
    matched = [row for row in document.rows if row.get("结果文件", "TXT文件").replace("\\", "/")
               == relative.split("/", 1)[-1]]
    if not matched and document.rows and all(row.unavailable for row in document.rows):
        matched = document.rows
    placeholder = bool(matched and all(row.unavailable for row in matched)) or is_placeholder(
        (line for i, line in enumerate(text.splitlines()) if i >= position), fields)
    out.node(file_node, [
        ("a", "kg:正文文件证据"), ("ont:来源文件路径", literal(relative)),
        ("kg:源文件摘要", literal(digest(data))), ("kg:源文本编码", nullable(encoding)),
        ("kg:原始来源字段", text_fields(fields) if fields else ""),
        ("ont:来源链接", nullable(url or (source_link if source_link.startswith("http") else ""))),
        *dates_and_status(fields),
    ])
    top = []
    if placeholder:
        issue("来源标注无可用正文", relative, document.identifier)
        return file_node, top, url
    order = Counter()
    order[""] = top_order
    stack = []
    block_count = 0
    for block in blocks_from(text, position):
        block_count += 1
        node = local(identity("block", document.identifier, file_node, str(block.start)))
        if block.level:
            while stack and stack[-1][0] >= block.level:
                stack.pop()
        parent = stack[-1][1] if stack else ""
        order[parent] += 1
        if block.level:
            stack.append((block.level, node))
        if parent:
            out.node(parent, [("ont:内容块包含子块", node)])
        else:
            top.append(node)
        predicates = [
            ("a", "ont:文档片段"), ("ont:块类型", literal(block.kind)),
            ("ont:块标题", nullable(block.title)), ("ont:块内容", literal(block.text, lang="zh")),
            ("ont:块顺序", str(order[parent])), ("kg:块开始行", literal(str(block.start), "positiveInteger")),
            ("kg:块结束行", literal(str(block.end), "positiveInteger")),
            ("kg:来自正文文件", file_node), ("kg:条款编号", nullable(block.article)),
        ]
        if document.library == REG and block.article:
            articles[document.identifier, title_key(block.article)].add(node)
        if document.library != REG:
            predicates.extend(citation_nodes(out, block, node, document, aliases, articles, counts))
        out.node(node, predicates)
    counts[f"内容块/{document.library}/{document.shard}"] += block_count
    if not top:
        issue("正文无有效内容块", relative, document.identifier)
    return file_node, top, url


def write_document(out, document, aliases, articles, counts, issue, written):
    node = local(document.identifier)
    counts[f"文档/{document.library}/{document.shard}"] += 1
    evidence = [row_evidence(row, out) for row in document.rows]
    top = []
    urls = {row.url for row in document.rows if row.url}
    for path, relative in document.files:
        file_node, blocks, url = file_content(
            document, path, relative, out, len(top), aliases, articles, counts, issue)
        evidence.append(file_node)
        top.extend(blocks)
        if url and not urls:
            urls.add(url)
    coverage = "正文可用" if top else "缺少正文"
    file_stem = document.files[0][0].stem if document.files else ""
    label, source_title = document_titles(document.title, document.platform, document.number, file_stem)
    if not source_title:
        issue("规则标题缺失", document.identifier, label)
    if not top:
        issue("文档未生成正文块", document.identifier, document.title)
    counts[f"{coverage}/{document.library}/{document.shard}"] += 1
    if document.files and not document.rows:
        counts[f"仅原文/{document.library}/{document.shard}"] += 1
    if document.rows and not document.files:
        counts[f"仅台账/{document.library}/{document.shard}"] += 1
    if len(document.rows) > 1:
        counts[f"多条清单证据/{document.library}/{document.shard}"] += 1
    if len(document.files) > 1:
        counts[f"多份正文证据/{document.library}/{document.shard}"] += 1
    level = next((row.get("效力层级") for row in document.rows if row.get("效力层级")), "")
    platform = local("platform-" + PLATFORMS[document.platform]) if document.platform else ""
    props = [
        ("a", f"kg:{CLASS_FOR[document.library]}"), ("a", "ont:规则文档"),
        ("rdfs:label", literal(label, lang="zh")),
        ("ont:规则名称", literal(source_title, lang="zh") if source_title else ""),
        ("kg:来源库", literal(document.library)), ("kg:来源规则编号", nullable(document.number)),
        ("kg:规则来源平台", platform), ("kg:正文覆盖", literal(coverage)),
        ("kg:文档形式", literal(document_form(document, level))),
        *[("ont:来源链接", literal(url)) for url in sorted(urls)],
        *[("ont:来源文件路径", literal(relative)) for _, relative in document.files],
        *[("kg:有来源证据", source) for source in evidence],
        *[("kg:归入来源栏目", category) for category in columns(document, out, written)],
        *[("ont:文档包含内容块", block) for block in top],
    ]
    if document.library == REG:
        props.append(("kg:效力层级原标", nullable(level)))
        if level in NORMATIVE_LEVELS:
            props.extend([("a", "kg:监管规范文本"), ("a", "ont:法律法规")])
        for name in sorted({row.get("发布单位") for row in document.rows} - {""}):
            institution = local(identity("issuer", name))
            if institution not in written:
                out.node(institution, [("a", "kg:监管机构"), ("rdfs:label", literal(name, lang="zh"))])
                written.add(institution)
            props.append(("kg:监管发布单位", institution))
    out.node(node, props)


def write_snapshot(root, baseline, staging):
    counts = Counter()
    aliases = defaultdict(set)
    articles = defaultdict(set)
    files = {}
    old, new = write_schema(baseline, staging / SCHEMA_NAME)
    with (staging / "audit.tsv").open("w", encoding="utf-8-sig", newline="") as audit_handle:
        audit = csv.writer(audit_handle, delimiter="\t")
        audit.writerow(["类型", "来源位置或实例", "说明"])

        def issue(kind, where, details):
            counts[f"问题/{kind}"] += 1
            audit.writerow([kind, where, details])

        groups = load_sources(root, issue, counts)
        for document in groups[REG, REG].values():
            regulatory_aliases(document, aliases)
        for library in LIBRARIES:
            for (name, shard), documents in sorted(groups.items()):
                if name != library:
                    continue
                folder = staging / FILE_GROUPS[library]
                folder.mkdir(exist_ok=True)
                file = folder / ("catalog.ttl" if library == REG else PLATFORMS[shard] + ".ttl")
                with file.open("w", encoding="utf-8", newline="\n") as handle:
                    out = Turtle(handle)
                    if library != REG:
                        platform = "美团" if shard == "美团2" else shard
                        out.node(local("platform-" + PLATFORMS[platform]),
                                 [("a", "ont:平台"), ("rdfs:label", literal(platform, lang="zh"))])
                    written = set()
                    for document in sorted(documents.values(), key=lambda d: d.identifier):
                        write_document(out, document, aliases, articles, counts, issue, written)
                    files[file.relative_to(staging).as_posix()] = {
                        "triples_written": out.count, "documents": len(documents)
                    }
                print(f"{file.relative_to(staging).as_posix()}: {len(documents)} 文档，"
                      f"{files[file.relative_to(staging).as_posix()]['triples_written']} 三元组", flush=True)
    report = {"schema_triples": {"v0_8": old, "v0_9": new}, "instance_files": files,
              "counts": dict(sorted(counts.items()))}
    (staging / "manifest.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="必须为尚不存在的版本构建目录")
    args = parser.parse_args()
    root, output = args.source.resolve(), args.output.resolve()
    if output.exists() or output.is_relative_to(root):
        parser.error("输出目录必须尚不存在，且位于数据源目录之外。")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".ttl-build-", dir=output.parent) as temp:
        staged = Path(temp) / "snapshot"
        staged.mkdir()
        write_snapshot(root, args.baseline, staged)
        os.rename(staged, output)
    print(f"输出：{output}", flush=True)


if __name__ == "__main__":
    main()
