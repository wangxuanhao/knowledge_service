"""Build the evidence-backed V0.10 vocabulary over the V0.9 ontology."""
import argparse
import csv
import json
import re
import sys
import unicodedata
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from rdflib import Graph, RDF, RDFS, URIRef
from rdflib.namespace import DCTERMS, OWL, XSD

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.with_name("platform_rules_v0_9")))
from sources import digest, identity, parse_text, read_text

PREFIXES = {
    "rule": "urn:knowledge:ontology:2d1f9c59-ce80-473a-adc2-f62d538871fb:",
    "model": "urn:knowledge:platform-rules:model:",
    "commerce": "urn:knowledge:platform-rules:commerce:",
    "app": "urn:knowledge:platform-rules:app:",
    "reg": "urn:knowledge:platform-rules:regulatory:",
    "evidence": "urn:knowledge:platform-rules:data:",
    "owl": str(OWL),
    "rdfs": str(RDFS),
    "dcterms": str(DCTERMS),
    "xsd": str(XSD),
}
NAMESPACE_LABELS = {"commerce": "快手电商", "app": "平台 APP", "reg": "监管依据"}
KINDS = {"class": OWL.Class, "relation": OWL.ObjectProperty, "attribute": OWL.DatatypeProperty}
KIND_LABELS = {"class": "实体类型", "relation": "关系", "attribute": "数据属性"}
DATATYPES = {"string", "integer", "decimal", "boolean", "date", "dateTime", "float", "double"}
INPUT_COLUMNS = ("kind", "name", "domain_or_parent", "range", "definition", "source", "anchor")
LOCAL_NAME = re.compile(r"[a-zA-Z\u3400-\u9fff][a-zA-Z0-9_\u3400-\u9fff]*")


@dataclass(frozen=True)
class Term:
    domain: str
    kind: str
    name: str
    domain_or_parent: str
    range: str
    definition: str
    source: str
    anchor: str

    @property
    def key(self):
        return f"{self.domain}:{self.name}"

    @property
    def iri(self):
        return expand(self.key)


@dataclass(frozen=True)
class Evidence:
    term: Term
    line: int
    file_iri: str


def expand(name):
    prefix, separator, local = name.partition(":")
    if not separator or prefix not in PREFIXES or not LOCAL_NAME.fullmatch(local):
        raise ValueError(f"术语 IRI 无效：{name}")
    return URIRef(PREFIXES[prefix] + local)


def normalize(value):
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def load_terms(directory):
    terms = []
    for domain in NAMESPACE_LABELS:
        with (directory / f"{domain}.psv").open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle, delimiter="|", quoting=csv.QUOTE_NONE)
            if tuple(reader.fieldnames or ()) != INPUT_COLUMNS:
                raise ValueError(f"{domain}.psv 列名错误")
            for fields in reader:
                if any(value is None for value in fields.values()) or None in fields:
                    raise ValueError(f"{domain}.psv 第 {reader.line_num} 行列数错误")
                values = {key: value.strip() for key, value in fields.items()}
                terms.append(Term(domain=domain, **values))
    return terms


