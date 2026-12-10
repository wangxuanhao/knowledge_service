/* List-first source browsing; original detail nodes live in an owned drawer. */
(() => {
  const page=$('tab-sources'),list=$('source-list'),title=$('source-title'),body=$('source-body'),refresh=$('load-sources');
  const layout=page.querySelector('.source-layout'),article=layout.querySelector('article');
  const summary=document.createElement('p');summary.className='source-summary subtle';summary.setAttribute('aria-live','polite');layout.before(summary);
  const meta=document.createElement('div');meta.id='source-meta';meta.className='source-meta';title.after(meta);
  const empty=document.createElement('div');empty.className='source-empty';empty.setAttribute('aria-live','polite');empty.hidden=true;
  empty.innerHTML='<div class="source-empty-icon" aria-hidden="true">📄</div><h3></h3><p></p>';layout.append(empty);
  refresh.textContent='刷新';refresh.classList.add('secondary');
  let serial=0,detailSerial=0,citationSerial=0,selected=null,activeTab='text',loadedProject=null,loadedScope=null,currentFilter='all';
  let materialCategory='platform_rule',processingMode='',fileType='';
  const materialBar=document.createElement('div');materialBar.className='regulatory-materials';
  materialBar.setAttribute('aria-label','资料类别');
  const categoryButtons=new Map();
  for(const [value,label] of [['platform_rule','平台规则'],['regulatory','监管依据']]){
    const button=document.createElement('button');
    button.type='button';button.textContent=label;button.className='secondary';
    button.onclick=()=>{if(materialCategory!==value){setMaterial(value);resetSearch();load();}};
    categoryButtons.set(value,button);materialBar.append(button);
  }
  const comparison=document.createElement('button');
  comparison.type='button';comparison.className='secondary admin-only';comparison.textContent='法规对照';
  comparison.onclick=()=>{if(window.Auth?.isAdmin?.())return window.TaskReview?.open({trigger:comparison,view:'regulatory'});};
  materialBar.append(comparison);
  page.querySelector('.source-actions-row').after(materialBar);
  function setMaterial(value){
    materialCategory=value;
    window.WorkspaceContext?.setSourceCategory?.(value);
    for(const [key,button] of categoryButtons)button.setAttribute('aria-pressed',String(key===value));
    $('upload-source').textContent=value==='regulatory'?'上传监管依据':'上传平台规则';
  }
  // 将资料类别、监管文件类型和发布机关合并到公共时间与适用范围。监管依据需要显式类别，旧资料缺少类别时归在平台规则视图。
  // 同一个目录接口因此可服务两种资料页，筛选不会丢掉用户已设置的其他条件。
  const regulatoryConditions=()=>window.ScopeFields?.materialConditions(window.WorkspaceContext?.material?.(current,'sources'))||[];
  function withMaterial(base,conditions){
    const field='metadata.material_category';
    const selected={field,op:'eq',value:materialCategory};
    const category=materialCategory==='regulatory'?selected:{or:[selected,{field,op:'exists',value:false}]};
    const filters=[base.filters,category,...conditions,
      processingMode&&{field:'metadata.extraction_mode',op:'eq',value:processingMode}].filter(Boolean);
    return {...base,filters:filters.length===1?filters[0]:{and:filters}};
  }
  setMaterial(materialCategory);
  const allDocuments=new Map(),directoryRows=new Map();
  const pageSize=20;
  const directoryPages=new Map(),pageCacheMs=60000;
  let prefetchTimer=null;
  let pageIndex=0,pageCursors=[null],pageComplete=true,indexCatchingUp=false;
  let inFlight=null,nextCursor=null,total=0,directoryCounts=null,appliedQuery='',loadedAt=0,composing=false;
  let retrievalMode='keyword',loadedMode=null,pendingModeChange=false,loadedRelevance=null;
  let searchSteps=[],addingStep=false,searchSucceeded=false,searchLoading=false,boundedBySemantic=false;
  const stepsStamp=()=>JSON.stringify(searchSteps);
  const rankedMode=value=>['semantic','hybrid'].includes(value);
  const modeLabel=value=>({keyword:'关键词',semantic:'向量检索',hybrid:'混合检索'})[value];
  const boundedSearch=()=>boundedBySemantic||semanticSearch()||searchSteps.some(step=>rankedMode(step.retrieval_mode));
  const semanticSearch=()=>rankedMode(retrievalMode)&&Boolean(appliedQuery);
  const searchForm=document.createElement('form');searchForm.id='source-search-form';searchForm.className='source-search';searchForm.setAttribute('role','search');
  searchForm.innerHTML='<label for="source-search-input" class="sr-only">搜索资料</label><label for="source-search-mode" class="sr-only">搜索方式</label><div class="source-search__row"><span class="source-search__seg" role="radiogroup" aria-label="搜索方式切换"><button type="button" role="radio" data-mode="keyword" aria-checked="true">关键词</button><button type="button" role="radio" data-mode="semantic" aria-checked="false">向量检索</button><button type="button" role="radio" data-mode="hybrid" aria-checked="false">混合检索</button></span><select id="source-search-mode" class="source-search__mode-select" tabindex="-1"><option value="keyword">关键词</option><option value="semantic">向量检索</option><option value="hybrid">混合检索</option></select><div class="source-search__field"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg><input id="source-search-input" type="search" maxlength="2000" placeholder="搜索名称、文件名或正文" autocomplete="off"></div><button type="submit">搜索</button><button id="source-search-clear" type="button" class="secondary">清空</button></div>';
  layout.before(searchForm);
  const searchInput=searchForm.querySelector('input');
  const searchMode=$('source-search-mode');searchMode.value=retrievalMode;
  const seg=searchForm.querySelector('.source-search__seg');
  const segButtons=[...seg.querySelectorAll('button')];
  function syncSeg(){segButtons.forEach(btn=>{const on=btn.dataset.mode===searchMode.value;btn.classList.toggle('active',on);btn.setAttribute('aria-checked',String(on));});}
  segButtons.forEach(btn=>btn.addEventListener('click',()=>{
    if(composing){pendingModeChange=true;searchMode.value=btn.dataset.mode;syncSeg();return;}
    if(addingStep&&!searchInput.value.trim()){searchMode.value=btn.dataset.mode;syncSeg();return;}
    searchMode.value=btn.dataset.mode;syncSeg();searchMode.dispatchEvent(new Event('change',{bubbles:true}));
  }));
  syncSeg();
  const stepsUI=document.createElement('div');stepsUI.id='source-search-steps';stepsUI.className='source-search__steps';stepsUI.setAttribute('aria-label','检索条件链');searchForm.append(stepsUI);
  const searchActions=document.createElement('div');searchActions.className='source-search__actions';searchForm.append(searchActions);
  const refine=document.createElement('button');refine.id='source-search-refine';refine.type='button';refine.className='secondary';refine.textContent='在结果中继续检索';searchActions.append(refine);
  const back=document.createElement('button');back.id='source-search-back';back.type='button';back.className='secondary';searchActions.append(back);
  function renderSearchSteps(){
    stepsUI.replaceChildren();syncSeg();
    const chain=[...searchSteps,...(appliedQuery?[{query:appliedQuery,retrieval_mode:retrievalMode,...(loadedRelevance?JSON.parse(loadedRelevance):window.SearchRelevance?.read('source'))}]:[])];
    stepsUI.hidden=!chain.length&&!addingStep;
    searchActions.hidden=!chain.length&&!addingStep;
    refine.disabled=addingStep||searchLoading||!searchSucceeded||!appliedQuery||!allDocuments.size||chain.length>=8;
    back.textContent=addingStep?'取消继续检索':'退回上一步';back.disabled=!addingStep&&!chain.length;
    if(!chain.length&&!addingStep)return;
    const head=document.createElement('div');head.className='source-search__head';
    const headTitle=document.createElement('span');headTitle.className='source-search__head-title';
    headTitle.textContent=addingStep?'正在追加条件：在上一步命中的全部正文中检索':'检索步骤';
    const progress=document.createElement('span');progress.className='source-search__progress';
    const bar=document.createElement('span');bar.className='source-search__bar';
    const pct=Math.min(100,chain.length/8*100)+'%';const barFill=document.createElement('i');barFill.setAttribute('style','width:'+pct);bar.append(barFill);
    const count=document.createElement('b');count.textContent=chain.length+' / 8 步';
    progress.append(bar,count);head.append(headTitle,progress);stepsUI.append(head);
    const trail=document.createElement('div');trail.className='source-search__chain';
    chain.forEach((step,index)=>{
      const node=document.createElement('div');node.className='source-search__step-node';
      const card=document.createElement('div');card.className='source-search__step'+(index===chain.length-1?' source-search__step--current':'');
      const num=document.createElement('span');num.className='source-search__num';num.textContent=index+1;
      const badge=document.createElement('span');badge.className='source-search__badge'+(rankedMode(step.retrieval_mode)?' source-search__badge--semantic':'');
      badge.textContent=modeLabel(step.retrieval_mode);
      const term=document.createElement('span');term.className='source-search__term';term.textContent=step.query;
      const remove=document.createElement('button');remove.type='button';remove.className='source-search__remove';remove.textContent='×';remove.setAttribute('aria-label','删除第 '+(index+1)+' 步：'+step.query);
      remove.onclick=()=>replaySteps(chain.filter((_,position)=>position!==index));
      card.append(num,badge,term,remove);node.append(card);
      if(index<chain.length-1){const arrow=document.createElement('span');arrow.className='source-search__arrow';arrow.setAttribute('aria-hidden','true');arrow.textContent='›';node.append(arrow);}
      trail.append(node);
    });
    stepsUI.append(trail);
    searchActions.replaceChildren(refine,back);
    stepsUI.append(searchActions);
    const hint=document.createElement('span');hint.className='source-search__hint subtle';hint.textContent=addingStep?'正在继续推进：最多8步。':'最多8步';
    stepsUI.append(hint);
  }
  // 渐进检索每次保留上一步已应用的词、模式和相关性设置。撤销任一步时，从剩余步骤重新构造查询后发给服务。
  // 每一步的命中依赖前面的候选范围，重算能避免删除中间步骤后还沿用它缩窄的候选。
  function replaySteps(chain){
    addingStep=false;const last=chain.at(-1);searchSteps=chain.slice(0,-1);appliedQuery=last?.query||'';
    if(last)window.SearchRelevance?.write('source',last);
    if(last)retrievalMode=last.retrieval_mode;searchMode.value=retrievalMode;searchInput.value=appliedQuery;return load();
  }
  refine.onclick=()=>{if(refine.disabled)return;addingStep=true;searchInput.value='';renderSearchSteps();searchInput.focus();};
  back.onclick=()=>{if(addingStep){addingStep=false;searchInput.value=appliedQuery;searchMode.value=retrievalMode;renderSearchSteps();return;}return replaySteps(searchSteps);};
  searchMode.addEventListener('change',()=>{
    if(composing){pendingModeChange=true;return;}
    if(addingStep&&!searchInput.value.trim()){syncSeg();return;}
    return applySearch();
  });
  document.addEventListener('sources:relevance-changed',()=>{if(!addingStep)return load();});
  searchInput.addEventListener('compositionstart',()=>{composing=true;});
  searchInput.addEventListener('compositionend',()=>{composing=false;if(pendingModeChange){pendingModeChange=false;if(addingStep&&!searchInput.value.trim())return;return applySearch();}});
  searchInput.addEventListener('keydown',event=>{
    if(event.key!=='Enter')return;
    event.preventDefault();if(!composing&&!event.isComposing&&event.keyCode!==229)applySearch();
  });
  searchForm.addEventListener('submit',event=>{event.preventDefault();if(!composing)applySearch();});
  // 按用户已确认的查询词发请求。追加筛选时把上一轮实际用过的模式和相关性写入步骤，让后端按顺序复现候选范围。
  function applySearch(){
    const term=searchInput.value.trim();
    if(addingStep){if(!term)return;searchSteps=[...searchSteps,{query:appliedQuery,retrieval_mode:loadedMode||retrievalMode,...(loadedRelevance?JSON.parse(loadedRelevance):window.SearchRelevance?.read('source'))}];addingStep=false;}
    if(!term&&searchSteps.length){searchInput.value=appliedQuery;searchMode.value=retrievalMode;renderSearchSteps();return;}
    retrievalMode=rankedMode(searchMode.value)?searchMode.value:'keyword';appliedQuery=term;searchInput.value=appliedQuery;return load();
  }
  function clearSearch(){retrievalMode=rankedMode(searchMode.value)?searchMode.value:'keyword';searchSteps=[];addingStep=false;boundedBySemantic=false;appliedQuery='';searchInput.value='';}
  function resetSearch(){clearSearch();retrievalMode='keyword';searchMode.value='keyword';pendingModeChange=false;}
  function clearAndLoad(){clearSearch();searchInput.focus();return load();}
  $('source-search-clear').onclick=clearAndLoad;
  const emptyClear=document.createElement('button');emptyClear.id='source-empty-clear-search';emptyClear.type='button';emptyClear.className='secondary';emptyClear.textContent='清空搜索';emptyClear.hidden=true;emptyClear.onclick=clearAndLoad;empty.append(emptyClear);
  let richContent=null,detailContent=null,readingControls=null,readingMode='rich',readingNote=null;
  const textReads=new Map();
  const pager=document.createElement('nav');pager.className='source-pager';pager.hidden=true;
  pager.setAttribute('aria-label','资料分页');
  pager.innerHTML='<button id="source-page-prev" type="button" class="secondary">‹ 上一页</button><span id="source-page-status" aria-live="polite"></span><button id="source-page-next" type="button" class="secondary">下一页 ›</button>';
  const previousPage=pager.querySelector('#source-page-prev'),nextPage=pager.querySelector('#source-page-next');
  const pageStatus=pager.querySelector('#source-page-status');
  previousPage.onclick=()=>{if(!previousPage.disabled)return load({targetPage:pageIndex-1});};
  nextPage.onclick=()=>{if(!nextPage.disabled)return load({targetPage:pageIndex+1});};
  function renderPager(){
    pager.hidden=!searchSucceeded;
    previousPage.disabled=searchLoading||pageIndex===0;
    nextPage.disabled=searchLoading||!nextCursor;
    if(pager.hidden){pageStatus.textContent='';return;}
    const pageCount=Math.ceil(total/pageSize);
    const position=!pageComplete?`第 ${pageIndex+1} 页`:pageCount?`第 ${pageIndex+1} / ${pageCount} 页`:'共 0 页';
    const rowCount=directoryRows.size;
    const partial=rowCount>0&&rowCount<pageSize?` · 本页 ${rowCount} 条`:'';
    pageStatus.textContent=`${position} · 每页 ${pageSize} 条${partial}`;
  }
  function resetPager(){
    clearTimeout(prefetchTimer);directoryPages.clear();
    pageIndex=0;pageCursors=[null];nextCursor=null;total=0;pageComplete=true;indexCatchingUp=false;renderPager();
  }
  // 相同检索条件下复用目录分页请求，切换项目或条件继续使用新的目录键。
  // 前台翻页和预取可以共用同一 Promise。缓存只留四个目录键，成功页短期复用，不完整的结果或读取失败会被移除。
  // 只有完整结果才可成为下一轮导航的复用依据，以便用户重试时重新向服务核对。
  function readDirectoryPage(key,fetchPage){
    const cached=directoryPages.get(key);
    if(cached&&cached.expires>Date.now())return cached.promise;
    const entry={promise:fetchPage(),expires:Infinity};
    directoryPages.delete(key);directoryPages.set(key,entry);
    if(directoryPages.size>4)directoryPages.delete(directoryPages.keys().next().value);
    const discard=()=>{if(directoryPages.get(key)===entry)directoryPages.delete(key);};
    entry.promise.then(result=>{
      if(result.complete===false)discard();
      else entry.expires=Date.now()+pageCacheMs;
    },discard);
    return entry.promise;
  }
  const visible=()=>!page.classList.contains('hidden');
  const canWrite=()=>Boolean(window.Auth?.isAdmin?.());
  const scopeStamp=()=>{try{return JSON.stringify([scope(),regulatoryConditions()]);}catch{return null;}};
  const drawer=window.WorkspaceDrawers.create({
    id:'source-detail-drawer',title,content:article,onClose:clearDetail,
  });

  function clearDetail(){
    clearReading();detailContent?.dispose();detailContent=null;readingControls=null;readingNote=null;
    detailSerial++;selected=null;activeTab='text';title.textContent='';meta.replaceChildren();body.textContent='';
    list.querySelectorAll('.source-item').forEach(button=>button.setAttribute('aria-current','false'));
  }
  function clearReading(){richContent?.dispose();richContent=null;body.classList.remove('source-rich-content','source-parsed-content');}
  function closeDetail(){drawer.close({restoreFocus:false});clearDetail();}
  function message(heading,detail){
    empty.querySelector('h3').textContent=heading;empty.querySelector('p').textContent=detail;
    emptyClear.hidden=!appliedQuery;empty.hidden=false;layout.classList.add('is-empty');list.replaceChildren();bulkChecks.clear();syncBulkSelection();
  }
  const FORMAT_LABELS={pdf:'PDF',docx:'Word',doc:'Word',md:'Markdown',markdown:'Markdown',txt:'纯文本',text:'纯文本',html:'HTML',htm:'HTML',image_pages:'多页图片'};
  function formatLabel(format){
    const key=String(format||'').toLowerCase();
    return Object.hasOwn(FORMAT_LABELS,key)?FORMAT_LABELS[key]:key.toUpperCase()||'资料正文';
  }
  const FILE_TYPES={
    pdf:'pdf',docx:'word',doc:'word',md:'markdown',markdown:'markdown',txt:'text',text:'text',
    html:'html',htm:'html',png:'image',jpg:'image',jpeg:'image',webp:'image',image_pages:'image',mp4:'video',webm:'video',
  };
  const FILE_ICONS={
    zip:'M4 8h16v12H4zM4 8l2-4h12l2 4M12 4v4M11 8v3h2v3h-2v3h2',
    markdown:'M3 17V7l4.5 5L12 7v10M18 7v10m-3-3 3 3 3-3',
    pdf:'M6 3h8l4 4v14H6zM14 3v4h4M9 12h6m-6 4h6',
    word:'M4 4h16v16H4zM7 8l2 8 3-5 3 5 2-8',
    text:'M4 5h16M4 10h11M4 15h16M4 20h11',
    html:'M3 4h18v16H3zM3 8h18m-12 3-3 3 3 3m6-6 3 3-3 3',
    image:'M3 5h18v14H3zM3 16l5-5 5 5 3-3 5 4M17 9h.01',
    video:'M3 5h18v14H3zM10 9l5 3-5 3z',
    doc:'M6 3h8l4 4v14H6zM14 3v4h4',
  };
  function documentFile(metadata){
    const format=String(metadata?.source_format||'').trim().toLowerCase();
    const filename=String(metadata?.source_file||'');
    const extension=filename.toLowerCase().match(/\.([a-z0-9]+)$/)?.[1];
    const originalArchive=String(metadata?.original_zip_name||'').trim();
    const archiveName=/\.zip$/i.test(originalArchive)?originalArchive:extension==='zip'?filename:'';
    if(archiveName||metadata?.package_single_document===true||format==='zip'||format.startsWith('zip-')){
      return {type:'zip',label:'ZIP',filename:archiveName,bodyName:extension==='zip'?'':filename};
    }
    const key=[extension,format].find(value=>Object.hasOwn(FILE_TYPES,value));
    return {type:key?FILE_TYPES[key]:'doc',label:formatLabel(format||extension),filename};
  }
  const sizeLabel=size=>typeof size!=='number'||!Number.isFinite(size)||size<0?'':size<1024?size+' B':size>=1048576?(size/1048576).toFixed(1)+' MB':(size/1024).toFixed(1)+' KB';
  const documentTitle=doc=>doc.metadata?.title||doc.metadata?.source_file||'资料 #'+String(doc.id).slice(0,8);
  function matchLocationButton(doc,project,accepts){
    const chunkVersionId=doc.match?.chunk_version_id,versionId=doc.metadata?.source_document_version_id;
    if(!chunkVersionId||!versionId||!window.SourceReader?.open)return null;
    const label=doc.metadata?.material_category==='regulatory'?'定位条款':'定位相关片段';
    const button=detailNode('button',label,'secondary source-match-locate');button.type='button';
    button.setAttribute('aria-haspopup','dialog');
    button.setAttribute('aria-label',label+' · '+documentTitle(doc));
    button.onclick=()=>{
      if(!accepts())return;
      window.WorkspaceDrawers.close({restoreFocus:false});
      return window.SourceReader.open({projectId:project,versionId,chunkVersionId,
        matchKind:doc.match.mode==='keyword'?'keyword':'semantic'});
    };
    return button;
  }
  function buildState(doc){
    const state=doc.metadata?.status;
    if(state==='failed')return {label:'知识构建失败',className:'failed',detail:'原文已安全保留，但实体、关系和片段没有写入知识图谱。可查看后台任务定位原因后重新提交。'};
    if(state==='processing')return {label:'等待 / 处理中',className:'processing',detail:'原文已保存，知识仍在构建中。'};
    if(state==='completed'||state==='ready'||state==='succeeded')return {label:'处理完成',className:'ready',detail:'处理任务已完成；检索与派生索引状态应分别核验。'};
    return {label:'状态待核验',className:'ready',detail:'已保存原文；未获得完整处理或索引就绪状态。'};
  }
  function platformLabel(doc){
    const platforms=doc.metadata?.applicability?.platforms;
    if(platforms?.mode==='all')return '全部平台';
    if(platforms?.mode==='specific'&&Array.isArray(platforms.values))return platforms.values.join('、');
    return '';
  }
  function scopeTags(doc){
    const applicability=doc.metadata?.applicability;
    const groups=[];
    for(const [dimension,label,all] of [['businesses','适用业务','全部业务'],['audiences','适用对象','全部对象']]){
      const scope=applicability?.[dimension];
      if(scope?.mode!=='all'&&scope?.mode!=='specific')continue;
      const values=scope.mode==='all'?[all]:scope.values;
      if(!Array.isArray(values)||!values.length)continue;
      const chips=values.map(value=>'<span class="source-scope-tag">'+esc(value)+'</span>').join('');
      groups.push('<span class="source-scope-group"><strong>'+label+'</strong>'+chips+'</span>');
    }
    return groups.length?'<span class="source-scope-tags">'+groups.join('')+'</span>':'';
  }
  function renderMeta(doc,state){
    const metadata=doc.metadata||{},parser=metadata.document_parser||'';
    const file=documentFile(metadata);
    const parserLabel=parser==='builtin-text'?'纯文本读取':['docling','semantica-docling'].includes(parser)?'文档转换解析':parser;
    const stats=[sizeLabel(metadata.source_size_bytes),parserLabel,metadata.page_count?metadata.page_count+' 页':''].filter(Boolean);
    const missing=file.type!=='zip'&&!metadata.source_file&&!metadata.source_format&&!stats.length;
    const effective=doc.valid_from||metadata.valid_from;
    const effectiveLabel=window.DisplayTime.format(effective,'');
    meta.innerHTML=`<section class="source-summary-box"><div class="source-meta__head">
      <span class="source-format source-format--big">${esc(file.label)}</span>
      <span class="source-state ${state.className}">${esc(state.label)}</span>
      ${effectiveLabel?`<span class="source-meta__stats">业务生效 ${esc(effectiveLabel)}</span>`:''}
    </div>
    <details class="source-technical"><summary>资料信息</summary><div class="source-technical__body">
      ${file.type==='zip'?`<p class="source-meta__file">原始压缩包 · ${esc(file.filename||'文件名未记录')}</p>`:
        file.filename?`<p class="source-meta__file">${esc(file.filename)}</p>`:''}
      ${file.bodyName?`<p class="source-meta__file">正文文件 · ${esc(file.bodyName)}</p>`:''}
      ${stats.length?`<p class="source-meta__stats">${esc(stats.join(' · '))}</p>`:''}
      ${missing?'<p class="source-meta__missing">未记录原始文件信息，可阅读已保存的正文。</p>':''}
      <p class="source-platform"><strong>适用平台</strong> <span>${esc(platformLabel(doc)||'未配置')}</span></p>
      <div class="source-meta__mapping"><h4>资料状态</h4><p>${esc(state.detail)}</p></div>
      ${window.DocumentTemporalUI?.render(doc)||''}
      <dl><dt>资料编号</dt><dd>${esc(doc.id)}</dd>${metadata.source_document_version_id?`<dt>原始文件版本编号</dt><dd>${esc(metadata.source_document_version_id)}</dd>`:''}${parser?`<dt>解析器</dt><dd>${esc(parser)}</dd>`:''}</dl>
    </div></details>${scopeTags(doc)}</section>`;
    const warnings=Array.isArray(metadata.warnings)?metadata.warnings:[];
    const paths=[...new Set(warnings.filter(w=>w?.code==='source_asset_missing'&&w.severity==='warning')
      .map(w=>w.path||w.message||'未记录图片路径'))];
    if(paths.length){
      const notice=detailNode('details',undefined,'source-asset-warning');
      const files=detailNode('ul');
      for(const path of paths)files.append(detailNode('li',path));
      notice.append(detailNode('summary',`已跳过 ${paths.length} 张缺失图片`),files);
      meta.append(notice);
    }
  }
  function updateCounts(){
    page.querySelector('.source-filter-bar')?.setAttribute('aria-label',boundedSearch()?'本次召回资料入库状态（最多100片段）':'资料入库状态');
    const counts=directoryCounts||{ready:0,processing:0,failed:0,all:allDocuments.size};
    if(!directoryCounts)for(const doc of allDocuments.values())counts[buildState(doc).className]++;
    for(const name of Object.keys(counts))$(name+'-count').textContent=counts[name];
  }
  // 检索进行中计数用“—”占位，而不是先归零：否则“全部 0”会让用户以为已经搜完且没有结果。
  function setCountsLoading(loading){
    const bar=page.querySelector('.source-filter-bar');
    if(bar){bar.setAttribute('aria-busy',String(loading));bar.classList.toggle('is-loading',loading);}
    if(loading)for(const name of ['ready','processing','failed','all']){const el=$(name+'-count');if(el)el.textContent='—';}
  }
  function createFilterUI(){
    const filterBar=document.createElement('div');filterBar.className='source-filter-bar';
    filterBar.setAttribute('aria-label','资料入库状态');
    filterBar.innerHTML=`
      <button type="button" class="source-filter-btn active" data-filter="all">全部 <span class="filter-count" id="all-count">0</span></button>
      <button type="button" class="source-filter-btn" data-filter="ready"><span class="filter-dot ready"></span>已入库 / 待核验 <span class="filter-count" id="ready-count">0</span></button>
      <button type="button" class="source-filter-btn" data-filter="processing"><span class="filter-dot processing"></span>入库中 <span class="filter-count" id="processing-count">0</span></button>
      <button type="button" class="source-filter-btn" data-filter="failed"><span class="filter-dot failed"></span>入库失败 <span class="filter-count" id="failed-count">0</span></button>`;
    const resultToolbar=document.createElement('div');resultToolbar.className='source-results-toolbar';
    const resultControls=detailNode('div',undefined,'source-result-controls');
    const filters=detailNode('div',undefined,'source-directory-filters');
    const resultInfo=document.createElement('div');resultInfo.className='source-result-info';
    const modeFilter=detailNode('label','处理方式');
    processingFilter.id='source-processing-mode';
    processingFilter.append(modeOption('','全部方式'),...Object.entries(processingModes).map(([value,label])=>modeOption(value,label)));
    processingFilter.onchange=()=>{processingMode=processingFilter.value;return load();};
    modeFilter.append(processingFilter);
    const typeFilter=detailNode('label','文件格式');
    fileTypeFilter.id='source-file-type';
    fileTypeFilter.append(...Object.entries(fileTypes).map(([value,label])=>modeOption(value,label)));
    fileTypeFilter.value=fileType;
    fileTypeFilter.onchange=()=>{fileType=fileTypeFilter.value;return load();};
    typeFilter.append(fileTypeFilter);
    filters.append(modeFilter,typeFilter);
    resultInfo.append(summary,pager);resultControls.append(filters,resultInfo);
    layout.before(resultToolbar);resultToolbar.append(filterBar,resultControls);
    page.querySelector('.source-actions-row').append(bulkToggle);
    layout.before(bulkToolbar);
    filterBar.querySelectorAll('.source-filter-btn').forEach(button=>{
      button.setAttribute('aria-pressed',String(button.dataset.filter===currentFilter));
      button.addEventListener('click',()=>{
        currentFilter=button.dataset.filter;
        syncFilterButtons();return load();
      });
    });
  }
  function syncFilterButtons(){
    page.querySelectorAll('.source-filter-btn').forEach(button=>{
      const active=button.dataset.filter===currentFilter;button.classList.toggle('active',active);button.setAttribute('aria-pressed',String(active));
    });
  }
  function modeOption(value,label){
    const option=detailNode('option',label);option.value=value;return option;
  }
  const activeProcessingTask=doc=>['queued','pending','running','retry_wait','interrupted'].includes(doc.processing_task?.status);
  function bulkBlockReason(doc,state){
    if(activeProcessingTask(doc)||state.className==='processing'&&!doc.processing_task)return '已有未结束的任务';
    return doc.metadata?.source_document_version_id?'':'缺少固定原件';
  }
  function renderBulkCheck(doc,reason){
    const title=documentTitle(doc);
    const label=detailNode('label',undefined,'source-batch-check');
    const check=detailNode('input');check.type='checkbox';
    check.setAttribute('aria-label','选择 '+title+(reason?' · '+reason:''));
    check.disabled=Boolean(reason);
    if(reason){
      bulkSelected.delete(doc.id);
    }else{
      check.checked=bulkSelected.has(doc.id);
      bulkChecks.set(doc.id,{check,title});
      check.onchange=()=>{
        if(check.checked)bulkSelected.set(doc.id,title);else bulkSelected.delete(doc.id);
        syncBulkSelection();
      };
    }
    label.append(check);
    return label;
  }
  function syncBulkSelection(){
    const onPage=[...bulkChecks.keys()].filter(id=>bulkSelected.has(id)).length;
    bulkToggle.textContent=bulkSelecting?'退出批量重处理':'批量重处理';
    bulkToggle.setAttribute('aria-expanded',String(bulkSelecting));
    bulkToggle.disabled=searchLoading||loadedHistorical||Boolean(bulkRequest)||(!bulkSelecting&&!directoryRows.size);
    bulkToggle.title=loadedHistorical?'请切换到当前资料版本后重新处理':'';
    bulkToolbar.hidden=!bulkSelecting;
    bulkAll.disabled=searchLoading||!bulkChecks.size;
    bulkAll.checked=bulkChecks.size>0&&onPage===bulkChecks.size;
    bulkAll.indeterminate=onPage>0&&onPage<bulkChecks.size;
    bulkAvailable.textContent=bulkChecks.size?'本页 '+bulkChecks.size+' 份可选':'本页暂无可选资料';
    bulkCount.textContent='已选 '+bulkSelected.size+' 份';
    bulkClear.hidden=!bulkSelected.size;
    bulkReview.disabled=searchLoading||!bulkSelected.size||Boolean(bulkRequest);
  }
  function resetBulkSelection(){
    bulkSelecting=false;bulkScope=null;bulkSelected.clear();bulkRequest=null;bulkRetry=null;
    bulkDrawer?.close({restoreFocus:false});
  }
  let ingestCapabilitiesRequest;
  function readIngestCapabilities(){
    if(!ingestCapabilitiesRequest){
      ingestCapabilitiesRequest=api('/api/ingest/capabilities',undefined,'GET',{timeoutMs:5000})
        .catch(()=>{ingestCapabilitiesRequest=null;return undefined;});
    }
    return ingestCapabilitiesRequest;
  }
  function discoveryContextControls(mode,prefix){
    const panel=detailNode('fieldset',undefined,'source-extraction-context');
    const select=detailNode('select'),budget=detailNode('input'),hint=detailNode('p',undefined,'source-extraction-hint');
    const choiceLabel=detailNode('label','抽取范围'),budgetLabel=detailNode('label','正文窗口上限');
    const error=detailNode('p',undefined,'source-extraction-error');error.setAttribute('role','alert');
    select.id=prefix+'-extraction-context';budget.id=prefix+'-window-tokens';
    hint.id=prefix+'-extraction-hint';error.id=prefix+'-extraction-error';
    select.setAttribute('aria-label','抽取范围');budget.setAttribute('aria-label','正文窗口上限');
    select.setAttribute('aria-describedby',hint.id);budget.setAttribute('aria-describedby',hint.id+' '+error.id);
    select.append(modeOption('chunks','按现有切片'),modeOption('adaptive','自适应长上下文'));
    select.value='chunks';budget.type='number';budget.step='1';budget.inputMode='numeric';
    choiceLabel.append(select);budgetLabel.append(budget);
    panel.append(detailNode('legend','抽取设置'),choiceLabel,budgetLabel,hint,error);
    let capabilities,pending,busy=false;
    function clearError(){error.textContent='';budget.removeAttribute('aria-invalid');}
    function render(){
      panel.hidden=mode.value!=='discovery';select.disabled=busy||!capabilities;
      const adaptive=Boolean(capabilities)&&select.value==='adaptive';
      budgetLabel.hidden=!adaptive;budget.disabled=busy||!adaptive;
      if(panel.hidden)return;
      if(pending){hint.textContent='正在检查服务支持的抽取方式…';return;}
      if(!capabilities){hint.textContent=capabilities===null?'当前服务版本只支持逐片抽取。':'暂时无法读取抽取设置，本次可使用现有切片。';return;}
      hint.textContent=adaptive
        ?'短文整篇抽取，长文分段抽取。留空时使用默认上限 '+capabilities.default_window_tokens.toLocaleString('zh-CN')+'。'+
          (capabilities.tokenCounting?'优先按模型的 Token 数计算，必要时按 UTF-8 字节估算。':'按 UTF-8 字节估算。')+
          '实际窗口还受模型输入容量限制。'
        :'沿用资料当前的切片粒度。两种方式都可从知识记录回查原文。';
    }
    function sync(){
      render();
      if(panel.hidden||capabilities!==undefined)return;
      if(pending)return pending;
      pending=readIngestCapabilities().then(data=>{
        capabilities=data?(data.discovery_context?{...data.discovery_context,tokenCounting:data.discovery_token_counting}:null):undefined;pending=null;
        if(capabilities){
          budget.min=String(capabilities.min_window_tokens);budget.max=String(capabilities.max_window_tokens);
          budget.placeholder=String(capabilities.default_window_tokens);
        }
        render();
      });
      render();return pending;
    }
    select.onchange=()=>{clearError();render();};budget.oninput=clearError;
    function values({useDefaultWindow=false}={}){
      if(mode.value==='discovery'&&pending)return null;
      if(mode.value!=='discovery'||!capabilities)return {};
      const settings={extraction_context:select.value};
      if(select.value!=='adaptive')return settings;
      if(!budget.value&&!budget.validity?.badInput){
        if(useDefaultWindow)settings.extraction_window_tokens=capabilities.default_window_tokens;
        return settings;
      }
      const value=Number(budget.value),minimum=capabilities.min_window_tokens,maximum=capabilities.max_window_tokens;
      if(!Number.isInteger(value)||value<minimum||value>maximum){
        budget.setAttribute('aria-invalid','true');error.textContent=`输入 ${minimum} 到 ${maximum} 之间的整数。`;
        budget.focus();return null;
      }
      settings.extraction_window_tokens=value;return settings;
    }
    render();
    return {panel,sync,values,setBusy(value){busy=value;render();},
      restore(settings){
        select.value=settings?.extraction_context||'chunks';
        budget.value=settings?.extraction_window_tokens??'';
        clearError();void sync();
      }};
  }
  function openBulkReview(){
    if(!canWrite()||!bulkSelected.size||bulkRequest||bulkScope!==directoryScope)return;
    const content=detailNode('div',undefined,'source-batch-confirm-content');
    const description=detailNode('p','已选 '+bulkSelected.size+' 份资料。重处理会沿用固定原件及原解析设置。');
    const label=detailNode('label','处理方式'),mode=detailNode('select');
    mode.append(...Object.entries(processingModes).map(([value,text])=>modeOption(value,text)));
    mode.value='discovery';label.append(mode);
    const note=detailNode('p',processingModeNotes[mode.value],'subtle');
    note.id='source-batch-mode-note';mode.setAttribute('aria-describedby',note.id);
    const extraction=discoveryContextControls(mode,'source-batch');
    mode.onchange=()=>{note.textContent=processingModeNotes[mode.value];return extraction.sync();};
    const concurrency=detailNode('select'),concurrencyLabel=detailNode('label','同时处理文件数');
    concurrency.id='source-batch-concurrency';
    concurrencyLabel.append(concurrency);concurrencyLabel.hidden=true;
    const concurrencyNote=detailNode('p','文件并发受服务上限约束。抽取还会使用所选模型的抽取并发上限。','subtle');
    concurrencyNote.id='source-batch-concurrency-note';concurrencyNote.hidden=true;
    concurrency.setAttribute('aria-describedby',concurrencyNote.id);
    const feedback=detailNode('p',undefined,'source-batch-feedback');feedback.setAttribute('role','status');
    const controls=detailNode('div',undefined,'source-batch-confirm-actions');
    const cancel=detailNode('button','取消','secondary'),submit=detailNode('button','创建处理批次');
    cancel.type=submit.type='button';submit.id='source-batch-submit';
    controls.append(cancel,submit);content.append(description,label,note,extraction.panel,concurrencyLabel,concurrencyNote,feedback,controls);
    if(!bulkDrawer)bulkDrawer=window.WorkspaceDrawers.create({id:'source-batch-confirm',title:'批量重处理'});
    bulkDrawer.body.replaceChildren(content);bulkDrawer.open({trigger:bulkReview});
    submit.disabled=true;
    const capabilityCheck=Promise.all([extraction.sync(),readIngestCapabilities()]).then(([,capabilities])=>{
      const maximum=Math.min(bulkSelected.size,capabilities?.server_concurrency_limit??0);
      if(!capabilities?.bulk_reprocessing_concurrency||maximum<2)return;
      concurrency.append(...capabilities.concurrency_choices.filter(value=>value==='auto'||value<=maximum)
        .map(value=>modeOption(String(value),value==='auto'?'自动（最多 '+maximum+' 份）':value+' 份')));
      concurrency.value='auto';
      concurrencyLabel.hidden=concurrencyNote.hidden=false;
    });
    mode.focus();
    cancel.onclick=()=>bulkDrawer.close();
    submit.onclick=async()=>{
      if(submit.disabled||!canWrite()||bulkRequest||!bulkDrawer.dialog.open||bulkScope!==directoryScope||!bulkSelected.size)return;
      const extractionOptions=extraction.values();if(!extractionOptions)return;
      const project=current,context=directoryScope,names=new Map(bulkSelected),category=materialCategory;
      const ids=[...names.keys()].sort(),extractionMode=mode.value;
      const concurrencyOptions=concurrency.value&&concurrency.value!=='auto'?{requested_concurrency:Number(concurrency.value)}:{};
      const fingerprint=JSON.stringify([project,extractionMode,ids,extractionOptions,concurrencyOptions]);
      if(bulkRetry?.fingerprint!==fingerprint)bulkRetry={
        fingerprint,key:window.crypto?.randomUUID?.()||Date.now().toString(36)+'-'+Math.random().toString(36).slice(2),
      };
      const operation={};bulkRequest=operation;
      mode.disabled=concurrency.disabled=submit.disabled=true;extraction.setBusy(true);feedback.textContent='正在创建处理批次…';syncBulkSelection();
      try{
        const result=await api('/api/projects/'+encodeURIComponent(project)+'/documents/reprocess',{
          document_ids:ids,extraction_mode:extractionMode,idempotency_key:bulkRetry.key,...extractionOptions,...concurrencyOptions,
        });
        if(bulkRequest!==operation||project!==current||directoryScope!==context||bulkScope!==context)return;
        const showBatch=()=>window.LibraryWorkspace?.openBatch?.({
          projectId:project,batchId:result.batch.id,trigger:bulkToggle,materialCategory:category,
        });
        const skipped=result.skipped||[];
        for(const id of ids)bulkSelected.delete(id);
        bulkSelecting=false;bulkScope=null;
        bulkRetry=null;
        load();
        if(!bulkDrawer.dialog.open)return;
        if(!skipped.length&&result.batch){
          bulkDrawer.close({restoreFocus:false});showBatch();return;
        }
        const results=detailNode('ul',undefined,'source-batch-skipped');
        for(const row of skipped)results.append(detailNode('li',(names.get(row.document_id)||row.document_id)+' · '+row.message));
        feedback.textContent='已提交 '+result.accepted_count+' 份，未提交 '+skipped.length+' 份。';
        controls.before(results);
        cancel.textContent='返回资料库';submit.hidden=!result.batch;
        if(result.batch){
          submit.textContent='查看处理批次';submit.disabled=false;
          submit.onclick=()=>{bulkDrawer.close({restoreFocus:false});showBatch();};
        }
      }catch(error){
        if(bulkRequest===operation&&bulkDrawer.dialog.open&&directoryScope===context&&bulkScope===context){
          feedback.textContent='创建失败：'+error.message;mode.disabled=concurrency.disabled=submit.disabled=false;extraction.setBusy(false);
        }
      }finally{
        if(bulkRequest===operation)bulkRequest=null;
        syncBulkSelection();
      }
    };
    return capabilityCheck.finally(()=>{if(submit.isConnected&&bulkDrawer.dialog.open&&!bulkRequest)submit.disabled=false;});
  }

  function renderDocumentList(documents){
    allDocuments.clear();directoryRows.clear();bulkChecks.clear();
    for(const doc of documents)allDocuments.set(doc.id,doc);
    const rows=document.createDocumentFragment();
    for(const [id,doc] of allDocuments){
      const state=buildState(doc);
      if(currentFilter!=='all'&&state.className!==currentFilter)continue;
      const {element,button}=renderDocumentRow(doc,state);
      directoryRows.set(id,button);
      rows.append(element);
    }
    list.replaceChildren(rows);updateCounts();syncBulkSelection();
    if(!allDocuments.size){
      if(appliedQuery){
        if(indexCatchingUp){message('索引正在同步','已同步范围内暂未命中。请在同步完成后点击“刷新”重试。');return;}
        if(!pageComplete){message('本次检索范围不完整','已检索范围内暂未命中，请点击“刷新”重试。');return;}
        if(boundedSearch())message('本次召回范围内无资料',`本次最多100片段召回范围内，当前条件和处理状态下没有可展示的资料。可调整条件、切换状态或清空搜索。`);
        else message('没有匹配的资料',`当前范围和处理状态下，搜索“${appliedQuery}”无结果。可调整关键词、切换状态或清空搜索。`);return;
      }
      if(currentFilter!=='all'&&directoryCounts?.all){message('当前筛选无结果','可切换其他处理状态查看资料。');return;}
      message('当前范围暂无原文',canWrite()?`可以切换项目、调整筛选条件，或点击“${$('upload-source').textContent}”上传资料。`:'可以切换项目或调整筛选条件查看已有资料。');return;
    }
    if(!directoryRows.size){
      const labels={ready:'处理完成或待核验',processing:'处理中',failed:'失败',all:'所有'};
      message('当前筛选无结果',`没有${labels[currentFilter]}的文档。`);return;
    }
    layout.classList.remove('is-empty');empty.hidden=true;
  }
  function renderDocumentRow(doc,state){
    const button=document.createElement('button'),id=doc.id;
    button.type='button';button.className='source-item';button.dataset.source=String(id);
    button.setAttribute('aria-haspopup','dialog');button.setAttribute('aria-controls','source-detail-drawer');
    button.setAttribute('aria-current',String(selected===id));
    button.addEventListener('click',()=>{
      if(directoryRows.get(id)===button)return openDocument(doc,button);
    });
    const file=documentFile(doc.metadata);
    const platform=platformLabel(doc);
    const title=documentTitle(doc),filename=file.filename&&file.filename!==title?file.filename:'';
    const task=doc.processing_task,taskDisplay=sourceTaskDisplay(doc,state);
    const mode=processingModes[doc.metadata?.extraction_mode];
    const savedMode=taskDisplay&&state.className==='ready'?['已入库',mode].filter(Boolean).join(' · '):mode;
    const bits=[file.label,doc.metadata?.source_size_bytes!=null?sizeLabel(doc.metadata.source_size_bytes):'',
      platform?'适用平台 '+platform:'',savedMode].filter(Boolean);
    const selectionMode=bulkSelecting&&canWrite(),blockReason=selectionMode?bulkBlockReason(doc,state):'';
    const taskDetails=[taskDisplay&&processingModes[task.extraction_mode],sourceProcessingStage(doc,state),
      taskDisplay&&task.status==='failed'&&task.public_error,blockReason].filter(Boolean);
    const shownState=taskDisplay||state;
    button.innerHTML=`<span class="source-item__icon source-item__icon--${file.type}" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" focusable="false"><path d="${FILE_ICONS[file.type]}"/></svg></span>
        <span class="source-item__main"><span class="source-item__name"><b>${esc(title)}</b>${filename?`<small>${esc(filename)}</small>`:''}</span>
        <span class="source-item__sub">${esc(bits.join(' · '))}</span>
        ${scopeTags(doc)}
        ${taskDetails.length?`<span class="source-item__task">${esc(taskDetails.join(' · '))}</span>`:''}</span>
        <span class="source-item__side"><span class="source-state ${shownState.className}">${esc(shownState.label)}</span></span>`;
    if(appliedQuery&&doc.match&&window.SourceMatchView){
      const snippet=document.createElement('span');snippet.className='source-item__match';window.SourceMatchView.render(snippet,doc.match);button.append(snippet);
      if(doc.match.mode==='keyword')for(const selector of ['.source-item__name b','.source-item__name small']){
        const field=button.querySelector(selector);if(!field)continue;
        const text=field.textContent;field.replaceChildren();window.SourceMatchView.appendText(field,text,doc.match.query,true);
      }
    }
    const project=loadedProject,stamp=loadedScope;
    const isVisibleRow=()=>directoryRows.get(id)===button&&loadedProject===project&&sameContext(project,stamp);
    const progress=doc.processing_task||state.className!=='ready'?
      progressButton(doc,project,isVisibleRow,doc.processing_task||doc.metadata):null;
    let clauses;
    const isRegulation=doc.metadata?.material_category==='regulatory';
    if(state.className==='ready'&&(isRegulation||window.Auth?.isAdmin?.())&&window.RegulatoryComparison?.openRegulation){
      const label=isRegulation?'条款与关联':'关联法规';
      clauses=detailNode('button',label,'secondary source-clause-link');
      clauses.type='button';clauses.setAttribute('aria-haspopup','dialog');
      clauses.setAttribute('aria-label',label+' · '+documentTitle(doc));
      clauses.onclick=()=>{if(isVisibleRow())return window.RegulatoryComparison.openRegulation(project,doc,clauses);};
    }
    const locate=appliedQuery?matchLocationButton(doc,project,isVisibleRow):null;
    const element=detailNode('div',undefined,'source-directory-row');
    if(selectionMode){element.classList.add('source-directory-selectable');element.append(renderBulkCheck(doc,blockReason));}
    element.append(button);
    if(progress||clauses||locate){
      const actions=detailNode('div',undefined,'source-directory-actions');
      if(progress){progress.classList.add('source-item-progress');actions.append(progress);}
      if(locate)actions.append(locate);
      if(clauses)actions.append(clauses);
      element.append(actions);
    }
    return {element,button};
  }
  function sourceTaskDisplay(doc,state){
    const task=doc.processing_task;
    if(!task)return null;
    const prefix=state.className==='ready'?'重处理':'处理';
    const states={pending:prefix+'排队中',queued:prefix+'排队中',running:prefix+'中',
      retry_wait:'等待自动重试',interrupted:prefix+'已中断',failed:prefix+'失败'};
    return states[task.status]?{label:states[task.status],className:['failed','interrupted'].includes(task.status)?'failed':'processing'}:null;
  }
  function sourceProcessingStage(doc,state){
    const task=doc.processing_task;
    const stage=task?.stage||(state.className==='processing'?doc.metadata?.active_stage:null);
    return detailStages[stage]||'';
  }
  function progressButton(doc,project,accepts,task=doc.processing_task||doc.metadata,existing=null){
    const batchId=task?.batch_id,itemId=task?.batch_item_id;
    const batchAvailable=batchId&&window.LibraryWorkspace?.openBatch;
    const jobId=task?.durable_task_id;
    if(!batchAvailable&&!(jobId&&window.IngestResults?.watch))return null;
    const button=existing||detailNode('button','查看进度','secondary');button.type='button';
    button.setAttribute('aria-label','查看进度 · '+documentTitle(doc));
    button.setAttribute('aria-haspopup','dialog');
    button.onclick=()=>{
      if(!accepts()||!button.isConnected)return;
      const trigger=button.classList.contains('source-item-progress')?button:directoryRows.get(doc.id);
      if(batchAvailable)window.LibraryWorkspace.openBatch({projectId:project,batchId,itemId,trigger,
        materialCategory:doc.metadata?.material_category||'platform_rule'});
      else{
        window.WorkspaceDrawers.close({restoreFocus:false});
        window.IngestResults.watch(jobId,documentTitle(doc),{projectId:project,mode:doc.metadata?.extraction_mode,focus:true,trigger});
      }
    };
    return button;
  }
  // 详情在单独抽屉中读取，列表与当前分页在打开和关闭时保持就绪。
  // 目录只载入资料摘要。用户打开抽屉时再按记录 ID 和当前双时态条件读正文，以减少第一次加载的成本。
  // 读操作可复用同一项目、范围和资料的在途请求。抽屉关闭、改选资料或切换范围后，回包失去当次展示资格。
  // 列表命中解释绑定摘要当时的版本。详情读到新版本时，清除旧匹配和定位信息，避免将旧片段位置指向新正文。
  async function openDocument(doc,trigger){
    if(!doc||loadedProject!==current||loadedScope!==scopeStamp())return;
    clearReading();detailContent?.dispose();detailContent=null;readingMode='rich';
    const project=current,stamp=scopeStamp(),request=++detailSerial,ticket=window.WorkspaceContext?.ticket(project,'sources');
    selected=doc.id;activeTab='text';drawer.open({trigger});
    const selectedRow=directoryRows.get(doc.id);
    list.querySelectorAll('.source-item').forEach(button=>button.setAttribute('aria-current',String(button===selectedRow)));
    title.textContent=documentTitle(doc);body.classList.remove('source-structured');body.textContent='正在读取原文…';meta.replaceChildren();
    const accepts=()=>request===detailSerial&&drawer.dialog.open&&selected===doc.id&&sameContext(project,stamp,ticket);
    try{
      const key=JSON.stringify([project,stamp,doc.id]);
      let read=textReads.get(key);
      if(!read){
        const query=['valid_at','known_at'].filter(name=>scope()[name]).map(name=>name+'='+encodeURIComponent(scope()[name])).join('&');
        read=api('/api/projects/'+encodeURIComponent(project)+'/records/'+encodeURIComponent(doc.id)+(query?'?'+query:''),undefined,'GET');
        textReads.set(key,read);read.finally(()=>{if(textReads.get(key)===read)textReads.delete(key);}).catch(()=>{});
      }
      const full=await read;if(!accepts())return;
      const changed=doc.version_id&&full.version_id&&doc.version_id!==full.version_id;
      doc={...doc,...full,metadata:{...doc.metadata,...full.metadata},...(changed?{match:null}:{})};
    }catch(error){if(accepts())body.textContent='原文读取失败：'+error.message;return;}
    title.textContent=documentTitle(doc);
    renderMeta(doc,buildState(doc));
    if(canWrite()&&!loadedHistorical&&doc.scope_correction_available===true&&doc.version){
      window.SourceScopeCorrection?.mount(meta,{
        document:doc,request:api,
        accepts:()=>drawer.dialog.open&&selected===doc.id&&sameContext(project,stamp,ticket),
        endpoint:'/api/projects/'+encodeURIComponent(project)+'/documents/'+encodeURIComponent(doc.id)+'/scope-correction',
        onSaved:()=>{
          status('资料范围已更正。');
          window.WorkspaceContext?.invalidateLookups();
          void load({keepDirectory:true});
        },
      });
    }
    if(doc.match&&window.SourceMatchView){
      const explanation=detailNode('section',undefined,'source-match-explanation');
      explanation.append(detailNode('h4','为什么找到这份资料'));window.SourceMatchView.render(explanation,doc.match,{detail:true});meta.prepend(explanation);
      const locate=matchLocationButton(doc,project,accepts);
      if(locate)explanation.append(locate);
    }
    renderDetailTabs(doc,project,stamp,ticket);
    await showText(doc,project,accepts);if(!accepts())return;body.scrollTop=0;
  }
  function sameContext(project,stamp,ticket){
    return project===current&&stamp===scopeStamp()&&(!ticket||window.WorkspaceContext.accepts(ticket,current,'sources'));
  }
  // 重新处理沿用可定位的原件并产生新处理任务。仅在有写入权限、无活跃处理任务且抽屉仍在当前范围时提交。
  // 沿用同一模式的幂等键，重试可核对已有任务回执。回包中的批次和批次项 ID 用来跳转进度详情。
  function renderReprocessing(host,actions,doc,project,stamp,ticket){
    if(!canWrite()||activeProcessingTask(doc))return;
    const panel=detailNode('section',undefined,'source-reprocess admin-only');
    panel.id='source-reprocess-form';panel.hidden=true;
    const toggle=detailNode('button','重新处理','secondary admin-only');toggle.type='button';
    toggle.setAttribute('aria-controls',panel.id);toggle.setAttribute('aria-expanded','false');
    toggle.onclick=()=>{panel.hidden=!panel.hidden;toggle.setAttribute('aria-expanded',String(!panel.hidden));};
    actions.append(toggle);host.append(panel);
    if(!doc.metadata?.source_document_version_id){
      panel.append(detailNode('p','此旧资料没有关联固定原始来源。请重新上传原文件，再选择处理方式；已有正文仍可阅读。'));return;
    }
    panel.append(detailNode('p','沿用固定原件并保留处理历史。补全 OCR 或转写后，可重新处理以更新切片和索引。'));
    const label=detailNode('label','处理方式'),select=detailNode('select');select.setAttribute('aria-label','重新处理方式');
    select.append(...Object.entries(processingModes).map(([value,text])=>modeOption(value,text)));
    select.value='documents';label.append(select);panel.append(label);
    const modeNote=detailNode('p',processingModeNotes[select.value]);modeNote.id='source-reprocess-mode-note';
    const extraction=discoveryContextControls(select,'source-reprocess');
    select.setAttribute('aria-describedby',modeNote.id);
    select.onchange=()=>{modeNote.textContent=processingModeNotes[select.value];return extraction.sync();};
    panel.append(modeNote,extraction.panel);
    const status=detailNode('p','','source-reprocess-status');status.setAttribute('role','status');
    const start=detailNode('button','创建处理任务','secondary');start.type='button';panel.append(start,status);
    let pending=false,submitted=false,requestSettings=null,key=null;
    const accepts=()=>panel.isConnected&&drawer.dialog.open&&selected===doc.id&&sameContext(project,stamp,ticket);
    start.onclick=async()=>{
      if(pending||submitted||!canWrite()||!accepts())return;
      const mode=select.value;
      const extractionOptions=extraction.values();if(!extractionOptions)return;
      const fingerprint=JSON.stringify([mode,extractionOptions]);
      if(fingerprint!==requestSettings){requestSettings=fingerprint;key=window.crypto?.randomUUID?.()||Date.now().toString(36)+'-'+Math.random().toString(36).slice(2);}
      pending=true;start.disabled=true;select.disabled=true;extraction.setBusy(true);status.textContent='正在创建处理任务…';
      try{
        const result=await api('/api/projects/'+encodeURIComponent(project)+'/documents/'+encodeURIComponent(doc.id)+'/reprocess',
          {extraction_mode:mode,idempotency_key:key,...extractionOptions});
        if(!accepts())return;
        submitted=true;status.textContent='已创建处理任务。';
        const task={batch_id:result.batch?.id,batch_item_id:result.item?.id};
        const view=progressButton(doc,project,accepts,task);
        if(view){view.textContent='查看处理任务';panel.append(view);}
      }catch(error){if(accepts())status.textContent='创建失败：'+error.message;}
      finally{pending=false;if(accepts()){start.disabled=submitted;select.disabled=submitted;extraction.setBusy(submitted);}}
    };
  }
  function renderReadingControls(doc,project,stamp,ticket){
    const version=doc.metadata?.source_document_version_id;
    const toolbar=detailNode('section',undefined,'source-reading-toolbar');
    readingNote=detailNode('p','','source-reading-note');readingNote.setAttribute('role','status');
    readingControls=detailNode('div',undefined,'source-reading-controls');readingControls.setAttribute('aria-label','原文显示方式');
    toolbar.append(readingControls,readingNote);
    if(!version)return toolbar;
    const accepts=()=>drawer.dialog.open&&selected===doc.id&&sameContext(project,stamp,ticket);
    const modes=[['rich',window.SourceContent?.isVideoSource?.(doc.metadata)?'视频':'图文'],['plain','纯文本']];
    if(window.SourceReader?.renderParsed)modes.push(['parsed','解析']);
    if(window.SourceContent)for(const [mode,label] of modes){
      const button=detailNode('button',label,'secondary');button.type='button';button.dataset.readingMode=mode;button.setAttribute('aria-pressed',String(mode===readingMode));
      button.onclick=()=>{if(!accepts()||activeTab!=='text')return;readingMode=mode;const request=++detailSerial;
        return showText(doc,project,()=>accepts()&&request===detailSerial&&activeTab==='text');};readingControls.append(button);
    }
    const actions=detailNode('div',undefined,'source-reading-actions');
    if(window.SourceContent){
      detailContent=window.SourceContent.createSession({host:toolbar,projectId:project,versionId:version,isCurrent:()=>accepts()&&activeTab==='text'});
      for(const option of window.SourceContent.downloadOptions(doc.metadata))actions.append(detailContent.downloadLink(option));
    }
    toolbar.append(actions);return toolbar;
  }
  // 原文阅读会绑定资料的固定来源版本。选择解析视图时交给阅读器加载切片，需要核对某处文字时可切回图文并保留定位。
  // 每次切换阅读模式释放上次会话。文档只有历史正文或原件加载失败时，仍可展示已保存的文字。
  async function showText(doc,project,accepts,media=null){
    clearReading();body.classList.remove('source-structured');
    readingControls?.querySelectorAll('button').forEach(button=>button.setAttribute('aria-pressed',String(button.dataset.readingMode===readingMode)));
    const plain=()=>{body.textContent=doc.text||'旧项目未保存完整原文；可查片段与原始导入记录。';};
    const version=doc.metadata?.source_document_version_id;
    if(readingMode==='plain'||!version||!window.SourceContent){plain();readingNote.textContent=!version?'旧资料仅保留已保存正文，未关联固定来源版本':readingMode==='plain'?'':'图文阅读暂不可用，当前显示已保存正文。';return;}
    const parsed=readingMode==='parsed';
    body.classList.toggle('source-parsed-content',parsed);
    body.textContent=parsed?'正在读取解析结果…':'正在读取图文原文…';readingNote.textContent='';
    const content=window.SourceContent.createSession({host:body,projectId:project,versionId:version,isCurrent:()=>accepts()&&activeTab==='text'});richContent=content;
    try{
      if(parsed){
        await window.SourceReader.renderParsed({host:body,projectId:project,versionId:version,view:content,
          onLocate(location,source){
            if(!content.active())return;
            readingMode='rich';
            return showText(doc,project,accepts,{location,source});
          },
          onRefresh:()=>content.active()?showText(doc,project,accepts):undefined});
        return;
      }
      if(media&&window.SourceContent.isPdfSource(media.source)){
        const {source,location}=media;
        await content.renderPdf(source,window.SourceReader.pdfPage(source,location),location);
        return;
      }
      await content.render();
      const importedTranscript=['provided_asr_json','provided_asr_txt'].includes(doc.metadata?.transcript_origin);
      window.SourceReader?.addVideoTranscript?.({host:body,projectId:project,versionId:version,
        doc:media?.source||doc.metadata,view:content,location:media?.location,
        transcriptText:importedTranscript?(doc.text||''):undefined});
      if(media&&content.active()){
        const {location}=media;
        const positioned=Number.isFinite(location.start_ms)?content.seekVideo(location.asset_id,location.start_ms):
          content.focusRegion(location.asset_id,location.boxes);
        if(!positioned){
          window.WorkspaceDrawers.close({restoreFocus:false});
          await window.SourceReader.open({projectId:project,versionId:version,location});
        }
      }
    }catch(error){
      if(error.name==='AbortError'||!content.active())return;
      clearReading();
      if(parsed){body.textContent='解析结果读取失败：'+error.message;return;}
      plain();readingNote.textContent='图文原文暂不可用，当前显示已保存正文。可重试图文阅读或下载原文件。';
    }
  }
  function renderDetailTabs(doc,project,stamp,ticket){
    const tabs=document.createElement('div');tabs.className='source-detail-tabs';tabs.setAttribute('aria-label','资料详情');
    meta.append(tabs);
    const readingToolbar=renderReadingControls(doc,project,stamp,ticket);
    const runTools=detailNode('section',undefined,'source-run-tools');runTools.hidden=true;
    const runActions=detailNode('div',undefined,'source-run-actions');runTools.append(runActions);
    const currentDocument=()=>drawer.dialog.open&&selected===doc.id&&sameContext(project,stamp,ticket);
    if(doc.version_id&&doc.metadata?.extraction_mode!=='documents'&&window.openDocumentDuplicateReview){
      const duplicate=detailNode('button','查找重复实体','secondary');duplicate.type='button';
      duplicate.title='核对这份资料提取的实体，可切换到与项目其他实体比对';
      duplicate.setAttribute('aria-haspopup','dialog');duplicate.setAttribute('aria-controls','ledger-governance-drawer');
      duplicate.onclick=()=>{
        if(currentDocument())window.openDocumentDuplicateReview({projectId:project,id:doc.id,version_id:doc.version_id,title:documentTitle(doc)});
      };
      meta.querySelector('.source-meta__head').append(duplicate);
    }
    const progress=progressButton(doc,project,currentDocument);
    if(progress)runActions.append(progress);
    renderReprocessing(runTools,runActions,doc,project,stamp,ticket);
    meta.append(readingToolbar,runTools);
    const views=[['text','原文'],['assertions','抽取结果'],['runs','处理记录'],['history','修订记录']];
    if(window.RegulatoryComparison)views.splice(1,0,['regulatory',doc.metadata?.material_category==='regulatory'?'条款与关联':'关联法规']);
    const regulatoryReads=new Map();
    let regulatoryLoad=null;
    for(const [name,label] of views){
      const button=document.createElement('button');button.type='button';button.className='secondary';button.textContent=label;button.setAttribute('aria-pressed',String(name==='text'));
      button.onclick=async()=>{
        if(name==='regulatory'&&(!currentDocument()||(activeTab===name&&regulatoryLoad)))return;
        const request=++detailSerial,id=doc.id,stamp=scopeStamp(),ticket=window.WorkspaceContext?.ticket(project,'sources');activeTab=name;
        clearReading();readingToolbar.hidden=name!=='text';runTools.hidden=name!=='runs'||!runActions.children.length;
        tabs.querySelectorAll('button').forEach(item=>item.setAttribute('aria-pressed',String(item===button)));
        body.classList.toggle('source-structured',name!=='text');
        const accepts=()=>request===detailSerial&&drawer.dialog.open&&selected===id&&activeTab===name&&button.isConnected&&sameContext(project,stamp,ticket);
        if(name==='text')return showText(doc,project,accepts);
        if(name==='regulatory'){
          const load={reads:regulatoryReads};
          regulatoryLoad=load;
          try{
            await window.RegulatoryComparison.renderDocument(body,{doc,project,accepts,initialReads:load.reads});
          }finally{
            if(regulatoryLoad===load)regulatoryLoad=null;
          }
          return;
        }
        body.textContent='正在读取…';
        const suffix=name==='assertions'?'/assertions?document_id='+encodeURIComponent(id):name==='runs'?'/ingest-runs?document_id='+encodeURIComponent(id):'/records/'+encodeURIComponent(id)+'/history';
        try{
          // A run describes ingestion; later review/publication updates source assertions.
          const confirmation=name==='runs'?api('/api/projects/'+encodeURIComponent(project)+'/assertions?document_id='+encodeURIComponent(id)+'&status=accepted',undefined,'GET').catch(()=>null):null;
          const result=await api('/api/projects/'+encodeURIComponent(project)+suffix,undefined,'GET');
          if(!accepts())return;
          if(name==='assertions')renderAssertions(result.assertions||[],project,doc);
          else if(name==='runs'){
            const status=renderRuns(result.runs||result.items||[],doc,project,result.processing_task),facts=await confirmation;
            if(!accepts())return;
            if(!Array.isArray(facts?.assertions))status.textContent='该资料事实入图状态暂未核验，请到「抽取结果」重试查看。';
            else{
              const confirmed=new Set(facts.assertions.filter(row=>row.document_id===id&&row.status==='accepted'&&['entity','relation','attribute'].includes(row.kind)&&row.canonical_record_id).map(row=>row.canonical_record_id));
              status.textContent=confirmed.size?'该资料已确认入图事实：'+confirmed.size+' 条（按当前来源断言核验）。不代表全部候选已入图或派生索引已同步。':'该资料尚无已确认入图事实。本体版本发布与资料事实入图需分别核验。';
            }
          }
          else renderHistory(result.versions||[]);
        }catch(error){if(accepts())body.textContent='读取失败：'+error.message;}
      };tabs.append(button);
    }
  }
  function renderCandidateAction(rows,doc,project){
    if(doc&&canWrite()&&rows.some(row=>row.status==='pending')){
      const modeling=document.createElement('button');modeling.type='button';modeling.className='secondary admin-only';modeling.textContent='完善本体结构';
      modeling.title='核对此资料的候选和来源，预览后明确加入哪份工作草案；仅复用正式术语时确认事实写入。';
      modeling.onclick=async()=>{
        if(!canWrite()||project!==current||selected!==doc.id||activeTab!=='assertions'||!drawer.dialog.open||!modeling.isConnected)return;
        window.WorkspaceDrawers.close({restoreFocus:false});window.KnowledgeTabs.open('ontology-model');
        try{
          if(!window.OntologyIntake)throw Error('结构候选模块尚未就绪，请刷新页面。');
          await window.OntologyIntake.open({projectId:project,documentId:doc.id,documentTitle:documentTitle(doc),trigger:modeling});
        }catch(error){window.OntologyModel?.status(error.message,true);}
      };body.append(modeling);
    }
  }
  const detailNode=(tag,text,css='')=>{const element=document.createElement(tag);if(text!==undefined)element.textContent=text;if(css)element.className=css;return element;};
  const detailStates={queued:'等待处理',pending:'等待处理',retry_wait:'等待重试',running:'处理中',processing:'处理中',completed:'处理结束',ready:'处理完成',failed:'处理失败',interrupted:'已中断',cancelled:'已取消'};
  const detailStages={document:'保存原文',parse:'文档解析',parsing:'文档解析',ocr:'图片文字识别',asr:'视频语音转写',chunking:'生成切片',reusing_chunks:'复用已解析切片',keyword:'关键词索引',semantic:'语义索引',extraction:'知识抽取',extracting:'知识抽取',discovery:'开放发现',merging:'知识融合',validating:'知识校验',committing:'保存结果',completed:'流程结束',failed:'处理失败'};
  const readinessLabels={document_ready:'原文',keyword_ready:'关键词检索',semantic_ready:'语义检索',candidate_ready:'候选生成',graph_ready:'当次入图'};
  const displayTime=value=>window.DisplayTime.format(value,'时间未记录');
  function rawData(value,label){
    const details=detailNode('details',undefined,'source-raw-data');details.open=false;
    details.append(detailNode('summary',label+'（原始 JSON）'));let loaded=false;
    details.addEventListener('toggle',()=>{if(details.open&&!loaded){details.append(detailNode('pre',JSON.stringify(value,null,2)));loaded=true;}});
    return details;
  }
  function activityHeading(item,label,state){
    const heading=detailNode('div',undefined,'source-activity-heading');heading.append(detailNode('h4',label));
    if(state){const badge=detailNode('span',detailStates[state]||state,'source-activity-state');badge.dataset.status=state;heading.append(badge);}
    item.append(heading);
  }
  function renderRuns(rows,doc,project,currentTask){
    const stamp=scopeStamp(),ticket=window.WorkspaceContext?.ticket(project,'sources');
    body.replaceChildren(detailNode('p','这里只显示当前处理状态和当次成功产物。','source-detail-intro'));
    const status=detailNode('p','正在核验该资料已确认入图的事实…','source-detail-intro source-graph-status');status.setAttribute('aria-live','polite');body.append(status);
    const latest=Array.isArray(rows)?rows.at(-1):null;
    const metadata=doc.metadata||{},task=currentTask||doc.processing_task;
    let run=latest;
    const taskTime=task?.updated_at||task?.created_at;
    if(task?.status&&task.status!=='succeeded'&&(!taskTime||!latest?.created_at||Date.parse(taskTime)>=Date.parse(latest.created_at))){
      run={status:task.status,active_stage:task.stage,created_at:task.updated_at||task.created_at,
        failure:task.public_error};
    }else if(['processing','failed'].includes(metadata.status)&&(!run||metadata.run_id!==run.id)){
      run={status:metadata.status,active_stage:metadata.active_stage,created_at:doc.recorded_at,
        failure:metadata.public_error};
    }
    if(!run){body.append(detailNode('p','暂无独立处理记录。结构化导入的正文或旧资料可能没有解析运行记录。','source-detail-empty'));return status;}
    const succeeded=run.status==='completed'||run.status==='ready';
    const item=detailNode('article',undefined,'source-activity source-processing-run');if(run.id)item.dataset.runId=run.id;
    activityHeading(item,'处理记录 · '+displayTime(run.created_at),run.status);
    const facts=[run.active_stage?'阶段：'+(detailStages[run.active_stage]||run.active_stage):'阶段未记录'];
    item.append(detailNode('p',facts.filter(Boolean).join(' · '),'source-activity-meta'));
    const metrics=detailNode('dl',undefined,'source-run-metrics');
    for(const [key,label] of Object.entries(succeeded?{chunks_total:'切片总数',records_accepted:'当次写入记录',assertions_pending:'当次待审核计数'}:{})){
      if(run.counts?.[key]==null)continue;const cell=detailNode('div');cell.append(detailNode('dt',label),detailNode('dd',run.counts[key]));metrics.append(cell);
    }
    if(metrics.children.length)item.append(metrics);
    const readiness=detailNode('div',undefined,'source-readiness');readiness.setAttribute('aria-label','当次处理结果');
    for(const [key,label] of Object.entries(readinessLabels)){
      if(!succeeded||typeof run.readiness?.[key]!=='boolean')continue;
      const value=key==='graph_ready'?(run.readiness[key]?'已完成':'未直接入图'):(run.readiness[key]?'就绪':'尚未就绪');
      const chip=detailNode('span',label+'：'+value);chip.dataset.ready=String(run.readiness[key]);readiness.append(chip);
    }
    if(readiness.children.length)item.append(readiness);
    if(run.failure){const failure=typeof run.failure==='string'?run.failure:run.failure.message||'本次处理未成功，详见原始数据。';item.append(detailNode('p',failure,'source-activity-error'));}
    // Pending assertions count formal review candidates only. Current document
    // metadata can describe this run only when its saved run identity matches.
    const mode=doc.metadata?.run_id===run.id?doc.metadata?.extraction_mode:null;
    const formalPending=run.counts?.assertions_pending>0;
    const formal=formalPending||run.readiness?.graph_ready===true||mode==='ontology';
    const discovery=!formal&&run.readiness?.candidate_ready===true
      &&(mode==='discovery'||run.readiness?.graph_ready===false);
    if(succeeded&&canWrite()&&run.id&&(formalPending||discovery)){
      const review=detailNode('button',formalPending?'查看项目待审核事实':'核对本次处理的候选','secondary admin-only');review.type='button';
      if(formalPending)item.append(detailNode('p','显示当前项目全部待审核事实，不按本次处理筛选','subtle'));
      review.onclick=async()=>{
        if(!canWrite()||!sameContext(project,stamp,ticket)||selected!==doc.id||!drawer.dialog.open)return;
        try{
          if(formalPending){
            if(!window.KnowledgeNavigation)throw Error('知识审核导航尚未就绪，请刷新页面。');
            window.WorkspaceDrawers.close({restoreFocus:false});
            await window.KnowledgeNavigation.open('reviews',{projectId:project});return;
          }
          if(!window.OntologyIntake)throw Error('候选核对模块尚未就绪，请刷新页面。');
          window.WorkspaceDrawers.close({restoreFocus:false});window.KnowledgeTabs.open('ontology-model');
          await window.OntologyIntake.open({projectId:project,documentId:doc.id,documentTitle:documentTitle(doc),runId:run.id,trigger:review});
        }catch(error){window.OntologyModel?.status(error.message,true);}
      };item.append(review);
    }
    if(run.id)item.append(rawData(run,'查看本次处理数据'));
    body.append(item);
    return status;
  }
  function sameValue(left,right){
    if(left===right)return true;
    if(!left||!right||typeof left!=='object'||typeof right!=='object'||Array.isArray(left)!==Array.isArray(right))return false;
    const keys=Object.keys(left);return keys.length===Object.keys(right).length&&keys.every(key=>Object.prototype.hasOwnProperty.call(right,key)&&sameValue(left[key],right[key]));
  }
  const shortValue=value=>value==null?'未设置':Array.isArray(value)?value.length+' 项':typeof value==='object'?'已更新':String(value).slice(0,80);
  const processingFields=new Set([
    'status','active_stage','run_id','batch_id','batch_item_id','document_generation','reprocessing',
    'uploaded_at','indexed_at','extracted_at','failed_at','error_type','validation_error_count','validation_errors',
    'readiness','llm','extraction_mode','ocr_mode','review_candidates','discovery_candidates','warnings',
    'document_parser','parser_version','page_count','page_summaries','table_count','table_summaries'
  ]);
  function revisionChanges(row,previous){
    const text=String(row.text??''),before=String(previous?.text??'');
    if(!previous)return ['首次保存资料 · 正文 '+text.length+' 字'];
    const changes=text===before?[]:['正文已变化：'+before.length+' 字 → '+text.length+' 字'];
    const labels={title:'标题',published_at:'发布时间',revised_at:'原文修订时间',applicability:'适用范围',source_file:'文件名',source_format:'文件格式',source_size_bytes:'文件大小',valid_from:'生效时间',valid_until:'失效时间'};
    const timeFields=new Set(['published_at','revised_at','valid_from','valid_until']);
    const changeValue=(key,value)=>timeFields.has(key)?window.DisplayTime.format(value,'未设置'):shortValue(value);
    const metadata=row.metadata||{},oldMetadata=previous.metadata||{};
    for(const key of new Set([...Object.keys(oldMetadata),...Object.keys(metadata)])){
      if(processingFields.has(key)||sameValue(metadata[key],oldMetadata[key]))continue;
      const label=labels[key]||key;
      if(key==='source_document_version_id')changes.push('原始文件版本已更新');
      else if(typeof metadata[key]==='object'&&metadata[key]!==null||typeof oldMetadata[key]==='object'&&oldMetadata[key]!==null)changes.push(label+'已更新');
      else changes.push(label+'：'+changeValue(key,oldMetadata[key])+' → '+changeValue(key,metadata[key]));
    }
    for(const key of ['valid_from','valid_until','type','kind'])if(!sameValue(row[key],previous[key]))changes.push((labels[key]||key)+'：'+changeValue(key,previous[key])+' → '+changeValue(key,row[key]));
    return changes;
  }
  function renderHistory(rows){
    body.replaceChildren(detailNode('p','这里显示已保存的正文和资料字段变更。','source-detail-intro'));
    const revisions=[];
    for(const row of Array.isArray(rows)?rows:[]){
      const status=row.metadata?.status;
      if(status&&status!=='ready'&&status!=='completed')continue;
      const changes=revisionChanges(row,revisions.at(-1)?.row);
      if(changes.length)revisions.push({row,changes});
    }
    if(!revisions.length){body.append(detailNode('p','没有可用的修订记录。','source-detail-empty'));return;}
    for(let index=revisions.length-1;index>=0;index--){
      const {row,changes}=revisions[index],item=detailNode('article',undefined,'source-activity source-revision');item.dataset.versionId=row.version_id||row.id;
      activityHeading(item,'修订 '+(index+1)+(index===revisions.length-1?' · 最新修订':''));
      item.append(detailNode('p','保存于 '+displayTime(row.recorded_at),'source-activity-meta'));
      const list=detailNode('ul',undefined,'source-change-list');
      for(const change of changes.slice(0,8))list.append(detailNode('li',change));
      if(changes.length>8)list.append(detailNode('li','另有 '+(changes.length-8)+' 项字段变化，可展开本版原始数据核对。'));
      item.append(list,rawData(row,'查看本版完整快照'));body.append(item);
    }
  }
  function distinctSourceEvidence(rows){
    const occurrences=new Map();
    return rows.filter(row=>{
      if(row.status!=='accepted'||!row.document_id||!row.document_version_id||!row.canonical_record_id
        ||!Number.isInteger(row.start_char)||!Number.isInteger(row.end_char)
        ||row.start_char>=row.end_char||!row.quote)return true;
      const key=JSON.stringify([row.document_id,row.document_version_id,row.source_hash,row.kind,
        row.canonical_record_id,row.start_char,row.end_char,row.quote]);
      const fact={...row.payload};
      for(const field of ['id','chunk_id','created_at','confidence'])delete fact[field];
      if(fact.metadata&&typeof fact.metadata==='object'&&!Array.isArray(fact.metadata)){
        fact.metadata={...fact.metadata};
        delete fact.metadata.chunk_id;
      }
      const seen=occurrences.get(key)||[];
      if(seen.some(prior=>sameValue(prior,fact)))return false;
      seen.push(fact);occurrences.set(key,seen);
      return true;
    });
  }
  function renderAssertions(rows,project,doc){
    const sourceScope=JSON.parse(JSON.stringify(window.WorkspaceContext?.read(project,'sources')||scope()));
    body.replaceChildren();
    if(!rows.length){body.textContent=doc?.metadata?.extraction_mode==='documents'?
      '当前仅用于文档检索，暂无抽取结果。':'此资料暂无抽取结果。';return;}
    if(doc)renderCandidateAction(rows,doc,project);
    for(const row of distinctSourceEvidence(rows)){
      const item=document.createElement('div');item.className='source-record-row';const payload=row.payload||{};
      const label=document.createElement('strong');
      const kinds={entity:'实体',relation:'关系',attribute:'属性'},states={pending:'待核对',accepted:'已确认',rejected:'已拒绝'};
      label.textContent=(kinds[row.kind]||row.kind||'断言')+' · '+(states[row.status]||row.status||'待核验');
      const text=document.createElement('p');text.textContent=payload.text||payload.name||[payload.subject,payload.predicate,payload.object??payload.value].filter(Boolean).join(' → ')||JSON.stringify(payload);
      item.append(label,text);
      if(row.quote){
        const quote=document.createElement('blockquote');quote.className='subtle';quote.textContent=row.quote;item.append(quote);
      }
      const version=doc?.metadata?.source_document_version_id;
      if(row.id&&row.chunk_id&&version&&window.SourceReader){
        const locate=document.createElement('button');locate.type='button';locate.className='secondary';locate.textContent='定位原文';
        locate.onclick=()=>{
          if(project!==current||selected!==doc.id||activeTab!=='assertions'||!locate.isConnected)return;
          window.WorkspaceDrawers.close({restoreFocus:false});
          return window.SourceReader.open({projectId:project,versionId:version,assertionId:row.id,focusText:row.quote});
        };
        item.append(locate);
      }
      if(row.canonical_record_id){
        const open=document.createElement('button');open.type='button';open.className='secondary';open.textContent='查看正式知识';
        open.onclick=async()=>{window.WorkspaceDrawers.close({restoreFocus:false});window.KnowledgeTabs.open('records');await window.openKnowledgeRecord?.({id:row.canonical_record_id,projectId:project,scope:sourceScope});};item.append(open);
      }
      body.append(item);
    }
  }
  // 游标只在目录请求的项目、范围、筛选和检索条件一致时用于继续翻页。
  // 切换查询从第一页重新读取，清空旧游标和详情选择。翻页失败会保留当前页。回包必须与最新序号和请求条件一致。
  // 只有无关键词、页完整且有下一页时才预取，避免在检索切换时为即将丢弃的搜索批次再请求一页。
  function load({targetPage,reuse=false,keepDirectory=false,processingRefresh=false}={}){
    const project=current,ticket=window.WorkspaceContext?.ticket(project,'sources');
    if(!project){searchSucceeded=false;searchLoading=false;renderSearchSteps();refresh.disabled=false;summary.textContent='尚未选择项目';message('选择项目后自动展示原文','请在左侧选择已有项目。');return false;}
    let filter,conditions,stamp,relevance,relevanceStamp;
    try{filter=scope();conditions=regulatoryConditions();stamp=JSON.stringify([filter,conditions]);relevance=window.SearchRelevance?.read('source')||{};relevanceStamp=JSON.stringify(relevance);}catch(error){searchSucceeded=false;searchLoading=false;renderSearchSteps();refresh.disabled=false;message('筛选条件不正确',error.message);return false;}
    const paging=targetPage!==undefined;
    const cursor=paging?(targetPage>pageIndex?nextCursor:pageCursors[targetPage]):null;
    const state=currentFilter,term=appliedQuery,mode=retrievalMode,chain=stepsStamp();
    const material=materialCategory,extraction=processingMode,type=fileType;
    const criteria=JSON.stringify([project,stamp,state,term,mode,chain,relevanceStamp,material,extraction,type]);
    if(bulkSelecting&&bulkScope!==criteria)resetBulkSelection();
    const pageKey=after=>JSON.stringify([criteria,after]);
    const key=pageKey(cursor);
    if(!keepDirectory&&inFlight?.key===key&&inFlight.serial===serial)return inFlight.promise;
    if(reuse&&pageComplete&&Date.now()-loadedAt<pageCacheMs&&directoryScope===criteria&&loadedProject===project)return Promise.resolve(true);
    const request=++serial,accepts=()=>request===serial&&sameContext(project,stamp,ticket)&&currentFilter===state&&appliedQuery===term&&retrievalMode===mode&&stepsStamp()===chain&&materialCategory===material&&processingMode===extraction&&fileType===type&&JSON.stringify(window.SearchRelevance?.read('source')||{})===relevanceStamp;
    clearTimeout(prefetchTimer);
    searchLoading=true;
    if(!paging){searchSucceeded=false;boundedBySemantic=false;}
    renderSearchSteps();
    if(!paging){
      closeDetail();resetPager();setCountsLoading(true);
      if(keepDirectory){
        summary.textContent='资料范围已更正，正在刷新目录…';
      }else{
        loadedProject=null;loadedScope=null;allDocuments.clear();directoryRows.clear();bulkChecks.clear();directoryCounts=null;
        summary.textContent=semanticSearch()?'正在进行'+modeLabel(mode)+'召回…':'正在读取当前项目的原文…';
        // 检索进行中保留列表占位，等当前请求返回后再展示结果。
        empty.hidden=true;layout.classList.remove('is-empty');
        list.innerHTML='<div class="source-placeholder">'+(semanticSearch()?modeLabel(mode)+'召回中，首次查询需要编码，请稍候…':'正在加载文档目录…')+'</div>';
      }
    }
    refresh.disabled=true;renderPager();syncBulkSelection();
    const promise=(async()=>{try{
      const query='?limit='+pageSize+'&summary_only=true&state='+encodeURIComponent(state)+(term?'&query='+encodeURIComponent(term):'')+(rankedMode(mode)?'&retrieval_mode='+encodeURIComponent(mode):'')+(type?'&file_type='+encodeURIComponent(type):'');
      const scoped=withMaterial(filter,conditions);
      const requestBody=searchSteps.length?{...scoped,...relevance,search_steps:JSON.parse(chain)}:{...scoped,...relevance};
      const fetchPage=after=>readDirectoryPage(pageKey(after),()=>api('/api/projects/'+encodeURIComponent(project)+'/sources'+query+(after?'&cursor='+encodeURIComponent(after):''),requestBody));
      const result=await fetchPage(cursor);
      if(!accepts())return false;
      loadedProject=project;loadedScope=stamp;loadedMode=mode;loadedRelevance=relevanceStamp;searchSucceeded=true;boundedBySemantic=result.bounded_by_semantic===true;
      loadedAt=Date.now();directoryScope=criteria;loadedHistorical=Boolean(filter.known_at);
      if(paging){if(!processingRefresh)closeDetail();pageIndex=targetPage;pageCursors[pageIndex]=cursor;}
      const focused=processingRefresh?document.activeElement:null;
      const focusedRow=focused?.closest('.source-directory-row');
      const focusedId=focusedRow?.querySelector('.source-item')?.dataset.source;
      const focusedProgress=focused?.classList.contains('source-item-progress');
      nextCursor=result.next_cursor||null;directoryCounts=result.counts||null;pageComplete=result.complete!==false;
      indexCatchingUp=result.incomplete_reason==='index_catching_up';
      renderDocumentList(result.documents||[]);total=result.total??allDocuments.size;
      if(focusedId){
        const button=directoryRows.get(focusedId);
        (focusedProgress&&button?.closest('.source-directory-row')?.querySelector('.source-item-progress')||button||refresh).focus();
      }
      const coverage=indexCatchingUp?' · 索引正在同步，仅覆盖已同步范围':pageComplete?'':' · 召回不完整，请刷新重试';
      summary.textContent=searchSteps.length&&boundedSearch()
        ?`召回范围内继续检索 · ${searchSteps.length+1} 步条件 · 已命中 ${directoryCounts?.all??total} 份${coverage}`
        :semanticSearch()
        ?`${modeLabel(mode)}召回 · “${term}” · 本次召回 ${directoryCounts?.all??total} 份资料（最多100片段）${coverage}`
        :(term?`搜索“${term}” · `:'')+`当前范围共 ${total} 份资料${result.complete===false?' · 结果不完整，请刷新重试':''}`;
      if(!term&&nextCursor&&result.complete!==false){
        const upcoming=nextCursor;
        prefetchTimer=setTimeout(()=>{
          if(visible()&&accepts())fetchPage(upcoming).catch(()=>{});
        },300);
      }
      return true;
    }catch(error){
      if(accepts()){
        if(keepDirectory)summary.textContent='资料范围已更正。目录刷新失败，请点击「刷新」重试。';
        else if(paging)summary.textContent='加载第 '+(targetPage+1)+' 页失败：'+error.message+'；可重试。';
        else{summary.textContent=semanticSearch()?modeLabel(mode)+'召回失败':'原文加载失败';message(semanticSearch()?'暂时无法进行'+modeLabel(mode)+'召回':'暂时无法读取原文',error.message+'；请点击右上角“刷新”重试。');}
      }return false;
    }finally{if(request===serial){searchLoading=false;setCountsLoading(false);renderSearchSteps();refresh.disabled=false;renderPager();syncBulkSelection();if(inFlight?.serial===request)inFlight=null;}}
    })();
    inFlight={key,serial:request,promise};return promise;
  }
  const processingModes={documents:'仅文档检索',discovery:'开放发现',ontology:'使用项目本体'};
  const processingModeNotes={
    documents:'重建正文切片与检索索引。',
    discovery:'使用项目的大语言模型生成待核对的知识与术语候选。',
    ontology:'使用项目的大语言模型，按已发布的本体抽取和校验事实。',
  };
  const processingFilter=detailNode('select');
  const fileTypes={'':'全部格式',pdf:'PDF',word:'Word',markdown:'Markdown',text:'纯文本',html:'HTML',image:'图片',video:'视频',zip:'ZIP'};
  const fileTypeFilter=detailNode('select');
  const bulkSelected=new Map(),bulkChecks=new Map();
  let bulkSelecting=false,bulkScope=null,directoryScope=null,loadedHistorical=false,bulkDrawer=null,bulkRequest=null,bulkRetry=null;
  const bulkToggle=detailNode('button','批量重处理','secondary admin-only');bulkToggle.id='source-batch-select';
  bulkToggle.type='button';bulkToggle.setAttribute('aria-controls','source-batch-toolbar');
  const bulkToolbar=detailNode('div',undefined,'source-batch-toolbar');bulkToolbar.id='source-batch-toolbar';
  const bulkLabel=detailNode('label'),bulkAll=detailNode('input');
  bulkAll.type='checkbox';bulkAll.id='source-batch-all';
  const bulkAvailable=detailNode('span',undefined,'source-batch-availability');
  bulkLabel.append(bulkAll,detailNode('span','全选本页'));
  const bulkActions=detailNode('div',undefined,'source-batch-selection-actions');
  const bulkCount=detailNode('span');bulkCount.id='source-batch-count';bulkCount.setAttribute('aria-live','polite');
  const bulkClear=detailNode('button','清除选择','secondary');bulkClear.type='button';
  const bulkReview=detailNode('button','配置重处理');bulkReview.type='button';bulkReview.id='source-batch-review';
  const bulkPage=detailNode('div',undefined,'source-batch-page');bulkPage.append(bulkLabel,bulkAvailable);
  bulkActions.append(bulkCount,bulkClear,bulkReview);bulkToolbar.append(bulkPage,bulkActions);
  bulkClear.onclick=()=>{bulkSelected.clear();for(const {check} of bulkChecks.values())check.checked=false;(bulkAll.disabled?bulkToggle:bulkAll).focus();syncBulkSelection();};
  bulkToggle.onclick=()=>{
    if(!canWrite()||searchLoading||loadedHistorical||bulkRequest)return;
    if(bulkSelecting)resetBulkSelection();
    else{bulkSelecting=true;bulkScope=directoryScope;}
    renderDocumentList([...allDocuments.values()]);
    if(bulkSelecting&&!bulkAll.disabled)bulkAll.focus();
  };
  bulkAll.onchange=()=>{
    for(const [id,{check,title}] of bulkChecks){
      check.checked=bulkAll.checked;
      if(check.checked)bulkSelected.set(id,title);else bulkSelected.delete(id);
    }
    syncBulkSelection();
  };
  bulkReview.onclick=openBulkReview;
  createFilterUI();syncBulkSelection();
  window.SourcesView={
    materialCategory:()=>materialCategory,
    discoveryContextControls,
    refreshProcessing(project){
      if(project!==current||project!==loadedProject||!visible()||!searchSucceeded||inFlight||loadedHistorical)return;
      directoryPages.clear();return load({targetPage:pageIndex,processingRefresh:true});
    },
    async open(){window.KnowledgeTabs?.open('sources');return load({reuse:true});},
    openRegulatoryCatalog(){
      closeDetail();
      if(materialCategory!=='regulatory'){setMaterial('regulatory');resetSearch();}
      window.KnowledgeTabs?.open('sources');
      return load({reuse:true});
    }
  };
  // Citation deep links are explicit selections, so they may open the matching drawer.
  // 证据跳转是用户明确选择。先清除资料列表的查询与状态筛选，再尝试按 ID 定位，并用独立的引用跳转序号处理连续点击。
  window.selectSource=async sourceId=>{
    if(!sourceId)throw Error('该证据没有可定位的来源');
    const citation=++citationSerial;
    resetSearch();processingMode=processingFilter.value='';fileType=fileTypeFilter.value='';
    if(currentFilter!=='all'){currentFilter='all';syncFilterButtons();}
    closeDetail();const project=current,stamp=scopeStamp(),loaded=await load({reuse:true}),request=serial,detailRequest=detailSerial;
    const accepts=()=>citation===citationSerial&&detailRequest===detailSerial&&request===serial&&project===current&&stamp===scopeStamp();
    if(!loaded||!accepts())throw Error('资料范围已更新，请重新选择原文');
    let doc=allDocuments.get(sourceId);
    if(!doc){
      const result=await api('/api/projects/'+encodeURIComponent(project)+'/sources?limit=50&summary_only=true&state=all&document_id='+encodeURIComponent(sourceId),scope());
      if(!accepts())throw Error('资料范围已更新，请重新选择原文');
      doc=result.documents?.find(item=>item.id===sourceId);
      if(doc){
        const category=doc.metadata?.material_category==='regulatory'?'regulatory':'platform_rule';
        if(category!==materialCategory){setMaterial(category);await load();if(citation!==citationSerial||project!==current)return;}
      }
    }
    if(!doc)throw Error('当前范围没有这条原文');
    await openDocument(doc,directoryRows.get(sourceId)||refresh);
  };
  refresh.onclick=()=>load();
  // Auth resolves asynchronously; its body role classes own entry visibility.
  const upload=$('upload-source');upload.classList.add('admin-only');
  upload.onclick=()=>{if(!canWrite())return;if(window.LibraryWorkspace)window.LibraryWorkspace.open('upload',{trigger:upload,materialCategory});else window.KnowledgeTabs.open('ingest');};
  document.querySelector('[data-tab="sources"]')?.addEventListener('click',()=>load({reuse:true}));
  document.addEventListener('workspace:scope-changed',event=>{if(event.detail.page==='sources'){serial++;closeDetail();resetBulkSelection();syncBulkSelection();if(visible())load();}});
  $('project').addEventListener('change',()=>{serial++;resetSearch();resetBulkSelection();processingMode=processingFilter.value='';fileType=fileTypeFilter.value='';closeDetail();loadedProject=null;loadedScope=null;loadedMode=null;allDocuments.clear();directoryRows.clear();directoryCounts=null;resetPager();updateCounts();message('正在切换项目','进入资料库后会自动加载。');if(visible())load();});
  if(visible())load();
})();
