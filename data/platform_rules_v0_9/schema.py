"""V0.9 additions to the V0.8 vocabulary."""
from rdflib import Graph

ONT = "urn:knowledge:ontology:2d1f9c59-ce80-473a-adc2-f62d538871fb:"
KG = "urn:knowledge:platform-rules:model:"
RES = "urn:knowledge:platform-rules:data:"
PREFIXES = {
    "ont": ONT,
    "kg": KG,
    "res": RES,
    "rdfs": "http://www.w3.org/2000/01/rdf-schema#",
    "owl": "http://www.w3.org/2002/07/owl#",
    "xsd": "http://www.w3.org/2001/XMLSchema#",
}
HEADER = "".join(f"@prefix {prefix}: <{iri}> .\n" for prefix, iri in PREFIXES.items()) + "\n"

CLASSES = {
    "平台经济规则文档": ("ont:规则文档", "来自平台规则中心或同类渠道的规则、公告、协议和解读。"),
    "平台APP规则文档": ("ont:规则文档", "从 APP 页面采集的规则、活动、优惠、协议或专题文本。"),
    "监管依据文档": ("ont:规则文档", "监管清单中的材料，涵盖法规、标准、政策、案例与讲话等。"),
    "监管规范文本": ("kg:监管依据文档", "来源清单明确归类为法律、行政法规、地方性法规、部门规章或司法解释的材料。"),
    "监管机构": ("", "监管依据台账或对应原文页首列明的发布单位，可保存联合发布单位的原始署名。"),
    "来源证据": ("", "一份可回查的采集正文文件或一条清单记录。"),
    "正文文件证据": ("kg:来源证据", "记录本地正文路径和原始字节摘要。"),
    "清单记录证据": ("kg:来源证据", "记录清单文件、工作表、数据行和原始字段。"),
    "规则栏目": ("", "来源清单在该平台下提供的分类路径，保留原有目录语义。"),
    "监管引用证据": ("", "定位书名号内明确引用的监管资料，并保存原文字样及所在内容块。"),
}

RELATIONS = {
    "规则来源平台": ("ont:规则文档", "ont:平台", "采集渠道所属平台。"),
    "有来源证据": ("ont:规则文档", "kg:来源证据", "支持文档元数据或正文的证据。"),
    "来自正文文件": ("ont:文档片段", "kg:正文文件证据", "内容块对应的具体文件版本。"),
    "归入来源栏目": ("ont:规则文档", "kg:规则栏目", "清单或文件名标注的栏目。"),
    "栏目上级": ("kg:规则栏目", "kg:规则栏目", "直接上一级栏目。"),
    "监管发布单位": ("kg:监管依据文档", "kg:监管机构", "监管资料来源所列的发布单位。"),
    "正文引用监管依据": ("ont:文档片段", "kg:监管依据文档", "正文中明确出现且能唯一解析的监管资料名称。"),
    "正文有引用证据": ("ont:文档片段", "kg:监管引用证据", "内容块中对应的原文引用证据。"),
    "引用所指监管依据": ("kg:监管引用证据", "kg:监管依据文档", "引用中提及的监管资料。"),
    "引用所指条款": ("kg:监管引用证据", "ont:文档片段", "原文明确给出且在目标材料中唯一匹配的条款。"),
}

FIELDS = {
    "来源库": ("ont:规则文档", "string", "源数据顶级目录的名称。"),
    "来源规则编号": ("ont:规则文档", "string", "按采集平台或监管清单解释的原始编号。"),
    "正文覆盖": ("ont:规则文档", "string", "正文可用、缺少正文或来源待复核。"),
    "文档形式": ("ont:规则文档", "string", "从标题或来源类别识别的形式，例如规则、征求意见、协议。"),
    "来源标注发布日期": ("kg:来源证据", "date", "来源中字段名称明确且能单独解析的发布日期。"),
    "来源标注更新日期": ("kg:来源证据", "date", "来源中字段名称明确且能单独解析的更新日期。"),
    "来源标注生效日期": ("kg:来源证据", "date", "来源中字段名称明确且能单独解析的生效日期。"),
    "来源标注状态": ("kg:来源证据", "string", "源台账或正文页首在采集时给出的状态。"),
    "来源版本标签": ("kg:来源证据", "string", "台账原样记录的版本标识。"),
    "效力层级原标": ("kg:监管依据文档", "string", "监管清单列明的效力层级，保留来源分类。"),
    "发现路径": ("kg:清单记录证据", "string", "在 APP 中找到规则时的页面步骤。"),
    "时效说明原文": ("kg:清单记录证据", "string", "APP 活动区间、相对时长或条件，保留原文。"),
    "识别方式状态": ("kg:清单记录证据", "string", "采集识别方式、成功或失败等标记。"),
    "清单工作表": ("kg:清单记录证据", "string", "Excel 台账中的原工作表名称。"),
    "清单数据行": ("kg:清单记录证据", "integer", "从 1 起算的 Excel 行号或 CSV 记录行号。"),
    "原始来源字段": ("kg:来源证据", "string", "来源中非空字段及原始值的 JSON 对象，保留复杂时效和目录字段。"),
    "源文件摘要": ("kg:正文文件证据", "string", "源文件字节的 SHA-256。"),
    "源文本编码": ("kg:正文文件证据", "string", "读取源文件使用的编码。"),
    "块开始行": ("ont:文档片段", "integer", "内容块在该来源文件中的首行，从 1 起算。"),
    "块结束行": ("ont:文档片段", "integer", "内容块在该来源文件中的末行，含该行。"),
    "条款编号": ("ont:文档片段", "string", "原文明示的条款编号。"),
    "引用原文": ("kg:监管引用证据", "string", "包含书名号及紧随条款号的原文。"),
    "引用条款号": ("kg:监管引用证据", "string", "引用文本中明示的条款号。"),
    "引用起始行": ("kg:监管引用证据", "integer", "书名号在源文件中的出现行。"),
}


def write_schema(baseline, output):
    from json import dumps

    def label(text):
        return dumps(text, ensure_ascii=False) + "@zh"

    original = baseline.read_text(encoding="utf-8-sig")
    with output.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(original.rstrip() + "\n\n# V0.9 三类来源、原文定位与监管引用\n")
        handle.write(HEADER)
        for name, (parent, comment) in CLASSES.items():
            hierarchy = f" ;\n    rdfs:subClassOf {parent}" if parent else ""
            handle.write(f"kg:{name} a owl:Class ;\n    rdfs:label {label(name)} ;\n"
                         f"    rdfs:comment {label(comment)}{hierarchy} .\n\n")
        for kind, terms in (("ObjectProperty", RELATIONS), ("DatatypeProperty", FIELDS)):
            for name, (domain, value_range, comment) in terms.items():
                target = value_range if kind == "ObjectProperty" else f"xsd:{value_range}"
                handle.write(f"kg:{name} a owl:{kind} ;\n    rdfs:label {label(name)} ;\n"
                             f"    rdfs:comment {label(comment)} ;\n"
                             f"    rdfs:domain {domain} ;\n    rdfs:range {target} .\n\n")
    graph = Graph().parse(output, format="turtle")
    legacy = Graph().parse(baseline, format="turtle")
    if any(triple not in graph for triple in legacy):
        raise ValueError("V0.9 本体出现 V0.8 迁移遗漏")
    return len(legacy), len(graph)