def build_graph(baseline, terms, source_root):
    legacy = Graph().parse(data=baseline, format="turtle")
    labels = {normalize(str(label)) for label in legacy.objects(None, RDFS.label)}
    class_uris = set(legacy.subjects(RDF.type, OWL.Class))
    class_uris.update(term.iri for term in terms if term.kind == "class")
    root = source_root.resolve()

    @lru_cache(maxsize=None)
    def read_source(relative):
        path = (root / relative).resolve()
        if not path.is_relative_to(root) or path.suffix.lower() not in {".md", ".txt"}:
            raise ValueError(f"正文来源路径无效：{relative}")
        raw = path.read_bytes()
        text, _ = read_text(raw)
        _, _, body_start = parse_text(text, "")
        return (text.splitlines(), body_start,
                identity("file", path.relative_to(root).as_posix(), digest(raw)))

    renamed = {"ont": "rule", "kg": "model", "res": "evidence"}
    translated = re.sub(r"\b(ont|kg|res):", lambda match: renamed[match[1]] + ":", baseline)
    header = "".join(f"@prefix {name}: <{iri}> .\n" for name, iri in PREFIXES.items())
    existing_prefixes = tuple(f"@prefix {name}:" for name in PREFIXES)
    body = [line for line in translated.splitlines() if not line.startswith(existing_prefixes)]
    first_section = next((index for index, line in enumerate(body)
                          if line.startswith("# =====") or (line.strip() and not line.startswith("#"))),
                         len(body))
    sections = {
        "# ===== 一、实体类型（文档结构 + 正文业务） =====": "# V0.8 沿用的跨平台实体类型",
        "# ===== 二、对象关系（文档结构 + 正文语义） =====": "# V0.8 沿用的跨平台对象关系",
        "# ===== 三、精简数据属性（规则文档 + 规则内容块） =====": "# V0.8 沿用的规则文档与内容块数据属性",
        "# V0.9 三类来源、原文定位与监管引用": "# V0.9 沿用的文档分类、来源证据与监管引用模型",
    }
    translated = "\n".join(sections.get(line, line) for line in body[first_section:])
    additions = Counter(term.kind for term in terms)
    totals = {kind: len(set(legacy.subjects(RDF.type, declaration))) + additions[kind]
              for kind, declaration in KINDS.items()}
    notes = [
        "# V0.10 平台规则与监管依据业务本体",
        "# 语料来源：平台经济规则、平台 APP 规则、监管依据。",
        f"# 本体定义：实体类型 {totals['class']}、对象关系 {totals['relation']}、数据属性 {totals['attribute']}。",
        "# 继承 V0.8 的跨平台定义和 V0.9 的来源证据模型，并加入经过原文核对的业务定义。",
        "# 新增定义覆盖快手电商、平台 APP 和监管依据，出处见术语来源.tsv。",
        "# 新增关系和属性声明定义域和值域。部分类型声明了上位类。",
        "# 文档、正文块和引用实例可按 ../platform_rules_v0_9/README.md 在本地生成。",
    ]
    stanzas = ["\n".join(notes), "\n\n", header, "\n", translated.rstrip(), "\n"]
    previous_domain = None
    evidence = []
    for term in terms:
        label = normalize(term.name)
        if term.kind not in KINDS or term.domain not in NAMESPACE_LABELS or not term.definition:
            raise ValueError(f"术语类型或定义无效：{term.key}")
        if term.domain != previous_domain:
            stanzas.append(f"\n# V0.10 {NAMESPACE_LABELS[term.domain]}新增业务定义\n")
            previous_domain = term.domain
        if label in labels or any(legacy.triples((term.iri, None, None))):
            raise ValueError(f"术语命名重复：{term.key}")
        labels.add(label)
        if term.domain_or_parent and expand(term.domain_or_parent) not in class_uris:
            raise ValueError(f"{term.key} 的父类或定义域未声明：{term.domain_or_parent}")
        if term.kind == "class":
            if term.range:
                raise ValueError(f"{term.key} 的类型行含有值域")
        elif not term.domain_or_parent:
            raise ValueError(f"{term.key} 缺少定义域")
        elif term.kind == "relation" and expand(term.range) not in class_uris:
            raise ValueError(f"{term.key} 的关系值域未声明：{term.range}")
        elif term.kind == "attribute":
            prefix, _, datatype = term.range.partition(":")
            if prefix != "xsd" or datatype not in DATATYPES:
                raise ValueError(f"{term.key} 的数据值域不受支持：{term.range}")

        lines, body_start, resource = read_source(term.source)
        matches = [index + 1 for index, line in enumerate(lines[body_start:], body_start)
                   if term.anchor and term.anchor in line]
        if not matches:
            raise ValueError(f"{term.key} 找不到正文证据：{term.source} / {term.anchor}")
        line = matches[0]
        evidence.append(Evidence(term, line, PREFIXES["evidence"] + resource))

        properties = [
            ("a", f"owl:{str(KINDS[term.kind]).removeprefix(str(OWL))}"),
            ("rdfs:label", json.dumps(term.name, ensure_ascii=False) + "@zh"),
            ("rdfs:comment", json.dumps(term.definition, ensure_ascii=False) + "@zh"),
            ("dcterms:source", f"evidence:{resource}"),
        ]
        if term.kind == "class" and term.domain_or_parent:
            properties.append(("rdfs:subClassOf", term.domain_or_parent))
        elif term.kind != "class":
            properties.extend([("rdfs:domain", term.domain_or_parent), ("rdfs:range", term.range)])
        detail = " ;\n    ".join(f"{predicate} {obj}" for predicate, obj in properties)
        stanzas.append(f"\n# 术语来源 {term.source} 第 {line} 行\n{term.key} {detail} .\n")

    result = "".join(stanzas)
    built = Graph().parse(data=result, format="turtle")
    if not set(legacy) <= set(built):
        raise ValueError("旧版定义或 IRI 被意外修改")
    return result, evidence


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--source", required=True, type=Path)
    cli.add_argument("--baseline", type=Path, default=HERE.with_name("platform_rules_v0_9") /
                     "platform_rules_ontology_v0_9.ttl")
    cli.add_argument("--output", type=Path, default=HERE)
    args = cli.parse_args()
    if args.output.resolve().is_relative_to(args.source.resolve()):
        cli.error("输出目录必须位于原始数据目录之外")
    terms = load_terms(HERE)
    result, evidence = build_graph(args.baseline.read_text(encoding="utf-8-sig"), terms, args.source)
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "platform_rules_ontology_v0_10.ttl").write_text(result, encoding="utf-8", newline="\n")
    with (args.output / "术语来源.tsv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t")
        writer.writerow(["来源板块", "定义种类", "术语", "IRI", "父类或定义域", "值域", "定义",
                         "来源文件", "行号", "原文证据", "来源实例 IRI"])
        for item in evidence:
            term = item.term
            writer.writerow([NAMESPACE_LABELS[term.domain], KIND_LABELS[term.kind], term.name,
                             str(term.iri), term.domain_or_parent, term.range, term.definition,
                             term.source, item.line, term.anchor, item.file_iri])
    counts = Counter((term.domain, term.kind) for term in terms)
    for domain, title in NAMESPACE_LABELS.items():
        print(title, {KIND_LABELS[kind]: counts[domain, kind] for kind in KINDS})
    graph = Graph().parse(data=result, format="turtle")
    print("本体合计", {KIND_LABELS[kind]: len(set(graph.subjects(RDF.type, declaration)))
                     for kind, declaration in KINDS.items()})
    print(f"原文证据 {len(evidence)} 条，源文件 {len({item.term.source for item in evidence})} 份")


if __name__ == "__main__":
    main()
