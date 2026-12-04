/* Field presentation and online retrieval capability; applied scopes stay intact. */
(() => {
  const technical=new Set(['active_stage','batch_id','batch_item_id','chunk_id','chunk_overlap',
    'chunk_size','chunk_strategy','confidence','discovery_candidate_id','discovery_candidate_ids',
    'discovery_candidates','discovery_draft_id','document_generation','effective_time_source',
    'end_char','error_code','evidence','extracted_at','extraction_mode','file_sha256',
    'heading_path','heading_paths','indexed_at','public_error','review_candidates','run_id',
    'source_document_version_id','source_kind','source_version_id','start_char','status','uploaded_at']);
  const local=field=>String(field||'').replace(/^metadata\./,'');
  const isSystemField=field=>technical.has(local(field).split('.')[0])||local(field).startsWith('readiness.');
  function visibleFacets(facets,{showSystem=false,selected=[],excluded=[]}={}){
    const keep=new Set(selected);
    return facets.filter(f=>keep.has(f.field)||(!excluded.includes(f.field)&&!local(f.field).startsWith('applicability.')&&
      (showSystem||!isSystemField(f.field))));
  }
  const fixedFields=[['id','记录 ID'],['kind','记录种类'],['type','知识类型'],
    ['source_id','原文片段所属文档 ID'],['valid_from','生效时间'],['valid_until','失效时间']];
  const fixedLabels=new Map(fixedFields);
  const metadataLabels=new Map(Object.entries({
    title:'文档标题',material_category:'资料类别',regulatory_type:'文件类型',regulatory_issuer:'发布机关',
    regulatory_number:'文号',regulatory_edition:'版本说明',regulatory_source_url:'来源链接',
    regulatory_source_classification:'效力层级',regulatory_catalog_number:'台账编号',
    published_at:'发布日期',revised_at:'修订时间',source_file:'文件名',source_format:'文件格式',
    source_size_bytes:'文件大小',source_published_url:'原文链接',source_kind:'来源类型',
    source_corpus:'来源资料库',source_key:'来源标识',source_published_at:'来源发布日期',
    source_relative_path:'原始文件路径',source_sha256:'来源 SHA-256',
    source_status_observations:'来源状态记录',source_temporal_correction:'来源时间修正',
    document_temporal:'文档时间信息',business_segment:'业务分类',
    extraction_mode:'处理方式',status:'处理状态',uploaded_at:'上传时间',indexed_at:'入库时间',
    effective_time_source:'生效时间依据',tags:'标签',aliases:'别名',language:'语言',
    source_document_version_id:'原件版本 ID',source_version_id:'来源记录版本 ID',batch_id:'批次 ID',
    chunk_strategy:'切片策略',chunk_size:'切片长度',chunk_overlap:'切片重叠',file_sha256:'文件 SHA-256',
  }));
  const materialCategories=Object.freeze({platform_rule:'平台规则',regulatory:'监管依据'});
  const regulatoryTypes=Object.freeze({law:'法律法规',policy:'政策与规范性文件',standard:'标准',other:'其他'});
  const valueLabels=new Map([
    ['material_category',new Map(Object.entries(materialCategories))],
    ['regulatory_type',new Map(Object.entries(regulatoryTypes))],
    ['extraction_mode',new Map(Object.entries({documents:'仅文档检索',ontology:'按本体抽取',discovery:'开放发现'}))],
    ['status',new Map(Object.entries({ready:'处理完成',processing:'处理中',failed:'失败'}))],
  ]);
  const label=field=>fixedLabels.get(field)||metadataLabels.get(local(field))||local(field);
  function materialConditions({category,types=[],issuers=[]}={}){
    if(category!=='regulatory')return [];
    return [['regulatory_type',types],['regulatory_issuer',issuers]]
      .filter(([,values])=>values.length)
      .map(([field,value])=>({field:'metadata.'+field,op:'in',value}));
  }
  const retrievalFields=()=>fixedFields.map(([v,l])=>({v,l}));
  const recordKinds=[['document','文档'],['chunk','原文片段'],['entity','实体'],['relation','关系'],['attribute','属性']];
  const kindLabels=new Map(recordKinds);
  const timeFields=new Set(['valid_from','valid_until','recorded_at']);
  const operatorLabel=op=>({
    eq:'等于',ne:'不等于',contains:'包含',in:'属于集合',gt:'大于',gte:'大于等于',
    lt:'小于',lte:'小于等于',exists:'存在',interval:'区间',
  }[op]||op);
  function displayValue(field,value,{formatTime}={}){
    if(Array.isArray(value))return '['+value.map(item=>displayValue(field,item,{formatTime})).join('、')+']';
    if(value===null)return '空值';
    if(value==='')return '空字符串';
    if(typeof value==='boolean')return value?'是':'否';
    if(field==='kind')return kindLabels.get(value)||String(value);
    if(timeFields.has(field)&&typeof value==='string')return formatTime?.(value,value)||value;
    return valueLabels.get(local(field))?.get(value)??(typeof value==='object'?JSON.stringify(value):String(value??'未提供值'));
  }
  function describeFilter(filter,{formatTime}={}){
    function describe(condition){
      if(!condition||typeof condition!=='object')return '自定义条件';
      if(Array.isArray(condition.and)&&condition.and.length)return '（'+condition.and.map(describe).join(' 且 ')+'）';
      if(Array.isArray(condition.or)&&condition.or.length)return '（'+condition.or.map(describe).join(' 或 ')+'）';
      if(condition.not)return '非 '+describe(condition.not);
      const {field,op,value}=condition;
      if(typeof field!=='string'||typeof op!=='string')return '自定义条件';
      if(op==='exists')return label(field)+(value===false?' 不存在':' 存在');
      return [label(field),operatorLabel(op),displayValue(field,value,{formatTime})].join(' ');
    }
    return describe(filter);
  }
  function usesPostgresFilters({page,purpose,retrievalMode,knownAt}={}){
    return page==='sources'||page==='records'||
      ((page==='search'||page==='qa')&&(!knownAt||retrievalMode==='keyword'));
  }
  function requireRetrievalScope(request={}){
    if(request.known_at&&request.retrieval_mode!=='keyword'){
      throw Error('历史时点仅支持关键词检索。原条件已保留，请切换关键词方式或明确清除历史时点。');
    }
    const invalid=()=>{throw Error('过滤器结构或运算符不受当前在线检索支持。原条件已保留，请修正后再检索。');};
    function visit(ast,depth=0){
      if(depth>16||!ast||Array.isArray(ast)||typeof ast!=='object')invalid();
      const keys=Object.keys(ast),group=keys.find(key=>['and','or','not'].includes(key));
      if(group){
        if(keys.length!==1)invalid();
        if(group==='not')throw Error('当前过滤器不支持 NOT。原条件已保留；请使用已支持的 AND、OR 或叶子条件。');
        else{if(!Array.isArray(ast[group])||!ast[group].length||ast[group].length>100)invalid();for(const child of ast[group])visit(child,depth+1);}
        return;
      }
      if(keys.length!==3||!keys.includes('field')||!keys.includes('op')||!keys.includes('value')||typeof ast.field!=='string')invalid();
      if([...ast.field].length>256||!/^(?!\p{Nd})[\p{L}\p{N}_][\p{L}\p{N}_-]*(?:\.(?!\p{Nd})[\p{L}\p{N}_][\p{L}\p{N}_-]*)*$/u.test(ast.field))invalid();
      if(!['eq','ne','in','gt','gte','lt','lte','exists','contains'].includes(ast.op))invalid();
      if(ast.op==='in'&&!Array.isArray(ast.value))invalid();
      if(ast.op==='exists'&&typeof ast.value!=='boolean')invalid();
      if(['gt','gte','lt','lte'].includes(ast.op)&&!['number','string'].includes(typeof ast.value))invalid();
      try{JSON.stringify(ast.value,(_key,value)=>{if(['undefined','function','symbol','bigint'].includes(typeof value)||(typeof value==='number'&&!Number.isFinite(value)))invalid();return value;});}catch(_error){invalid();}
    }
    if(request.filters!=null)visit(request.filters);
    return request;
  }
  function countConditions(filter){
    if(!filter||typeof filter!=='object')return 0;
    if(typeof filter.field==='string')return 1;
    return ['and','or'].reduce((count,key)=>count+(Array.isArray(filter[key])?
      filter[key].reduce((sum,item)=>sum+countConditions(item),0):0),0)+countConditions(filter.not);
  }
  const api={visibleFacets,isSystemField,label,operatorLabel,recordKinds,describeFilter,displayValue,
    materialCategories,regulatoryTypes,materialConditions,
    countConditions,retrievalFields,usesPostgresFilters,requireRetrievalScope};
  if(typeof module!=='undefined')module.exports=api;
  if(typeof window!=='undefined')window.ScopeFields=api;
})();
