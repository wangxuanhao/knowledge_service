# 这里定义跨层共享的请求和记录结构。接口参数或默认值变化时，要同时考虑 API 校验和服务层的调用者。
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator

from .utils.attributes import primitive_datatype
from .core.time import normalize_time
from .domain.applicability import normalize_applicability


# HTTP 请求采用明确的字段清单。未知顶层字段会触发校验错误，避免拼错参数后被悄悄忽略。
# 需要携带自由业务字段时，通过各模型显式声明的 metadata 或 properties 传递。
class Request(BaseModel):
    model_config = ConfigDict(extra='forbid')


# 项目可从已发布本体、开放发现或仅资料检索等入口开始。ontology_mode 表达新调用方的初始化方案。
# use_default_ontology 仍供旧调用方使用，具体如何初始化由项目创建流程解释。
class ProjectCreate(Request):
    name: str = Field(min_length=1, max_length=200)
    metadata: dict[str, Any] = Field(default_factory=dict)
    use_default_ontology: bool = True
    ontology_mode: Literal['ontology','discovery','documents'] | None = None


# 此请求只允许更新项目名称，项目 ID 会继续作为记录、资料与权限引用的稳定标识。
class ProjectUpdate(Request):
    name: str = Field(min_length=1, max_length=200)


# 统一写入模型支持资料、实体、关系、属性和正文切片。kind 决定记录表示什么，type 用于标注业务类型或本体术语。
# 新记录可由服务生成 ID。修改已有记录时，外层修订请求还要带调用方看到的修订号。
class RecordWrite(Request):
    id: str | None = Field(default=None, min_length=1, max_length=200)
    kind: Literal['document', 'entity', 'relation', 'attribute', 'chunk']
    text: str = Field(min_length=1, max_length=1_000_000)
    type: str = ''
    metadata: dict[str, Any] = Field(default_factory=dict)
    properties: dict[str, Any] = Field(default_factory=dict)
    # 资料与切片可直接引用来源。正式知识可能由多份资料共同支撑。服务会在落库时把支撑关系转换为独立断言。
    source_id: str | None = None
    # 关系连接 subject_id 与 object_id 两个实体。属性只有所属实体与原始值，例如商品的价格 100。
    subject_id: str | None = None
    object_id: str | None = None
    value: str | bool | int | float | None = None
    datatype: str | None = None
    ontology_id: str | None = None
    # valid_from 和 valid_until 表达事实在现实业务中的适用区间，采用左闭右开。
    # 系统何时记录该修订由存储层生成，历史查询可以单独指定系统时间。
    valid_from: str | None = None
    valid_until: str | None = None

    # 在 Pydantic 转换前核对原始 JSON 值。字符串 100 与数字 100 含义可能不同，提前检查能保留调用者提供的类型。
    @field_validator('value', mode='before')
    @classmethod
    def check_native_attribute_value(cls, value):
        if value is not None and type(value) not in (str, bool, int, float):
            raise ValueError('属性值必须使用原生字符串、布尔值、整数或浮点数')
        return value

    @model_validator(mode='after')
    def check_attribute(self):
        # 只有属性需要这组所属实体、类型、值和数据类型检查。0 与 false 也是有效值，缺失用 None 判定。
        if self.kind != 'attribute':
            return self
        if not self.subject_id or not self.type or self.value is None or not self.datatype:
            raise ValueError('属性记录需要 subject_id、type、value 和 datatype')
        # 声明的数据类型必须与原值一致。后续本体验证和比较属性值时才能按正确类型解释它。
        if self.datatype != primitive_datatype(self.value):
            raise ValueError('属性 datatype 必须与值的原始类型一致')
        return self


# expected_version 是用户打开编辑器时看到的修订号。写入时核对它，防止并发编辑无意覆盖其他人的更新。
class Revision(Request):
    record: RecordWrite
    expected_version: int = Field(ge=1)


