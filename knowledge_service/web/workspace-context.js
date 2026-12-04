// 检索和问答按项目共享已应用范围，资料库和台账在各自的页面状态中保存范围。
/* Search and QA share one applied scope per project. Other pages own their scopes. */
(function(root,factory){const api=factory();if(typeof module==='object'&&module.exports)module.exports=api;else root.WorkspaceContext=api;})(typeof window==='object'?window:globalThis,function(){
  const pages=new Set(['sources','qa','search','records']);
  const scopeOwners=new Set([...pages,'sources-regulatory']);
  const clone=value=>JSON.parse(JSON.stringify(value));
  const empty=()=>({known_at:null,valid_at:null,filters:null,include_unknown:true});
  const scopePage=page=>page==='qa'?'search':page;
  const hasRestrictions=value=>value.known_at||value.valid_at||value.filters||value.include_unknown===false||
    value.kinds?.length||value.ontology_ids?.length||value.material?.category||
    Object.values(value.applicability||{}).some(dimension=>dimension.values.length||dimension.mode==='unknown_only');
  function applicability(value){
    const dimensions=['platforms','businesses','audiences'];
    if(!value||Array.isArray(value)||typeof value!=='object'||Object.keys(value).some(key=>!dimensions.includes(key)))throw Error('适用范围必须为维度对象');
    return Object.fromEntries(dimensions.map(name=>{
      const dimension=value[name]??{mode:'unknown',values:[]};
      const needsValues=['specific','specific_or_unknown'].includes(dimension.mode);
      if(Array.isArray(dimension)||typeof dimension!=='object'||
        !['specific','all','unknown','unknown_only','specific_or_unknown'].includes(dimension.mode)||!Array.isArray(dimension.values)||
        dimension.values.some(item=>typeof item!=='string')||
        (needsValues?!dimension.values.length:dimension.values.length))throw Error('适用范围维度必须为 mode/values 对象');
      return [name,clone(dimension)];
    }));
  }
  function normalize(value={}){
    const result={...empty(),...clone(value)};
    if(typeof result.filters==='string'){try{result.filters=result.filters.trim()?JSON.parse(result.filters):null;}catch{throw Error('更多字段 JSON 格式不正确，请修正后应用');}}
    if(result.applicability!=null)result.applicability=applicability(result.applicability);
    return result;
  }
  function createStore(storage=null){
    const entries=new Map();let generation=0;
    const storageKey='kg_workspace_scope_v2';
    const key=(project,page)=>JSON.stringify([project,scopePage(page)]);
    try{
      for(const [id,value] of JSON.parse(storage?.getItem(storageKey)||'[]')){
        const [project,page]=JSON.parse(id);
        if(!project||!scopeOwners.has(page))continue;
        const owner=key(project,page),applied=normalize(value),previous=entries.get(owner);
        // Older sessions stored separate entries. Keep a configured search scope first.
        if(previous&&(!hasRestrictions(applied)||(page==='qa'&&hasRestrictions(previous.applied))))continue;
        entries.set(owner,{applied,draft:clone(applied),revision:++generation});
      }
    }catch{}
    const persist=()=>{try{storage?.setItem(storageKey,JSON.stringify([...entries].map(([id,row])=>[id,row.applied])));}catch{}};
    const entry=(project,page)=>{const id=key(project,page);if(!entries.has(id))entries.set(id,{applied:empty(),draft:empty(),revision:++generation});return entries.get(id);};
    const store={
      read(project,page){return !project||!scopeOwners.has(page)?empty():clone(entry(project,page).applied);},
      draft(project,page){return clone(entry(project,page).draft);},
      edit(project,page,value){if(scopeOwners.has(page))entry(project,page).draft=clone(value);},
      apply(project,page){if(!project||!scopeOwners.has(page))return empty();const row=entry(project,page),next=normalize(row.draft);row.applied=next;row.draft=clone(next);row.revision=++generation;persist();return clone(next);},
      cancel(project,page){const row=entry(project,page);row.draft=clone(row.applied);},
      reset(project,page){if(!scopeOwners.has(page))return;store.edit(project,page,empty());return store.apply(project,page);},
      copy(project,from,to){store.edit(project,to,store.read(project,from));return store.apply(project,to);},
      ticket(project,page){return {project,page,revision:entry(project,page).revision};},
      accepts(ticket,project,page){return ticket.project===project&&ticket.page===page&&ticket.revision===entry(project,page).revision;},
      removeProject(project){for(const id of entries.keys())if(JSON.parse(id)[0]===project)entries.delete(id);generation++;persist();},
      clear(){entries.clear();generation++;try{storage?.removeItem(storageKey);}catch{}},
    };return store;
  }
  let session=null;try{if(typeof sessionStorage!=='undefined')session=sessionStorage;}catch{}
  const store=createStore(session);let page='search',bridge=null,sourceCategory='platform_rule';
  const owner=name=>name==='sources'&&sourceCategory==='regulatory'?'sources-regulatory':name;
  const scopeLookups=new Set();
  function createLookup(){
    let entry=null;
    const fresh=key=>entry?.key===key&&entry.ownsSession()&&entry.expires>Date.now();
    const clear=()=>{entry=null;};
    scopeLookups.add(clear);
    return {
      peek(key){return fresh(key)?entry.value:undefined;},
      read(key,load){
        if(fresh(key))return entry.promise;
        const ownsSession=(typeof window==='object'&&window.Auth?.scopeCacheOwner?.())||(()=>true);
        const next={key,ownsSession,expires:Infinity};entry=next;
        next.promise=Promise.resolve().then(load).then(value=>{
          next.value=value;next.expires=Date.now()+30_000;return value;
        },error=>{if(entry===next)clear();throw error;});
        return next.promise;
      },
    };
  }
  function invalidateLookups(){for(const clear of scopeLookups)clear();}
  function projectPayload(name){name=String(name||'').trim();if(!name)throw Error('请输入项目名称');return {name,ontology_mode:'discovery',use_default_ontology:false};}
  function accountPolicy(actor,target){
    const writer=['admin','superadmin'].includes(actor?.role),self=actor?.id===target?.id;
    const edit=writer&&(target?.role!=='superadmin'||actor?.role==='superadmin');
    const protectedTarget=self||target?.role==='superadmin';
    return {edit,role:edit&&!protectedTarget,status:edit&&!protectedTarget,password:edit&&!self,delete:edit&&!protectedTarget};
  }
  function requireRetrievalMode(requested,result={}){
    if(requested==='keyword')return;
    const active=result.active_mode?[result.active_mode]:result.active_modes||[];
    if(result.degraded||active.some(mode=>mode!==requested))throw Error('Milvus 语义检索未按所选模式完成。请到「构建与任务」检查向量连接、模型维度和索引后重试。');
  }
  return {createStore,store,createLookup,invalidateLookups,projectPayload,accountPolicy,requireRetrievalMode,isContentPage:name=>pages.has(name),get page(){return page;},
    sourceCategory(){return sourceCategory;},
    setSourceCategory(category){if(category!==sourceCategory){sourceCategory=category;if(page==='sources')bridge?.restore();}},
    read(project,name=page){const {material,...scope}=store.read(project,owner(name));return scope;},
    material(project,name=page){return store.read(project,owner(name)).material;},
    graphMaterialScope(project){
      const selected=store.read(project,'search').material;
      return selected?.category?{source_material:selected}:{};
    },
    edit(project,value,name=page){store.edit(project,owner(name),value);return store.apply(project,owner(name));},
    resetApplied(project,name=page){return store.reset(project,owner(name));},
    enter(name){page=name;bridge?.restore();},
    register(value){bridge=value;bridge.restore();},
    restore(){bridge?.restore();},
    apply(){return bridge?.apply();},
    reset(){return bridge?.reset();},
    ticket(project,name=page){return store.ticket(project,owner(name));},
    accepts(ticket,project,name=page){return store.accepts(ticket,project,owner(name));},
    clear(){store.clear();invalidateLookups();bridge?.restore();},
  };
});
