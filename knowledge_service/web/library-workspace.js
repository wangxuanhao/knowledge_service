// 工作台布局复用原有上传控件及提交处理，移动节点时保留已经绑定的交互。
/* Layout adapter only: original upload nodes and server submission remain authoritative. */
(function(root,factory){
  const api=factory(root);
  if(typeof module==='object'&&module.exports)module.exports=api;
  else root.LibraryWorkspace=api.init();
})(typeof window==='object'?window:globalThis,root=>{
  function createState({canWrite=()=>false,clear=()=>{}}={}){
    let owner=null,active=false,mode='upload',draftMode='upload',step=0,generation=0;
    const snapshot=()=>({project:owner,active,mode,step,generation});
    return {
      snapshot,
      open(next,project){
        if(next===undefined)next=owner===project?draftMode:'upload';
        if(!['upload','batches','structured'].includes(next))throw Error('未知资料操作');
        if(!project)throw Error('请先选择项目');
        if(next!=='batches'&&!canWrite())throw Error('只有管理员可以添加资料或导入记录');
        if(owner&&owner!==project){clear();step=0;draftMode='upload';}
        if(next!=='batches')draftMode=next;
        owner=project;active=true;mode=next;generation++;return snapshot();
      },
      step(value){step=Math.max(0,Math.min(2,Number(value)||0));return snapshot();},
      close(){active=false;generation++;},
      projectChanged(project){active=false;generation++;if(owner&&owner!==project){clear();step=0;draftMode='upload';}owner=project||null;},
      ticket(){return {project:owner,generation};},
      accepts(ticket,project){return Boolean(active&&ticket&&ticket.project===project&&owner===project&&ticket.generation===generation);},
    };
  }
  function init(){
    const document=root.document,get=id=>document.getElementById(id),host=get('tab-ingest');
    let preparation=null,preparationHost=null,noticeTimer=null;
    const node=(tag,css,text)=>{const e=document.createElement(tag);if(css)e.className=css;if(text!==undefined)e.textContent=text;return e;};
    const button=(text,fn,css='secondary')=>{const e=node('button',css,text);e.type='button';e.onclick=fn;return e;};
    const project=()=>typeof current==='string'?current:'';
    const panel=host.querySelector('.document-upload-panel'),batches=get('ingest-batches'),structured=host.querySelector('.structured-import');
    host.firstElementChild.hidden=true;
    const state=createState({canWrite:()=>Boolean(root.Auth?.isAdmin?.()),clear(){
      root.DocumentUploadQueue?.clear();
      for(const id of ['doc-title','doc-meta','doc-platforms','doc-businesses','doc-audiences','doc-published-at','doc-valid-from','doc-valid-until'])get(id).value='';
      const timeMode=get('doc-time-mode');
      if(timeMode){timeMode.value='auto';timeMode.dispatchEvent(new Event('change'));}
      for(const name of ['platforms','businesses','audiences']){const select=get('doc-'+name+'-mode');select.value='unknown';select.dispatchEvent(new Event('change'));}
      get('batch').value=initialBatch;get('doc-submit-results').replaceChildren();
    }});
    const initialBatch=get('batch').value;
    const shell=root.WorkspaceDrawers.create({id:'library-workspace-drawer',title:'上传平台规则',
      description:'选好文件后，可配置资料字段和处理方式。',content:host,dismissOnBackdrop:false,
      onClose(){if(typeof closeChunkPreview==='function')closeChunkPreview();preparation?.close();const previous=state.snapshot();state.close();host.classList.add('hidden');root.IngestBatches?.visibilityChanged();notice.textContent='';
        if(previous.mode==='batches')void root.SourcesView?.refreshProcessing?.(previous.project);}});
    const title=get('library-workspace-drawer-title');
    const description=get('library-workspace-drawer-description');
    const nav=node('nav','library-workspace-nav');nav.setAttribute('aria-label','资料操作');
    const sections={upload:node('section','library-operation'),batches:node('section','library-operation'),structured:node('section','library-operation')};
    const tabs={};
    tabs.batches=button('处理批次',()=>open('batches',{materialCategory:uploadMaterial}));
    tabs.drafts=button('上传草稿与解析',()=>open('upload',{progress:true,materialCategory:uploadMaterial}),'secondary admin-only');
    tabs.upload=button('上传平台规则',()=>open('upload',{materialCategory:uploadMaterial}),'secondary admin-only');
    tabs.structured=button('结构化导入',()=>open('structured',{materialCategory:uploadMaterial}),'secondary admin-only');
    for(const [key,tab] of Object.entries(tabs)){tab.dataset.libraryView=key;nav.append(tab);}
    sections.upload.append(panel);sections.batches.append(batches);
    host.querySelector('.ingest-results-bar').hidden=true;
    structured.open=true;structured.querySelector('summary').hidden=true;sections.structured.append(structured);
    const note=node('p','subtle','导入结构化记录会执行整批校验；已有记录请到知识台账修订。');sections.structured.prepend(note);
    const notice=node('p','library-workspace-notice');notice.id='library-workspace-notice';notice.setAttribute('role','status');notice.setAttribute('aria-live','polite');
    const context=node('p','library-project-context');context.id='library-project-context';
    host.append(nav,context,notice,...Object.values(sections));
    const taskLink=button('查看全部后台任务 ↗',async()=>{
      shell.close({restoreFocus:false});
      await root.KnowledgeNavigation.open('jobs',{projectId:project()});
    });sections.batches.append(taskLink);
    const workspace=panel.querySelector('.document-upload-workspace'),fileMain=panel.querySelector('.document-upload-main'),options=panel.querySelector('.document-options');
    const fileZone=fileMain.querySelector('.document-upload-zone');fileZone.classList.add('library-upload-drop');
    fileZone.append(get('doc-batch-help'));
    const advanced=panel.querySelector('.parse-settings'),actions=panel.querySelector('.document-actions');
    const stages=[0,1,2].map(()=>node('section','library-upload-stage'));
    workspace.append(...stages);
    stages[0].append(fileMain);stages[1].append(get('ingest-mode-slot'),options);
    const summary=node('div','library-upload-confirm');summary.id='library-upload-confirm';summary.setAttribute('aria-live','polite');
    const previews=get('preview-source').closest('.document-preview-actions');
    stages[2].append(node('h3',null,'确认本批处理'),summary,advanced);
    if(previews){
      const hint=node('p','subtle','使用上方切片设置预览已选文件；ZIP 需一包一份资料。预览不会提交或保存文件。');
      stages[2].append(hint,previews);
    }
    stages[2].append(actions);
    const metadata=node('details','library-upload-metadata');metadata.append(node('summary',null,'更多资料字段（Metadata）'));
    const metadataLabel=get('doc-meta').closest('label');metadata.append(metadataLabel,get('doc-meta-help'));options.append(metadata);
    const steps=node('nav','library-upload-steps');steps.setAttribute('aria-label','添加文件步骤');
    const stepButtons=['选择文件','资料与处理方式','确认并处理'].map((text,i)=>{
      const b=button(String(i+1).padStart(2,'0')+'  '+text,()=>setStep(i));b.dataset.uploadStep=i;steps.append(b);return b;
    });
    const selection=node('section','library-upload-selection');selection.id='library-upload-selection';selection.setAttribute('aria-label','本批资料');selection.setAttribute('aria-live','polite');
    const selectionInfo=node('div','library-upload-selection-info'),selectionCount=node('strong'),selectionNames=node('span','library-upload-selection-names');
    const editFiles=button('返回修改文件',()=>{setStep(0);(get('preparation-files')||get('doc-dropzone'))?.focus();});
    selectionInfo.append(selectionCount,selectionNames);selection.append(selectionInfo,editFiles);
    workspace.replaceChildren(...stages);panel.append(steps,selection,workspace);
    const footer=node('div','library-wizard-navigation'),previous=button('上一步',()=>setStep(state.snapshot().step-1)),next=button('下一步：资料与处理方式',()=>setStep(state.snapshot().step+1),'');
    footer.append(previous,next);panel.append(footer);
    get('ingest').textContent='开始处理';
    get('doc-retry-files').textContent='重试前确认';
    get('doc-retry-files').addEventListener('click',event=>{event.preventDefault();event.stopImmediatePropagation();setStep(2);},true);
    // Preview is an existing non-native overlay. Keeping its original node in the
    // top-layer dialog makes it usable without closing or duplicating this form.
    const preview=get('chunk-preview');if(preview)shell.dialog.append(preview);
    get('open-ingest-results').addEventListener('click',()=>shell.close({restoreFocus:false}),true);
    function updateSelection(){
      const rows=root.DocumentUploadQueue?.items?.()||[],names=rows.slice(0,3).map(item=>item.file.name);
      for(const id of ['preview-source','preview-chunks']){
        const control=get(id);if(control)control.disabled=!rows.length||!project();
      }
      selectionCount.textContent=rows.length+' 份资料';
      selectionNames.textContent=names.length?names.join('、')+(rows.length>3?'；另 '+(rows.length-3)+' 份':''):'尚未选择文件';
    }
    function updateSummary(){
      summary.replaceChildren();
      const mode=get('extraction-mode'),modeLabel=mode?.selectedOptions?.[0]?.textContent||'按所选方式处理';
      const rows=[['文件',get('doc-upload-summary').textContent],['处理方式',modeLabel],['本体依据',mode?.value==='documents'?'仅文档问答，无需本体':root.IngestOntology?.state?.().release?.id||'请核对当前处理方式中的本体提示'],
        ['范围与时间',get('doc-time-mode')?.value==='manual'?'按本批手工填写的时间处理；空白生效时间沿用发布时间推定。':
          '留空时间逐份识别，手工填写的时间覆盖本批所有文件；查询页筛选不会写入资料。']];
      for(const [label,value] of rows){const row=node('p');row.append(node('strong',null,label+'：'),node('span',null,value));summary.append(row);}
      summary.append(node('p','subtle','提交后在“处理批次”查看进度、失败重试和实际写入结果。'));
    }
    function setStep(value){
      const currentState=state.step(value);stages.forEach((e,i)=>e.hidden=i!==currentState.step);
      selection.hidden=currentState.step===0;updateSelection();
      stepButtons.forEach((e,i)=>e.setAttribute('aria-current',i===currentState.step?'step':'false'));
      previous.hidden=currentState.step===0;next.hidden=currentState.step===2;
      next.textContent=currentState.step===0?'下一步：资料与处理方式':'下一步：确认处理';
      if(currentState.step===2)updateSummary();shell.body.scrollTop=0;
    }
    let uploadMaterial='platform_rule';
    function open(mode,{trigger,progress=false,materialCategory}={}){
      try{
        const view=state.open(mode,project());
        mode=view.mode;
        if(materialCategory)uploadMaterial=materialCategory;
        else if(mode==='upload'&&!progress)uploadMaterial='platform_rule';
        sections.upload.hidden=mode!=='upload';sections.batches.hidden=mode!=='batches';sections.structured.hidden=mode!=='structured';
        tabs.drafts.hidden=!preparation||!root.Auth?.isAdmin?.();
        tabs.batches.setAttribute('aria-pressed',String(mode==='batches'));
        tabs.drafts.setAttribute('aria-pressed',String(progress));
        const uploadLabel=uploadMaterial==='regulatory'?'上传监管依据':'上传平台规则';
        tabs.upload.textContent=uploadLabel;
        tabs.upload.setAttribute('aria-pressed',String(mode==='upload'&&!progress));
        tabs.structured.setAttribute('aria-pressed',String(mode==='structured'));
        title.textContent=mode==='batches'||progress?'处理进度':{upload:uploadLabel,structured:'结构化记录导入'}[mode];
        if(description)description.textContent=mode==='batches'?'查看上传提交和批量重处理的结果。':progress?
          '查看提交前的文件解析进度。':mode==='upload'?'选好文件后，可配置资料字段和处理方式。':'';
        context.textContent='当前项目：'+(get('project').selectedOptions?.[0]?.textContent||view.project);
        notice.textContent='';clearTimeout(noticeTimer);host.classList.remove('hidden');shell.open({trigger});if(mode==='upload')setStep(view.step);
        if(preparation){if(mode==='upload')void preparation.open({progress,materialCategory:uploadMaterial});else preparation.close();}
        root.IngestBatches?.visibilityChanged();
        if(mode==='upload'){void root.IngestBatches?.loadCapabilities();void root.loadApplicabilityVocabulary?.();void root.IngestOntology?.refresh();}
        if(mode==='batches')root.IngestBatches?.loadRecent();return true;
      }catch(error){if(typeof status==='function')status(error.message,true);return false;}
    }
    function openBatch({projectId,batchId,itemId,trigger,materialCategory}){
      if(projectId!==project()||!batchId||!root.IngestBatches)return false;
      if(!open('batches',{trigger,materialCategory}))return false;
      const control=root.IngestBatches.monitor(projectId,{id:batchId},{itemId});
      control.card.scrollIntoView?.({block:'start'});
      return true;
    }
    const controls=get('tab-sources').querySelector('.panel > .row');
    const batchesButton=button('处理进度',()=>open('batches',{
      trigger:batchesButton,materialCategory:root.SourcesView?.materialCategory?.(),
    }));
    controls.append(batchesButton);
    if(root.MutationObserver)new root.MutationObserver(()=>{
      if(!shell.dialog.open)return;
      const source=get('status'),text=source.textContent.trim();
      clearTimeout(noticeTimer);
      if(!text){notice.textContent='';notice.classList.remove('error');return;}
      notice.textContent=text;notice.classList.toggle('error',source.classList.contains('error'));
      // 抽屉内的状态镜像同样自动收起，否则旧提示会一直霸占位置。
      noticeTimer=setTimeout(()=>{notice.textContent='';notice.classList.remove('error');},source.classList.contains('error')?9000:5000);
    }).observe(get('status'),{childList:true,subtree:true,characterData:true});
    if(root.PreparationView){
      preparationHost=node('div','library-preparation-host');
      sections.upload.prepend(preparationHost);
      const slot=get('ingest-mode-slot');
      preparation=root.PreparationView.mount(preparationHost,{project,modeSlot:slot,advanced,
        settings(){
          const mode=get('extraction-mode').value;
          const parsing=readParseSettings();
          if(uploadMaterial==='regulatory')parsing.chunk_strategy='regulatory';
          return {...parsing,...root.IngestOntology.settings(project(),mode),extraction_mode:mode};
        },
        onPublished(result){
          const view=state.snapshot();
          if(result.batch_id&&view.active&&view.mode==='upload')openBatch({projectId:view.project,batchId:result.batch_id});
        }});
      panel.hidden=true;
      // 拖放只在"添加文件"抽屉内生效：资料库页面级的全屏拖放提示、自动切换页签
      // 已按下述结论移除——拖到页面其它位置是浏览器自身的文件拖放行为差异
      // （Chrome 与 Edge 表现不同），不做页面级兜底；需要上传时打开本抽屉即可。
    }
    setStep(0);
    return {open,openBatch,close:options=>shell.close(options),projectChanged(id){shell.close({restoreFocus:false});preparation?.projectChanged();state.projectChanged(id);get('ingest').disabled=false;},
      ticket:()=>state.ticket(),
      accepts:(ticket,id)=>state.accepts(ticket,id)&&project()===id,
      queueChanged(){const view=state.snapshot();if(view.active&&view.mode==='upload'){updateSelection();if(view.step===2)updateSummary();}},
      showBatch({projectId,batchId,ticket}){if(state.accepts(ticket,projectId))openBatch({projectId,batchId});},
      snapshot:()=>state.snapshot()};
  }
  return {createState,init};
});
