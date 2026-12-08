// 界面按上传核对、配置、解析检查和确认处理组织各步骤，沿用公共准备接口保存进度。
/* Human upload workflow; preparation endpoints are the same ones used by API clients. */
(function(root){
  'use strict';
  root.PreparationView={mount};
  function mount(host,{project,settings=()=>({}),modeSlot,advanced,createDiscoveryControls,onPublished=()=>{}}){
    const D=root.document,P=root.DocumentPreparation;
    const node=(tag,text,css)=>{const e=D.createElement(tag);if(text!==undefined)e.textContent=text;if(css)e.className=css;return e;};
    const makeButton=(text,fn,css='secondary')=>{const e=node('button',text,css);e.type='button';e.onclick=async()=>{const ticket=generation;e.disabled=true;try{await fn();}catch(error){if(ticket===generation)showError(error);}finally{e.disabled=false;if(e===next||e===retryAll)updateFooter();}};return e;};
    let session=null,viewData={items:[]},owner=null,step=0,active=false,timer=null,uploading=0,generation=0,editing=null,previewScope=null,busy=null,configurationVersion=0;
    let material='platform_rule',platformStrategy=null,platformMode=null;
    const selected=new Set(),independent=new Set(),locals=new Map(),uploads=new Map();
    let preparationRead=null;
    function restorePreparation(target){
      if(preparationRead?.target===target)return preparationRead.promise;
      const read={target};
      read.promise=target.restore().finally(()=>{if(preparationRead===read)preparationRead=null;});
      preparationRead=read;
      return read.promise;
    }
    const container=node('section',undefined,'preparation-workflow');container.id='preparation-workflow';
    const notice=node('p',undefined,'preparation-notice');notice.setAttribute('role','status');notice.setAttribute('aria-live','polite');notice.hidden=true;
    const nav=node('nav',undefined,'library-upload-steps');nav.setAttribute('aria-label','添加文件步骤');
    const titles=['上传核对','配置资料','解析与检查','确认处理'];
    const tabs=titles.map((text,i)=>{const b=makeButton(`${i+1}  ${text}`,()=>go(i));nav.append(b);return b;});
    const stages=titles.map((_,i)=>{const e=node('section',undefined,'preparation-stage');e.dataset.preparationStep=i;return e;});
    const instruction=node('p','文件先暂存，配置后可开始解析。','subtle');
    const input=node('input');input.type='file';input.id='preparation-files';input.multiple=true;
    const drop=node('label',undefined,'preparation-drop');drop.htmlFor=input.id;
    drop.append(node('strong','选择文件，或拖放到这里'),node('span','每个文件对应一份资料。'),input);
    const zipHelp=node('details',undefined,'preparation-zip-help');
    const zipSummary=node('summary'),zipIcon=node('span','!','preparation-zip-icon');
    zipIcon.setAttribute('aria-hidden','true');
    zipSummary.append(zipIcon,node('span','ZIP 打包说明'));
    const zipGuide=node('div',undefined,'preparation-zip-guide');
    zipGuide.append(
      node('p','每份资料单独打包。将一个 Markdown（.md）或 HTML（.html）主文档放在 ZIP 根目录，图片、视频等附件放入 assets/ 文件夹。'),
      node('pre','规则.zip\n├── 规则.md\n└── assets/\n    └── 示例.png'),
      node('p','正文用相对路径引用附件，例如 assets/示例.png。选中主文档和 assets/ 文件夹，一起压缩为 .zip。')
    );
    zipHelp.append(zipSummary,zipGuide);
    const limits=node('p',undefined,'subtle'),uploadList=node('div',undefined,'preparation-files');
    limits.hidden=true;
    const drafts=node('details',undefined,'preparation-drafts');drafts.append(node('summary','未提交的文件与解析进度'));
    const draftList=node('div');drafts.append(node('p','查看提交前的解析进度，或继续配置文件。已提交的任务在「处理批次」。','subtle'),draftList);drafts.ontoggle=()=>{if(drafts.open&&active)loadDrafts().catch(error=>{if(active)showError(error);});};
    stages[0].append(drop,instruction,zipHelp,limits,uploadList,drafts);
    const configFiles=node('section',undefined,'preparation-config-files');
    const configHeader=node('header',undefined,'preparation-config-header preparation-toolbar');
    const filesHeading=node('h3','待处理文件','preparation-config-title');filesHeading.id='preparation-config-files-title';
    configFiles.setAttribute('aria-labelledby',filesHeading.id);configHeader.append(filesHeading);
    const selectionPanel=node('div',undefined,'preparation-selection');
    const configTools=node('div',undefined,'preparation-toolbar');
    const configCount=node('span',undefined,'preparation-selection-count');configCount.setAttribute('role','status');
    const all=makeButton('全选',()=>{items().filter(i=>i.status!=='published').forEach(i=>selected.add(i.id));render();});
    const none=makeButton('清除选择',()=>{selected.clear();render();});
    const bulk=makeButton('批量设置所选文件',()=>openEditor(null),'secondary preparation-settings-toggle preparation-bulk-toggle');configTools.append(configCount,all,none,bulk);
    const configList=node('div',undefined,'preparation-files'),configSummary=node('p',undefined,'preparation-selection-summary'),bulkEditorHost=node('div',undefined,'preparation-bulk-editor');
    selectionPanel.append(configTools,configSummary,bulkEditorHost);configFiles.append(configHeader,selectionPanel,configList);
    const parseConfig=node('section',undefined,'preparation-parse-config');
    const parseConfigHeading=node('h3','本批解析设置','preparation-config-title');parseConfigHeading.id='preparation-parse-config-title';
    parseConfig.setAttribute('aria-labelledby',parseConfigHeading.id);parseConfig.append(parseConfigHeading);
    const modeValue=()=>D.getElementById('extraction-mode')?.value;
    const discovery=createDiscoveryControls?.({get value(){return modeValue();}},'preparation');
    if(modeSlot)parseConfig.append(modeSlot);
    if(discovery){
      parseConfig.append(discovery.panel);
      modeSlot?.addEventListener('change',event=>{if(event.target.id==='extraction-mode')void discovery.sync();});
    }
    if(advanced)parseConfig.append(advanced);
    if(modeSlot||advanced)stages[1].append(parseConfig);
    stages[1].append(configFiles);
    const editor=node('section',undefined,'preparation-editor');editor.id='preparation-settings-editor';editor.hidden=true;bulkEditorHost.append(editor);
    const editorStatus=node('p',undefined,'preparation-editor-status preparation-error');editorStatus.setAttribute('role','status');editorStatus.tabIndex=-1;editorStatus.hidden=true;
    const onEditorChange=()=>{editorStatus.hidden=true;updateFooter();};
    editor.addEventListener('input',onEditorChange);editor.addEventListener('change',onEditorChange);
    const vocabularyRefreshers=new Map();
    const vocabularyObserver=new root.MutationObserver(changes=>{
      if(!editing)return;
      for(const list of new Set(changes.map(change=>change.target)))vocabularyRefreshers.get(list)?.();
    });
    bulk.setAttribute('aria-controls',editor.id);bulk.setAttribute('aria-expanded','false');
    if(advanced){
      advanced.append(makeButton('将切片设置应用到所选文件',async()=>{
        if(!finishEditor())return;
        await run(async(target,current)=>{
          const ids=items().filter(i=>selected.has(i.id)).map(i=>i.id);
          if(!ids.length)throw Error('请先勾选文件。');
          const values=root.readParseSettings();
          await target.bulk(ids,{chunk_strategy:values.chunk_strategy,chunk_size:values.chunk_size,chunk_overlap:values.chunk_overlap},'overwrite');
          if(!current())return;
          message('所选文件的切片设置已更新；已有正文将复用，只需更新切片结果。');
        });
      }));
    }
    const parseHeading=node('h3','文件解析','preparation-progress-heading');
    const parseExplanation=node('p',undefined,'subtle');
    parseExplanation.hidden=true;
    const progressSummary=node('div',undefined,'batch-counts preparation-progress-summary');progressSummary.setAttribute('role','status');
    const resultList=node('div',undefined,'preparation-files');
    const retryAll=makeButton('重试失败或过期项',()=>reparse(items().filter(retryable).map(i=>i.id)));
    stages[2].append(parseHeading,parseExplanation,progressSummary,retryAll,resultList);
    const publishList=node('div',undefined,'preparation-files'),publicationSummary=node('p',undefined,'preparation-counts');
    const confirmationIntro=node('p',undefined,'subtle');stages[3].append(confirmationIntro,publicationSummary,publishList);
    const footer=node('div',undefined,'library-wizard-navigation');
    const submitStatus=node('p',undefined,'preparation-submit-status');submitStatus.setAttribute('role','status');
    const previous=makeButton('上一步',()=>go(step-1));
    const next=makeButton('下一步：配置资料',async()=>{
      if(step===0){if(uploading)throw Error('文件正在上传，请稍候。');if(!items().length)throw Error('请先上传有效文件。');await go(1);}
      else if(step===1)await startParse();
      else if(step===2)go(3);
      else await publish();
    },'');footer.append(previous,submitStatus,next);
    const dropHint=node('div','松开鼠标即可添加文件','preparation-drop-hint');dropHint.hidden=true;dropHint.setAttribute('aria-hidden','true');drop.append(dropHint);
    const overlay=node('dialog',undefined,'preparation-preview');overlay.id='preparation-preview';
    const previewHeader=node('header',undefined,'document-preview-header preparation-preview-header');
    const previewTitle=node('h3'),previewContent=node('div',undefined,'preparation-preview-body');
    const previewActions=node('div',undefined,'document-preview-actions');
    const previewDownload=node('a','下载原件','document-preview-download');
    const previewDownloadStatus=node('span',undefined,'source-download-error');
    previewDownloadStatus.setAttribute('role','status');
    previewTitle.id='preparation-preview-title';overlay.setAttribute('aria-labelledby',previewTitle.id);
    function clearPreviewDownload(){
      previewDownload.hidden=true;previewDownload.removeAttribute('href');previewDownload.onclick=null;
      previewDownloadStatus.textContent='';
    }
    const closePreview=()=>{previewScope?.dispose?.();previewScope=null;overlay.close();previewContent.replaceChildren();clearPreviewDownload();};
    clearPreviewDownload();
    previewActions.append(previewDownloadStatus,previewDownload,makeButton('关闭预览',closePreview));
    previewHeader.append(previewTitle,previewActions);overlay.append(previewHeader,previewContent);
    overlay.addEventListener('cancel',event=>{event.preventDefault();closePreview();});
    const refreshTools=node('div',undefined,'preparation-toolbar');
    const refreshButton=makeButton('刷新未完成文件',async()=>{
      if(busy||uploading)throw Error('请先完成当前上传或保存设置。');
      if(!finishEditor())return;
      if(!session)return;const target=session,ticket=generation;await restorePreparation(target);if(ticket!==generation)return;const finished=clearSubmittedSession(target);if(!finished)restoreSettings();render();schedule();message(finished?'文件均已提交，可继续添加新文件；进度请到“处理批次”查看。':'已刷新未完成文件，请核对设置后继续。');
    });
    container.append(nav,notice,...stages,refreshTools,footer,overlay);host.append(container);
    const items=()=>(viewData.items||[]).filter(item=>item.status!=='published');
    const processingMode=()=>viewData.publication_settings?.extraction_mode||modeValue()||'documents';
    const processing=()=>P.processingCopy(processingMode());
    const retryable=item=>['failed','cancelled','stale'].includes(item.status);
    const ready=item=>['completed','reused'].includes(item.status)&&item.result_ready!==false;
    const sameContent=item=>item.file_sha256||item.id;
    const requiresIndependent=item=>{
      if(item.existing_documents?.length)return true;
      const position=items().findIndex(i=>i.id===item.id);
      return items().slice(0,position).some(other=>selected.has(other.id)&&ready(other)&&sameContent(other)===sameContent(item));
    };
    function normalisePublication(){
      const seen=new Set();for(const item of items())if(selected.has(item.id)&&ready(item)){
        if((item.existing_documents?.length||seen.has(sameContent(item)))&&!independent.has(item.id))selected.delete(item.id);
        else seen.add(sameContent(item));
      }
    }
    const key=()=>`kg_preparation:${root.Auth?.user?.()?.id||'local'}:${owner}${material==='regulatory'?':regulatory':''}`;
    const saveId=id=>{try{root.localStorage?.setItem(key(),id);}catch{}};
    let noticeTimer=null;
    function hideNotice(){clearTimeout(noticeTimer);noticeTimer=null;notice.hidden=true;notice.textContent='';notice.classList.remove('error');}
    // 提示按类别自动收起：普通说明 5 秒，异常 9 秒；点击可立即关闭。
    function announce(text,isError,milliseconds){
      notice.hidden=false;notice.classList.toggle('error',isError);notice.textContent=text;notice.title='点击关闭提示';
      clearTimeout(noticeTimer);noticeTimer=setTimeout(hideNotice,milliseconds);
    }
    const showError=error=>announce(error.message||String(error),true,9000);
    const message=text=>announce(text,false,5000);
    notice.addEventListener('click',hideNotice);
    notice.addEventListener('keydown',event=>{if(event.key==='Enter'||event.key===' '){event.preventDefault();hideNotice();}});
    function attach(id=null){
      session?.dispose();viewData={id,items:[]};const currentGeneration=++generation;
      const defaults={metadata:{material_category:material}};
      if(material==='regulatory'){
        defaults.metadata.regulatory_type='law';
        defaults.chunk_strategy='regulatory';
      }
      session=P.createSession({project:owner,sessionId:id,defaults,upload:P.uploadRequest,onChange:data=>{
        if(currentGeneration!==generation)return;viewData=data;saveId(data.id);render();
      }});return session;
    }
    async function ensure(){
      if(owner!==project())reset();owner=project();if(!owner)throw Error('请先选择项目。');
      if(!session)attach();return session.ensure();
    }
    async function run(fn,operation='save'){
      if(busy)throw Error('正在保存操作，请稍候。');const ticket=generation,target=session;busy=operation;render();
      try{return await fn(target,()=>ticket===generation&&target===session);}finally{if(ticket===generation){busy=null;render();}}
    }
    async function saveSettings(target,current){
      await discovery?.sync();
      if(!current())return false;
      const context=discovery?discovery.values({useDefaultWindow:true}):{};
      if(!context)return false;
      await target.configureSettings({...settings(),...context},configurationVersion);
      if(!current())return false;
      configurationVersion=target.snapshot().settings_version||0;
      return true;
    }
    async function go(value){
      if(busy)throw Error('正在保存操作，请稍候。');
      if(value>0&&!items().length){showError(Error('请先上传有效文件。'));return;}
      if(value>=2&&!items().some(i=>!['staged','cancelled'].includes(i.status))){showError(Error('请先完成配置并开始解析。'));return;}
      if(value===3&&!items().some(ready)){showError(Error('没有解析完整的资料，请先重试失败项。'));return;}
      if(!finishEditor())return;
      const ticket=generation;
      if(step===1&&value>1&&!(await run(saveSettings)))return;
      if(ticket!==generation)return;
      if(value===1){
        configurationVersion=session.snapshot().settings_version||0;
        void discovery?.sync();
      }
      step=Math.max(0,Math.min(3,value));render();schedule();
    }
    function fileSummaryFields(options={}){
      const metadata=options.metadata||{},applicability=options.applicability||metadata.applicability;
      const fields=material==='regulatory'?[
        ['文件类型',root.ScopeFields.regulatoryTypes[metadata.regulatory_type]||'待确定'],
        ['发布机关',metadata.regulatory_issuer||'待确定'],
      ]:[['platforms','平台'],['businesses','业务'],['audiences','受众']].map(([name,label])=>{
        const scope=applicability?.[name];
        return [label,scope?.mode==='all'?'不限':scope?.mode==='specific'?scope.values.join('、'):'待确定'];
      });
      if(options.valid_from)fields.push(['生效',window.DisplayTime.format(options.valid_from)]);
      return fields;
    }
    function rowFor(item,phase){
      const row=node('article',undefined,'preparation-file');row.dataset.status=item.status;row.dataset.itemId=item.id;
      const heading=node('div',undefined,'preparation-file-heading');
      if(phase===1||phase===3){const label=node('label',undefined,'preparation-select'),check=node('input');check.type='checkbox';check.checked=selected.has(item.id);check.disabled=item.status==='published'||phase===3&&(!ready(item)||(requiresIndependent(item)&&!independent.has(item.id)));check.setAttribute('aria-label','选择 '+item.original_name);check.onchange=()=>{check.checked?selected.add(item.id):selected.delete(item.id);if(phase===3)render();else updateFooter();};label.append(check);heading.append(label);}
      const title=item.options?.title||item.original_name;
      heading.append(node('strong',title),node('span',P.progressLabel(item),'preparation-state'));row.append(heading);
      const size=item.size_bytes<1024?item.size_bytes+' B':item.size_bytes<1048576?(item.size_bytes/1024).toFixed(1)+' KB':(item.size_bytes/1048576).toFixed(1)+' MB';
      const fileInfo=[item.original_name!==title?item.original_name:null,item.size_bytes?size:null].filter(Boolean);
      if(fileInfo.length)row.append(node('p',fileInfo.join(' · '),'preparation-filename'));
      if(phase>=2)row.append(node('p',fileSummaryFields(item.options).map(([label,value])=>label+'：'+value).join(' · '),'preparation-scope'));
      if(item.reusable||item.duplicate_of)row.append(node('p','检测到相同文件；兼容的解析结果或运行任务将复用。','subtle'));
      if(phase===3&&ready(item)&&(requiresIndependent(item)||item.duplicate_of||independent.has(item.id))){
        row.append(node('p',item.existing_documents?.length?'已有相同内容的资料，默认不重复入库。可查看原资料后修订；需要保留另一份时明确选择独立入库。':'清单中有相同内容，默认只入库一份；需要另一份时明确选择独立入库。','subtle'));
        const label=node('label',undefined,'preparation-enable'),copy=node('input');copy.type='checkbox';copy.checked=independent.has(item.id);copy.setAttribute('aria-label','确认将 '+item.original_name+' 作为独立资料入库');
        copy.onchange=()=>{if(copy.checked){independent.add(item.id);selected.add(item.id);}else{independent.delete(item.id);selected.delete(item.id);}render();};label.append(copy,node('span','作为独立资料入库'));row.append(label);
      }
      if(['running','queued','cancelling'].includes(item.status)){
        const track=node('div',undefined,'batch-progress batch-progress--file'),progress=node('progress');
        progress.setAttribute('aria-label',item.original_name+'解析进度');
        if(item.progress?.total>0){progress.max=item.progress.total;progress.value=item.progress.completed;}
        track.append(progress);row.append(track);
        if(item.started_at){const seconds=Math.max(0,Math.floor((Date.now()-new Date(item.started_at))/1000));row.append(node('small',`已耗时 ${seconds} 秒`+(item.heartbeat_at?' · 最近活动 '+window.DisplayTime.format(item.heartbeat_at):'')));}
      }
      if(item.error)row.append(node('p',typeof item.error==='string'?item.error:item.error.message||JSON.stringify(item.error),'preparation-error'));
      const actions=node('div',undefined,'preparation-file-actions');
      actions.append(makeButton('原件预览',()=>previewOriginal(item)));
      if(phase===0)actions.append(makeButton('移除',()=>run(()=>session.remove(item.id))));
      if(phase===1&&item.status!=='published'){
        const settingsButton=makeButton(material==='regulatory'?'设置法规资料':'设置此文件',()=>openEditor(item),'secondary preparation-settings-toggle');settingsButton.setAttribute('aria-controls',editor.id);settingsButton.setAttribute('aria-expanded','false');actions.append(settingsButton);
      }
      if(phase>=2&&ready(item))actions.append(makeButton('查看正文与切片',()=>previewResult(item)),makeButton('重新拆分',()=>rechunk([item.id])));
      if(phase===2&&['queued','running'].includes(item.status))actions.append(makeButton('取消解析',()=>run(()=>session.cancel([item.id]))));
      if(phase>=1&&retryable(item))actions.append(makeButton('重新解析',()=>reparse([item.id])));
      if(item.batch_id)actions.append(makeButton('查看处理进度',()=>onPublished({batch_id:item.batch_id})));
      if(phase===3&&root.SourceReader)for(const original of item.existing_documents||[])if(original.source_version_id)actions.append(makeButton('查看已有资料：'+original.title,()=>{root.LibraryWorkspace?.close({restoreFocus:false});return root.SourceReader.open({projectId:owner,versionId:original.source_version_id});}));
      if(phase===1){
        const config=node('div',undefined,'preparation-file-config');
        const scope=node('dl',undefined,'preparation-file-scope');
        for(const [label,value] of fileSummaryFields(item.options)){
          const field=node('div');field.append(node('dt',label),node('dd',value));scope.append(field);
        }
        config.append(scope,actions);row.append(config);
      }else row.append(actions);
      return row;
    }
    function render(){
      for(const item of viewData.items||[])if(item.status==='published')selected.delete(item.id);
      if(step===3)normalisePublication();
      editor.inert=Boolean(busy);configTools.inert=Boolean(busy);publishList.inert=busy==='publish';
      if(!editing){editor.hidden=true;bulkEditorHost.append(editor);}
      bulk.setAttribute('aria-expanded',String(editing?.itemId===null));
      stages.forEach((e,i)=>e.hidden=step!==i);tabs.forEach((e,i)=>e.setAttribute('aria-current',step===i?'step':'false'));
      const refreshHost=step===1?configHeader:refreshTools;
      if(refreshButton.parentElement!==refreshHost)refreshHost.append(refreshButton);
      refreshTools.hidden=step===1;
      for(const [phase,list] of [[0,uploadList],[1,configList],[2,resultList],[3,publishList]]){
        if(phase===1&&step===1&&editing)continue;
        list.replaceChildren();if(phase===step)for(const item of items())list.append(rowFor(item,phase));
      }
      if(step===0)for(const [file,entry] of uploads){
        const row=node('article',undefined,'preparation-file'),progress=node('progress');
        if(entry.total){progress.max=entry.total;progress.value=entry.loaded;}
        row.append(node('strong',file.name),node('p',entry.error||(entry.total&&entry.loaded>=entry.total?'上传完成，正在校验…':'正在上传…')),progress);
        if(entry.error)row.append(makeButton('重试上传',()=>uploadOne(file,entry)),makeButton('移除失败文件',()=>{uploads.delete(file);render();}));
        uploadList.append(row);
      }
      if(step===2){
        const files=items(),count=states=>files.filter(i=>states.includes(i.status)).length;
        const totals=[['completed','已完成 '+count(['completed','reused','published'])+' / '+files.length+' 份'],
          ...[['running','解析中'],['queued','排队'],['failed','失败'],['stale','需重新解析']]
            .flatMap(([state,label])=>{const n=count([state]);return n?[[state,label+' '+n]]:[];})];
        progressSummary.replaceChildren(...totals.map(([state,label])=>{
          const chip=node('span',label,'batch-count');chip.dataset.status=state;return chip;
        }));
      }
      const publication=viewData.publication_settings||{};
      const discoveryMode=processingMode()==='discovery',adaptive=publication.extraction_context==='adaptive';
      parseExplanation.hidden=!discoveryMode;
      parseExplanation.textContent=(material==='regulatory'?'此处核对正文和检索条款。':'此处核对正文和检索切片。')+
        ' 提交处理后才开始知识抽取。';
      confirmationIntro.textContent=processing().description+' 解析结果直接复用，提交后在“处理批次”查看进度。';
      const windowLimit=publication.extraction_window_tokens;
      const context=!discoveryMode?'':adaptive?'自适应长上下文 · 正文窗口 '+
        (Number.isInteger(windowLimit)?windowLimit.toLocaleString('en-US')+'（上限）':'使用服务默认'):'按现有切片抽取';
      const concurrency=publication.requested_concurrency;
      publicationSummary.textContent=['处理方式：'+processing().label,context,
        Number.isInteger(concurrency)?'文件并发 '+concurrency+' 份':items().filter(i=>selected.has(i.id)&&ready(i)).length>1?'文件并发 自动':'',
        publication.ontology_id?'本体版本：'+publication.ontology_id:''].filter(Boolean).join(' · ');
      updateFooter();
    }
    function updateFooter(){
      const blocked=Boolean(busy),submitting=busy==='publish';
      tabs.forEach(e=>e.disabled=blocked);
      previous.hidden=step===0;previous.disabled=blocked;next.disabled=blocked||uploading>0;
      const unsaved=step===1&&editing?.hasChanges();
      submitStatus.hidden=!submitting&&!unsaved;
      submitStatus.textContent=submitting?'正在创建处理批次，提交成功后将自动打开进度。':unsaved?'有未保存的资料设置':'';
      next.setAttribute('aria-busy',String(submitting));
      const available=items(),chosen=available.filter(i=>selected.has(i.id)),parseCount=chosen.length,reusable=chosen.filter(i=>i.reusable).length,
        pending=chosen.filter(i=>!i.reusable&&['queued','running'].includes(i.existing_task_status||i.status)).length;
      const bulkEditing=editing?.itemId===null;
      all.disabled=none.disabled=bulkEditing;
      bulk.disabled=blocked||!parseCount;
      for(const check of configList.querySelectorAll('.preparation-select input'))check.disabled=bulkEditing;
      configCount.textContent=`已选 ${parseCount} / ${available.length} 份`;
      configSummary.hidden=!parseCount;
      configSummary.textContent=[`需要解析 ${parseCount-reusable-pending} 份`,reusable?`可复用 ${reusable} 份`:'',pending?`已有运行任务 ${pending} 份`:''].filter(Boolean).join(' · ');
      const retryCount=items().filter(retryable).length;
      retryAll.textContent=`重试失败或过期项（${retryCount}）`;retryAll.disabled=blocked||retryCount===0;
      const publishCount=items().filter(i=>selected.has(i.id)&&ready(i)).length;
      next.textContent=submitting?'正在提交…':['下一步：配置资料',`开始解析（${parseCount} 份）`,'下一步：确认处理',`${processing().action}（${publishCount} 份）`][step];
      if(step===2)next.disabled=blocked||uploading>0||!items().some(ready);
      if(step===3)next.disabled=blocked||uploading>0||publishCount===0;
    }
    async function uploadOne(file,old){
      const ticket=generation,target=session,entry=old||{key:root.crypto?.randomUUID?.()||Date.now().toString(36)+Math.random().toString(36).slice(2),loaded:0,total:0};
      uploads.set(file,entry);entry.error=null;uploading++;render();
      try{
        const item=await target.upload(file,file.name,(loaded,total)=>{if(ticket!==generation)return;entry.loaded=loaded;entry.total=total;render();},entry.key);
        if(ticket!==generation)return;locals.set(item.id,file);uploads.delete(file);selected.add(item.id);
      }catch(error){if(ticket===generation){entry.error=error.message;showError(error);}}
      finally{if(ticket===generation){uploading--;render();}}
    }
    async function addFiles(files){
      const requestedProject=project(),owned=await ensure();
      if(requestedProject!==project()||!session||owned.id!==session.snapshot().id)return;
      const ticket=generation,capabilities=await P.request('/api/ingest/capabilities');
      if(ticket!==generation)return;
      input.accept=capabilities.supported_extensions.join(',');
      limits.textContent=`单文件最大 ${(capabilities.max_file_bytes/1000000).toFixed(1)} MB。`+
        (capabilities.asr_max_duration_seconds?` 视频转写最长 ${capabilities.asr_max_duration_seconds} 秒。`:'');
      limits.hidden=false;
      for(const file of files){
        if(ticket!==generation)return;
        const suffix='.'+file.name.split('.').pop().toLowerCase();
        if(!capabilities.supported_extensions.includes(suffix)){showError(Error(file.name+(suffix==='.doc'?'：暂不支持旧版 DOC，请用 Word 等工具另存为 DOCX 后上传，修改后缀无效。':'：当前不支持该格式。')));continue;}
        if(file.size>capabilities.max_file_bytes){showError(Error(file.name+'：超过单文件大小上限。'));continue;}
        if([...locals.values(),...uploads.keys()].some(old=>old===file)){message(file.name+' 已在清单中。');continue;}
        await uploadOne(file);
      }
    }
    input.onchange=()=>{const files=[...input.files],p=project();input.value='';addFiles(files).catch(error=>{if(p===project())showError(error);});};
    // The whole workflow accepts drops, not just the dashed hint: dropping next to
    // the box used to navigate the browser to the file or silently do nothing.
    // 接收范围只限"选择文件"虚线框本身：热区与拖动高亮都不许超出这个区域。
    const carriesFiles=event=>[...(event.dataTransfer?.types||[])].includes('Files');
    let dragTimer=null;
    const dragging=on=>{drop.classList.toggle('drag-over',on);dropHint.hidden=!on;};
    const holdDrag=()=>{dragging(true);clearTimeout(dragTimer);dragTimer=setTimeout(()=>dragging(false),180);};
    drop.addEventListener('dragenter',event=>{if(!carriesFiles(event))return;event.preventDefault();holdDrag();});
    drop.addEventListener('dragover',event=>{if(!carriesFiles(event))return;event.preventDefault();if(event.dataTransfer)event.dataTransfer.dropEffect='copy';holdDrag();});
    drop.addEventListener('dragleave',event=>{if(!carriesFiles(event))return;event.preventDefault();if(!drop.contains(event.relatedTarget)){clearTimeout(dragTimer);dragging(false);}});
    drop.addEventListener('drop',event=>{
      if(!carriesFiles(event))return;event.preventDefault();clearTimeout(dragTimer);dragging(false);
      const files=[...event.dataTransfer.files];if(!files.length)return;
      if(step!==0){step=0;render();}
      const p=project();addFiles(files).catch(error=>{if(p===project())showError(error);});
    });
    // 抽屉内其它位置不接收拖放，但也不让浏览器把文件当成新页面打开。
    const guardDrag=event=>{if(active&&carriesFiles(event))event.preventDefault();};
    D.addEventListener('dragover',guardDrag);D.addEventListener('drop',guardDrag);
    function field(label,value,type='text'){
      const wrap=node('label',undefined,'preparation-field'),input=node(type==='select'?'select':'input');
      if(type!=='select')input.type=type;input.value=value??'';input.setAttribute('aria-label',label);wrap.append(node('span',label),input);return {wrap,input};
    }
    function editorToggle(itemId){
      if(itemId===null)return bulk;
      return [...configList.children].find(row=>row.dataset.itemId===itemId)?.querySelector('.preparation-settings-toggle');
    }
    function clearEditor(){
      editing=null;editor.hidden=true;editorStatus.hidden=true;
      vocabularyObserver.disconnect();vocabularyRefreshers.clear();
    }
    function showEditorError(text){
      editorStatus.textContent=text;editorStatus.hidden=false;editorStatus.focus();
    }
    function finishEditor(){
      if(!editing)return true;
      if(editing.hasChanges()){
        showEditorError('请先保存或取消当前设置。');return false;
      }
      clearEditor();render();return true;
    }
    function openEditor(item){
      if(busy)throw Error('正在保存设置，请稍候。');
      const itemId=item?.id??null;
      if(editing){
        const same=editing.itemId===itemId;
        if(!finishEditor())return;
        if(same){editorToggle(itemId)?.focus();return;}
        if(itemId!==null){item=items().find(entry=>entry.id===itemId);if(!item)return;}
      }
      const ids=item?[item.id]:items().filter(i=>selected.has(i.id)).map(i=>i.id);
      const editorVersions=Object.fromEntries(items().filter(i=>ids.includes(i.id)).map(i=>[i.id,i.metadata_version]));
      if(!ids.length)throw Error('请先勾选要批量设置的文件。');
      editor.replaceChildren();editor.hidden=false;
      (item?editorToggle(itemId).closest('.preparation-file'):bulkEditorHost).append(editor);
      editorToggle(itemId).setAttribute('aria-expanded','true');
      editor.append(node('h3',item?'设置：'+item.original_name:`批量设置 ${ids.length} 份资料`));
      if(!item)editor.append(node('p','勾选要修改的字段，再保存到所选文件。','preparation-editor-help'));
      const options=item?.options||{},controls=[],grid=node('div',undefined,'preparation-editor-grid');
      const more=node('details',undefined,'preparation-more'),moreGrid=node('div',undefined,'preparation-editor-grid');more.append(node('summary','时间与识别、切片设置'),moreGrid);
      const add=(key,label,control,read,host=key==='title'||key.includes('.')?grid:moreGrid)=>{
        const wrap=node('div',undefined,'preparation-edit-field'),enable=node('input');enable.type='checkbox';enable.checked=!!item;enable.setAttribute('aria-label','修改'+label);
        if(!item){const enabled=node('label',undefined,'preparation-enable');enabled.append(enable,node('span','修改'+label));wrap.append(enabled);}
        wrap.append(control);host.append(wrap);controls.push({key,enable,read});
      };
      if(item){const title=field('资料标题',options.title||item.original_name);title.input.id='preparation-edit-title';add('title','标题',title.wrap,()=>title.input.value.trim());}
      editor.append(grid);
      let scopeGrid=grid;
      if(material==='regulatory'){
        const stored=options.metadata||{},type=field('文件类型',null,'select');
        for(const [value,label] of Object.entries(root.ScopeFields.regulatoryTypes)){
          const option=node('option',label);option.value=value;type.input.append(option);
        }
        type.input.value=stored.regulatory_type||'law';
        add('metadata.regulatory_type','文件类型',type.wrap,()=>type.input.value);
        for(const [name,label] of [['regulatory_issuer','发布机关'],['regulatory_number','文号'],['regulatory_edition','版本说明'],['regulatory_source_url','来源链接']]){
          const control=field(label,stored[name]||'',name.endsWith('_url')?'url':'text');
          add('metadata.'+name,label,control.wrap,()=>control.input.value.trim());
        }
        const scope=node('details',undefined,'preparation-more');
        scopeGrid=node('div',undefined,'preparation-editor-grid');
        scope.append(node('summary','适用范围'),scopeGrid);editor.append(scope);
      }
      for(const [dimension,label,listId] of [
        ['platforms','平台','doc-platform-options'],
        ['businesses','业务','doc-business-options'],
        ['audiences','受众','doc-audience-options'],
      ]){
        const scope=(options.applicability||options.metadata?.applicability)?.[dimension],mode=field(label+'范围',null,'select'),values=field(label+'值（逗号分隔）',scope?.values?.join('，')||'');
        for(const [value,text] of [['unknown','暂不确定'],['all','不限'],['specific','指定范围']]){const option=node('option',text);option.value=value;mode.input.append(option);}
        mode.input.value=scope?.mode||'unknown';
        const picker=field('添加已有'+label,null,'select'),list=D.getElementById(listId);
        const refreshPicker=()=>{
          const choices=Array.from(list?.options||[],option=>option.value);
          const prompt=node('option',choices.length?'选择'+label:'暂无已有'+label);
          prompt.value='';prompt.disabled=true;
          picker.input.replaceChildren(prompt,...choices.map(value=>{
            const option=node('option',value);option.value=value;return option;
          }));
          picker.input.value='';picker.input.disabled=!choices.length;
        };
        refreshPicker();
        if(list){
          vocabularyRefreshers.set(list,refreshPicker);
          vocabularyObserver.observe(list,{childList:true});
        }
        const readValues=()=>[...new Set(values.input.value.split(/[,，]/).map(value=>value.trim()).filter(Boolean))];
        picker.input.onchange=()=>{
          const value=picker.input.value,selectedValues=readValues();
          if(value&&!selectedValues.includes(value))values.input.value=[...selectedValues,value].join('，');
          picker.input.value='';
        };
        values.input.placeholder='可手动输入新'+label;
        const specified=node('div');specified.append(picker.wrap,values.wrap);
        const syncMode=()=>{specified.hidden=mode.input.value!=='specific';};
        mode.input.onchange=syncMode;syncMode();
        const group=node('div');group.append(mode.wrap,specified);
        add('applicability.'+dimension,label,group,()=>{
          const result={mode:mode.input.value,values:mode.input.value==='specific'?readValues():[]};
          if(result.mode==='specific'&&!result.values.length)throw Error('请填写'+label+'值。');return result;
        },scopeGrid);
      }
      const time=field('时间识别方式',null,'select');for(const [value,label] of [['auto','从正文识别（填写项优先）'],['manual','手工填写']]){const option=node('option',label);option.value=value;time.input.append(option);}time.input.value=options.document_time_mode||'auto';add('document_time_mode','时间方式',time.wrap,()=>time.input.value);
      const timeHelp=node('span','自动模式逐份识别留空的时间字段。解析完成后，在「查看正文与切片」核对日期和原文依据。','subtle');
      timeHelp.id='preparation-time-help';time.input.setAttribute('aria-describedby',timeHelp.id);time.wrap.append(timeHelp);
      const ocr=field('扫描文字识别',null,'select');for(const [value,label] of [['default','沿用系统设置'],['auto','自动识别扫描文字'],['disabled','关闭扫描文字识别']]){const option=node('option',label);option.value=value;ocr.input.append(option);}ocr.input.value=options.parse_config?.ocr_mode||'default';add('parse_config','识别方式',ocr.wrap,()=>ocr.input.value==='default'?{}:{ocr_mode:ocr.input.value});
      for(const [key,label] of [['published_at','发布时间'],['valid_from','生效时间'],['valid_until','失效时间']]){
        const raw=options[key],value=raw?new Date(new Date(raw).getTime()-new Date(raw).getTimezoneOffset()*60000).toISOString().slice(0,16):'';
        const control=field(label,value,'datetime-local');add(key,label,control.wrap,()=>control.input.value?new Date(control.input.value).toISOString():null);
      }
      for(const [key,label,fallback] of [['chunk_size','切片最大字符数',1800],['chunk_overlap','重叠字符数',200]]){
        const control=field(label,options[key]??fallback,'number');control.input.min=key==='chunk_size'?100:0;control.input.max=key==='chunk_size'?10000:2000;add(key,label,control.wrap,()=>Number(control.input.value));
      }
      editor.append(more);
      const bulkMode=field('应用方式',null,'select');
      for(const [value,label] of [['fill','只填未设置项'],['overwrite','覆盖所选文件的勾选字段']]){const o=node('option',label);o.value=value;bulkMode.input.append(o);}
      if(!item)editor.append(bulkMode.wrap);
      const inputValue=input=>input.type==='checkbox'?input.checked:input.value;
      const initial=[...editor.querySelectorAll('input, select')].map(input=>[input,inputValue(input)]);
      const draft=editing={itemId,hasChanges:()=>initial.some(([input,value])=>inputValue(input)!==value)};
      const tools=node('div',undefined,'preparation-toolbar preparation-editor-actions');
      tools.append(editorStatus,makeButton('取消设置',()=>{clearEditor();render();editorToggle(itemId)?.focus();}),makeButton('保存设置',async()=>{
        const ticket=generation;
        try{
          await run(async(target,current)=>{
            const fields={};for(const control of controls)if(control.enable.checked){
              const value=control.read();
              if(control.key.includes('.')){const [group,name]=control.key.split('.');fields[group]??={};fields[group][name]=value;}
              else fields[control.key]=value;
            }
            if(!Object.keys(fields).length)throw Error('请至少勾选一个要修改的字段。');
            if(item)await target.configure(item.id,P.applyFields(options,fields),item.metadata_version);else await target.bulk(ids,fields,bulkMode.input.value,editorVersions);
            if(!current())return;
            clearEditor();message('资料设置已保存。');
          });
          if(ticket===generation)editorToggle(itemId)?.focus();
        }catch(error){
          if(editing===draft)showEditorError(error.message||String(error));
        }
      },''));
      editor.append(tools);updateFooter();editor.scrollIntoView?.({block:'nearest'});
    }
    async function reparse(ids){
      if(!ids.length)throw Error('没有需要重新解析的文件。');
      if(!finishEditor())return;
      await run(async(target,current)=>{
        await target.parse(ids);if(!current())return;
        if(overlay.open)closePreview();
        step=2;message('已提交重新解析，沿用原文件和资料配置；兼容的结果将直接复用。');schedule();
      });
    }
    async function rechunk(ids){
      // 已解析文件按当前切片设置重新拆分：正文与识别结果复用，不重复 OCR/转写。
      if(!ids.length)throw Error('没有需要重新拆分的文件。');
      if(!finishEditor())return;
      await run(async(target,current)=>{
        if(!(await saveSettings(target,current)))return;
        await target.parse(ids);if(!current())return;
        if(overlay.open)closePreview();
        step=2;message('已按当前切片设置重新拆分；正文与识别结果直接复用，无需重新识别。');schedule();
      });
    }
    async function startParse(){
      if(!finishEditor())return;
      await run(async(target,current)=>{
        const ids=items().filter(i=>selected.has(i.id)&&i.status!=='published').map(i=>i.id);if(!ids.length)throw Error('请勾选要解析的文件。');
        if(!(await saveSettings(target,current)))return;
        await target.parse(ids);if(!current())return;step=2;
        message(target.snapshot().items.filter(i=>ids.includes(i.id)).every(i=>i.status==='reused')?'已复用解析结果，无需重复识别；请核对正文与切片。':'解析任务已提交；可离开页面，稍后恢复进度。');schedule();
      });
    }
    async function publish(){
      let sent=null;
      await run(async(target,current)=>{
        const ids=items().filter(i=>selected.has(i.id)&&ready(i)).map(i=>i.id);if(!ids.length)throw Error('请选择已核对、解析完成的文件。');
        const result=await target.publish(ids,{},ids.filter(id=>independent.has(id)));if(!current())return;
        sent={target,result,copy:processing()};
      },'publish');
      if(!sent||session!==sent.target)return;
      const finished=clearSubmittedSession(sent.target);if(!finished)step=items().length?2:0;
      message(sent.copy.done+'，请到“处理批次”查看进度。');render();onPublished(sent.result);
    }
    function schedule(){
      clearTimeout(timer);if(!active||!session||!items().some(i=>['queued','running','cancelling'].includes(i.status)))return;
      const captured=session;
      timer=setTimeout(async()=>{
        try{if(captured===session)await restorePreparation(captured);}catch(error){if(captured===session&&active)showError(error);}finally{if(captured===session)schedule();}
      },2000);
    }
    async function previewOriginal(item){
      const suffix=item.original_name.split('.').pop().toLowerCase();
      const rendered=['zip','md','html','htm','docx'].includes(suffix);
      const video=['mp4','webm'].includes(suffix);
      const image=['png','jpg','jpeg','webp'].includes(suffix);
      previewScope?.dispose?.();
      const source=root.SourceContent;
      const ticket=previewScope=source?.createResourceScope()||(()=>{
        const urls=[],controller=new AbortController();
        return {signal:controller.signal,objectUrl(blob){const url=URL.createObjectURL(blob);urls.push(url);return url;},
          dispose(){controller.abort();urls.forEach(url=>URL.revokeObjectURL(url));}};
      })();
      const current=()=>overlay.open&&ticket===previewScope;
      clearPreviewDownload();
      overlay.dataset.previewKind=rendered||suffix==='pdf'?'document':video?'video':image?'image':'text';
      previewTitle.textContent=item.original_name;
      const loading=node('p',video?'正在读取视频…':'正在打开原件…');
      loading.setAttribute('role','status');previewContent.replaceChildren(loading);overlay.showModal();
      try{
        const path=await session.original(item.id);if(!current())return;
        const read=async()=>{
          if(ticket.read)return ticket.read(path,'blob');
          const response=await root.fetch(path,{signal:ticket.signal,redirect:'error'});
          if(!response.ok)throw Error('原件读取失败。');
          return response.blob();
        };
        let original,downloading=false;
        const load=()=>original??=read().catch(error=>{original=null;throw error;});
        const downloadUrl=blob=>{
          if(!previewDownload.href.startsWith('blob:'))previewDownload.href=ticket.objectUrl(blob);
          return previewDownload.href;
        };
        previewDownload.href=path;previewDownload.download=item.original_name;previewDownload.hidden=false;
        previewDownload.onclick=async event=>{
          if(previewDownload.href.startsWith('blob:'))return;
          event.preventDefault();if(downloading)return;
          downloading=true;previewDownloadStatus.textContent='';
          try{
            const blob=await load();if(!current())return;
            downloadUrl(blob);previewDownload.click();
          }catch(error){if(current()&&error.name!=='AbortError')previewDownloadStatus.textContent='下载失败，请重试。';}
          finally{downloading=false;}
        };
        if(rendered){
          const result=await session.preview(item.id);if(!current())return;
          const frame=node('iframe');frame.title='原件预览';frame.setAttribute('sandbox','');
          const hasAttachments=result.attachments?.length&&source?.mountPdfAttachments;
          if(suffix==='docx')frame.srcdoc=result.html;
          else{
            const policy='<meta http-equiv="Content-Security-Policy" content="script-src \'none\'; object-src \'none\'; base-uri \'none\'; form-action \'none\'">';
            const stylesheet=D.querySelector('link[href*="/assets/document-preview.css"]');
            const style=node('link');style.rel='stylesheet';if(stylesheet)style.href=stylesheet.href;
            frame.allowFullscreen=true;
            frame.srcdoc='<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'+policy+
              (stylesheet?style.outerHTML:'')+'</head><body class="preview-document">'+result.html+'</body></html>';
          }
          if(hasAttachments){
            const hasInlineLinks=result.html.includes('data-pdf-attachment-id=');
            let viewer;
            if(hasInlineLinks){
              // Bind links inside srcdoc while keeping document scripts and downloads sandboxed.
              frame.setAttribute('sandbox','allow-same-origin');
              frame.addEventListener('load',()=>{
                const document=frame.contentDocument;
                if(ticket.active()&&document?.URL==='about:srcdoc')viewer?.bindLinks(document);
              },{signal:ticket.signal});
            }
            viewer=source.mountPdfAttachments(previewContent,frame,()=>result,ticket,
              id=>session.attachmentUrl(item.id,id),
              {showPackageList:result.attachments.some(item=>item.package_path)});
          }else if(suffix==='docx'){
            previewContent.replaceChildren(node('p','按 Word 原文结构渲染，字体以本机系统字体呈现；分页、页眉页脚与自动编号以 Word 打开为准。','subtle preparation-word-note'),frame);
          }else previewContent.replaceChildren(frame);
          for(const warning of result.warnings||[])previewContent.append(node('p',String(warning),'subtle'));return;
        }
        if(!video&&!image&&suffix!=='pdf'&&suffix!=='txt'){
          previewContent.replaceChildren(node('p','该格式暂不支持原版式预览，请下载原件核对；开始解析后可查看正文。'));
          return;
        }
        const blob=await load();if(!current())return;
        const url=downloadUrl(blob);
        if(video){
          const player=node('video',undefined,'document-preview-video'),state=node('span',undefined,'source-video-state');
          player.setAttribute('aria-label',item.original_name);
          if(source)source.bindVideoPreview(player,state,ticket);
          else{player.controls=true;player.playsInline=true;player.preload='metadata';}
          player.src=url;previewContent.replaceChildren(player,state);
        }else if(image){
          const picture=node('img',undefined,'document-preview-image');picture.src=url;picture.alt=item.original_name;
          previewContent.replaceChildren(picture);
        }else if(suffix==='pdf'){
          const frame=node('iframe');frame.src=url;frame.title=item.original_name;previewContent.replaceChildren(frame);
        }else{
          const text=await blob.text();if(current())previewContent.replaceChildren(node('pre',text));
        }
      }catch(error){if(current()&&error.name!=='AbortError'){
        const status=node('p',error.message,'preparation-error');status.setAttribute('role','status');previewContent.replaceChildren(status);
      }}
    }
    async function previewResult(item){
      previewScope?.dispose?.();previewScope=null;const marker={};previewScope=marker;
      clearPreviewDownload();overlay.dataset.previewKind='text';
      const fallbackTitle=item.options?.title||item.original_name;
      previewTitle.textContent=fallbackTitle+' · 正文与切片';previewContent.replaceChildren(node('p','读取结果…'));overlay.showModal();
      try{const result=await session.result(item.id);if(!overlay.open||previewScope!==marker)return;
        const title=result.title||fallbackTitle;
        previewTitle.textContent=title+' · 正文与切片';
        previewContent.replaceChildren();
        if(result.source_title&&result.source_title!==title)previewContent.append(node('p','原文标题 · '+result.source_title));
        if(result.document_time&&root.DocumentTemporalUI){
          previewContent.insertAdjacentHTML('beforeend',root.DocumentTemporalUI.render(result.document_time));
        }
        const text=P.previewText(result.text||'',item.original_name);
        previewContent.append(node('h4','解析正文'),node('pre',text||'未识别到正文'));
        for(const warning of result.warnings||[])previewContent.append(node('p',typeof warning==='string'?warning:(warning.message||warning.code||'解析提示'),warning?.severity==='warning'?'subtle':'preparation-error'));
        const chunks=result.chunks||[];previewContent.append(node('h4',`切片（${chunks.length}）`));
        chunks.forEach((chunk,i)=>{
          const detail=node('details'),location=[chunk.metadata?.article_number,P.sourceLabel(chunk)].filter(Boolean).join(' · ');
          const text=P.previewText(chunk.text||'',item.original_name);
          const summary=node('summary',`片段 ${i+1} · ${text.length} 字`+(location?' · '+location:''));
          detail.append(summary,node('pre',text));previewContent.append(detail);
        });
      }catch(error){if(overlay.open&&previewScope===marker){
        previewContent.replaceChildren(node('p',error.message,'preparation-error'));
        if(error.status===409&&item.status!=='published')previewContent.append(makeButton('重新解析此文件',()=>reparse([item.id])));
      }}
    }
    const hasParseHistory=()=>items().some(i=>i.status!=='staged');
    async function loadDrafts(){
      const p=owner,category=material,result=await P.request('/api/projects/'+encodeURIComponent(p)+'/preparations');if(owner!==p||material!==category||!active)return;
      draftList.replaceChildren();for(const draft of result.items||[]){
        if((draft.defaults?.metadata?.material_category||'platform_rule')!==category)continue;
        const unfinished=(draft.items||[]).filter(i=>i.status!=='published');if(!unfinished.length)continue;
        const running=unfinished.filter(i=>['queued','running','cancelling'].includes(i.status)).length;
        draftList.append(makeButton(`${unfinished[0].original_name} · ${unfinished.length} 份 · ${running?running+' 份解析中':'查看详情'}`,async()=>{
        if(uploading||busy)throw Error('请等待当前操作完成。');const restored=attach(draft.id),ticket=generation;await restorePreparation(restored);if(ticket!==generation||!active)return;if(clearSubmittedSession(restored)){render();message('这些文件已提交，请到“处理批次”查看进度。');return;}restoreSettings();selected.clear();items().forEach(i=>selected.add(i.id));step=hasParseHistory()?2:0;render();schedule();
      }));}
      if(!draftList.children.length)draftList.append(node('p','没有未完成的上传。'));
    }
    function clearSubmittedSession(target=session){
      if(!target||target!==session||!viewData.items?.length||items().length||uploading>0||uploads.size>0)return false;
      clearTimeout(timer);target.dispose();session=null;viewData={items:[]};step=0;configurationVersion=0;
      selected.clear();independent.clear();locals.clear();uploads.clear();clearEditor();
      try{root.localStorage?.removeItem(key());}catch{}
      if(material==='regulatory')selectMode('documents');
      discovery?.restore();
      restoreConcurrency();
      return true;
    }
    function reset(){
      clearTimeout(timer);session?.dispose();session=null;viewData={items:[]};owner=null;generation++;step=0;selected.clear();independent.clear();locals.clear();uploads.clear();uploading=0;busy=null;clearEditor();hideNotice();previewScope?.dispose?.();previewScope=null;if(overlay.open)overlay.close();discovery?.restore();restoreConcurrency();render();
    }
    function selectMode(value){
      const mode=D.getElementById('extraction-mode');
      if(!mode||!value||mode.value===value)return;
      mode.value=value;
      mode.dispatchEvent(new Event('change',{bubbles:true}));
    }
    function restoreConcurrency(value='auto'){
      const select=D.getElementById('ingest-concurrency');
      if(!select)return;
      if(!Array.from(select.options).some(option=>option.value===String(value))){
        const option=node('option',value+' 份');option.value=value;select.append(option);
      }
      select.value=String(value);
    }
    function restoreSettings(){
      configurationVersion=session?.snapshot().settings_version||0;
      const saved=session?.snapshot().publication_settings;
      selectMode(saved?.extraction_mode||(material==='regulatory'?'documents':null));
      discovery?.restore(saved);
      restoreConcurrency(saved?.requested_concurrency);
      if(!saved)return;
      for(const [key,element] of Object.entries({chunk_strategy:'parse-strategy',chunk_size:'parse-size',chunk_overlap:'parse-overlap',extract_attributes:'parse-attributes',relation_constraint_mode:'parse-relation-constraints',resolve_entities:'parse-resolve',auto_merge:'parse-merge',merge_threshold:'parse-threshold'})){
        const input=D.getElementById(element);if(!input||saved[key]===undefined)continue;if(input.type==='checkbox')input.checked=saved[key];else input.value=saved[key];
      }
    }
    render();
    return {
      async open({materialCategory=material}={}){
        const projectId=project(),projectChanged=owner!==projectId,materialChanged=material!==materialCategory;
        if(projectChanged||materialChanged)reset();
        active=true;owner=projectId;
        const strategy=D.getElementById('parse-strategy');
        if(materialChanged){
          if(materialCategory==='regulatory'){
            platformStrategy=strategy?.value;
            platformMode=D.getElementById('extraction-mode')?.value;
          }else{
            if(strategy&&platformStrategy)strategy.value=platformStrategy;
            selectMode(platformMode);
          }
        }
        material=materialCategory;
        if(material==='regulatory'&&(projectChanged||materialChanged)){
          if(strategy)strategy.value='regulatory';
          selectMode('documents');
        }
        if(strategy)strategy.disabled=material==='regulatory';
        instruction.textContent=material==='regulatory'?'一份文件对应一个法规版本。上传后填写发布机关、文号、来源和生效日期，再检查按条切分的结果。':'文件先暂存，配置后可开始解析。';
        if(!session){let old;try{old=root.localStorage?.getItem(key());}catch{}
          if(old){const restored=attach(old),ticket=generation;try{await restorePreparation(restored);if(ticket!==generation||!active)return;if(!clearSubmittedSession(restored)){restoreSettings();items().forEach(i=>selected.add(i.id));step=hasParseHistory()?2:0;}}catch(error){if(ticket!==generation||!active)return;if([403,404,410].includes(error.status)){try{root.localStorage.removeItem(key());}catch{}session.dispose();session=null;}else showError(error);}}
        }else if(!busy&&!uploading&&!editing){
          clearTimeout(timer);
          const target=session,ticket=generation;
          try{await restorePreparation(target);}
          catch(error){if(ticket===generation&&active)showError(error);}
          if(ticket!==generation||!active)return;
          clearSubmittedSession(target);
        }
        if(step===0&&drafts.open)loadDrafts().catch(error=>{if(active)showError(error);});
        render();schedule();
      },
      close(){active=false;clearTimeout(timer);clearTimeout(dragTimer);dragging(false);if(overlay.open)closePreview();},
      projectChanged:reset,snapshot:()=>({step,project:owner,session:session?.snapshot()}),
    };
  }
})(window);
