/* 知识台账（实例层的"家"）：查 / 改 / 并重复项 / 撤销误操作。
   边界一句话（用户反复追问的就是边界）：**这里管"具体的东西"，分类不在这** —— 要改类/属性/关系去「本体建模层」。
   与审核台的分工：审核台管"结构要不要过"，台账管"已经进来的具体知识长什么样、要不要纠错"。
   创建、修订和治理均复用正式服务；表格与实体选择器从服务端分页，不预载全项目。 */
(() => {
  const host=$('records'), tab=$('tab-records');let rows=[],total=0,request=0,page=0,view='entity',loadedScope=null;
  const visible=()=>!tab.hidden&&!tab.classList.contains('hidden');
  const pageCounts=new Map();let pager=null,loading=false,searchTimer=null,operationsRequest=0,operationsState='idle';
  let countRequest=0,countState='idle',countScopeStamp=null;
  let endpointNames=new Map();
  const pendingDeletes=new Set();
  const openCreator=(kind,options)=>{if(window.RecordCreate?.open)return window.RecordCreate.open(kind,options);status('知识创建组件未加载，请刷新页面重试。',true);};
  // 分页资料与按需打开的台账工具共享当前项目：
  //   ontology  本体版本表（本体归属列：这条知识挂在哪一版本体上）
  //   assertions 关联断言（血缘数量与审核状态，不把全部关联都称为有效支撑）
  //   operations 可撤销的操作（撤销入口）
  let ontology=null,assertions=null,operations=[],rowEnrichments=[];
  // 图谱里点「在台账查看」→ 跳回台账定位到那一行。跨页签跳转要先记下目标，等 load() 把
  // 数据取回来再滚动高亮（rows 在 load 完成前是空的，立刻定位会扑空）。
  let pendingLedgerFocus=null,exactLedgerId=null;
  const node=(tag,cls,text)=>{const item=document.createElement(tag);if(cls)item.className=cls;if(text!==undefined)item.textContent=text;return item;};
  const libraryPanel=host.closest('.panel');libraryPanel.classList.add('record-library-panel');
  // Documents are ingestion receipts and belong to 原文数据源.  This view is
  // limited to knowledge that was actually committed.
  // 台账维护的四类「具体的东西」：实体 / 关系 / 属性 / 原文片段。
  // 属性（attribute）是一条独立记录（subject_id + 属性名 + 值 + 数据类型），以前台账里根本没有这一视角，
  // 于是"实体身上的属性"只能靠代码/接口看 —— 用户点名的就是这一条。
  const kinds={chunk:'原文片段',entity:'实体',relation:'关系',attribute:'属性'};
  const VIEW_ORDER=['entity','relation','attribute','chunk'];
  const VIEW_HELP={
    entity:'每个实体挂在本体的哪个类上、用的是哪一版本体。',
    relation:'谁和谁之间是什么关系（端点、类型、本体归属）。',
    attribute:'实体身上的属性值（属性名 = 值）：归属在哪个实体、哪一版本体上。',
    chunk:'知识背后的原文片段：只读 —— 要改原文请重新上传并解析文档。',
  };
  const COLUMNS={
    entity:['名称','本体类型','本体归属','知识修订','关联断言','操作'],
    relation:['关系','关系类型','本体归属','知识修订','关联断言','操作'],
    attribute:['属性','所属实体','本体归属','知识修订','关联断言','操作'],
    chunk:['原文片段','来源文档','知识修订','关联断言','操作'],
  };
  const header=libraryPanel.querySelector('.records-actions-row')||node('div');
  header.classList.add('ledger-toolbar');
  const intro=node('p','ledger-intro','在这里查找和维护已入库的知识。调整类型定义请前往「本体建模层」。');
  const tabs=node('div','ledger-tabs');tabs.id='ledger-tabs';tabs.setAttribute('role','tablist');tabs.setAttribute('aria-label','知识类别');
  const operations_section=node('section','ledger-operations');operations_section.id='ledger-operations';
  const operationsFeedback=node('p','ledger-tool-feedback');operationsFeedback.setAttribute('role','status');
  const model_section=node('section','ledger-model-tools');
  const stale_notice=node('p','ledger-stale-notice');stale_notice.id='ledger-stale-notice';stale_notice.hidden=true;
  const entries=node('div','ledger-entry-actions');entries.setAttribute('aria-label','知识维护入口');
  const creationButtons=new Map();
  for(const [kind,label] of [['entity','新增实体'],['relation','新增关系'],['attribute','新增属性']]){
    const button=node('button','admin-only',label);button.type='button';button.dataset.createRecord=kind;
    button.onclick=()=>openCreator(kind);creationButtons.set(kind,button);entries.append(button);
  }
  const tool=(id,label,onclick,drawerId)=>{
    const button=node('button','secondary',label);button.type='button';button.id=id;button.onclick=onclick;
    if(drawerId){button.setAttribute('aria-haspopup','dialog');button.setAttribute('aria-controls',drawerId);}
    return button;
  };
  const reviewButton=tool('ledger-open-reviews','知识审核',()=>{
    if(window.TaskReview?.open)return window.TaskReview.open({trigger:reviewButton});
    status('知识审核组件未加载，请刷新页面重试。',true);
  },'knowledge-review-drawer');
  const governanceButton=tool('ledger-open-governance','查重与合并',()=>openDuplicateReview(),'ledger-governance-drawer');
  const operationsButton=tool('ledger-open-operations','可撤销的操作',()=>openOperations(operationsButton),'ledger-operations-drawer');
  const modelButton=tool('ledger-open-model','本体检查',()=>openDrawer(modelDrawer,modelButton),'ledger-model-drawer');
  const makeDrawer=(id,title,description,content,options)=>{
    const drawer=window.WorkspaceDrawers?.create({id,title,description,content,...options});
    drawer?.dialog.classList.add('ledger-tool-drawer');return drawer;
  };
  const openDrawer=(drawer,trigger)=>{
    if(drawer)return drawer.open({trigger});
    status('台账抽屉组件未加载，请刷新页面重试。',true);
  };
  const operationsDrawer=makeDrawer('ledger-operations-drawer','可撤销的操作','按时间查看记录变更，并整批撤销合并、删除或恢复。',operations_section);
  const modelDrawer=makeDrawer('ledger-model-drawer','本体检查','查看旧版本归属和待建模概念。',model_section);
  const modelCheck=tool('ledger-check-ownership','检查本体归属',()=>loadGovernanceInfo('reclassify'));
  const modelFeedback=node('p','ledger-tool-feedback');modelFeedback.setAttribute('role','status');
  const pendingButton=tool('ledger-check-pending','读取待建模概念',()=>loadGovernanceInfo('pending'));
  const pendingFeedback=node('div','ledger-tool-feedback');pendingFeedback.id='ledger-pending-feedback';pendingFeedback.setAttribute('role','status');
  modelFeedback.id='ledger-ownership-feedback';
  const modelActions=node('div','ledger-tool-actions');modelActions.append(modelCheck,pendingButton);
  model_section.append(modelActions,modelFeedback,stale_notice,pendingFeedback);
  entries.append(reviewButton,governanceButton,operationsButton,modelButton);
  header.append(entries);host.before(header,tabs);
  host.after(intro);
  const bar=document.createElement('div');bar.className='record-library-tools';
  bar.innerHTML='<label>搜索记录<input id="record-search" placeholder="名称、正文、别名或记录编号"></label><button type="button" id="record-search-submit" class="secondary record-search-submit">查询</button>'
    +'<label class="record-kind-search">知识类别<select id="record-kind">'
    +Object.entries(kinds).map(([k,v])=>`<option value="${k}">${v}</option>`).join('')+'</select></label>'
    +'<label class="record-ontology-search">本体版本<select id="record-ontology" aria-label="按本体版本筛选知识"></select></label>'
    +'<span id="record-count" aria-live="polite"></span>';
  const listActions=node('div','ledger-list-actions');
  const refreshRecords=$('load-records');refreshRecords.textContent='刷新列表';refreshRecords.classList.add('secondary');
  listActions.append(refreshRecords);
  const graphButton=$('load-graph');
  if(graphButton){graphButton.textContent='查看图谱';listActions.append(graphButton);}
  bar.append(listActions);
  host.before(bar);
  // 旧面板里的类别下拉与页签是同一件事的两种说法：选择页签时同步它，保证老逻辑（含测试）仍然成立。
  const syncKindSelect=()=>{const select=$('record-kind');if(select&&select.value!==view)select.value=view;};
  syncKindSelect();

  const governance=[...tab.querySelectorAll('.panel')].find(p=>p.querySelector('#resolve-text'));
  const reviews_section=node('section','ledger-resolution-reviews');reviews_section.hidden=true;
  const duplicateFeedback=node('p','ledger-tool-feedback');duplicateFeedback.id='ledger-duplicate-feedback';duplicateFeedback.setAttribute('role','status');
  let governanceDrawer,showDuplicateReview,renderDuplicateGroups;
  function openDuplicateReview(source=null){
    if(!openDrawer(governanceDrawer,governanceButton))return false;
    window.EntityGovernance?.setDocumentScope?.(source);
    showDuplicateReview();
    return true;
  }
  window.openDocumentDuplicateReview=({projectId,id,version_id,title})=>{
    if(projectId!==current||!id||!version_id)return false;
    if(!governanceDrawer||!window.EntityGovernance?.setDocumentScope||!window.KnowledgeTabs){
      status('查重与合并组件尚未加载，请刷新页面重试。',true);return false;
    }
    window.KnowledgeTabs.open('records');
    return openDuplicateReview({id,version_id,title});
  };
  if(governance){
    const content=node('div','record-governance');
    const switcher=node('div','ledger-tool-actions');switcher.setAttribute('aria-label','实体治理方式');
    const manualButton=tool('ledger-manual-merge','查找并合并',()=>{showResolution(false);syncSelection();});
    const resolutionButton=tool('ledger-open-resolution','批量查重与复核',()=>showResolution(true));
    function showResolution(show){
      manualButton.setAttribute('aria-pressed',String(!show));resolutionButton.setAttribute('aria-pressed',String(show));
      governance.hidden=show;reviews_section.hidden=!show;
      if(show&&!reviews_section.firstChild&&window.EntityGovernance)
        void window.EntityGovernance.mount(reviews_section,{reload:load});
    }
    showDuplicateReview=()=>showResolution(true);
    switcher.append(resolutionButton,manualButton);content.append(switcher,governance,reviews_section);
    governanceDrawer=makeDrawer('ledger-governance-drawer','查重与合并','按资料或全项目找重复实体，核对差异和影响后确认合并。',content,{dismissOnBackdrop:false,onClose:()=>showResolution(false)});
    showResolution(false);
    const controls=governance.querySelector('.entity-governance-bar');
    const nameInput=$('resolve-text'),threshold=$('resolve-threshold'),resolveButton=$('resolve-entity');
    const resultPanel=$('resolve-result'),keepInput=$('keep-id'),dropInput=$('drop-id');
    const mergeButton=$('merge-entities'),confirm=$('merge-confirm'),aliasInput=$('alias-name'),aliasButton=$('add-alias');
    const operationsLink=$('load-operations');
    const lookup=node('section','governance-lookup'),review=node('section','governance-review');
    const searchFields=node('div','governance-search-fields');
    const duplicateButton=tool('ledger-find-duplicates','查找同名实体',()=>loadGovernanceInfo('duplicates'));
    const resultHint=node('p','governance-result-hint','输入名称或别名查重，再为两条记录分别选择角色。');
    threshold.closest('label').firstChild.textContent='匹配阈值';
    nameInput.placeholder='输入实体名称或别名';
    resolveButton.classList.remove('secondary');
    searchFields.append(nameInput.closest('label'),threshold.closest('label'),resolveButton);
    lookup.append(node('h3',null,'查找实体'),searchFields,duplicateButton,duplicateFeedback,resultPanel,resultHint);

    keepInput.closest('label').classList.add('governance-technical-id');dropInput.closest('label').classList.add('governance-technical-id');
    const selectedCard=(role,label)=>{
      const id='governance-'+role,card=node('div','governance-selection is-empty');
      card.dataset.role=role;
      card.innerHTML=`<small>${label}</small><strong id="${id}-name">尚未选择</strong><span id="${id}-description"></span><button type="button" id="clear-${id}" class="secondary" aria-label="清除${label}的实体" hidden>清除</button>`;
      return card;
    };
    const keepCard=selectedCard('keep','合并后保留'),dropCard=selectedCard('drop','合并后停用');
    const pair=node('div','governance-pair');pair.append(keepCard,dropCard);
    const preview=node('div','governance-merge-preview');preview.setAttribute('role','status');
    const aliasDetails=node('details','governance-alias');
    const aliasFields=node('div','governance-alias-fields');
    aliasFields.append(aliasInput.closest('label'),aliasButton);
    aliasDetails.append(node('summary',null,'给保留实体添加别名'),aliasFields);
    const actions=node('div','governance-merge-actions');actions.append(operationsLink,mergeButton);
    operationsLink.textContent='可撤销的操作';
    review.append(node('h3',null,'合并预览'),keepInput.closest('label'),dropInput.closest('label'),pair,preview,aliasDetails,confirm.closest('label'),actions);
    controls.replaceChildren(lookup,review);
    let selectedKeep='',selectedDrop='',mergePending=false;
    const selectedRow=id=>wb.records.get(id)||rows.find(row=>row.id===id);
    const sourceContext=row=>{const source=selectedRow(row?.source_id),metadata=row?.metadata||{},sourceMetadata=source?.metadata||{};const value=metadata.source_file||metadata.title||sourceMetadata.source_file||sourceMetadata.title||source?.text;return value?` · 来源 ${String(value).replace(/\s+/g,' ').slice(0,34)}`:'';};
    const recordContext=row=>`${labelOf(row.type)||'未分类'} · 版本 ${row.version??1}${sourceContext(row)}`;
    function paintSelection(input,card){
      const id='governance-'+card.dataset.role,row=selectedRow(input.value);
      card.classList.toggle('is-empty',!input.value);
      $(id+'-name').textContent=row?.text||input.value||'尚未选择';
      $(id+'-description').textContent=row?`${recordContext(row)} · ${shortId(row.id)}`:'';
      $('clear-'+id).hidden=!input.value;
    }
    /* 当前页只能作为选择辅助；正式融合影响面由 EntityGovernance 的服务端预检给出。 */
    function impactOf(dropId){
      const relations=rows.filter(row=>row.kind==='relation'&&(row.subject_id===dropId||row.object_id===dropId));
      const support=assertions?supportCount(selectedRow(dropId)):null;
      return {relations:relations.length,support,
        selfRelations:relations.filter(row=>row.subject_id===dropId&&row.object_id===dropId).length};
    }
    function syncSelection(){
      if(selectedKeep!==keepInput.value||selectedDrop!==dropInput.value)confirm.checked=false;
      selectedKeep=keepInput.value;selectedDrop=dropInput.value;
      paintSelection(keepInput,keepCard);paintSelection(dropInput,dropCard);
      const keep=selectedRow(keepInput.value),drop=selectedRow(dropInput.value),same=keepInput.value&&keepInput.value===dropInput.value;
      const ready=!!(keepInput.value&&dropInput.value&&!same);
      preview.classList.toggle('is-error',!!same);
      if(same){preview.innerHTML='<b>不能选择同一个实体</b><span>保留实体和待合并实体必须是两条不同记录。</span>';}
      else if(keep&&drop){
        const impact=impactOf(dropInput.value);
        const supportText=impact.support===null?'':' · 转移 '+impact.support+' 条关联断言';
        const selfText=impact.selfRelations?' （其中 '+impact.selfRelations+' 条自关联的两端都会重定向）':'';
        preview.innerHTML=`<b>合并影响面</b><small>转移 ${impact.relations} 条关系${selfText}${supportText}（仅当前页参考）。下一步核对完整影响与冲突。</small>`;
      }else if(ready){preview.innerHTML='<b>待核对合并影响</b><span>下一步由服务端读取这两条记录并检查合并影响。</span>';}
      else{
        const missing=keepInput.value?'选择要停用的重复项':dropInput.value?'选择要保留的实体':'从结果中选择两条实体';
        preview.innerHTML=`<b>${missing}</b><span>两条实体可以来自不同次搜索。</span>`;
      }
      confirm.disabled=!ready||mergePending;
      mergeButton.disabled=confirm.disabled||!confirm.checked;
      aliasButton.disabled=!keepInput.value||!aliasInput.value.trim();
      resultPanel.querySelectorAll('.candidate').forEach(card=>{
        const keepAction=card.querySelector('[data-keep]'),dropAction=card.querySelector('[data-drop]');
        const isKept=keepAction.dataset.keep===keepInput.value,isDropped=dropAction.dataset.drop===dropInput.value;
        keepAction.setAttribute('aria-pressed',String(isKept));dropAction.setAttribute('aria-pressed',String(isDropped));
        card.dataset.role=isKept?'keep':isDropped?'drop':'';
      });
    }
    function selectCandidate(id,target,other){
      target.value=id;
      if(other.value===id)other.value='';
      syncSelection();
    }
    function decorateResults(){
      const candidates=[...resultPanel.querySelectorAll('.candidate')];
      const statusLine=resultPanel.querySelector(':scope>p');
      if(statusLine){
        statusLine.className='governance-result-status';
        statusLine.setAttribute('role','status');
        statusLine.textContent=candidates.length?`查重结果（${candidates.length}）`:'未找到匹配实体。试试其他名称或降低阈值。';
      }
      for(const card of candidates){
        if(card.querySelector('.governance-candidate-actions'))continue;
        const keepAction=card.querySelector('[data-keep]'),dropAction=card.querySelector('[data-drop]');
        const id=keepAction.dataset.keep,row=selectedRow(id),name=card.querySelector('strong'),detail=card.querySelector('small');
        const info=node('div','governance-candidate-info'),title=node('div','governance-candidate-title');
        title.append(name);
        if(Number.isFinite(row?.score))title.append(node('span','governance-match-score',row.score.toFixed(3)));
        if(row)detail.textContent=`${recordContext(row)} · ${shortId(id)}`;
        detail.title='技术 ID：'+id;
        info.append(title,detail);
        const roleActions=node('div','governance-candidate-actions');
        keepAction.classList.add('secondary');
        keepAction.textContent='保留';keepAction.setAttribute('aria-label',`保留 ${name.textContent}（${shortId(id)}）`);
        dropAction.textContent='设为重复项';dropAction.setAttribute('aria-label',`将 ${name.textContent}（${shortId(id)}）设为重复项`);
        keepAction.onclick=()=>selectCandidate(id,keepInput,dropInput);
        dropAction.onclick=()=>selectCandidate(id,dropInput,keepInput);
        roleActions.append(keepAction,dropAction);card.replaceChildren(info,roleActions);
      }
      syncSelection();
    }
    const resolveAction=resolveButton.onclick;
    resolveButton.onclick=async()=>{duplicateFeedback.textContent='';await resolveAction();decorateResults();};
    searchFields.addEventListener('keydown',event=>{
      if(event.key==='Enter'&&!event.isComposing&&event.target.tagName==='INPUT'){
        event.preventDefault();resolveButton.click();
      }
    });
    const mergeAction=mergeButton.onclick;
    if(mergeAction)mergeButton.onclick=async()=>{
      mergePending=true;syncSelection();
      try{await mergeAction();}finally{mergePending=false;syncSelection();}
    };
    $('clear-governance-keep').onclick=()=>{keepInput.value='';syncSelection();};$('clear-governance-drop').onclick=()=>{dropInput.value='';syncSelection();};
    keepInput.oninput=syncSelection;dropInput.oninput=syncSelection;aliasInput.oninput=syncSelection;confirm.onchange=syncSelection;
    confirm.closest('label').lastChild.textContent='我确认将停用重复实体，并把关系转到保留实体';
    mergeButton.textContent='核对合并影响';syncSelection();
    /* 把服务端同名分组渲染成查重结果同款卡片，
       点一下就能选定"保留/合并"两个角色，不用再自己输入名称查一遍。 */
    renderDuplicateGroups=groups=>{
      const cards=groups.flatMap(group=>group.members);
      cards.forEach(card=>wb.records.set(card.id,{...card,...(selectedRow(card.id)||{})}));
      $('resolve-result').innerHTML='<p>同名同类型实体分组（服务端口径：名称完全相同、本体类型相同）</p>'
        +cards.map(card=>`<div class="candidate"><strong>${esc(card.text)}</strong> ${typeHint(card.type)}`
          +`<small>${esc(card.id)} · v${card.version||1} · ${esc(ownership(card))}</small>`
          +`<button data-keep="${esc(card.id)}">设为保留实体</button> <button data-drop="${esc(card.id)}" class="secondary">设为合并实体</button></div>`).join('');
      decorateResults();
    };
  }
  const nameOf=id=>{const row=wb.records.get(id)||rows.find(x=>x.id===id);return row?row.text:(endpointNames.get(id)??(id||'(未加载)'));};
  const shortId=id=>{const text=String(id==null?'':id);return !text?'未知 ID':(text.length>16?`${text.slice(0,9)}…${text.slice(-4)}`:text);};
  const versionFields=()=>{
    const context=wb.versionContext||{};
    if(context.ontologyScope==='ids'&&Array.isArray(context.ontologyIds)&&context.ontologyIds.length){
      return {ontology_scope:'ids',ontology_ids:[...context.ontologyIds]};
    }
    if(context.ontologyScope==='unknown')return {ontology_scope:'unknown',ontology_ids:null};
    return {ontology_scope:'all',ontology_ids:null};
  };
  /* 本体归属只信 /ontologies 返回的权威 version；同一个 vN 可以有多次不可变发布，
     因此碰撞时必须带短 ID，后发布的同版本条目标作「标注修订」，不能按数组位置推成 vN+1。 */
  function buildOntology(versions){
    return RecordVersionContext.build(versions);
  }
  function releaseLabel(release){
    return RecordVersionContext.releaseLabel(release);
  }
  function renderOntologyFilter(){
    const select=$('record-ontology');if(!select)return;
    const fields=versionFields(),selected=fields.ontology_scope==='ids'
      ?`id:${fields.ontology_ids[0]}`:fields.ontology_scope;
    const option=(value,label)=>{const item=document.createElement('option');item.value=value;item.textContent=label;return item;};
    const items=[option('all','全部本体')];
    for(const release of ontology?.list||[])items.push(option(`id:${release.id}`,releaseLabel(release)));
    if(selected.startsWith('id:')&&!items.some(item=>item.value===selected)){
      items.push(option(selected,`已选本体 ${shortId(fields.ontology_ids[0])}（项目版本列表中不存在）`));
    }
    items.push(option('unknown','未知本体'));
    select.replaceChildren(...items);select.value=items.some(item=>item.value===selected)?selected:'all';
  }
  function ownershipSummary(row){
    if(!row||!row.ontology_id)return '未知本体';
    if(!ontology)return '本体归属读取中…';
    const found=ontology.byId.get(row.ontology_id);
    return found?`依据${releaseLabel(found)}`:'未知本体';
  }
  function ownership(row){
    if(!row)return '—';
    if(!row.ontology_id)return '未知本体';
    if(!ontology)return '本体归属读取中…';
    const found=ontology.byId.get(row.ontology_id);
    if(!found)return '未知本体';
    const date=window.DisplayTime.format(found.created_at,"");
    return `${ownershipSummary(row)}${date?' · '+date:''}`;
  }
  function ownershipDetail(row){
    if(!row||!row.ontology_id)return '这条记录没有本体归属信息';
    const found=ontology&&ontology.byId.get(row.ontology_id);
    return found?`${releaseLabel(found)}：${window.DisplayTime.format(found.created_at,"时间未记录")}`:'该本体版本不在这个项目的版本列表里';
  }
  renderOntologyFilter();
  /* 关联断言数：这条知识能追溯到几条断言（发现时冻结的原句）。
     “关联”只描述血缘，不等于每条都已审核通过，也不保证它对应当前修订的全部内容。
     两条血缘都要数，且要**去重**，否则同一句会被算两次：
       ① 发现候选：记录里的 discovery_candidate_id(s) === 断言的 id；
       ② 已归位：断言的 canonical_record_id === 这条记录的 id。 */
  function linkedAssertions(row){
    if(!assertions||!row||assertions.failures?.has(row.id))return null;
    const metadata=row.metadata||{},ids=new Set();
    if(metadata.discovery_candidate_id)ids.add(metadata.discovery_candidate_id);
    for(const id of metadata.discovery_candidate_ids||[])ids.add(id);
    const hits=new Set();
    for(const id of ids)if(assertions.byId.has(id))hits.add(id);
    for(const item of assertions.byCanonical.get(row.id)||[])hits.add(item.id);
    return [...hits].map(id=>assertions.byId.get(id)).filter(Boolean);
  }
  function supportCount(row){
    const linked=linkedAssertions(row);return linked===null?null:linked.length;
  }
  function supportBreakdown(row){
    const linked=linkedAssertions(row);if(linked===null)return null;
    const counts={accepted:0,pending:0,superseded:0,rejected:0,other:0};
    for(const item of linked){
      const key=item.status==='contradicting'?'pending':item.status;
      if(Object.hasOwn(counts,key))counts[key]++;else counts.other++;
    }
    return {total:linked.length,counts,incomplete:assertions.incomplete?.has(row.id)};
  }
  let reclassifyPlan;
  const viewButtons=new Map();
  for(const key of VIEW_ORDER){
    const button=node('button','ledger-tab');
    const count=node('span','ledger-tab-count');
    button.type='button';button.dataset.ledgerView=key;button.setAttribute('role','tab');
    button.title=VIEW_HELP[key];button.append(node('span','ledger-tab-label',kinds[key]),count);
    button.onclick=()=>setView(key);tabs.append(button);viewButtons.set(key,{button,count});
  }
  function renderTabs(){
    for(const [key,{button,count}] of viewButtons){
      button.classList.toggle('is-active',view===key);
      button.setAttribute('aria-selected',String(view===key));
      const value=pageCounts.get(key);
      count.hidden=!Number.isFinite(value);count.textContent=count.hidden?'':String(value);
    }
    for(const [key,button] of creationButtons)button.classList.toggle('ledger-create-current',key===view);
  }
  renderTabs();
  function setView(key){
    if(!VIEW_ORDER.includes(key)){syncKindSelect();return;}
    if(key!==view&&exactLedgerId){pendingLedgerFocus=exactLedgerId=null;$('record-search').value='';}
    view=key;syncKindSelect();renderTabs();return loadPage(undefined,{reuseCounts:true});
  }
  function actionsCell(row,index){
      const box=node('div','record-actions');
      const edit=node('button','admin-only','编辑');edit.dataset.editRow=String(index);edit.type='button';
      const history=node('button','secondary','修订历史');history.dataset.historyRow=String(index);history.type='button';
      box.append(edit,history);
      if(row.kind==='entity')for(const [kind,label] of [['relation','新增关系'],['attribute','新增属性']]){
        const create=node('button','secondary admin-only',label);create.type='button';create.dataset.createForEntity=kind;
        create.onclick=()=>openCreator(kind,{subject:row});box.append(create);
      }
      // D1「台账 → 图谱」：把这一个实体/关系画到图谱中心（复用检索命中那套跳转，不重新造定位逻辑）。
      // 属性也能定位：它挂在实体上，所以把「所属实体」画到图谱中心（属性本身不是图上的点）。
      const seed=row.kind==='attribute'?row.subject_id:(['entity','relation'].includes(row.kind)?row.id:null);
      if(seed){
        const locate=node('button','secondary','在图谱定位');locate.type='button';
        locate.title='跳到「检索与交互图谱」并把这一个实体/关系画在画布中心（不改变台账的查询范围）';
        locate.dataset.locateGraph=String(seed);
        locate.onclick=()=>{
          window.suppressNextAutoGraph?.();        // 别让进检索页的自动补画把刚选中的实体冲掉
          window.showTab?.('search');
          Promise.resolve(window.openKnowledgeRecord?.({id:seed,kind:row.kind==='attribute'?'entity':row.kind,
            projectId:current,scope:loadedScope||undefined,...(row.kind==='attribute'?{}:{version_id:row.version_id,version:row.version})}))
            .catch(error=>window.status?.(error?.message||String(error),true));
        };
        box.append(locate);
      }
      if(row.kind!=='chunk'&&!row.metadata?._deleted&&!loadedScope?.known_at&&window.Auth?.isAdmin?.()){
        const remove=node('button','danger admin-only','删除');remove.type='button';
        remove.setAttribute('aria-haspopup','dialog');
        remove.onclick=()=>openDeleteRow(row,remove);box.append(remove);
      }
      // 撤销：这条记录是某次操作（合并/删除/撤销）改过的，就能连那次操作一起撤掉 —— 接口早就有了，以前 UI 点不到。
      const operationId=row.metadata&&row.metadata._operation_id;
      if(operationId){
        const undo=node('button','secondary admin-only','撤销这次操作');undo.type='button';undo.dataset.undoOperation=operationId;
        undo.title='把这条记录连同那次操作影响到的其它记录恢复到操作之前（版本 +1，不覆盖历史）';
        undo.onclick=()=>undoOperation(operationId);
        box.append(undo);
      }
      return box;
    }
  /* 结构待定徽标（C1）：状态是**服务端推导**给的（row.structure_pending），前端不自己判断
     "类型在不在本体里" —— 否则台账、问答、收件箱会各说一套。
     已解除的也留一个灰徽标：不然"我当初标记的东西呢"没人答得上来。 */
  function pendingBadge(row){
    const state=row.structure_pending;if(!state)return null;
    const pending=state.state==='pending';
    const badge=node('span','ledger-pending-badge'+(pending?'':' is-cleared'),
      pending?'结构待定':'结构待定已解除');
    badge.title=pendingBadgeTitle(state);
    return badge;
  }
  function pendingBadgeTitle(state){
    const description=state.state==='pending'
      ?`类型「${(state.terms||[]).join('、')||'（未命名）'}」在本体里还没有${state.via?.length?'（因为端点 '+(state.via||[]).map(nameOf).join('、')+' 的概念还没有）':''}。这条知识已收下：能查、能看原文、能被引用，但不作为正式证据；去「本体建模层」把概念建出来并发布，标记自动解除。`
      :`本体里已经有这些概念了（${(state.marked||[]).join('、')}），标记自动解除，不需要人工清理。`;
    return description+' 当前治理状态按当前本体判断，不代表已迁移或通过绑定本体校验。';
  }
  function migrationBadge(row,release){
    if(!release||release.isCurrent)return null;
    let text='迁移状态未知',state=' is-unknown';
    if(reclassifyPlan===undefined){text='迁移状态未检查';state=' is-unknown';}
    else if(reclassifyPlan){
      const key=`${row.ontology_id||'none'}:${row.kind}:${row.type||''}`;
      const group=(reclassifyPlan.groups||[]).find(item=>item.key===key);
      if(group){text=group.migratable?'待迁移':'迁移阻塞';state=group.migratable?' is-pending':' is-blocked';}
    }
    const badge=node('span','ledger-migration-badge'+state,text);
    badge.title=text==='待迁移'?'本体建模层已给出迁移去向；迁移会生成新的知识修订，不覆盖当前修订。'
      :text==='迁移阻塞'?'新本体里没有可确认的去向，需要先在本体建模层补齐映射。'
        :text==='迁移状态未检查'?'点击台账上方“检查本体归属”读取服务端迁移计划。':'迁移计划不可用或没有覆盖这条知识，不能推断迁移状态。';
    return badge;
  }
  function appendExcerpt(cell,excerpt,fullText=excerpt.textContent){
    const detail=node('details','record-fulltext');detail.hidden=true;
    const content=node('div','record-fulltext-content',fullText);
    detail.append(node('summary',null,'查看全文'),content);
    cell.append(excerpt,detail);
    return content;
  }
  function syncExcerptVisibility(){
    const details=[...host.querySelectorAll('.record-fulltext')]
      .filter(detail=>detail.previousElementSibling.getClientRects().length);
    details.forEach(detail=>detail.previousElementSibling.classList.add('has-fulltext'));
    const overflowing=details.map(detail=>{
      const excerpt=detail.previousElementSibling;
      return excerpt.scrollHeight>excerpt.clientHeight+1;
    });
    details.forEach((detail,index)=>{
      detail.hidden=!overflowing[index];
      detail.previousElementSibling.classList.toggle('has-fulltext',overflowing[index]);
    });
  }
  // Recheck actual wrapping after container resizing or stylesheet/font layout changes.
  const excerptObserver=window.ResizeObserver?new window.ResizeObserver(syncExcerptVisibility):null;
  excerptObserver?.observe(host);
  function updateText(element,text){
    if(element.textContent===text)return false;
    element.textContent=text;return true;
  }
  function renderSupport(cell,row){
    const summary=supportBreakdown(row);
    if(summary===null){cell.textContent=assertions?'关联断言读取失败；可刷新重试':'读取中…';return;}
    const {total:count,counts,incomplete}=summary,strong=node('b',null,(incomplete?'已读 ':'')+(count?String(count):'0'));
    const statusText=[['accepted','已采纳'],['pending','待审核'],['superseded','已失效'],['rejected','已拒绝'],['other','其他状态']]
      .filter(([key])=>counts[key]).map(([key,label])=>`${label} ${counts[key]}`).join(' · ');
    cell.title=incomplete?'候选血缘未完整读取，不能据此判断是否没有来源。':count?'这些断言与该知识存在血缘关联；审核状态见下方。是否支持当前修订需在来源详情中核对。':'未找到关联断言，可能是人工写入或旧数据未归位。';
    cell.replaceChildren(strong,node('small',null,'条关联断言'));
    if(statusText)cell.append(node('small',null,statusText));
    if(incomplete)cell.append(node('small','error','候选血缘未完整读取，计数不完整'));
  }
  function cells(row){
    const labelUpdates=[];
    const entityLink=id=>{
      if(!id)return node('span',null,'未关联实体');
      const link=node('button','secondary',nameOf(id));link.type='button';
      link.dataset.ledgerEntity=id;link.title='在台账查看实体：'+id;
      link.onclick=()=>window.focusLedgerRecord({id,kind:'entity'});
      labelUpdates.push(()=>updateText(link,nameOf(id)));
      return link;
    };
    const typeLabel=(tag,fallback='')=>{
      const label=node(tag),read=()=>typeHint(row.type)||fallback;
      let html=read();label.innerHTML=html;
      labelUpdates.push(()=>{
        const next=read();if(next===html)return false;
        html=next;label.innerHTML=html;return true;
      });
      return label;
    };
    const referencedExcerpt=(cell,excerpt)=>{
      const content=appendExcerpt(cell,excerpt);
      labelUpdates.push(()=>updateText(content,excerpt.textContent));
    };
    const appendPendingBadge=cell=>{
      const badge=pendingBadge(row);if(!badge)return;
      cell.append(badge);
      if(row.structure_pending.via?.length)labelUpdates.push(()=>{
        const title=pendingBadgeTitle(row.structure_pending);
        if(badge.title!==title)badge.title=title;
        return false;
      });
    };
    const finish=(first,second)=>{
      const version=node('td'),ownershipText=node('small'),support=node('td');
      const ownershipCell=view==='chunk'?null:node('td'),ownershipLabel=ownershipCell?node('b'):null;
      ownershipCell?.append(ownershipLabel);
      version.append(node('b',null,'修订 r'+row.version),ownershipText,node('small',null,window.DisplayTime.format(row.recorded_at)));
      let migration;
      const refreshMigration=()=>{
        const next=migrationBadge(row,ontology?.byId.get(row.ontology_id));
        if(next?.textContent===migration?.textContent)return;
        migration?.remove();migration=next;
        if(migration)version.append(migration);
      };
      const refreshOntology=()=>{
        if(ownershipLabel){
          updateText(ownershipLabel,ownership(row));
          ownershipLabel.title=ownershipDetail(row);
        }
        updateText(ownershipText,ownershipSummary(row));refreshMigration();
      };
      const refreshSupport=()=>renderSupport(support,row);
      refreshOntology();refreshSupport();
      rowEnrichments.push({refreshOntology,refreshSupport,refreshMigration,labelUpdates});
      return ownershipCell?[first,second,ownershipCell,version,support]:[first,second,version,support];
    };
    if(view==='chunk'){
      const text=node('td');const excerpt=node('div','record-excerpt',String(row.text||''));
      appendExcerpt(text,excerpt);
      const detail=document.createElement('details');detail.innerText='';detail.append(node('summary',null,'编号与有效期'),node('small',null,`${row.id}\n${window.DisplayTime.format(row.valid_from,"未知")} → ${window.DisplayTime.format(row.valid_until,"未知")}`));
      text.append(detail);
      const source=node('td');
      const sourceName=()=>{
        const sourceRow=wb.records.get(row.source_id)||rows.find(item=>item.id===row.source_id);
        return sourceRow?(sourceRow.metadata?.title||sourceRow.text||row.source_id):(row.source_id||'—');
      };
      const sourceText=node('div','record-excerpt');
      const name=node('b',null,sourceName());sourceText.append(name);
      labelUpdates.push(()=>updateText(name,sourceName()));
      referencedExcerpt(source,sourceText);
      return finish(text,source);
    }
    /* 属性视角：一条属性记录 = 某个实体 + 属性名 + 值 + 数据类型（不是实体、也不是关系）。
       列也不同（第二列是「所属实体」而不是「本体类型」），所以在这里单独一支。 */
    if(view==='attribute'){
      const first=node('td');
      const shown=row.value===undefined?'':(typeof row.value==='string'?row.value:JSON.stringify(row.value));
      const excerpt=node('div','record-excerpt');
      const label=typeLabel('b',esc(row.type||'（未命名属性）'));
      excerpt.append(label,document.createTextNode(' = '+shown));
      appendExcerpt(first,excerpt,String(shown));
      const detail=document.createElement('details');
      detail.append(node('summary',null,'编号、数据类型与有效期'),
        node('small',null,`${row.id}\n数据类型 ${row.datatype||'—'} · ${window.DisplayTime.format(row.valid_from,"未知")} → ${window.DisplayTime.format(row.valid_until,"未知")}`));
      first.append(detail);
      appendPendingBadge(first);
      const subject=node('td');
      const subjectText=node('div','record-excerpt');subjectText.append(entityLink(row.subject_id));
      referencedExcerpt(subject,subjectText);subject.append(node('small',null,'所属实体'));
      return finish(first,subject);
    }
    const first=node('td');
    if(view==='relation'){
      const excerpt=node('div','record-excerpt');
      const predicate=typeLabel('span');
      excerpt.append(entityLink(row.subject_id),' —[',predicate,']→ ',entityLink(row.object_id));
      referencedExcerpt(first,excerpt);
      const detail=document.createElement('details');detail.append(node('summary',null,'原文上下文'),node('small',null,String(row.text||'')));
      first.append(detail);
    }else{
      const excerpt=node('div','record-excerpt',String(row.text||''));
      appendExcerpt(first,excerpt);
      const detail=document.createElement('details');detail.append(node('summary',null,'编号与有效期'),node('small',null,`${row.id}\n${window.DisplayTime.format(row.valid_from,"未知")} → ${window.DisplayTime.format(row.valid_until,"未知")}`));
      first.append(detail);
    }
    appendPendingBadge(first);
    const typeCell=node('td');
    // The shared typeHint helper returns HTML with escaped labels and identifiers.
    typeCell.append(node('span','record-kind-tag',kinds[row.kind]||row.kind),typeLabel('small','—'));
    return finish(first,typeCell);
  }
  function renderPageTotals(){
    const known=Number.isFinite(total),pages=known?Math.max(1,Math.ceil(total/50)):'—';
    const summary=known?`共 ${total} 条`:countState==='loading'?'总数统计中':'总数暂不可用';
    $('record-count').textContent=`${summary} · 本页 ${rows.length} 条`;
    const position=host.querySelector('.record-page-position');
    if(position)position.textContent=`${page+1} / ${pages} 页 · 每页最多 50 条`;
    renderTabs();
  }
  function render(){
    rowEnrichments=[];
    const state=pager?.snapshot()||{};
    if(!rows.length){host.innerHTML='<div class="record-empty">当前范围没有匹配记录<p>查询已在服务端覆盖当前全部范围；可切换视角或调整条件。</p></div>';renderPageTotals();return;}
    const visible=rows;
    const head=COLUMNS[view].map(label=>`<th scope="col">${label}</th>`).join('');
    host.innerHTML='<div class="table-scroll"><table class="record-library ledger-'+view+'"><thead><tr>'+head+'</tr></thead><tbody></tbody></table></div>'
      +'<div class="record-pages"><button id="records-prev" class="secondary">上一页</button><span class="record-page-position"></span><button id="records-next" class="secondary">下一页</button></div>';
    renderPageTotals();
    const body=host.querySelector('tbody');
    visible.forEach((row,index)=>{
          const tr=node('tr');tr.dataset.recordId=row.id;   // 给「在台账查看/定位」一个稳定锚点（CSS.escape 兜底 id 里的特殊字符）
          const actions=node('td');actions.append(actionsCell(row,index));
          [...cells(row),actions].forEach((cell,column)=>{
            cell.dataset.label=COLUMNS[view][column];
            tr.append(cell);
          });
          body.append(tr);
        });
    syncExcerptVisibility();
    host.querySelectorAll('[data-edit-row]').forEach(b=>b.onclick=()=>editRecord(visible[Number(b.dataset.editRow)]));
    host.querySelectorAll('[data-history-row]').forEach(b=>b.onclick=()=>historyFor(visible[Number(b.dataset.historyRow)]));
    $('records-prev').disabled=loading||page===0;$('records-next').disabled=loading||!state.next_cursor;
    $('records-prev').onclick=()=>loadPage('previous');$('records-next').onclick=()=>loadPage('next');
  }
  /* 可撤销的操作：合并 / 删除这类"一批记录一起变"的动作，一次撤销整批回滚。
     空态要把话说清楚 —— 用户看到"没有东西"时必须知道是"本来就没有"还是"读取失败"。 */
  function renderOperations(){
    operations_section.replaceChildren();
    const head=node('div','ledger-operations-head');
    if(operationsState==='ready')head.append(node('small',null,`共 ${operations.length} 条 · 最近的在最上面`));
    const refresh=tool('ledger-refresh-operations','刷新操作历史',loadOperations);refresh.disabled=operationsState==='loading';head.append(refresh);
    operations_section.append(head,operationsFeedback);
    if(operationsState!=='ready'){
      const feedback=node('p','ledger-empty',operationsState==='loading'?'正在读取操作历史…':operationsState);
      feedback.setAttribute('role','status');operations_section.append(feedback);return;
    }
    if(!operations.length){
      operations_section.append(node('p','ledger-empty','这个项目还没有可撤销的合并或删除操作。做过一次合并或删除之后，这里会出现「撤销」按钮。'));
      return;
    }
    operations.forEach((operation,index)=>{
      const row=node('div','ledger-operation'+(operation.metadata?.operation==='undo'?' is-reversal':''));
      const kind=operation.metadata?.operation||'操作';
      const label={'merge':'合并实体','delete':'软删除','undo':'撤销过的一次操作','revise':'修订',
        'reclassify':'迁到新本体'}[kind]||kind;
      const note=kind==='undo'?'再撤销 = 把这次撤销回退（等于重新做一次被撤销的操作）':'';
      const heading=node('div','ledger-operation-heading'),info=node('div','ledger-operation-summary');
      info.append(node('b',null,label),
        node('small',null,`${window.DisplayTime.format(operation.recorded_at)} · 影响 ${(operation.metadata?.before||[]).length} 条记录${note?' · '+note:''}`));
      const undo=node('button','secondary admin-only','撤销');undo.type='button';
      undo.dataset.undoOperation=String(operation.metadata?.operation_id||'');
      undo.title='把这次操作影响到的记录整批恢复到操作之前（版本 +1，历史仍可查）';
      undo.disabled=!operation.metadata?.operation_id;
      undo.onclick=()=>undoOperation(operation.metadata?.operation_id);
      const [detail,body]=operationDetailControl(operation,index);
      const actions=node('div','ledger-operation-actions');actions.append(detail,undo);
      heading.append(info,actions);row.append(heading,body);
      operations_section.append(row);
    });
  }
  function operationDetailControl(operation,index){
    const p=current,serial=operationsRequest,id=operation.metadata?.operation_id;
    const button=node('button','secondary','查看详情'),body=node('div','ledger-operation-details');
    button.type='button';body.id='ledger-operation-detail-'+index;body.hidden=true;
    button.setAttribute('aria-controls',body.id);button.setAttribute('aria-expanded','false');
    let loaded=false,loading=false;
    const accepts=()=>body.isConnected&&p===current&&serial===operationsRequest&&operationsDrawer?.dialog.open;
    const load=async()=>{
      if(!accepts()||loading)return;
      const before=operation.metadata?.before||[];
      if(!id){renderOperationDetail(body,{before});loaded=true;return;}
      loading=true;
      const progress=node('p',null,'正在读取操作详情…');progress.setAttribute('role','status');body.replaceChildren(progress);
      try{
        const base='/api/projects/'+encodeURIComponent(p);
        const result=await api(base+'/operations/'+encodeURIComponent(id),undefined,'GET').catch(error=>{
          if(error.status!==404||error.message!=='Not Found')throw error;
          return readOperationHistory(base,id,before,operation.metadata?.operation,accepts);
        });
        if(accepts()){renderOperationDetail(body,result,{projectId:p,accepts});loaded=true;}
      }catch(error){
        if(!accepts())return;
        const message=node('p','error','操作详情读取失败：'+error.message);message.setAttribute('role','alert');
        const retry=node('button','secondary','重试读取详情');retry.type='button';retry.onclick=load;
        const fallback=node('div');renderOperationDetail(fallback,{before},{missingAfter:'操作后快照暂不可读取。'});
        body.replaceChildren(message,retry,fallback);
      }finally{loading=false;}
    };
    button.onclick=()=>{
      const expanded=body.hidden;body.hidden=!expanded;
      button.textContent=expanded?'收起详情':'查看详情';button.setAttribute('aria-expanded',String(expanded));
      if(expanded&&!loaded)void load();
    };
    return [button,body];
  }
  async function readOperationHistory(base,id,before,kind,accepts){
    const after=[],batchSize=6;
    for(let offset=0;offset<before.length&&accepts();offset+=batchSize){
      const snapshots=await Promise.all(before.slice(offset,offset+batchSize).map(async old=>{
        try{
          const data=await api(base+'/records/'+encodeURIComponent(old.id)+'/history',undefined,'GET');
          // History is ascending. Later edits can preserve the original operation marker.
          return (data.versions||[]).find(row=>row.version>(old.version??0)&&row.metadata?._operation_id===id);
        }catch(error){if(error.status!==404)throw error;}
      }));
      after.push(...snapshots.filter(Boolean));
    }
    const redirects=kind==='merge'?Object.fromEntries(after
      .filter(row=>row.kind==='entity'&&row.metadata?._deleted&&row.metadata.merged_into)
      .map(row=>[row.id,row.metadata.merged_into])):{};
    return {before,after,redirects};
  }
  async function readOriginalOperationSources(projectId,requests,accepts){
    const base='/api/projects/'+encodeURIComponent(projectId)+'/assertions/';
    const batchSize=6;
    for(let offset=0;offset<requests.length&&accepts();offset+=batchSize){
      await Promise.all(requests.slice(offset,offset+batchSize).map(async ({assertionId,target,fallback})=>{
        try{
          const result=await api(base+encodeURIComponent(assertionId)+'/evidence',undefined,'GET');
          if(!accepts())return;
          const document=result.document;
          target.textContent=(document?.source_content==='full_version'&&document.title)||fallback||'该记录的原始出处不可用。';
          const location=result.source_location;
          if(location?.document_version_id&&window.SourceReader){
            const open=node('button','secondary button-inline-action','查看原文');open.type='button';
            open.onclick=()=>{if(accepts())void window.SourceReader.open({projectId,versionId:location.document_version_id,location,assertionId});};
            target.after(open);
          }
        }catch{
          if(accepts())target.textContent=fallback||'原始出处读取失败。';
        }
      }));
    }
  }
  function renderOperationDetail(body,{before=[],after=[],redirects={}},
      {missingAfter='操作后快照未保存。',projectId,accepts}={}){
    const prior=new Map(before.map(row=>[row.id,row])),saved=new Map(after.map(row=>[row.id,row]));
    const recordIds=new Set([...prior.keys(),...saved.keys()]);
    const titleOf=id=>(prior.get(id)||saved.get(id))?.text||id;
    const nameOf=id=>{
      const name=titleOf(id);
      return name&&name!==id?`${name}（${id}）`:id;
    };
    const revision=row=>row.version==null?'修订号未知':`r${row.version}`;
    const state=row=>{
      if(row.metadata?._deleted)return row.metadata.merged_into?'已停用':'已软删除';
      return row.metadata?._quarantined?'待属性冲突审核':'未停用';
    };
    const metadataKeys=new Set(['_operation_id','_deleted','_quarantined','applicability','aliases','merged_into','superseded_by_attribute','merge_backend','merge_advice']);
    const extraMetadata=row=>Object.fromEntries(Object.entries(row.metadata||{}).filter(([key])=>!metadataKeys.has(key)));
    const valueText=value=>value==null||value===''?'—':Array.isArray(value)&&value.every(item=>typeof item==='string')
      ?value.join('、')||'—':typeof value==='object'?JSON.stringify(value,null,2):String(value);
    const time=value=>window.DisplayTime.format(value,'—');
    const applicability=row=>row.applicability??row.metadata?.applicability;
    const scopeText=value=>window.ApplicabilityUI?.describe?.({applicability:value})||valueText(value);
    const fields=[
      ['状态',state],['名称 / 正文',row=>row.text],['类型',row=>row.type],['本体归属',row=>row.ontology_id],
      ['起点',row=>row.kind==='relation'?row.subject_id:null,nameOf],['终点',row=>row.object_id,nameOf],
      ['所属实体',row=>row.kind==='attribute'?row.subject_id:null,nameOf],
      ['属性值',row=>row.value],['数据类型',row=>row.datatype],['来源',row=>row.source_id,nameOf],
      ['适用范围',applicability,scopeText],['生效时间',row=>row.valid_from,time],['失效时间',row=>row.valid_until,time],
      ['合并后使用',row=>row.metadata?.merged_into,nameOf],['替代属性',row=>row.metadata?.superseded_by_attribute,nameOf],
      ['别名',row=>row.metadata?.aliases||[]],['属性数据',row=>row.properties||{}],['其他元数据',extraMetadata],
    ];
    body.replaceChildren();
    const mergedInto=new Map(),sourceRequests=[];
    for(const [from,to] of Object.entries(redirects)){
      if(!mergedInto.has(to))mergedInto.set(to,new Set());
      mergedInto.get(to).add(from);
    }
    for(const [to,duplicates] of mergedInto){
      const keptTitle=titleOf(to);
      const otherTitles=[...new Set([...duplicates].map(titleOf))].filter(title=>title!==keptTitle);
      const impacts=[`停用 ${duplicates.size} 条重复记录${otherTitles.length?`（${otherTitles.join('、')}）`:''}`];
      let relations=0,attributes=0,pendingAttributes=0;
      for(const next of after){
        if(next.metadata?._deleted)continue;
        const old=prior.get(next.id);
        const movedSubject=duplicates.has(old?.subject_id)&&next.subject_id===to;
        const movedObject=duplicates.has(old?.object_id)&&next.object_id===to;
        if(next.kind==='relation'&&(movedSubject||movedObject))relations++;
        if(next.kind==='attribute'&&movedSubject){
          if(next.metadata?._quarantined)pendingAttributes++;
          else attributes++;
        }
      }
      if(relations)impacts.push(`转接 ${relations} 条关系`);
      if(attributes)impacts.push(`归入 ${attributes} 条属性`);
      if(pendingAttributes)impacts.push(`${pendingAttributes} 条属性待审核`);
      const hasSameName=[...duplicates].some(id=>titleOf(id)===keptTitle);
      const heading=hasSameName&&!otherTitles.length?`合并了 ${duplicates.size+1} 条同名记录「${keptTitle}」`:`合并后继续使用「${keptTitle}」`;
      body.append(node('p','ledger-operation-direction',heading),
        node('p','ledger-operation-context',impacts.join(' · ')));
      if(hasSameName){
        const sources=node('ul','ledger-operation-source-roles');
        for(const id of [to,...duplicates]){
          const entry=node('li'),role=id===to?'合并后继续使用':'停用的重复记录';
          const metadata=prior.get(id)?.metadata;
          const fallback=metadata?.document_title||metadata?.source_file;
          const assertionId=metadata?.discovery_candidate_id||metadata?.discovery_candidate_ids?.[0];
          const canRead=projectId&&typeof assertionId==='string'&&assertionId;
          const title=node('span','ledger-operation-source-title',canRead?'正在读取原始出处…':fallback||'该记录没有留档原始出处。');
          entry.append(node('b',null,titleOf(id)===keptTitle?role:`${role} · ${titleOf(id)}`),title);
          if(canRead)sourceRequests.push({assertionId,target:title,fallback});
          sources.append(entry);
        }
        body.append(sources);
      }
    }
    if(!recordIds.size){body.append(node('p','subtle','这条操作没有保存记录快照。'));return;}
    body.append(node('p','ledger-operation-diff-caption',after.length?'操作前 → 操作后':missingAfter));
    const list=node('ul','ledger-operation-records');
    for(const id of recordIds){
      const old=prior.get(id),next=saved.get(id),record=old||next;
      const entry=node('li');
      const kind=kinds[record.kind]||(record.kind==='document'?'文档':record.kind||'记录');
      const versions=old&&next?`${revision(old)} → ${revision(next)}`:revision(record);
      const type=record.type&&labelOf(record.type);
      const scope=window.ApplicabilityUI?.describe?.(record);
      const source=record.metadata?.document_title||record.metadata?.source_file;
      const context=[type,scope,source&&`来源「${source}」`].filter(Boolean).join(' · ');
      entry.append(node('b',null,record.text||id));
      if(context)entry.append(node('p','ledger-operation-context',context));
      entry.append(node('small',null,`${kind} · ${id} · ${versions}`));
      if(old&&next){
        const changes=node('dl','ledger-operation-changes');
        for(const [label,read,format=valueText] of fields){
          const from=read(old),to=read(next);
          if(JSON.stringify(from??null)===JSON.stringify(to??null))continue;
          const pair=node('dd');
          pair.append(node('span',null,format(from)??'—'),node('span','ledger-operation-arrow','→'),node('span',null,format(to)??'—'));
          changes.append(node('dt',null,label),pair);
        }
        entry.append(changes.childElementCount?changes:node('small',null,'仅生成新修订。'));
      }else if(after.length){
        entry.append(node('small',null,old?'这条记录的操作后快照不可用。':'这条记录的操作前快照不可用。'));
      }
      list.append(entry);
    }
    body.append(list);
    if(sourceRequests.length)void readOriginalOperationSources(projectId,sourceRequests,accepts);
  }
  function openDeleteRow(row,button){
    const p=current,key=JSON.stringify([p,row.id]);
    const previous=$('ledger-delete-confirmation');
    if(previous?.open||!p||!visible()||!rows.includes(row)||pendingDeletes.has(key)||!window.Auth?.isAdmin?.()||scope()?.known_at)return;
    previous?.remove();
    const serial=request,stamp=JSON.stringify(readCriteria()),ticket=window.WorkspaceContext?.ticket(p,'records');
    const label=String(row.text||'').trim().replace(/\s+/g,' ')||row.id;
    const name=label.length>70?label.slice(0,70)+'…':label;
    const impact=row.kind==='entity'?'该实体的关联关系和属性也会一并删除。':'';
    const dialog=node('dialog');dialog.id='ledger-delete-confirmation';
    dialog.setAttribute('aria-labelledby','ledger-delete-title');
    dialog.setAttribute('aria-describedby','ledger-delete-target ledger-delete-impact');
    dialog.innerHTML='<h2 id="ledger-delete-title"></h2><p id="ledger-delete-target"></p><p id="ledger-delete-impact"></p>'
      +'<p class="ledger-delete-error" role="alert" hidden></p><div class="ledger-delete-actions">'
      +'<button type="button" class="secondary" autofocus>取消</button><button type="button" class="danger">确认删除</button></div>';
    dialog.querySelector('h2').textContent=`删除${kinds[row.kind]}？`;
    dialog.querySelector('#ledger-delete-target').textContent=name;
    dialog.querySelector('#ledger-delete-impact').textContent=impact+'可在「可撤销的操作」中恢复。';
    const feedback=dialog.querySelector('[role="alert"]'),cancel=dialog.querySelector('.secondary'),confirm=dialog.querySelector('.danger');
    const showError=message=>{feedback.textContent=message;feedback.hidden=false;};
    cancel.onclick=()=>dialog.close();
    dialog.addEventListener('close',()=>dialog.remove(),{once:true});
    dialog.addEventListener('cancel',event=>{if(pendingDeletes.has(key))event.preventDefault();});
    confirm.onclick=async()=>{
      if(!dialog.open||confirm.disabled||pendingDeletes.has(key))return;
      if(!guard(serial,p,stamp,ticket)||!window.Auth?.isAdmin?.()||scope()?.known_at){
        showError('项目、查询范围或操作权限已变化，请取消后重新选择记录。');confirm.disabled=true;return;
      }
      feedback.hidden=true;pendingDeletes.add(key);button.disabled=cancel.disabled=confirm.disabled=true;
      confirm.textContent='正在删除…';
      try{
        const result=await api('/api/projects/'+encodeURIComponent(p)+'/delete',{record_id:row.id,expected_version:row.version});
        if(dialog.open)dialog.close();
        if(p!==current)return;
        let refreshFailed;
        try{
          refreshFailed=window.KnowledgeChanges
            ?await window.KnowledgeChanges.notify({projectId:p,records:result.records||[],kind:'delete'})
            :visible()&&(await loadPage())===false;
        }catch{refreshFailed=true;}
        if(p===current)status(`已删除 ${result.deleted} 条记录，可在「可撤销的操作」中恢复。`+
          (refreshFailed?' 部分视图刷新失败，请重试刷新。':''));
      }catch(error){
        if(dialog.open)showError('删除失败：'+error.message);
        else if(p===current)status('删除失败：'+error.message,true);
      }finally{
        pendingDeletes.delete(key);button.disabled=cancel.disabled=confirm.disabled=false;confirm.textContent='确认删除';
      }
    };
    document.body.append(dialog);dialog.showModal();
  }
  async function undoOperation(operationId){
    if(!operationId)return;
    if(!window.Auth?.isAdmin?.()){status('只有管理员可以撤销治理操作',true);return;}
    if(!window.confirm('撤销这次操作会把受影响的记录恢复到操作之前（产生新版本，历史不丢）。继续？'))return;
    const p=current,serial=request;
    try{
      const result=await api('/api/projects/'+encodeURIComponent(p)+'/operations/'+encodeURIComponent(operationId)+'/undo',{});
      const refreshFailed=await window.KnowledgeChanges?.notify({projectId:p,records:result.records||[],kind:'undo'});
      if(p!==current)return;
      const message=`已撤销：恢复 ${result.restored} 条记录到这次操作之前。`+(refreshFailed?' 部分视图刷新失败，请重试刷新。':'');
      if(operationsDrawer?.dialog.open)operationsFeedback.textContent=message;
      status(message);
      if(!window.KnowledgeChanges)await load();
      if(p===current&&operationsDrawer?.dialog.open)await loadOperations();
    }catch(error){
      if(p!==current||serial!==request)return;
      const message='撤销失败：'+error.message;
      if(operationsDrawer?.dialog.open)operationsFeedback.textContent=message;
      status(message,true);
    }
  }
  /* 「还有知识挂在旧本体版本上」：只在真有时给**一行**真话，并且说清去哪儿处理。
     三态照旧：读不到就什么都不说（不编数字），0 也不显示（那本来就是最正常的情况）。
     为什么台账不在这里迁：迁移是**本体版本**的事，触发点是「本体建模层」发布新版本的那一刻
     （那边发完就告诉你还差多少条、给一个可撤销的迁移按钮）。台账这一页只做「具体的东西」的
     查 / 改 / 并重复项 / 撤销 —— 用户原话：「这块是为了展示什么的，感觉也不需要吧」。 */
  function renderStaleNotice(){
    if(!stale_notice)return;
    const plan=reclassifyPlan;
    if(!plan||!plan.stale_records){stale_notice.hidden=true;stale_notice.replaceChildren();return;}
    const migratable=plan.migratable_records||0,unmapped=plan.unmapped_records||0;
    stale_notice.hidden=false;
    stale_notice.replaceChildren(
      node('b',null,`另有 ${plan.stale_records} 条知识还挂在旧本体版本上`),
      node('span',null,`（${migratable} 条能搬到 ${plan.current_version||'当前版本'}${unmapped?`，${unmapped} 条在新本体里没有去处`:''}）。`
        +'它们能查、能用，只是类型还是旧结构。要不要搬，去「本体建模层」发布新版本那一步处理（迁移可整批撤销）。'));
  }

  const readCriteria=()=>({...scope(),...versionFields(),kinds:[view],...(exactLedgerId
    ? {record_ids:[exactLedgerId]} : {query:$('record-search').value.trim()})});
  function ownsCriteria(p,stamp,ticket){return visible()&&p===current&&stamp===JSON.stringify(readCriteria())
    &&(!ticket||window.WorkspaceContext.accepts(ticket,p,'records'));}
  function guard(serial,p,stamp,ticket){return serial===request&&ownsCriteria(p,stamp,ticket);}
  async function loadCounts(p,criteria,stamp,ticket){
    const serial=countRequest,selected=criteria.kinds[0];
    try{
      const result=await api('/api/projects/'+encodeURIComponent(p)+'/records/counts',criteria);
      if(serial!==countRequest||!ownsCriteria(p,stamp,ticket))return;
      const count=result.counts?.[selected];
      if(Number.isFinite(count))pageCounts.set(selected,count);
    }catch{
      if(serial!==countRequest||!ownsCriteria(p,stamp,ticket))return;
    }
    total=pageCounts.get(selected)??null;countState='idle';if(!loading)renderPageTotals();
  }
  async function pageAssertions(p,visible,accepts){
    const items=[],failures=new Set(),incomplete=new Set();
    for(let index=0;index<visible.length&&accepts();index+=100){
      const batch=visible.slice(index,index+100);
      try{
        const result=await api('/api/projects/'+encodeURIComponent(p)+'/assertions/batch',{record_ids:batch.map(row=>row.id)});
        if(!accepts())break;
        for(const row of batch){
          const found=result.assertions_by_record?.[row.id]||[];items.push(...found);
          const metadata=row.metadata||{},candidateIds=[metadata.discovery_candidate_id,...(metadata.discovery_candidate_ids||[])].filter(Boolean);
          if(candidateIds.some(id=>!found.some(item=>item.id===id))||result.truncated_record_ids?.includes(row.id))incomplete.add(row.id);
        }
      }catch{for(const row of batch)failures.add(row.id);}
    }
    return {byId:new Map(items.map(item=>[item.id,item])),failures,incomplete,
      byCanonical:items.reduce((acc,item)=>{if(item.canonical_record_id){if(!acc.has(item.canonical_record_id))acc.set(item.canonical_record_id,[]);acc.get(item.canonical_record_id).push(item);}return acc;},new Map())};
  }
  async function pageReferences(p,visible,criteria,accepts){
    const ids=[...new Set(visible.flatMap(row=>[row.subject_id,row.object_id,row.kind==='chunk'?row.source_id:null]).filter(Boolean))],found=[];
    for(let index=0;index<ids.length&&accepts();index+=100){try{
      const result=await api('/api/projects/'+encodeURIComponent(p)+'/records/page',{
        valid_at:criteria.valid_at||null,known_at:criteria.known_at||null,include_unknown:true,
        record_ids:ids.slice(index,index+100),limit:100,include_total:false,
      });
      if(!accepts())break;
      found.push(...(result.records||[]).filter(record=>!record.metadata?._deleted));
    }catch{/* A missing reference remains an explicit ID in the table. */}}
    return found;
  }
  async function loadPage(direction,{reuseCounts=false}={}){
    if(!visible())return false;
    clearTimeout(searchTimer);const serial=++request,p=current,criteria=readCriteria(),stamp=JSON.stringify(criteria),ticket=window.WorkspaceContext?.ticket(p,'records');
    const {kinds,query,record_ids,...recordScope}=criteria;
    if(!direction)countRequest++;
    if(!p){pager?.invalidate();rows=[];rowEnrichments=[];total=0;countState='idle';pageCounts.clear();renderTabs();$('record-count').textContent='';host.innerHTML='<div class="record-empty">请先在左侧选择项目</div>';return;}
    if(!window.RecordCreate?.createPager){host.textContent='记录分页组件未加载，请刷新页面重试。';return false;}
    pager??=window.RecordCreate.createPager(body=>api('/api/projects/'+encodeURIComponent(current)+'/records/page',body));
    loading=true;host.setAttribute('aria-busy','true');$('record-count').textContent='正在查询…';
    try{
      if(!direction){
        const scopeStamp=JSON.stringify([p,recordScope,query,record_ids]);
        if(!reuseCounts||scopeStamp!==countScopeStamp)pageCounts.clear();
        countScopeStamp=scopeStamp;total=pageCounts.get(view)??null;countState=total===null?'loading':'idle';
        renderTabs();rows=[];rowEnrichments=[];assertions=null;host.innerHTML='<div class="record-empty" role="status">正在读取服务端分页…</div>';
      }
      const result=await (direction==='next'?pager.next():direction==='previous'?pager.previous():pager.load({...criteria,include_total:false}));
      if(!guard(serial,p,stamp,ticket)||!result)return;
      rows=result.records;loadedScope=JSON.parse(JSON.stringify(recordScope));page=result.page;assertions=null;
      endpointNames=new Map(Object.entries(result.endpoint_names||{}));
      if(!direction&&(record_ids||!result.next_cursor)){total=rows.length;pageCounts.set(view,total);countState='idle';}
      // Exact navigation pins a globally unique record ID to its known kind.
      if(record_ids)for(const kind of VIEW_ORDER)if(kind!==view)pageCounts.set(kind,0);
      // Keep only bounded visible records in the ledger cache; other readers may own node caches separately.
      wb.records=new Map(rows.map(row=>[row.id,row]));loading=false;syncKindSelect();render();
      const accepts=()=>guard(serial,p,stamp,ticket);
      if(!accepts())return;
      const versionsReady=ontology?null:api('/api/projects/'+encodeURIComponent(p)+'/ontologies?metadata_only=true',undefined,'GET')
        .catch(()=>null).then(versions=>{
          if(!accepts())return;
          if(versions){
            ontology=buildOntology(versions.versions||[]);
            for(const row of rowEnrichments)row.refreshOntology();
          }
          renderOntologyFilter();
        });
      const assertionsReady=pageAssertions(p,rows,accepts).then(lineage=>{
        if(!accepts())return;
        assertions=lineage;
        for(const row of rowEnrichments)row.refreshSupport();
      });
      const referencesReady=result.endpoint_names==null?pageReferences(p,rows,criteria,accepts).then(references=>{
        if(!accepts())return;
        for(const record of references)wb.records.set(record.id,record);
        let labelsChanged=false;
        for(const row of rowEnrichments){
          for(const update of row.labelUpdates)labelsChanged=update()||labelsChanged;
        }
        if(labelsChanged)syncExcerptVisibility();
      }):null;
      if(!direction&&countState==='loading')void loadCounts(p,criteria,stamp,ticket);
      await Promise.all([versionsReady,assertionsReady,referencesReady]);
      if(!accepts())return;
      if(pendingLedgerFocus){const id=pendingLedgerFocus;pendingLedgerFocus=null;locateLedgerRow(id);}
      return true;
    }catch(error){if(guard(serial,p,stamp,ticket)){rowEnrichments=[];$('record-count').textContent='';host.textContent='读取失败：'+error.message+'；可点击“刷新列表”重试。';status(error.message,true);}return false;}
    finally{if(serial===request){loading=false;host.setAttribute('aria-busy','false');}}
  }
  async function load(){
    if(!visible())return false;
    pager?.invalidate();ontology=null;reclassifyPlan=undefined;
    pendingFeedback.textContent='';modelFeedback.textContent='';duplicateFeedback.textContent='';
    if(governanceDrawer?.dialog.open&&!reviews_section.hidden&&window.EntityGovernance)
      void window.EntityGovernance.mount(reviews_section,{reload:load});
    else reviews_section.replaceChildren();
    renderStaleNotice();if($('operations'))$('operations').replaceChildren();return loadPage();
  }
  function openOperations(trigger){
    if(openDrawer(operationsDrawer,trigger)){
      operationsFeedback.textContent='';
      return loadOperations();
    }
  }
  async function loadOperations(){
    operations=[];operationsState=current?'loading':'请先在左侧选择项目。';renderOperations();
    if(!current)return;
    const p=current,serial=++operationsRequest;try{
      const result=await api('/api/projects/'+encodeURIComponent(p)+'/operations',undefined,'GET');
      if(p!==current||serial!==operationsRequest||!operationsDrawer?.dialog.open)return;
      operations=(result.operations||[]).filter(item=>item.metadata?.operation).sort((a,b)=>String(b.metadata.created_at||b.recorded_at||'').localeCompare(String(a.metadata.created_at||a.recorded_at||'')));
      operationsState='ready';renderOperations();
    }catch(error){if(p===current&&serial===operationsRequest&&operationsDrawer?.dialog.open){operationsState='操作历史读取失败：'+error.message;renderOperations();}}
  }
  async function loadGovernanceInfo(kind){
    const feedback={duplicates:duplicateFeedback,pending:pendingFeedback,reclassify:modelFeedback}[kind];
    if(!current){feedback.textContent='请先在左侧选择项目。';return;}
    feedback.textContent='正在读取…';
    const p=current,serial=request,path={duplicates:'duplicate-groups',pending:'structure-pending',reclassify:'reclassify'}[kind];
    try{const data=await api('/api/projects/'+encodeURIComponent(p)+'/'+path,undefined,'GET');if(p!==current||serial!==request)return;
      if(kind==='duplicates'){
        const duplicates=data.groups||[];
        feedback.textContent=duplicates.length?`找到 ${duplicates.length} 组同名同类型实体。`:'没有找到同名同类型实体。';
        if(duplicates.length)renderDuplicateGroups?.(duplicates);
        else $('resolve-result').replaceChildren();
      }
      if(kind==='pending'){
        const count=data.pending_structure;
        feedback.textContent=typeof count==='number'?'当前没有待建模概念。':'暂时读不到待建模概念。';
        if(typeof count==='number'&&count>0){
          const openIntake=tool('ledger-open-pending','前往本体建模层处理',async()=>{
            const project=current;modelDrawer.close({restoreFocus:false});window.showTab?.('ontology-model');
            try{
              if(!window.OntologyIntake)throw Error('结构候选模块尚未就绪，请刷新页面。');
              await window.OntologyIntake.open({projectId:project});
            }catch(error){status(error.message,true);}
          });
          feedback.textContent=`有 ${count} 个概念待建模。`;
          const examples=(data.terms||[]).slice(0,3).map(item=>labelOf(item.term)).filter(Boolean);
          if(examples.length)feedback.append(node('p',null,examples.join('、')));
          feedback.append(openIntake);
        }
      }
      if(kind==='reclassify'){
        reclassifyPlan=typeof data.stale_records==='number'?data:null;renderStaleNotice();
        for(const row of rowEnrichments)row.refreshMigration();
        feedback.textContent=!reclassifyPlan?'暂时读不到本体归属信息。':data.stale_records?'':'当前没有待迁移的旧本体归属记录。';
      }
    }catch(error){
      if(p===current&&serial===request){
        feedback.textContent='治理信息读取失败：'+error.message;
      }
    }
  }
  window.focusLedgerRecord=async record=>{
    const id=typeof record==='string'?record:record?.id;if(!id)return;
    const p=current;let kind=typeof record==='string'?null:record.kind;
    if(!kind){try{const row=await api('/api/projects/'+encodeURIComponent(p)+'/records/'+encodeURIComponent(id),undefined,'GET');if(p!==current)return;kind=row.kind;}catch(error){status('定位失败：'+error.message,true);return;}}
    if(!VIEW_ORDER.includes(kind))return;view=kind;syncKindSelect();renderTabs();pendingLedgerFocus=exactLedgerId=id;
    $('record-search').value=id;document.querySelector('[data-tab="records"]')?.click();
  };
  function locateLedgerRow(id){
    if(!rows.some(row=>row.id===id)){status('当前台账范围内未找到这条记录，请检查业务时间、本体和筛选条件。',true);return;}
    requestAnimationFrame(()=>requestAnimationFrame(()=>{const tr=host.querySelector('[data-record-id="'+CSS.escape(id)+'"]');if(!tr)return;
      tr.scrollIntoView({block:'center',behavior:'smooth'});tr.classList.add('ledger-row-located');window.setTimeout(()=>tr.classList.remove('ledger-row-located'),1800);}));
  }
  $('record-search-submit').onclick=()=>loadPage();
  $('record-search').oninput=()=>{pendingLedgerFocus=exactLedgerId=null;clearTimeout(searchTimer);searchTimer=setTimeout(()=>void loadPage(),350);};
  $('record-search').onkeydown=event=>{if(event.key==='Enter'){event.preventDefault();void loadPage();}};
  $('record-kind').onchange=()=>setView($('record-kind').value);
  $('record-ontology').onchange=()=>{
    const value=$('record-ontology').value;
    if(value==='unknown')wb.setVersionContext({ontologyScope:'unknown',ontologyIds:null,ontologyVersion:null,source:'knowledge-ledger'});
    else if(value.startsWith('id:')){
      const id=value.slice(3),release=ontology?.byId.get(id);
      wb.setVersionContext({ontologyScope:'ids',ontologyIds:[id],ontologyVersion:release?.version??null,source:'knowledge-ledger'});
    }else wb.setVersionContext({ontologyScope:'all',ontologyIds:null,ontologyVersion:null,source:'knowledge-ledger'});
  };
  document.addEventListener('version-context:changed',()=>{
    renderOntologyFilter();
    if(!tab.classList.contains('hidden'))load();
  });
  $('load-records').onclick=load;
  /* 「操作历史」按钮（在合并步骤里）不再摆第二份列表：合并/删除之后要撤销，去台账那一节。
     旧实现把同样的东西渲染进 #operations（一个隐藏节点），于是同一个动作有了两个入口 —— 正是用户说的"环节冲突"。 */
  $('load-operations').onclick=()=>openOperations(operationsButton);
  document.querySelector('[data-tab="records"]').addEventListener('click',load);
  document.addEventListener('workspace:page-changed',()=>{
    // Every visit has its own request generation, including a leave-and-return
    // before the old response finishes or navigation without a menu click.
    $('ledger-delete-confirmation')?.close?.();
    request++;countRequest++;pager?.invalidate();clearTimeout(searchTimer);loading=false;host.setAttribute('aria-busy','false');
  });
  $('project').addEventListener('change',()=>{
    $('ledger-delete-confirmation')?.close?.();
    request++;countRequest++;operationsRequest++;pager?.invalidate();clearTimeout(searchTimer);
    rows=[];rowEnrichments=[];total=0;ontology=null;assertions=null;endpointNames=new Map();operations=[];pendingLedgerFocus=exactLedgerId=null;reclassifyPlan=undefined;
    $('record-search').value='';
    if(governance){
      for(const id of ['resolve-text','keep-id','drop-id','alias-name'])$(id).value='';
      $('merge-confirm').checked=false;
    }
    syncKindSelect();if(visible())load();
  });
  window.refreshKnowledgeLedger=async detail=>visible()?(await (detail?.preserveGovernance?loadPage():load()))!==false:true;
  document.addEventListener('records:created',event=>{if(!window.KnowledgeChanges&&event.detail?.projectId===current&&!tab.classList.contains('hidden'))void loadPage();});
  document.addEventListener('workspace:scope-changed',event=>{
    if(event.detail?.page==='records'&&!tab.classList.contains('hidden'))void load();
  });
})();
