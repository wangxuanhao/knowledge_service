"""证据定位路由（GET assertion evidence 与 POST formal-record evidence）。

业务逻辑在 services.evidence；本文件只把 HTTP 请求转成对业务函数的调用。
"""
from ..models import Scope
from ..services.evidence import evidence
from ..services.entity_attributes import EntityAttributes
from pydantic import Field


# 实体侧栏的三个读取共享业务范围。展开具体值或来源时可传上一屏显示的属性版本 ID，用于防止跨版本对照。
class AttributeValueRequest(Scope):
    expected_version_id:str|None=Field(default=None,max_length=200)


# 一页最多 50 项。predicate 限定属性类型，focus_record_id 把列表聚焦到从其他面板定位来的属性记录。
class AttributePage(AttributeValueRequest):
    limit:int=Field(default=20,ge=1,le=50)
    cursor:str|None=Field(default=None,max_length=5000)
    predicate:str|None=Field(default=None,max_length=2000)
    focus_record_id:str|None=Field(default=None,max_length=200)


def install(app, service):
    # 用户展开实体侧栏时，分页获取该实体在当前范围内的属性值摘要，按属性类型分组，并带各组条数和待处理冲突。
    # 长字符串先给预览，需要时再展开全文。列表游标绑定项目、实体、筛选范围和知识水位，变化后需重新加载。
    @app.post('/api/projects/{p}/entities/{entity_id}/attributes')
    def attributes(p:str,entity_id:str,request:AttributePage):
        data=request.model_dump();limit=data.pop('limit');cursor=data.pop('cursor');predicate=data.pop('predicate');data.pop('expected_version_id');focus=data.pop('focus_record_id')
        return EntityAttributes(service).page(p,entity_id,data,limit=limit,cursor=cursor,predicate=predicate,focus_record_id=focus)

    # 用户点开被截断的属性摘要时，返回完整值、数据类型和有效时间。
    # 服务核对记录确实属于该实体且符合当前范围。若提供的 expected_version_id 与查到的版本不同，提示先刷新。
    @app.post('/api/projects/{p}/entities/{entity_id}/attributes/{record_id}')
    def attribute_value(p:str,entity_id:str,record_id:str,request:AttributeValueRequest):
        data=request.model_dump();expected=data.pop('expected_version_id')
        return EntityAttributes(service).value(p,entity_id,record_id,data,expected_version_id=expected)

    # 属性面板的来源页依照记录版本分页列出支持该值的证据。先核对实体、属性归属与预期版本。
    # 来源页游标还绑定具体属性记录和项目水位，避免同一实体的不同属性或更新前后的证据混在一页。
    @app.post('/api/projects/{p}/entities/{entity_id}/attributes/{record_id}/sources')
    def attribute_sources(p:str,entity_id:str,record_id:str,request:AttributePage):
        data=request.model_dump();limit=data.pop('limit');cursor=data.pop('cursor');data.pop('predicate');data.pop('focus_record_id');expected=data.pop('expected_version_id')
        return EntityAttributes(service).sources(p,entity_id,record_id,data,limit=limit,cursor=cursor,expected_version_id=expected)

    # 在审核单或证据抽屉中打开一条断言时，解析它保存的文档版本、原文引句和位置。
    # 若资料或定位信息不完整，服务保留可核对的内容并带定位状态或警告，供用户判断证据的可追溯程度。
    @app.get('/api/projects/{p}/assertions/{assertion_id}/evidence')
    def assertion_evidence(p: str, assertion_id: str):
        return service.data.assertion_evidence(p, assertion_id)

    # 从正式记录反查支持材料。按 Scope 确定可见的记录版本，再汇总与该记录关联的断言及各状态条数。
    # 服务按文档版本去重并优先展示定位质量较高的材料，最多带回 20 个来源条目。没有可解析的来源时返回说明。
    @app.post('/api/projects/{p}/records/{record_id}/evidence')
    def source_evidence(p: str, record_id: str, request: Scope):
        return evidence(service, p, record_id, request.model_dump())
