"""Joint planning for source-checked historical relations and additive ontology terms."""
from collections import defaultdict
from difflib import SequenceMatcher
import re
import unicodedata


def batch_minimum(project, release, ids, approval=None):
    from scripts.history_semantic import MINIMUM_NEW_EDGES
    if approval is None:
        return MINIMUM_NEW_EDGES
    if (not ids or approval["project"] != project or approval["release"] != release
            or not set(ids) <= set(approval["ids"])):
        raise ValueError("单次授权与项目、版本或审核清单不匹配")
    return 1


def joint_ids(ready, proposals):
    return set(ready) | {i for i, row in proposals.items() if row.get("evidence") == "verified"}


def resolvable_classes(o):
    from rdflib import RDFS
    from knowledge_service.services.ontology import UnknownOntologyTerm
    valid = set()
    for node in o.classes:
        label = str(o.graph.value(node, RDFS.label) or "")
        if not label:
            continue
        try:
            if o.resolve(label, o.classes) == node and o.is_active_term(node):
                valid.add(label)
        except UnknownOntologyTerm:
            continue
    return valid


def normalized(label):
    text = re.sub(r"[\W_]", "", unicodedata.normalize("NFKC", label).casefold())
    if re.fullmatch(r"(?:用户|消费者)?(?:开票申请|申请开票)", text):
        return "申请开票"
    return text


def reviewed_description(row):
    signature = row["name"], row["left"], row["right"]
    raw = row["definition"].strip()
    if (signature == ("配送费用组成", "资费标准", "资费标准")
            and "配送费用" in raw and "组成" in raw and not re.search("不含|不包括|不由|除外|排除", raw)):
        return "配送费用由规则列明的费用项目组成。各项目适用条件和金额按对应原文保留。"
    if (signature == ("参与经营意愿调研", "商户主体", "平台")
            and "自愿" in raw and "经营意愿" in raw and "问卷" in raw):
        return "商户自愿填写平台问卷表达经营意愿，参与调研本身不构成经营许可或准入。"
    return raw


def choose_definitions(rows, existing):
    """Ambiguities are held as a group. Never map a similar name automatically."""
    blocked = {normalized(label) for label in existing}
    groups = defaultdict(lambda: defaultdict(list))
    for cid, row in rows.items():
        if row.get("evidence") != "verified":
            continue
        name = row["name"]
        key = normalized(name)
        if not key or key in blocked:
            continue
        # A terminal Chinese full stop is editorial. Keep role, modality,
        # internal punctuation and all other wording as conflict signals.
        description = reviewed_description(row).removesuffix("。").rstrip()
        if description:
            groups[key][name, row["left"], row["right"], description].append(cid)
    definitions, selected = {}, {}
    names = blocked | set(groups)
    for key, variants in groups.items():
        if len(variants) != 1:
            continue
        if any(other != key and abs(len(other)-len(key)) <= 2
               and SequenceMatcher(None, key, other).ratio() >= 0.9 for other in names):
            continue
        (name, left, right, definition), ids = next(iter(variants.items()))
        definitions[name] = (left, right, definition)
        selected.update(dict.fromkeys(ids, name))
    return definitions, selected


def used_definitions(definitions, selected, accepted):
    return {selected[i]: definitions[selected[i]] for i in accepted if i in selected}


def confirm_joint(expected, actual, minimum):
    if actual != expected or len({row[0] for row in actual.values()}) < minimum:
        raise ValueError("联合发布的正式连线数量、方向或类型发生变化")


def additive_commands(command, owned):
    from rdflib import RDFS
    commands = command["commands"]
    created = [c["target_iri"] for c in commands if c["action"] == "create_term"]
    if (not owned or set(created) != owned or len(created) != len(owned)
            or any(c["target_iri"] not in owned or
                   c["action"] not in {"create_term","add_annotation"}
                   or (c["action"] == "add_annotation" and
                       c.get("predicate") not in {str(RDFS.label), str(RDFS.comment)})
                   or (c["action"] == "create_term" and c.get("kind") != "relation") for c in commands)):
        raise ValueError("联合发布仅允许创建本批关系类型并添加名称和说明")
    return [dict(c, reason=command["reason"]) for c in commands]


def vocabulary(pub, project, base, definitions, note):
    from rdflib import Literal, OWL, RDF, RDFS, URIRef
    o = pub.Ontology(base["turtle"])
    # Endpoint types verify these examples only. Never promote their classes
    # into global rdfs:domain or rdfs:range restrictions.
    for label in sorted({label for left, right, _ in definitions.values() for label in (left, right)}):
        if o.resolve(label, o.classes) not in o.classes:
            raise ValueError("新增关系的实体类型尚未发布")
    commands = []
    for name, (_, _, description) in sorted(definitions.items()):
        iri = pub.generated_term_iri(project, name)
        node = URIRef(iri)
        if any(o.graph.triples((node, None, None))):
            raise ValueError("新增关系标识已存在")
        o.graph.add((node, RDF.type, OWL.ObjectProperty))
        commands.append(dict(action="create_term", target_iri=iri, kind="relation"))
        for pred, value in ((RDFS.label, name), (RDFS.comment, description)):
            o.graph.add((node, pred, Literal(value, lang="zh")))
            commands.append(dict(action="add_annotation", target_iri=iri,
                                 predicate=str(pred), value=value, language="zh"))
    turtle = o.graph.serialize(format="turtle")
    if not pub.additive_review_ontology(base["turtle"], turtle):
        raise ValueError("本体变更超出新增关系的范围")
    return turtle, dict(action="batch", reason=note, commands=commands)