# 支持一批提交多条记录，便于一条关系与它的端点一并写入。长度上限约束单次校验和事务的工作量。
class RecordBatch(Request):
    records: list[RecordWrite] = Field(min_length=1, max_length=1000)


# 适用性描述一条资料或事实适合哪些业务场景。specific 表示明确列出的范围，all 表示全部适用，unknown 表示尚未确认。
# 缺失时使用 unknown，使未标注的数据在以后仍可单独筛选和补录。
class ApplicabilityDimension(Request):
    mode: Literal['specific', 'all', 'unknown'] = 'unknown'
    values: list[str] = Field(default_factory=list)


# 平台、业务和适用对象分开描述，例如同一规则可适用某个平台的全部业务，但只面向指定对象。
class Applicability(Request):
    platforms: ApplicabilityDimension = Field(default_factory=ApplicabilityDimension)
    businesses: ApplicabilityDimension = Field(default_factory=ApplicabilityDimension)
    audiences: ApplicabilityDimension = Field(default_factory=ApplicabilityDimension)

    @model_validator(mode='before')
    @classmethod
    def normalize_scope(cls, value):
        return normalize_applicability(value)


# 查询还允许专门定位未知范围，或在特定范围内包含未知记录。这些选项只用于读请求，事实保存的是自己的适用性。
class ApplicabilityFilterDimension(ApplicabilityDimension):
    mode: Literal['specific', 'all', 'unknown', 'unknown_only', 'specific_or_unknown'] = 'unknown'


# 查询按筛选语义归一化三种业务维度，使浏览页面、检索和问答对同一选择的解释一致。
class ApplicabilityFilter(Applicability):
    platforms: ApplicabilityFilterDimension = Field(default_factory=ApplicabilityFilterDimension)
    businesses: ApplicabilityFilterDimension = Field(default_factory=ApplicabilityFilterDimension)
    audiences: ApplicabilityFilterDimension = Field(default_factory=ApplicabilityFilterDimension)

    @model_validator(mode='before')
    @classmethod
    def normalize_scope(cls, value):
        return normalize_applicability(value, query=True)


class SourceMaterialFilter(Request):
    category: Literal['platform_rule', 'regulatory']
    types: list[Literal['law', 'policy', 'standard', 'other']] = Field(default_factory=list, max_length=4)
    issuers: list[Annotated[str, Field(min_length=1)]] = Field(default_factory=list, max_length=100)

    @model_validator(mode='after')
    def validate_category(self):
        if self.category != 'regulatory' and (self.types or self.issuers):
            raise ValueError('文件类型和发布机关仅适用于监管依据')
        return self


# Scope 是所有读操作共享的限定条件。除适用性外，还可限定附加字段、记录种类和已经发布的本体版本。
# valid_at 回答某个业务时刻什么有效，known_at 回答系统在某个记录时刻知道什么。两者一起使用，可复核过去当时能看到的规则。
# include_unknown 控制是否将未知起始时间等信息不足的记录纳入适用判断。只看有明确生效依据时可以关闭。
class Scope(Request):
    applicability: ApplicabilityFilter | None = None
    filters: dict[str, Any] | None = None
    valid_at: str | None = None
    known_at: str | None = None
    include_unknown: bool = True
    kinds: list[Literal['document', 'entity', 'relation', 'attribute', 'chunk']] | None = None
    ontology_scope: Literal['all', 'ids', 'unknown'] = 'all'
    ontology_ids: list[str] | None = None
    source_material: SourceMaterialFilter | None = None

    @model_serializer(mode='wrap')
    def serialize_scope(self, handler):
        result = handler(self)
        if self.source_material is None:
            result.pop('source_material', None)
        return result

    @model_validator(mode='after')
    def check_ontology_scope(self):
        # 只有明确按本体 ID 筛选时才接收版本清单。去掉首尾空白和重复项，减少同一选择产生多个不同的筛选请求。
        if self.ontology_scope == 'ids':
            normalized = [ontology_id.strip() for ontology_id in self.ontology_ids or []]
            if not normalized or any(not ontology_id for ontology_id in normalized):
                raise ValueError('ids 本体范围需要非空 ontology_ids')
            self.ontology_ids = list(dict.fromkeys(normalized))
        elif self.ontology_ids is not None:
            raise ValueError('只有 ids 本体范围可以提供 ontology_ids')
        return self


