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
  function visibleFacets(facets,{showSystem=false,selected=[]}={}){
    const keep=new Set(selected);
    return facets.filter(f=>keep.has(f.field)||(!local(f.field).startsWith('applicability.')&&
      (showSystem||!isSystemField(f.field))));
  }
  const fixedFields=[['id','记录 ID'],['kind','记录种类'],['type','知识类型'],
    ['source_id','原文片段所属文档 ID'],['valid_from','生效时间'],['valid_until','失效时间']];
  const fixedLabels=new Map(fixedFields);
  const label=field=>fixedLabels.get(field)||(local(field)==='title'?'文档标题':local(field));
  const retrievalFields=()=>fixedFields.map(([v,l])=>({v,l}));
  const recordKinds=[['document','文档'],['chunk','原文片段'],['entity','实体'],['relation','关系'],['attribute','属性']];
  const kindLabels=new Map(recordKinds);
  const timeFields=new Set(['valid_from','valid_until','recorded_at']);
  const operatorLabel=op=>({
    eq:'等于',ne:'不等于',contains:'包含',in:'属于集合',gt:'大于',gte:'大于等于',
    lt:'小于',lte:'小于等于',exists:'存在',interval:'区间',
  }[op]||op);
  function describeFilter(filter,{formatTime}={}){
    function displayValue(field,value){
      if(Array.isArray(value))return '['+value.map(item=>displayValue(field,item)).join('、')+']';
      if(value===null)return '空值';
      if(value==='')return '空字符串';
      if(typeof value==='boolean')return value?'是':'否';
      if(field==='kind')return kindLabels.get(value)||String(value);
      if(timeFields.has(field)&&typeof value==='string')return formatTime?.(value,value)||value;
      return typeof value==='object'?JSON.stringify(value):String(value??'未提供值');
    }
    function describe(condition){
      if(!condition||typeof condition!=='object')return '自定义条件';
      if(Array.isArray(condition.and)&&condition.and.length)return '（'+condition.and.map(describe).join(' 且 ')+'）';
      if(Array.isArray(condition.or)&&condition.or.length)return '（'+condition.or.map(describe).join(' 或 ')+'）';
      if(condition.not)return '非 '+describe(condition.not);
      const {field,op,value}=condition;
      if(typeof field!=='string'||typeof op!=='string')return '自定义条件';
      if(op==='exists')return label(field)+(value===false?' 不存在':' 存在');
      return [label(field),operatorLabel(op),displayValue(field,value)].join(' ');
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
  const api={visibleFacets,isSystemField,label,operatorLabel,recordKinds,describeFilter,
    countConditions,retrievalFields,usesPostgresFilters,requireRetrievalScope};
  if(typeof module!=='undefined')module.exports=api;
  if(typeof window!=='undefined')window.ScopeFields=api;
})();
