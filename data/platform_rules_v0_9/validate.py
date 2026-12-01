"""Validate the generated Turtle snapshot with bounded parser memory."""
import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

from rdflib import Graph, RDF, RDFS, URIRef
from rdflib.plugins.parsers.notation3 import RDFSink, SinkParser

from build import SCHEMA_NAME
from schema import KG, ONT, RES
from sources import read_text

try:
    from pyoxigraph import NamedNode, RdfFormat, parse
except ImportError:
    parse = None

DOCUMENT = URIRef(ONT + "规则文档")
BLOCK = URIRef(ONT + "文档片段")
FILE = URIRef(KG + "正文文件证据")
TOP = URIRef(ONT + "文档包含内容块")
CHILD = URIRef(ONT + "内容块包含子块")
POSITION = URIRef(ONT + "块顺序")
CONTENT = URIRef(ONT + "块内容")
SOURCE = URIRef(KG + "来自正文文件")
EVIDENCE = URIRef(KG + "有来源证据")
BEGIN = URIRef(KG + "块开始行")
END = URIRef(KG + "块结束行")
LOD_COVERAGE = URIRef(KG + "正文覆盖")
FILE_PATH = URIRef(ONT + "来源文件路径")
SHA = URIRef(KG + "源文件摘要")
CITATION = URIRef(KG + "监管引用证据")
ARTICLE_REF = URIRef(KG + "引用所指条款")


def require(condition, message):
    if not condition:
        raise ValueError(message)


class StreamingGraph(Graph):
    def __init__(self, callback):
        super().__init__()
        self.callback = callback

    def add(self, triple):
        self.callback(*triple)
        return self


def stream_turtle(path, receive):
    if parse is not None:
        predicates = {}
        for item in parse(path=path, format=RdfFormat.TURTLE):
            iri = item.predicate.value
            predicate = predicates.get(iri)
            if predicate is None:
                predicate = predicates[iri] = URIRef(iri)
            obj = item.object
            value = URIRef(obj.value) if isinstance(obj, NamedNode) else obj.value
            receive(URIRef(item.subject.value), predicate, value)
        return
    # Stanza boundaries in generated Turtle are blank lines. This keeps the
    # parser's prefix state across batches without storing the RDF in memory.
    parser = SinkParser(RDFSink(StreamingGraph(receive)), baseURI=path.as_uri(), turtle=True)
    parser.startDoc()
    with path.open(encoding="utf-8") as handle:
        batch = []
        size = 0
        for line in handle:
            batch.append(line)
            size += len(line)
            if line == "\n" and size >= 1024 * 1024:
                parser.feed("".join(batch))
                batch = []
                size = 0
        if batch:
            parser.feed("".join(batch))
    parser.endDoc()