# 语义阈值用于过滤相似度过低的结果。混合检索可独立召回后融合名次，也可限定在关键词候选内再按语义排序。
# 相关性设置影响找到什么和排序方式，授权与业务范围仍按 Scope 判定。
class RetrievalOptions(Request):
    min_semantic_score: float = Field(default=.35, ge=-1, le=1, allow_inf_nan=False)
    hybrid_strategy: Literal['fusion', 'keyword_rerank'] = 'fusion'


# query 是用户输入的检索词，k 限制主列表大小。各内容类型与平台另外有自己的结果预算。
# 为实体、关系、属性和正文切片保留独立额度，可防止正文较多时挤掉用于图谱和问答的结构化证据。
class Search(Scope, RetrievalOptions):
    query: str = Field(min_length=1, max_length=10000)
    k: int = Field(default=10, ge=1, le=100)
    retrieval_mode: Literal['hybrid', 'semantic', 'keyword'] = 'hybrid'
    k_entities: int = Field(default=5, ge=0, le=50)
    k_chunks: int = Field(default=5, ge=0, le=50)
    k_relations: int = Field(default=5, ge=0, le=50)
    k_attributes: int = Field(default=5, ge=0, le=50)
    # 明确选择多个平台时可逐平台保留结果。k_unknown 单独限制未填写平台范围的补充结果数量。
    k_per_platform: int = Field(default=5, ge=1, le=20)
    k_unknown: int = Field(default=3, ge=1, le=20)
    # 本体扩展（P0-1）：开启后顺着本体的父子关系补召回 —— 查询里出现类名（含业务标签）时，
    # 命中该类的**全部子类**；这些子类实例即使正文里没有查询词也会被召回，关键词也会按类名/别名
    # 多词 OR 扩召回（同一条记录取最高分，不累加）。
    # 只补召回、不放宽可见范围：权限与时态仍由 scope 唯一裁决。
    # 默认关：关闭时检索路径与响应字段和改动前逐字节一致。
    ontology_expansion: bool = Field(default=False, description=(
        '本体扩展：按本体父子关系补召回（查父类名也会命中子类实例）。'
        '只补召回，不放宽可见范围；关闭时行为与不传该字段一致。'))


# 追问可带少量前文来解释“它”“刚才说的规则”等指代。字段长度受限，避免把完整历史作为每次请求的输入。
class QuestionContextTurn(Request):
    question: str = Field(min_length=1, max_length=1000)
    answer: str = Field(default='', max_length=600)


# 问答先复用检索范围和排序，再决定是否返回历史等参考、附带多少引用、扩展几跳图谱证据，或调用模型生成文本。
# generate 默认为 false，调用方可以先只检查本次选中的证据。
class Question(Search):
    include_references: bool = True
    reference_k: int = Field(default=5, ge=1, le=20)
    generate: bool = False
    hops:int=Field(default=2,ge=0,le=3)
    conversation_context: list[QuestionContextTurn] = Field(default_factory=list, max_length=3)


# 消歧审核可决定合并、保留分开或拒绝提案。提交理由和审核项修订，合并时还可带上实体版本、预览指纹与属性裁决。
class ResolutionReviewDecision(Request):
    decision: Literal['merged','separate','rejected']
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1,max_length=2000)
    expected_entity_versions: dict[str,int] = Field(default_factory=dict)
    attribute_winners: list[str] = Field(default_factory=list)
    preview_fingerprint: str | None = Field(default=None, min_length=64, max_length=64)

