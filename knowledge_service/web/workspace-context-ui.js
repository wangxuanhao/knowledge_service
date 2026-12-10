// 编辑条件先更新草稿，页面发请求时只读取已经应用的条件。
/* The existing condition builder edits a draft; requests only read the store. */
(()=>{
  const context=window.WorkspaceContext,get=id=>document.getElementById(id);
  get('ingest-back-sources').onclick=()=>window.KnowledgeTabs.open('sources');
  get('ingest-open-jobs').onclick=()=>showRuntimeView('jobs');
  const panel=get('scope'),details=get('cb-details');let trigger=null;
  const dimensions=['platforms','businesses','audiences'],vocabularyLookup=context.createLookup();
  const materialSource=get('scope-material-category'),typePicker=get('scope-material-type');
  const issuerPicker=get('scope-material-issuer'),issuerInput=get('scope-issuer-query');
  const issuerLookup=context.createLookup();
  let vocabulary={},vocabularyRequest=0,vocabularyStatus='';
  let types=new Set(),issuers=new Set(),issuerValues=[],issuerRequest=0,issuerTimer=null;
  const category=()=>context.page==='sources'?context.sourceCategory():context.page==='search'?materialSource.value:'';
  const vocabularyKey=(project,material)=>JSON.stringify([project,material]);
  const materialValue=()=>category()?{category:category(),
    ...(category()==='regulatory'?{types:[...types],issuers:[...issuers]}:{})}:undefined;
  function option(value,label,values){
    const row=document.createElement('label'),box=document.createElement('input');
    box.type='checkbox';box.value=value;box.checked=values.has(value);
    row.append(box,label);return row;
  }
  function materialSummary(){
    const typeLabels=[...types].map(value=>window.ScopeFields.regulatoryTypes[value]||value);
    for(const [control,values] of [[typePicker,typeLabels],[issuerPicker,[...issuers]]]){
      const summary=control.querySelector('summary span');
      summary.textContent=values.join('、')||'不限';summary.title=values.join('、');
    }
  }
  function renderIssuers(){
    const options=get('scope-issuer-options');
    const values=new Set([...issuers,...issuerValues]);
    options.replaceChildren(...[...values].map(value=>{
      const row=option(value,value,issuers);
      row.firstChild.disabled=issuers.size>=100&&!issuers.has(value);
      return row;
    }));
    materialSummary();
  }
  async function loadIssuers(){
    if(!current||!details.open||!issuerPicker.open||category()!=='regulatory')return;
    const project=current,revision=++issuerRequest,q=issuerInput.value.trim();
    const knownAt=context.read(project).known_at||null;
    const active=()=>revision===issuerRequest&&project===current&&details.open&&issuerPicker.open&&category()==='regulatory';
    const status=get('scope-issuer-status');
    status.textContent='正在读取发布机关…';
    try{
      const params=new URLSearchParams({field:'regulatory_issuer',q});
      const key=JSON.stringify([project,knownAt,q]);
      const result=await issuerLookup.read(key,()=>api(endpoint('/metadata/facets?'+params),{known_at:knownAt}));
      if(!active()||issuerLookup.peek(key)!==result)return;
      if(!Array.isArray(result?.values))throw Error('发布机关选项暂不可用');
      issuerValues=result.values;
      status.textContent=result.has_more?'显示前 50 项，可输入关键词缩小范围。':
        issuerValues.length?'':q?'没有匹配的发布机关':'当前项目暂无发布机关';
    }catch{
      if(!active())return;
      issuerValues=[];
      status.textContent='发布机关读取失败，请修改搜索词或重新展开。';
    }
    renderIssuers();
  }
  function renderMaterial(){
    get('scope-material-source').hidden=context.page!=='search';
    get('scope-material-fields').hidden=category()!=='regulatory';
    get('scope-applicability').open=context.page!=='search'||category()==='platform_rule'||
      (category()!=='regulatory'&&get('scope-purpose').value!=='graph');
    if(category()==='regulatory'){
      const options=typePicker.querySelector('.scope-choice-options');
      options.replaceChildren(...Object.entries(window.ScopeFields.regulatoryTypes)
        .map(([value,label])=>option(value,label,types)));
      renderIssuers();
    }
  }
  function restoreMaterial(){
    const material=context.material(current);
    materialSource.value=context.page==='search'?material?.category||'':'';
    types=new Set(material?.types||[]);issuers=new Set(material?.issuers||[]);issuerValues=[];
    issuerRequest++;
    if(issuerTimer!==null)clearTimeout(issuerTimer);
    issuerTimer=null;issuerInput.value='';
    typePicker.open=issuerPicker.open=false;
    renderMaterial();
  }
  const picker=name=>get('query-'+name);
  const pickerSearch=name=>get('scope-'+name+'-query');
  function filterPicker(name){
    const input=pickerSearch(name);
    if(!input)return;
    const query=input.value.trim().toLowerCase();
    const options=picker(name).querySelector('.scope-choice-options');
    for(const row of options.querySelectorAll('label')){
      const box=row.firstChild;
      row.hidden=Boolean(box.value&&!box.checked&&!box.value.toLowerCase().includes(query));
    }
  }
  const selected=name=>Array.from(picker(name)?.querySelectorAll?.('input:checked')||[],input=>input.value);
  function updatePicker(name){
    const label=picker(name)?.querySelector?.('summary span');
    if(!label)return;
    const values=selected(name).map(value=>value||'待确认');
    label.textContent=values.join('、')||'不限';
    label.title=values.join('、');
  }
  function renderPickers(applicability){
    for(const name of dimensions){
      const options=picker(name)?.querySelector?.('.scope-choice-options');
      if(!options)continue;
      const checked=new Set(applicability?.[name]?.values||[]);
      const values=new Set([...checked,...(vocabulary[name]||[])]);
      const includesUnfilled=window.ApplicabilityUI?.includesUnfilled?.(applicability?.[name]);
      options.replaceChildren();
      for(const value of [...values,'']){
        const label=document.createElement('label'),input=document.createElement('input');
        input.type='checkbox';input.value=value;input.checked=value?checked.has(value):!!includesUnfilled;
        input.disabled=!current;
        label.append(input,value||'待确认');options.append(label);
      }
      if(vocabularyStatus||!values.size){
        const message=document.createElement('small');message.textContent=vocabularyStatus||'当前项目没有已填写的值';options.append(message);
      }
      updatePicker(name);
      filterPicker(name);
    }
  }
  async function loadVocabulary(){
    if(!current||!details.open||!get('scope-applicability').open)return;
    const project=current,material=category(),request=++vocabularyRequest;
    const key=vocabularyKey(project,material);
    const ownsSession=window.Auth?.scopeCacheOwner?.();
    const active=()=>request===vocabularyRequest&&project===current&&material===category()&&
      details.open&&get('scope-applicability').open&&(!ownsSession||ownsSession());
    const draft=()=>window.ApplicabilityUI?.readQueryScope?.().applicability;
    const cached=vocabularyLookup.peek(key);
    if(cached){
      if(cached!==vocabulary||vocabularyStatus){vocabulary=cached;vocabularyStatus='';renderPickers(draft());}
      return;
    }
    vocabulary={};vocabularyStatus='正在读取选项…';renderPickers(draft());
    const suffix=material?'?material_category='+encodeURIComponent(material):'';
    const url=endpoint('/applicability-values'+suffix);
    try{
      const values=await vocabularyLookup.read(key,()=>api(url,undefined,'GET'));
      if(!active()||vocabularyLookup.peek(key)!==values)return;
      vocabulary=values||{};vocabularyStatus='';
    }catch{
      if(!active())return;
      vocabularyStatus='选项读取失败，请关闭后重新打开筛选';
    }
    renderPickers(draft());
  }
  function timeControls(){
    const mode=get('scope-time-mode').value;
    get('scope-valid-at-field').hidden=mode!=='at';get('scope-valid-at').disabled=mode!=='at';
    get('scope-include-unknown').disabled=mode==='all';
    if(mode==='all')get('scope-include-unknown').checked=true;
  }
  function placePanel(page){
    // Each content page owns one inline entry row; search keeps its header slot.
    const tab=get('tab-'+page);
    if(!tab)return;
    const query=selector=>typeof tab.querySelector==='function'?tab.querySelector(selector):null;
    if(page==='sources'){
      const row=query('.source-actions-row');
      if(row){row.prepend(panel);return;}
    }
    if(page==='records'){
      const row=query('.panel > .row');
      if(row){const heading=typeof row.querySelector==='function'?row.querySelector('h2'):null;
        if(heading?.parentNode===row)row.insertBefore(panel,heading.nextSibling);
        else row.prepend(panel);
        return;}
    }
    if(page==='qa'){
      const active=tab.dataset?.communityActive==='questions'?'#community-questions':'#qa-page';
      const heading=query(active+' > .qa-page-heading')||query('.qa-page-heading');
      if(heading){heading.append(panel);return;}
    }
    tab.prepend(panel);
  }
  document.addEventListener('community:question-view-changed',()=>{
    if(context.page==='qa'){details.open=false;placePanel('qa');}
  });
  function restore(){
    const page=context.page,allowed=context.isContentPage(page);
    panel.classList.toggle('hidden',!allowed);details.open=false;
    const purpose=get('scope-purpose-controls');if(purpose)purpose.hidden=page!=='search';
    const shared=page==='search'||page==='qa';
    const selectedGraph=page==='search'&&get('scope-purpose').value==='graph';
    get('scope-heading').textContent=selectedGraph?'图谱筛选':shared?'检索与问答范围':'资料筛选';
    get('scope-applicability-help').textContent=shared?'从当前项目的已有值中多选。应用后，检索与问答共用这些条件。':'从当前项目的已有值中选择，可多选。';
    if(allowed&&!window.GraphWorkspaceLayout?.placeScope(panel))placePanel(page);
    const value=context.read(current);
    restoreMaterial();
    vocabularyRequest++;
    vocabulary=vocabularyLookup.peek(vocabularyKey(current,category()))||{};
    vocabularyStatus=current?'':'请先选择项目';
    for(const name of dimensions){
      picker(name).open=false;
      const input=pickerSearch(name);if(input)input.value='';
    }
    renderPickers(value.applicability);
    const time=window.TemporalScope.restore(value);
    get('known-at').value=value.known_at||'';get('scope-known-at').value=time.knownAt;get('scope-valid-at').value=time.validAt;
    get('scope-time-mode').value=time.mode;get('scope-include-unknown').checked=time.includeUnknown;timeControls();
    get('filters').value=value.filters?JSON.stringify(value.filters,null,2):'';
    get('cb-raw-json').value=get('filters').value;
    window.ScopeEditor?.restore(value);
    renderChips();
  }
  function capture(){
    window.ScopeEditor?.validate?.();
    const raw=get('cb-raw-json').value.trim(),canonical=get('filters').value.trim();
    const filters=raw||canonical;
    // Parse before changing the applied entry. A failed draft keeps the old scope.
    if(filters){try{JSON.parse(filters);}catch{get('cb-raw-json').focus();throw Error('更多字段 JSON 格式不正确，请修正后应用');}}
    const applied=context.read(current),preserved={};
    const time=window.TemporalScope.capture({mode:get('scope-time-mode').value||'all',validAt:get('scope-valid-at').value,
      knownAt:get('scope-known-at').value,includeUnknown:get('scope-include-unknown').checked},()=>new Date(),applied);
    for(const key of ['ontology_scope','ontology_ids','kinds'])if(applied[key]!==undefined)preserved[key]=applied[key];
    const queryScope=window.ApplicabilityUI?.readQueryScope?.()||{};
    if(Object.values(queryScope.applicability||{}).some(dimension=>dimension.values.length>64))throw Error('每个适用范围最多选择 64 个值');
    const material=context.page==='qa'?context.material(current,'search'):materialValue();
    return {...preserved,...time,filters:filters?JSON.parse(filters):null,...queryScope,
      ...(material?{material}:{})};
  }
  function changed(){
    details.open=false;renderChips();
    document.dispatchEvent(new CustomEvent('workspace:scope-changed',{detail:{projectId:current,page:context.page,scope:context.read(current)}}));
  }
  function apply(){context.edit(current,capture());changed();}
  function reset(){
    const material=context.page==='qa'?context.material(current,'search'):undefined;
    context.resetApplied(current);
    if(material)context.edit(current,{material});
    restore();changed();
  }
  function renderChips(){
    const host=get('applied-scope-chips');if(!host)return;host.replaceChildren();
    const value=context.read(current),material=context.material(current),parts=[];
    if(material)value.material=material;
    if(context.page==='search'&&material?.category){
      parts.push({label:'图谱来源：'+window.ScopeFields.materialCategories[material.category],remove(){delete value.material;}});
    }
    if(context.page==='search'||context.page==='sources'){
      for(const [key,condition] of [['types','文件类型'],['issuers','发布机关']]){
        const values=material?.[key]||[];
        if(values.length)parts.push({label:condition+'：'+values.map(item=>key==='types'?
          window.ScopeFields.regulatoryTypes[item]||item:item).join('、'),remove(){delete value.material[key];}});
      }
    }
    for(const [key,label] of [['platforms','平台'],['businesses','适用业务'],['audiences','适用对象']]){
      const labels=(window.ApplicabilityUI?.selectionLabels?.(value.applicability?.[key])||[])
        .map(label=>label==='未填写'?'待确认':label);
      if(labels.length)parts.push({label:label+'：'+labels.join('、'),key});
    }
    if(value.valid_at)parts.push({label:'业务时点（固定）：'+window.DisplayTime.format(value.valid_at)+' · '+(value.include_unknown===false?'不含生效时间未知':'含生效时间未知'),key:'valid_at'});
    if(value.known_at)parts.push({label:'系统修订时点：'+window.DisplayTime.format(value.known_at),key:'known_at'});
    if(value.filters){
      const conjunction=Array.isArray(value.filters.and)&&value.filters.and.length&&Object.keys(value.filters).length===1
        ?value.filters.and:null;
      (conjunction||[value.filters]).forEach((condition,index)=>parts.push({
        label:window.ScopeFields.describeFilter(condition,{formatTime:window.DisplayTime.format}),
        join:index>0,
        remove(){
          const remaining=conjunction?.filter((_,position)=>position!==index);
          value.filters=remaining?.length?{and:remaining}:null;
        },
      }));
    }
    if(context.page==='qa'){
      const label=document.createElement('span');label.className='qa-scope-project';
      const projectName=String(get('project').selectedOptions?.[0]?.textContent||'当前项目').trim();
      label.textContent=current?projectName+(parts.length?'':' · 全部资料'):'请选择项目';
      host.append(label);
    }
    for(const item of parts){
      if(item.join){
        const join=document.createElement('span');join.className='scope-chip-join subtle';join.textContent='且';host.append(join);
      }
      const button=document.createElement('button');button.type='button';button.className='applied-scope-chip secondary';
      button.textContent=item.label+' ×';button.title=item.label;
      button.onclick=()=>{
        if(item.remove)item.remove();
        else if(dimensions.includes(item.key))delete value.applicability[item.key];
        else{value[item.key]=null;if(item.key==='valid_at')value.include_unknown=true;}
        context.edit(current,value);restore();changed();
      };
      host.append(button);
    }
    get('scope-time-applied').textContent='已应用：'+window.TemporalScope.describe(value);
    get('scope-toggle').textContent=(context.page==='qa'?'问答范围':'筛选')+(parts.length?' · '+parts.length:'');
    get('scope-toggle').setAttribute('aria-expanded',String(details.open));
  }
  function positionPanel(){
    if(!details.open||!get('scope-toggle').getBoundingClientRect)return;
    const anchor=get('scope-toggle').getBoundingClientRect();
    const width=Math.min(320,document.documentElement.clientWidth-24),height=window.innerHeight;
    const left=Math.max(12,Math.min(anchor.left,document.documentElement.clientWidth-width-12));
    const below=anchor.bottom+8;
    const top=height-below>=240?below:Math.max(12,height-Math.min(600,height-24)-12);
    Object.assign(details.style,{position:'fixed',left:left+'px',right:'auto',top:top+'px',
      width:width+'px',maxHeight:Math.max(0,height-top-12)+'px'});
  }
  get('scope-toggle').onclick=()=>{
    if(details.open){restore();}
    else{
      restore();details.open=true;trigger=get('scope-toggle');positionPanel();
      (category()==='regulatory'?typePicker.querySelector('summary'):
        get('scope-applicability').open?picker('platforms').querySelector('summary'):get('scope-applicability').querySelector('summary')).focus();
      if(get('scope-applicability').open)void loadVocabulary();
    }
    renderChips();
  };
  window.addEventListener?.('resize',positionPanel);
  get('scope-close').onclick=()=>{restore();trigger?.focus();};
  details.addEventListener('toggle',()=>get('scope-toggle').setAttribute('aria-expanded',String(details.open)));
  document.addEventListener('keydown',event=>{if(event.key==='Escape'&&details.open){restore();trigger?.focus();}});
  get('scope-time-mode').addEventListener('change',timeControls);
  get('scope-applicability').addEventListener('toggle',()=>{
    if(details.open&&get('scope-applicability').open)void loadVocabulary();
  });
  materialSource.addEventListener('change',()=>{
    get('scope-purpose').value='graph';renderMaterial();
    get('scope-heading').textContent='图谱筛选';
    if(category()==='regulatory'&&issuerPicker.open)void loadIssuers();
    void loadVocabulary();
  });
  get('scope-purpose').addEventListener('change',event=>{
    get('scope-heading').textContent=event.target.value==='graph'?'图谱筛选':'检索与问答范围';
    renderMaterial();
    void loadVocabulary();
  });
  typePicker.addEventListener('change',event=>{
    const box=event.target;
    if(box.type==='checkbox'){if(box.checked)types.add(box.value);else types.delete(box.value);materialSummary();}
  });
  issuerPicker.addEventListener('change',event=>{
    const box=event.target;
    if(box.type==='checkbox'){
      if(box.checked)issuers.add(box.value);else issuers.delete(box.value);
      for(const input of get('scope-issuer-options').querySelectorAll('input')){
        input.disabled=issuers.size>=100&&!issuers.has(input.value);
      }
      materialSummary();
    }
  });
  issuerPicker.addEventListener('toggle',()=>{if(issuerPicker.open)void loadIssuers();});
  issuerInput.addEventListener('input',()=>{
    issuerRequest++;clearTimeout(issuerTimer);
    issuerValues=[];renderIssuers();
    get('scope-issuer-status').textContent='正在查找…';
    if(issuerInput.value.trim())issuerTimer=setTimeout(loadIssuers,220);
    else void loadIssuers();
  });
  for(const name of dimensions){
    picker(name).addEventListener('change',()=>{updatePicker(name);filterPicker(name);});
    pickerSearch(name)?.addEventListener('input',()=>filterPicker(name));
  }
  context.register({restore,apply,reset});
})();
