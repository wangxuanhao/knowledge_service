"""链接图谱工作台使用的紧凑、受范围限制的探索契约。"""
import json
import re
from typing import Literal as TypingLiteral
from fastapi import Query
from pydantic import Field
from rdflib import URIRef

from ..models import Scope
from ..services.ontology import Ontology, absolute_iri, relation_usage, term_kind, term_impact


# 工作台链接探索继承业务时间、知悉时间、适用性和过滤条件。query 决定是否先检索种子，entity_type 和 predicate 决定图中可留哪些节点和边。
# retrieval_mode 优先于旧 semantic 开关，兼容只提交旧字段的客户端。k 和 hops 分别限制检索命中和图中向外扩展的层数。
class Explore(Scope):
    query: str = Field(default='', max_length=2000)
    semantic: bool = False
    retrieval_mode: TypingLiteral['hybrid','semantic','keyword'] | None = None
    k: int = Field(default=15, ge=1, le=100)
    hops: int = Field(default=1, ge=0, le=3)
    entity_type: str = ''
    predicate: str = ''
    include_subclasses: bool = True


def install(app, service):
    from ..services.explorer import Explorer

    # 在工作台中，输入关键词后先在筛选范围内找命中，再把相关实体作为种子，按指定跳数生成子图。
    # query 为空时返回类型和谓词筛选后的范围图，同时可按本体继承关系包含子类。
    # 响应含原始命中、种子和实际检索模式。服务核对知识版本与项目水位，避免一次探索混用更新前后的结果。
    @app.post('/api/projects/{p}/explore')
    def linked_explore(p: str, request: Explore):
        return Explorer(service).linked_explore(p, request.model_dump())

    # 为工作台筛选器返回当前范围里的实体候选、已出现的关系类型和记录业务起止日期。
    # 只读取实体和关系，将实体压成 ID、名称、类别和来源标签，减少打开下拉框时的读取和传输成本。
    @app.post('/api/projects/{p}/entity-options')
    def options(p: str, request: Scope):
        # PERF：下拉只需要实体/关系，下推 kinds 跳过 document/chunk 的 payload 解码
        rows = service.scoped(p, {**request.model_dump(), 'kinds': ['entity', 'relation']})
        return {'entities':[{'id':r['id'],'text':r['text'],'type':r.get('type',''),
                'source':(r.get('metadata') or {}).get('source_file') or (r.get('metadata') or {}).get('title') or ''}
                for r in rows if r['kind']=='entity'],
                'predicates':sorted({r['type'] for r in rows if r['kind']=='relation'}),
                'dates':sorted({r[k][:10] for r in rows for k in ('valid_from','valid_until') if r.get(k)})}

    # 供用户沿系统知悉时间回看知识。仓储按真实入库时间合并同一时刻的变更，并统计新增和修订条数。
    # limit 默认 100、最多 200，返回最近的时间点并按时间正序供界面绘制。truncated 表示还有更早的事件。
    @app.get('/api/projects/{p}/timeline')
    def timeline(p: str, limit: int = 100):
        return service.data.timeline_events(p, limit)

    # 让用户发现当前视图能用哪些动态元数据字段做筛选。读取时保留时间与业务范围，暂时忽略已有 filters，
    # 这样用户可以把某个条件改成范围内的其他值。响应给出字段类型、记录数量、候选值及可使用的运算符。
    @app.post('/api/projects/{p}/metadata/facets')
    def metadata_facets(p: str, request: Scope,
                        field: TypingLiteral['regulatory_issuer'] | None = None,
                        q: str = Query(default='', max_length=200)):
        if field == 'regulatory_issuer':
            return service.data.regulatory_issuer_options(p, request.known_at, q.strip())
        # 在所选时间下发现该项目的字段，与当前 metadata 谓词无关，
        # 以便用户能更改该谓词。
        rows = service.data.metadata_groups(p, request.model_dump())
        fields = {}
        truncated = False
        records = 0
        # 仓储把相同的 metadata 对象合并为一组，用 weight 表示实际记录数。found 让一个字段在同一组只加一次。
        # 递归展开合法的嵌套字段路径，超过深度、字段数量或值数量预算会标记截断，避免动态选项撑大响应。
        def walk(value, path, found, weight, depth=0):
            nonlocal truncated
            if depth>5:
                truncated=True
                return
            if isinstance(value, dict):
                for key, child in value.items():
                    if key.startswith('_') or not re.fullmatch(r'[^\W\d][\w-]*',key):continue
                    walk(child, path+[key], found, weight, depth+1)
                return
            # 给前端完整字段路径，例如多层嵌套也能定位到唯一位置。忽略私有键和筛选语法不能表达的键。
            name='metadata.'+'.'.join(path)
            if len(name)>256 or (name not in fields and len(fields)>=200):
                truncated=True
                return
            field=fields.setdefault(name, {'field':name,'records':0,'types':set(),'values':{},'truncated':False})
            if name not in found:field['records']+=weight;found.add(name)
            values=value if isinstance(value,list) else [value]
            for item in values:
                if isinstance(item,(dict,list)):continue
                typ='null' if item is None else 'boolean' if isinstance(item,bool) else 'number' if isinstance(item,(int,float)) else 'string'
                field['types'].add('array' if isinstance(value,list) else typ)
                encoded=json.dumps(item,ensure_ascii=False,allow_nan=False)
                # 数组候选值按成员包含生成条件，标量生成相等条件。JSON 编码让数字、布尔、空值和字符串保留各自类型。
                key=('contains' if isinstance(value,list) else 'eq',encoded)
                if len(encoded)>500 or (key not in field['values'] and len(field['values'])>=50):
                    field['truncated']=True
                    continue
                if key not in field['values']:field['values'][key]={'value':item,'op':key[0]}
        for metadata, weight in rows:
            records += weight
            walk(metadata,[],set(),weight)
        return {'project_id':p,'records':records,'truncated':truncated,
                'fields':[{**f,'types':sorted(f['types']),'values':list(f['values'].values())} for _,f in sorted(fields.items())]}

    # 在调整或停用已发布术语前评估波及范围。uri 是术语的绝对标识，从当前已发布本体检查该术语是否存在。
    # 服务统计直接引用术语的记录、两端涉及该术语的关系，以及关联约束和待审核候选，帮助用户先核对影响再改本体。
    @app.get('/api/projects/{p}/ontology/term-impact')
    def term_impact_view(p:str,uri:str):
        latest=service.data.get_ontology(p);ontology=Ontology(latest['turtle'])
        if not absolute_iri(uri) or not term_kind(ontology,URIRef(uri)):raise KeyError(uri)
        return {'ontology_id':latest['id'],'kind':term_kind(ontology,URIRef(uri)),
                **term_impact(service,p,uri,ontology)}

    # 关系类型的两端（domain/range）推断：用户反馈「关系没办法显示」的根因是抽出来的关系
    # 没有声明 rdfs:domain/range，画布就画不出线。这里给出「本体现在声明的」与
    # 「实际入库用法反推的候选」两份读数，写回仍走草案命令通道（add_domain/add_range）。
    #
    # draft_id 必须能传：画布画的是草案时，两端要按**草案**报。否则回填刚写进草案、
    # 这里还按已发布版本回一句"未声明"，界面就成了"改了没反应"——正是本轮要修的病。
    # 返回 used 表示采用此关系类型的实例数，inferred 候选按各类的实际出现次数排序，并附具体用法示例。
    # declared 是当前所看版本的声明，missing 标出哪一端还没有声明。界面用它决定是否提供补填入口。
    # 如果 uri 不是绝对标识，或在所选版本中没有声明为关系类型，按资源不存在处理。
    @app.get('/api/projects/{p}/ontology/relation-usage')
    def relation_usage_view(p:str,uri:str,draft_id:str|None=None):
        latest=service.data.get_ontology(p)
        source,origin=latest,'published'
        if draft_id:
            existing=service.ontology_drafts().get(p,draft_id)
            if not existing:raise KeyError(draft_id)      # 草案不存在就报错，不静默回落到已发布
            source,origin=existing,'draft'
        ontology=Ontology(source['turtle'])
        if not absolute_iri(uri) or term_kind(ontology,URIRef(uri))!='relation':raise KeyError(uri)
        return {'ontology_id':latest['id'],'kind':'relation','source':origin,
                **relation_usage(service,p,uri,ontology)}