# 摄取是把一份资料变成可检索记录及可选知识的过程。正文与上传文件共用这组参数，批次可为所有文件设置默认值。
class IngestSettings(Request):
    metadata: dict[str, Any] = Field(default_factory=dict)
    # auto 模式允许后续从原文识别日期。manual 模式在没有显式生效时间时可以采用已给出的发布时间。
    document_time_mode: Literal['auto', 'manual'] = 'manual'
    applicability: Applicability | None = None
    published_at: str | None = None
    valid_from: str | None = None
    valid_until: str | None = None
    # ontology 使用已发布的类型规则抽取，discovery 提出可审核的候选，documents 以资料及切片检索为目标。
    # 调用方可先建资料索引，日后再对固定来源重新处理。
    extraction_mode: Literal['ontology','discovery','documents'] = 'ontology'
    extraction_context: Literal['chunks', 'adaptive'] = 'chunks'
    extraction_window_tokens: int | None = Field(default=None, strict=True, ge=1024, le=262144)
    # 属性抽取允许为实体收集文字、数值等属性候选。按实体和整份资料设置独立上限，避免长文或高频提及造成候选膨胀。
    extract_attributes: bool = False
    attribute_max_per_entity: int = Field(default=50, ge=1, le=500)
    attribute_max_total: int = Field(default=500, ge=1, le=500)
    # 关系约束检查两端类型是否符合本体定义。调用方可只收警告、把不合规项送审、严格拦下或关闭该检查。
    relation_constraint_mode: Literal['advisory','review','strict','off'] = 'review'
    ontology_id: str | None = None
    # 消歧判断不同提法是否指同一实体。启用自动合并还需更高匹配阈值，阈值之间的候选可留给人工审核。
    resolve_entities:bool=True
    auto_merge:bool=False
    review_threshold:float=Field(default=.72,ge=0,le=1)
    merge_threshold:float=Field(default=.88,ge=0,le=1)
    # 切片让长文按块检索和引用，可按固定长度、段落、文档结构或监管条文分段。重叠区为跨边界的句意保留上下文。
    chunk_strategy: Literal['fixed', 'paragraph', 'structural', 'regulatory'] = 'fixed'
    chunk_size: int = Field(default=1800, ge=100, le=10000)
    chunk_overlap: int = Field(default=200, ge=0, le=2000)

    @model_validator(mode='after')
    def check_chunk_settings(self):
        if self.extraction_context == 'adaptive' and self.extraction_mode != 'discovery':
            raise ValueError('按文档抽取目前仅支持开放发现')
        if self.extraction_window_tokens is not None and self.extraction_context != 'adaptive':
            raise ValueError('抽取窗口预算只适用于按文档抽取')
        # 重叠必须小于最大切片长度，否则按窗口向前移动时无法推进，也会使后续片段高度重复。
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError('重叠长度必须小于切片长度')
        if self.auto_merge and not self.resolve_entities:
            raise ValueError('语义合并需要先开启实体消歧')
        if self.review_threshold >= self.merge_threshold:
            raise ValueError('审核阈值必须低于自动合并阈值')
        # 复制输入 metadata 后再补标准字段。显式 applicability 优先，旧请求也能从 metadata 中提供适用性。
        self.metadata = dict(self.metadata)
        scope = normalize_applicability(self.applicability if self.applicability is not None
                                        else self.metadata.get('applicability'))
        self.metadata['applicability'] = scope
        published = self.published_at if self.published_at is not None else self.metadata.get('published_at')
        self.published_at = normalize_time(published)
        if self.published_at is not None:
            self.metadata['published_at'] = self.published_at
        # 先记下用户是否明确填写生效时间。手动模式用发布时间补缺时，需要把这个推定来源保留下来，供后续审核与证据资格判断。
        explicit = self.valid_from is not None
        correction = self.metadata.get('scope_correction')
        date_overrides = correction.get('date_overrides') if isinstance(correction, dict) else None
        cleared_start = isinstance(date_overrides, dict) and 'valid_from' in date_overrides and date_overrides['valid_from'] is None
        self.valid_from = (normalize_time(self.valid_from) if explicit else
                           self.published_at if self.document_time_mode == 'manual' and not cleared_start else None)
        self.valid_until = normalize_time(self.valid_until)
        if self.valid_from and self.valid_until and self.valid_until <= self.valid_from:
            raise ValueError('失效时间必须晚于生效时间')
        previous_source = self.metadata.get('effective_time_source')
        temporal = self.metadata.get('document_temporal')
        temporal_fields = temporal.get('fields') if isinstance(temporal, dict) else None
        temporal_start = temporal_fields.get('valid_from') if isinstance(temporal_fields, dict) else None
        source = ('explicit' if explicit else
                  'published_at' if self.valid_from else 'unknown')
        # 请求跨阶段重新校验时，已经从正文识别出的时间可能已经填入 valid_from。使用已保存的提取状态恢复它真正的来源。
        if (self.document_time_mode == 'auto' and isinstance(temporal_start, dict)
                and temporal_start.get('value') == self.valid_from
                and temporal_start.get('status') == 'extracted'):
            source = 'extracted'
        elif (self.valid_from is not None and self.document_time_mode == 'manual' and previous_source == 'published_at'
              and self.valid_from == self.published_at):
            source = 'published_at'
        self.metadata['effective_time_source'] = source
        return self