class SnapshotValidation:
    def __init__(self, declared):
        self.declared = declared
        self.defined = set()
        self.external_targets = set()
        self.samples = {}
        self.blocks = set()
        self.articles = set()
        self.article_references = set()

    def inspect_file(self, path, expected):
        counts = Counter()
        subjects = set()
        references = set()
        parents = {}
        block_position = {}
        coverage = {}
        top_parents = set()
        doc_evidence = set()
        doc_types = set()
        current = {}
        current_subject = ""
        sample = None

        def finish():
            nonlocal sample
            if RDF.type not in current:
                return
            node_types = current[RDF.type]
            subjects.add(current_subject)
            for node_type in node_types:
                require(node_type in self.declared, f"{path} 类型未声明：{node_type}")
            if BLOCK in node_types:
                require(current_subject not in self.blocks, f"内容块重复：{current_subject}")
                self.blocks.add(current_subject)
                position = int(current[POSITION][0])
                start, end = int(current[BEGIN][0]), int(current[END][0])
                require(position > 0 and 0 < start <= end and len(current[SOURCE]) == 1 and
                        len(current[CONTENT]) == 1, f"内容块缺少定位：{current_subject}")
                block_position[current_subject] = position
                if URIRef(KG + "条款编号") in current:
                    self.articles.add(current_subject)
                if sample is None:
                    sample = (current[SOURCE][0], start, end, str(current[CONTENT][0]))
            if FILE in node_types:
                self.samples[current_subject] = (current[FILE_PATH][0], current[SHA][0])
            if DOCUMENT in node_types:
                counts["documents"] += 1
                require(len(current[LOD_COVERAGE]) == 1, f"文档缺少正文覆盖状态：{current_subject}")
                coverage[current_subject] = str(current[LOD_COVERAGE][0])
                doc_types.add(current_subject)
            if CITATION in node_types:
                counts["citations"] += 1

        def receive(subject, predicate, value):
            nonlocal current_subject
            counts["triples"] += 1
            if subject != current_subject:
                finish()
                current.clear()
                current_subject = subject
            current.setdefault(predicate, []).append(value)
            require(predicate == RDF.type or predicate in self.declared or predicate == RDFS.label,
                    f"{path} 谓词未声明：{predicate}")
            if isinstance(value, URIRef) and value.startswith(RES):
                references.add(value)
            if predicate in {TOP, CHILD}:
                require(value not in parents, f"内容块多父节点：{value}")
                parents[value] = subject
            if predicate == TOP:
                top_parents.add(subject)
            if predicate == EVIDENCE:
                doc_evidence.add(subject)
            if predicate == ARTICLE_REF:
                self.article_references.add(value)

        stream_turtle(path, receive)
        finish()
        require(counts["triples"] == expected["triples_written"], f"{path} 三元组数量不符")
        require(counts["documents"] == expected["documents"], f"{path} 文档数量不符")
        require(parents.keys() == block_position.keys(), f"{path} 内容块覆盖不符")
        require(doc_types <= doc_evidence, f"{path} 存在无证据文档")
        require(top_parents == {node for node, status in coverage.items() if status == "正文可用"},
                f"{path} 正文覆盖状态与内容块不符")
        siblings = Counter()
        positions = set()
        for block, parent in parents.items():
            position = block_position[block]
            require((parent, position) not in positions, f"同父内容块顺序重复：{block}")
            positions.add((parent, position))
            siblings[parent] += 1
        for parent, position in positions:
            require(position <= siblings[parent], f"内容块顺序不连续：{parent}")
        self.defined.update(subjects)
        self.external_targets.update(references - subjects)
        return counts, sample

    def check_sample(self, root, sample):
        file_node, start, end, expected = sample
        relative, fingerprint = self.samples[file_node]
        data = (root / str(relative)).read_bytes()
        require(hashlib.sha256(data).hexdigest() == str(fingerprint), f"原文件摘要不符：{relative}")
        text, _ = read_text(data)
        require("\n".join(text.splitlines()[start - 1:end]) == expected, f"原文行号不符：{relative}:{start}")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("snapshot", type=Path)
    cli.add_argument("--source", required=True, type=Path)
    cli.add_argument("--baseline", required=True, type=Path)
    args = cli.parse_args()
    path = args.snapshot.resolve()
    manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
    schema = Graph().parse(path / SCHEMA_NAME)
    legacy = Graph().parse(args.baseline)
    require(all(triple in schema for triple in legacy), "V0.8 三元组未完整保留")
    require(manifest["schema_triples"] == {"v0_8": len(legacy), "v0_9": len(schema)}, "本体计数不符")
    require({item.relative_to(path).as_posix() for item in path.rglob("*.ttl")}
            == manifest["instance_files"].keys() | {SCHEMA_NAME}, "TTL 文件与清单不符")
    verification = SnapshotValidation(set(schema.subjects(RDF.type)))
    total = Counter()
    for relative, expected in manifest["instance_files"].items():
        counts, sample = verification.inspect_file(path / relative, expected)
        if sample:
            verification.check_sample(args.source, sample)
        total.update(counts)
        print(f"{relative}: {counts['documents']} 文档，{counts['triples']} 三元组，校验通过", flush=True)
    invalid = verification.external_targets - verification.defined
    require(not invalid, f"RDF 关系目标缺失：{list(invalid)[:6]}")
    require(verification.article_references <= verification.articles, "引用存在未定位条款")
    require(total["citations"] == manifest["counts"].get("引用证据", 0), "引用证据计数不符")
    print(f"通过：{len(schema)} 本体三元组，{total['documents']} 文档，"
          f"{len(verification.blocks)} 内容块，{total['citations']} 监管引用，"
          f"{total['triples']} 实例三元组。", flush=True)


if __name__ == "__main__":
    main()