# 用于已经有正文的调用方。标题用于资料展示及检索，正文供切片、日期识别和可选知识抽取使用。
class Ingest(IngestSettings):
    title: str = Field(min_length=1, max_length=300)
    text: str = Field(min_length=1, max_length=1_000_000)


# multipart 上传只需额外填写业务设置，正文由服务解析文件取得。标题缺省时可使用上传文件名。
class UploadOptions(IngestSettings):
    title: str | None = Field(default=None, max_length=300)


# SPARQL 是查询 RDF 图的语言。这份契约同时保留项目读范围和可选本体 ID，以便服务选定对应的知识图。
class Sparql(Scope):
    query: str = Field(min_length=1, max_length=10000)
    ontology_id: str | None = None

# 上传界面根据能力响应动态调整接收格式、大小与并发提示。OCR 和 ASR 分别表示从图像读取文字、从视频音轨转写语音。
class IngestCapabilities(BaseModel):
    max_batch_items: int
    max_file_bytes: int
    max_batch_bytes: int
    concurrency_choices: list[str | int]
    server_concurrency_limit: int
    llm_concurrency_limit: int | None
    ocr_concurrency_limit: int
    ocr_available: bool
    ocr_languages: list[str]
    ocr_image_extensions: list[str]
    ocr_max_pixels: int
    ocr_max_image_bytes: int = 10 * 1024 * 1024
    one_document_per_package: bool = True
    package_schema_versions: list[int] = Field(default_factory=lambda: [2])
    asr_available: bool = False
    asr_video_extensions: list[str] = Field(default_factory=lambda: ['.mp4','.webm'])
    asr_concurrency_limit: int = 1
    asr_max_duration_seconds: int = 600
    supported_extensions: list[str]
    markdown_package: bool
    source_reader: bool

# 批次请求给出期望并发，执行时仍会按当前服务器并发上限确定实际并发。
IngestConcurrency = Literal['auto', 1, 2, 4, 8, 16]

class IngestBatchSettings(IngestSettings):
    requested_concurrency: IngestConcurrency = 'auto'
    llm_profile_id: str | None = Field(default=None, min_length=1, max_length=128)

class IngestBatchCreate(Request):
    settings: IngestBatchSettings = Field(default_factory=IngestBatchSettings)

class IngestBatchConcurrency(Request):
    requested_concurrency: IngestConcurrency

# resume_checkpoint 可复用有效检查点，retry_failed_chunks 用于重跑失败切片，restart_document 请求从整份资料开始重试。
class IngestItemRetry(Request):
    mode: Literal['resume_checkpoint','retry_failed_chunks','restart_document'] = 'resume_checkpoint'
