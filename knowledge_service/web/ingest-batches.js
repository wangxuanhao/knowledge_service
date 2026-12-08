// 浏览器负责提交文件和控制指令，持久化的批次状态由后台处理并回传。
/* Durable batch control: browser uploads bytes; server owns processing state. */
(() => {
  async function pool(items,limit,run){
    const results=new Array(items.length);let next=0;
    await Promise.all(Array.from({length:Math.min(limit,items.length)},async()=>{
      while(next<items.length){const i=next++;try{results[i]={status:'fulfilled',value:await run(items[i],i)};}
        catch(reason){results[i]={status:'rejected',reason};}}
    }));return results;
  }
  const retryLabels={resume_checkpoint:'从断点继续',retry_failed_chunks:'只重试失败切片',restart_document:'整份重新处理'};
  const adaptiveDiscovery=(item,settings)=> (item.extraction_mode??settings?.extraction_mode)==='discovery'&&
    (item.extraction_context??settings?.extraction_context)==='adaptive';
  function failureLocation(item,adaptive){
    if(item.failed_chunk_ordinal==null)return '';
    return adaptive?'抽取窗口失败':'第 '+(item.failed_chunk_ordinal+1)+' 个切片';
  }
  function failureCsv(items,settings){
    const cell=value=>'"'+String(value??'').replace(/^[=+@-]/,"'$&").replace(/"/g,'""')+'"';
    return '\uFEFF'+[['文件','阶段','失败范围','错误码','原因','重试次数','下次重试'],...items.map(x=>[
      x.original_name,x.stage,failureLocation(x,adaptiveDiscovery(x,settings)),x.error_code,x.public_error,x.auto_retry_count,x.next_retry_at])]
      .map(row=>row.map(cell).join(',')).join('\r\n');
  }
  function assertSessionSettings(previous,current){
    if(previous?.extraction_mode!==current.extraction_mode||(previous?.ontology_id??null)!==(current.ontology_id??null)){
      throw Error('未完成上传批次的提取模式或本体版本与当前选择不同。请先清空文件列表，再重新选择文件提交新批次。');
    }
    if((previous?.document_time_mode||'manual')!==(current.document_time_mode||'manual')){
      throw Error('未完成上传批次的文档时间模式与当前选择不同。请先清空文件列表，再重新选择文件提交新批次。');
    }
  }
  function queueLease(queue,project,currentProject){
    const generation=queue?.generation;
    const current=()=>Boolean(queue&&project===currentProject()&&queue.generation===generation);
    return {current,setSession(value){if(current())queue.batchSession=value;},
      release(value){if(current()&&queue.batchSession===value)queue.batchSession=null;},
      setStatus(...args){if(current())queue.setStatus(...args);}};
  }
  const helpers={pool,retryLabels,failureCsv,assertSessionSettings,queueLease};
  if(typeof module!=='undefined')module.exports=helpers;
  if(typeof window==='undefined')return;
  const states={draft:'待上传',uploading:'上传中',staged:'已上传',pending:'排队',queued:'排队',running:'处理中',parsing:'解析',parse:'解析',ocr:'图像识别',asr:'语音转写',chunking:'生成切片',reusing_chunks:'复用已解析切片',extracting:'抽取',extraction:'抽取',merging:'融合',validating:'校验',committing:'写入',commit:'写入',completed:'完成',completed_with_errors:'部分失败',retry_wait:'等待自动重试',needs_attention:'需要处理',failed:'失败',interrupted:'已中断',paused:'已暂停',skipped:'已跳过',cancelled:'已取消'};
  const runtimeStates={pending:'排队中',queued:'排队中',completed:'已完成'};
  const modeLabels={documents:'仅文档检索',discovery:'开放发现',ontology:'使用项目本体'};
  const pauseReasons={llm_timeout:'多个文件遇到模型超时，检查模型连接后继续。',llm_rate_limited:'模型持续限流，稍后检查连接并继续。',llm_unavailable:'模型服务暂时不可用，检查服务后继续。',llm_auth_failed:'模型认证失败，请修正服务配置后继续。',llm_model_not_found:'配置的模型不存在，请修正配置后继续。'};
  const root=document.getElementById('ingest-batches');
  let capabilities=null,capabilityError=null,capabilityRead=null;
  const mounted=new Map();
  const overviews=new Map();let overviewSequence=0;
  const base=p=>'/api/projects/'+encodeURIComponent(p)+'/ingest-batches';
  const currentProject=()=>document.getElementById('project')?.value;
  const node=(tag,text,className='')=>{const n=document.createElement(tag);n.textContent=text??'';n.className=className;return n;};
  const pageVisible=id=>{const page=document.getElementById(id);return Boolean(page&&!page.hidden&&!page.classList.contains('hidden'));};
  const batchesVisible=()=>{
    if(window.LibraryWorkspace){const view=window.LibraryWorkspace.snapshot();return view.active&&view.mode==='batches'&&pageVisible('tab-ingest');}
    const page=document.getElementById('tab-ingest');return Boolean(root&&!root.hidden&&(!page||pageVisible('tab-ingest')));
  };
  const jobsVisible=()=>pageVisible('tab-runtime')&&pageVisible('tab-jobs');
  const listVisible=()=>batchesVisible()||jobsVisible();
  const pollingStates=new Set(['uploading','queued','running','parsing','parse','ocr','asr','chunking','reusing_chunks','extracting','extraction','merging','validating','committing','commit','retry_wait']);
  async function request(path,body,headers={},signal,method=body===undefined?'GET':'POST'){
    const multipart=typeof FormData!=='undefined'&&body instanceof FormData;
    const response=await fetch(path,{method,headers:{...(!multipart&&body!==undefined?{'Content-Type':'application/json'}:{}),...headers},body:body===undefined?undefined:multipart?body:JSON.stringify(body),...(signal?{signal}:{})});
    const data=await response.json();if(!response.ok)throw Error(typeof data.detail==='string'?data.detail:data.detail?.message||'批次请求失败（'+response.status+'）');return data;
  }
  function loadCapabilities(){
    if(capabilities)return Promise.resolve(capabilities);
    if(capabilityRead)return capabilityRead;
    capabilityRead=(async()=>{try{
      capabilities=await request('/api/ingest/capabilities');
      capabilityError=null;
      window.DocumentUploadQueue?.setCapabilities?.(capabilities);
      const select=document.getElementById('ingest-concurrency');
      if(select){
        const requested=select.value||'auto';
        const choices=capabilities.concurrency_choices||['auto'];
        const maximum=capabilities.server_concurrency_limit;
        select.replaceChildren();
        for(const choice of choices){
          if(choice!=='auto'&&choice>maximum&&String(choice)!==requested)continue;
          const label=choice==='auto'?(maximum?'自动（最多 '+maximum+' 份）':'自动'):choice+' 份';
          const option=node('option',label);option.value=choice;select.append(option);
        }
        select.value=choices.some(choice=>String(choice)===requested)?requested:'auto';
      }
      return capabilities;
    }catch(error){capabilityError=error;const help=document.getElementById('doc-upload-limits');if(help)help.textContent='未取得服务能力，暂不能提交批次。'+error.message;return null;}
    finally{capabilityRead=null;}})();return capabilityRead;
  }
  // Preserve the awaitable controller-ready contract without a hidden fetch.
  const ready=Promise.resolve();
  function button(text,action){const b=node('button',text,'secondary');b.type='button';b.onclick=async()=>{b.disabled=true;try{await action();}catch(e){status(e.message,true);}finally{b.disabled=b.dataset.inactive==='true';}};return b;}
  function batchProgress(batch){
    const counts=batch.counts||batch.summary||{};
    const total=Number(batch.total??batch.total_items??Object.values(counts).reduce((sum,n)=>sum+Number(n||0),0));
    const finished=['completed','succeeded','needs_attention','failed','interrupted','cancelled','skipped']
      .reduce((sum,state)=>sum+Number(counts[state]||0),0);
    return {counts,total,finished:Math.min(total,finished)};
  }
  function renderCounts(host,counts){
    host.replaceChildren();
    for(const [state,count] of Object.entries(counts)){
      if(!count)continue;
      const chip=node('span',(states[state]||state)+' '+count,'batch-count');
      chip.dataset.status=state;host.append(chip);
    }
    host.hidden=!host.children.length;
  }
  function batchConcurrency(id,{getBatch,visible,save}){
    const container=node('div','','batch-capacity'),row=node('div','','batch-capacity-row');
    const summary=node('p','','batch-capacity-value'),adjust=node('button','调整并发','secondary');
    const editor=node('form','','batch-capacity-editor'),heading=node('h4','调整批次并发');
    const note=node('p','所有批次共享服务处理名额。降低并发只影响后续排队，正在处理的文件会继续。','batch-capacity-note');
    const fields=node('div','','batch-capacity-fields'),label=node('label','同时处理文件数'),select=node('select');
    const actions=node('div','','batch-capacity-actions'),cancel=node('button','取消','secondary');
    const submit=node('button','保存并发'),error=node('p','','batch-error');
    const requested=()=>String(getBatch().requested_concurrency??'auto');
    const editable=()=>visible()&&batchProgress(getBatch()).total>1&&
      getBatch().can_configure_concurrency===true&&window.Auth?.isAdmin?.();
    let revision=0,loading=false,saving=false,original='';
    editor.id=id;heading.id=id+'-heading';note.id=id+'-note';select.id=id+'-count';label.htmlFor=select.id;
    editor.setAttribute('aria-labelledby',heading.id);select.setAttribute('aria-describedby',note.id);
    adjust.type=cancel.type='button';submit.type='submit';adjust.setAttribute('aria-controls',id);
    error.setAttribute('role','status');
    const field=node('div','','batch-capacity-field');field.append(label,select);
    actions.append(cancel,submit);fields.append(field,actions);editor.append(heading,note,fields);
    row.append(summary,adjust);container.append(row,editor,error);container.hidden=true;editor.hidden=true;
    adjust.hidden=true;adjust.setAttribute('aria-expanded','false');
    function syncButtons(){
      adjust.disabled=loading||saving;cancel.disabled=select.disabled=saving;
      submit.disabled=saving||!select.value||select.value===original;
    }
    function close(restoreFocus=false){
      revision++;loading=saving=false;editor.hidden=true;error.textContent='';
      adjust.setAttribute('aria-expanded','false');syncButtons();
      if(restoreFocus&&editable())adjust.focus();
    }
    function render(){
      const {total}=batchProgress(getBatch()),limit=Math.min(total,Number(getBatch().effective_concurrency));
      const canAdjust=editable();
      container.hidden=!visible()||total<2||!(limit>0);
      adjust.hidden=!canAdjust;
      if(!canAdjust)close();
      const value=requested();
      summary.textContent='本批并发 '+(value==='auto'?'自动':value+' 份')+' · 上限 '+limit+' 份';
    }
    adjust.onclick=async()=>{
      if(!editable()||loading||saving)return;
      if(!editor.hidden){close(true);return;}
      const version=++revision;
      loading=true;error.textContent='';syncButtons();
      const limits=await loadCapabilities();
      if(version!==revision||!editable())return;
      loading=false;
      if(!limits){error.textContent='未取得批次并发选项，请重试。';syncButtons();adjust.focus();return;}
      const {total}=batchProgress(getBatch());
      const max=Math.min(total,limits.server_concurrency_limit??total);
      const options=limits.concurrency_choices.filter(value=>value==='auto'||Number(value)<=max).map(value=>{
        const option=node('option',value==='auto'?'自动（最多 '+max+' 份）':value+' 份');option.value=String(value);return option;
      });
      original=requested();
      if(!options.some(option=>option.value===original)){
        const current=node('option','当前设置 · '+original+' 份');current.value='';current.disabled=true;options.unshift(current);original='';
      }
      select.replaceChildren(...options);select.value=original;editor.hidden=false;
      adjust.setAttribute('aria-expanded','true');syncButtons();select.focus();
    };
    select.onchange=()=>{error.textContent='';syncButtons();};
    cancel.onclick=()=>close(true);
    editor.onkeydown=event=>{
      if(event.key==='Escape'){event.preventDefault();event.stopPropagation();if(!saving)close(true);}
    };
    editor.onsubmit=async event=>{
      event.preventDefault();if(!editable()||editor.hidden||submit.disabled)return;
      const version=revision,value=select.value;
      saving=true;error.textContent='';syncButtons();
      try{await save(value==='auto'?'auto':Number(value));if(version===revision)close(true);}
      catch(failure){if(version===revision&&editable()){
        error.textContent='保存并发失败：'+failure.message;saving=false;syncButtons();submit.focus();
      }}
    };
    return {container,render};
  }
  function openBatch(project,batch,trigger){
    if(project!==currentProject())return;
    if(!batchesVisible()){
      if(window.LibraryWorkspace?.openBatch)return window.LibraryWorkspace.openBatch({projectId:project,batchId:batch.id,trigger});
      if(window.LibraryWorkspace)window.LibraryWorkspace.open('batches');
      else window.KnowledgeTabs?.open('ingest');
    }
    monitor(project,batch);
  }
  function createOverview(project,batch){
    const key=project+':'+batch.id,card=node('section','','ingest-batch-card');
    const overview=node('div','','batch-overview'),identity=node('div','','batch-identity');
    const heading=node('h3'),created=node('p','','batch-created'),badge=node('span','','batch-status');
    const extraction=node('p','','batch-created batch-extraction-context');
    const confirmation=node('p','','batch-created');confirmation.hidden=true;confirmation.setAttribute('role','status');
    const description=node('div','','batch-identification');description.append(heading,created,extraction,confirmation);
    const counts=node('div','','batch-counts'),progress=node('progress'),progressLabel=node('span'),progressRow=node('div','','batch-progress');
    const detail=node('div','','batch-detail');detail.id='batch-detail-'+(++overviewSequence);detail.hidden=true;
    const toggle=button('查看批次详情',()=>{
      if(project!==currentProject())return;
      const control=mounted.get(key);
      if(overviews.get(key)===view&&control?.expanded&&batchesVisible()){control.collapse();return;}
      return openBatch(project,batch,toggle);
    });
    toggle.classList.add('batch-toggle');toggle.setAttribute('aria-expanded','false');toggle.setAttribute('aria-controls',detail.id);
    progress.setAttribute('aria-label','本批已结束文件数');
    identity.append(description,badge);progressRow.append(progressLabel,progress);
    overview.append(identity,progressRow,counts,toggle);card.append(overview,detail);
    function update(value){
      batch=value;
      heading.textContent=modeLabels[batch.settings?.extraction_mode]||'文档处理批次';
      const settings=batch.settings||{};
      extraction.hidden=settings.extraction_mode!=='discovery'||!settings.extraction_context;
      if(!extraction.hidden){
        const upperLimit=settings.extraction_window_tokens;
        extraction.textContent=settings.extraction_context==='adaptive'
          ?'自适应长上下文 · 正文窗口 '+(Number.isInteger(upperLimit)?upperLimit.toLocaleString('en-US')+'（上限）':'使用服务默认')
          :'按现有切片抽取';
      }
      const admission=batch.discovery_confirmation;
      confirmation.hidden=!admission;
      if(admission){
        const result=admission.result||{};
        if(result.status==='needs_review'){
          confirmation.textContent='本体版本已变化 · 本批需重新核对';
        }else if(admission.status==='completed'){
          const confirmed=Number(result.confirmed||0)+Number(result.already_confirmed||0);
          confirmation.textContent='已确认入图 '+confirmed+' 条 · 待复核 '+Number(result.needs_review||0)+' 条';
        }else if(pollingStates.has(admission.status)){
          confirmation.textContent=admission.status==='running'?'正在核对本批知识':'等待核对本批知识';
        }else{
          confirmation.textContent='自动确认需检查 · 可在后台任务中重试';
        }
      }
      const time=window.DisplayTime.format(batch.created_at,'');
      created.textContent=['批次 #'+String(batch.id).slice(0,8),time].filter(Boolean).join(' · ');
      created.setAttribute('title',batch.id);
      const values=batchProgress(batch);
      const succeeded=Number(values.counts.completed||0)+Number(values.counts.succeeded||0);
      const failures=Number(values.counts.needs_attention||0)+Number(values.counts.failed||0);
      badge.textContent=batch.status==='completed_with_errors'&&!succeeded&&failures?'处理失败':states[batch.status]||batch.status||'正在读取';
      badge.dataset.status=batch.status||'';
      progressRow.dataset.tone=failures||values.counts.interrupted?'warning':batch.status==='completed'?'success':'active';
      progressRow.hidden=!values.total;
      renderCounts(counts,values.counts);
      progress.max=Math.max(1,values.total);progress.value=values.finished;progress.hidden=!values.total;
      progressLabel.textContent='已结束 '+values.finished+' / '+values.total+' 份';
    }
    const view={card,overview,detail,toggle,update};update(batch);return view;
  }
  function batchOverview(project,batch){
    const key=project+':'+batch.id;let view=overviews.get(key);
    if(!view){view=createOverview(project,batch);overviews.set(key,view);}else view.update(batch);
    return view;
  }
  function monitor(project,batch,{itemId=null}={}){
    const key=project+':'+batch.id;if(mounted.has(key)){const control=mounted.get(key);control.show(itemId);return control;}
    const view=overviews.get(key)||batchOverview(project,batch),{card,detail,toggle}=view;card.dataset.batchId=batch.id;
    const error=node('p','','batch-error');error.setAttribute('role','status');
    const fileHeading=node('h4','本批文件'),fileToolbar=node('div','','batch-files-toolbar');
    const actions=node('div','','batch-actions'),filter=node('select');filter.setAttribute('aria-label','筛选文件状态');
    for(const [value,label] of [['','全部文件'],['needs_attention','需要处理'],['retry_wait','等待重试'],['completed','完成'],['interrupted','中断']]){const o=node('option',label);o.value=value;filter.append(o);}
    const rows=node('div','','batch-items'),pages=node('div','','batch-actions');
    const fileActions=node('div','','batch-file-toolbar-actions'),operations=node('div','','batch-operations');
    operations.hidden=true;
    let focusedItem=null,cursor='',nextCursor=null,timer=null,inFlight=null,generation=0,active=false,expanded=false,allFailures=[];
    let renderedItems=new Map();
    const url=base(project)+'/'+encodeURIComponent(batch.id);
    const showAll=button('查看本批全部文件',()=>control.show(null));
    fileActions.append(filter,showAll,button('刷新进度',()=>reload()));fileToolbar.append(fileHeading,fileActions);
    operations.append(node('h4','批次操作','batch-controls-heading'),actions);
    detail.append(error,fileToolbar,rows,pages,operations);
    function requireWriter(){if(project!==currentProject())throw Error('项目已变化，请重新打开当前项目批次');if(!window.Auth?.isAdmin?.())throw Error('只有管理员可以更改处理批次');}
    async function action(name,body={},method='POST'){requireWriter();await request(url+'/'+name,body,{},undefined,method);await reload();}
    const visible=()=>active&&expanded&&project===currentProject()&&batchesVisible();
    const concurrency=batchConcurrency(detail.id+'-concurrency',{getBatch:()=>batch,visible,
      save:value=>action('concurrency',{requested_concurrency:value},'PATCH')});
    view.overview.insertBefore(concurrency.container,toggle);
    const start=button('开始处理',()=>action('start')),pause=button('暂停',()=>action('pause')),resume=button('继续',()=>action('resume'));
    const retry=button('重试全部失败',()=>action('retry-failed',{mode:'resume_checkpoint'})),cancel=button('取消未开始文件',()=>action('cancel')),download=button('下载失败明细',async()=>{
      allFailures=[];let c='';do{const r=await request(url+'/items?status=needs_attention&limit=100&summary_only=true'+(c?'&cursor='+encodeURIComponent(c):''));allFailures.push(...(r.items||[]));c=r.next_cursor;}while(c);
      const blob=new Blob([failureCsv(allFailures,batch.settings)],{type:'text/csv;charset=utf-8'}),link=node('a');link.href=URL.createObjectURL(blob);link.download='批次失败明细.csv';link.click();setTimeout(()=>URL.revokeObjectURL(link.href),1000);
    });
    const review=button('核对本批次候选',async()=>{
      requireWriter();window.WorkspaceDrawers?.close({restoreFocus:false});await window.KnowledgeNavigation.open('ontology-model',{projectId:project});
      if(!window.OntologyIntake)throw Error('候选核对模块尚未就绪，请刷新页面。');
      await window.OntologyIntake.open({projectId:project,batchId:batch.id,trigger:review});
    });review.classList.add('admin-only');review.hidden=batch.settings?.extraction_mode!=='discovery';
    actions.append(start,pause,resume,retry,cancel,download,review);
    for(const control of [start,pause,resume,retry,cancel])control.classList.add('admin-only');
    filter.onchange=()=>{cursor='';reload();};
    function refresh(){
      clearTimeout(timer);
      if(!visible()){card.hidden=project!==currentProject()||!batchesVisible();return Promise.resolve();}
      if(inFlight)return inFlight.promise;
      card.hidden=false;
      const read={generation,controller:typeof AbortController==='function'?new AbortController():null};
      const accepts=()=>read===inFlight&&read.generation===generation&&visible();
      inFlight=read;
      read.promise=(async()=>{try{
        const signal=read.controller?.signal;
        const query=focusedItem?'limit=1&item_id='+encodeURIComponent(focusedItem):
          'limit=50&status='+encodeURIComponent(filter.value)+(cursor?'&cursor='+encodeURIComponent(cursor):'');
        const list=await request(url+'/items?'+query+'&include_batch=true&summary_only=true',undefined,{},signal);
        if(!accepts())return;
        const detail=list.batch||await request(url,undefined,{},signal);
        if(!accepts())return;
        batch=detail;
        view.update(batch);
        card.dataset.status=batch.status;
        const counts=batch.counts||batch.summary||{};
         review.hidden=batch.settings?.extraction_mode!=='discovery'||!(counts.completed||counts.succeeded);
        concurrency.render();
        const failures=(counts.needs_attention||0)+(counts.interrupted||0);
        const pending=['draft','uploading','staged','pending','queued','retry_wait'].some(s=>counts[s]>0);
        const controls=[[start,['draft','uploading','queued'].includes(batch.status)],[pause,batch.status==='running'],[resume,batch.status==='paused'],[retry,failures>0],[cancel,pending],[download,counts.needs_attention>0]];
        const writer=Boolean(window.Auth?.isAdmin?.());
        for(const [b,enabled] of controls){b.dataset.inactive=String(!enabled);b.disabled=!enabled;b.hidden=!enabled||(!writer&&b!==download);}
        operations.hidden=!(controls.some(([b])=>!b.hidden)||writer&&!review.hidden);
        error.textContent=batch.status==='paused'?(pauseReasons[batch.paused_reason]||batch.paused_reason||''):'';
        const nextItems=new Map(),visibleRows=[];
        for(const item of list.items||[]){
          const previous=renderedItems.get(item.id);
          const documentId=item.document_id||item.result?.document?.id||item.result?.document_id;
          const adaptive=adaptiveDiscovery(item,batch.settings);
          const stage=adaptive&&['extracting','extraction'].includes(item.stage)?'长上下文抽取':states[item.stage]||item.stage;
          const signature=JSON.stringify([item.original_name,item.status,item.stage,item.progress,item.error_code,
            item.failed_chunk_ordinal,item.public_error,item.auto_retry_count,item.next_retry_at,
            documentId,item.source_version_id,batch.settings?.extraction_mode,adaptive]);
          if(previous?.signature===signature){
            previous.item=item;
            nextItems.set(item.id,previous);visibleRows.push(previous.row);
            continue;
          }
          const row=node('article','','batch-item');row.dataset.status=item.status;
          const entry={signature,row,item,diagnostics:null};
          const heading=node('div','','batch-file-heading');
          heading.append(node('strong',item.original_name),node('span',states[item.status]||item.status,'batch-file-status'));row.append(heading);
          if(item.stage&&!item.error_code){
            const percent=item.status==='running'&&Number.isFinite(item.progress)?' · '+Math.round(item.progress)+'%':'';
            row.append(node('p','当前阶段：'+stage+percent,'batch-file-stage'));
            if(percent){const track=node('div','','batch-progress batch-progress--file'),progress=node('progress');
              progress.max=100;progress.value=item.progress;progress.setAttribute('aria-label',item.original_name+'处理进度');
              track.append(progress);row.append(track);}
          }
          const rowActions=node('div','','batch-item-actions');
          if(item.error_code){const diagnostics=node('details','','batch-item-details');diagnostics.open=previous?.diagnostics?.open??true;
            entry.diagnostics=diagnostics;
            diagnostics.append(node('summary',['失败详情',stage,failureLocation(item,adaptive)].filter(Boolean).join(' · ')),
              node('p',item.public_error||item.error_code,'batch-error'));
            if(item.auto_retry_count||item.next_retry_at)diagnostics.append(node('small','自动重试 '+(item.auto_retry_count||0)+' 次'+(item.next_retry_at?' · 下次 '+window.DisplayTime.format(item.next_retry_at):'')));
            const tools=node('div','','batch-actions admin-only');
            for(const [mode,label] of Object.entries(retryLabels)){
              if(mode==='retry_failed_chunks'&&(item.failed_chunk_ordinal==null||item.error_code==='llm_not_configured'))continue;
              const retryLabel=adaptive&&mode==='retry_failed_chunks'?'只重试失败窗口':label;
              tools.append(button(retryLabel,()=>{requireWriter();return request(url+'/items/'+encodeURIComponent(item.id)+'/retry',{mode}).then(reload);}));
            }
            diagnostics.append(tools);row.append(diagnostics);
          }
          if(item.source_version_id)rowActions.append(button('查看资料',()=>{
            if(project!==currentProject())return;
            window.WorkspaceDrawers?.close({restoreFocus:false});
            return window.SourceReader?.open({projectId:project,versionId:item.source_version_id});
          }));
          if(item.status==='completed'&&documentId){
            if(batch.settings?.extraction_mode!=='documents')rowActions.append(button('查看本次抽取结果',()=>{
              const selected=entry.item;
              window.WorkspaceDrawers?.close({restoreFocus:false});
              return window.IngestResults?.showBatchItem(selected,{
                projectId:project,mode:batch.settings?.extraction_mode||'ontology',ontologyId:batch.settings?.ontology_id,
                async loadItem(){
                  if(Object.hasOwn(selected,'result'))return selected;
                  const page=await request(url+'/items?limit=1&item_id='+encodeURIComponent(selected.id));
                  const [saved]=page.items||[];
                  if(saved?.id!==selected.id)throw Error('未找到这份文件的处理结果。');
                  return saved;
                },
              });
            }));
            if(batch.settings?.extraction_mode==='discovery'){
              const structure=button('核对候选与完善结构',async()=>{
                requireWriter();window.WorkspaceDrawers?.close({restoreFocus:false});
                await window.KnowledgeNavigation.open('ontology-model',{projectId:project});
                if(!window.OntologyIntake)throw Error('结构候选模块尚未就绪，请刷新页面。');
                const currentItem=entry.item;
                const runId=currentItem.run_id||currentItem.result?.run_id||currentItem.result?.document?.metadata?.run_id;
                if(!runId)throw Error('此文件结果缺少本次处理的运行标识；请从资料库查看当前文档候选。');
                await window.OntologyIntake.open({projectId:project,documentId,documentTitle:currentItem.original_name,batchId:currentItem.batch_id||batch.id,runId,trigger:structure});
              });structure.className+=' admin-only';rowActions.append(structure);
            }
          }
          if(rowActions.childElementCount)row.append(rowActions);
          nextItems.set(item.id,entry);visibleRows.push(row);
        }
        renderedItems=nextItems;
        if(!visibleRows.length){
          const message=focusedItem?'本批次中未找到该文件。':'当前筛选没有文件。';
          if(rows.children.length!==1||rows.children[0].textContent!==message)rows.replaceChildren(node('p',message,'subtle'));
        }else{
          // Drop obsolete rows first so later unchanged rows are not moved.
          const keep=new Set(visibleRows);
          for(const row of Array.from(rows.children))if(!keep.has(row))rows.removeChild(row);
          visibleRows.forEach((row,index)=>{
            if(rows.children[index]!==row)rows.insertBefore(row,rows.children[index]||null);
          });
        }
        nextCursor=list.next_cursor;pages.replaceChildren();if(cursor)pages.append(button('回到首页',()=>{cursor='';return reload();}));if(nextCursor)pages.append(button('下一页',()=>{cursor=nextCursor;return reload();}));
      }catch(e){if(accepts()&&e.name!=='AbortError')error.textContent='批次更新失败：'+(e.message==='Failed to fetch'?'无法连接服务，请检查连接后重试。':e.message);}
      finally{if(read===inFlight){inFlight=null;if(visible()&&(pollingStates.has(batch.status)||pollingStates.has(batch.discovery_confirmation?.status)))timer=setTimeout(refresh,2000);}}
      })();return read.promise;
    }
    function abortRead(){generation++;clearTimeout(timer);inFlight?.controller?.abort();inFlight=null;}
    function reload(){abortRead();return refresh();}
    function suspend(){active=false;abortRead();concurrency.render();}
    function hide(){suspend();card.hidden=true;}
    const control={card,refresh,get expanded(){return expanded;},
      show(itemId){for(const other of mounted.values())if(other!==control)other.collapse();
        if(focusedItem!==itemId){
          focusedItem=itemId;cursor='';filter.value='';abortRead();error.textContent='';rows.replaceChildren(node('p','正在读取文件进度…','subtle'));pages.replaceChildren();
        }
        fileHeading.textContent=focusedItem?'资料处理进度':'本批文件';showAll.hidden=!focusedItem;filter.hidden=Boolean(focusedItem);
        if(![...listHost.children].includes(card))listHost.prepend(card);
        expanded=true;active=batchesVisible()&&project===currentProject();detail.hidden=false;toggle.textContent='收起文件';toggle.setAttribute('aria-expanded','true');return refresh();},
      collapse(){suspend();expanded=false;detail.hidden=true;toggle.textContent='查看批次详情';toggle.setAttribute('aria-expanded','false');},
      resume(){card.hidden=false;if(expanded&&!active){active=true;void refresh();}},hide,
      stop(){hide();card.remove();mounted.delete(key);overviews.delete(key);}};
    mounted.set(key,control);control.show(itemId);return control;
  }
  async function submit(project,documents,settings){
    const queue=window.DocumentUploadQueue,lease=queueLease(queue,project,currentProject);
    await loadCapabilities();
    if(!capabilities)throw Error('未取得服务能力，请刷新后重试。'+(capabilityError?.message||''));
    let session=lease.current()?queue.batchSession:null;
    if(session?.project===project)assertSessionSettings(session.batch.settings,settings);
    if(!session||session.project!==project){const created=await request(base(project),{settings});session={project,batch:created};lease.setSession(session);}
    const batch=session.batch;
    const results=await pool(documents,3,async(doc)=>{
      lease.setStatus(doc.file,'uploading');
      const form=new FormData();form.append('file',doc.file,doc.file.name);form.append('options',JSON.stringify({title:doc.title,metadata:doc.metadata}));
      const idempotencyKey=doc.queueItem?.idempotencyKey||crypto.randomUUID();if(doc.queueItem)doc.queueItem.idempotencyKey=idempotencyKey;
      try{const item=await request(base(project)+'/'+encodeURIComponent(batch.id)+'/files',form,{'Idempotency-Key':idempotencyKey});lease.setStatus(doc.file,'queued',item.id||'已上传');return item;}
      catch(e){lease.setStatus(doc.file,'failed',e.message);throw e;}
    });
    const failed=results.filter(r=>r.status==='rejected').length;
    if(failed){throw Error(failed+' 个文件上传失败。已上传文件保留，点击“重试失败”补传后开始处理。');}
    await request(base(project)+'/'+encodeURIComponent(batch.id)+'/start',{});lease.release(session);
    return batch;
  }
  const listError=node('div','','batch-list-error');listError.setAttribute('role','alert');listError.hidden=true;
  const listHost=node('div','','batch-list');
  const listEmpty=node('p','当前项目还没有处理批次，添加文件并提交后会在这里展示。','batch-list-empty');
  root?.prepend(listError,listHost);
  let listRead=null,listGeneration=0,mountedProject=currentProject();
  function invalidateList(){listGeneration++;listRead?.controller?.abort();listRead=null;}
  function visibilityChanged(){
    for(const control of mounted.values()){if(batchesVisible())control.resume();else control.hide();}
    if(!listVisible())invalidateList();
  }
  function summaryCard(project,batch){
    const {counts,total,finished}=batchProgress(batch);
    const card=node('article','','runtime-task');
    const header=node('header','','runtime-task-header'),identity=node('div','','runtime-task-identity');
    const title=node('h4',modeLabels[batch.settings?.extraction_mode]||'文档处理批次','runtime-task-title');
    const timestamp=window.DisplayTime.format(batch.created_at,'');
    const meta=node('p',['批次 #'+String(batch.id).slice(0,8),timestamp].filter(Boolean).join(' · '),'runtime-task-meta');
    meta.title=batch.id;
    const badge=node('span',runtimeStates[batch.status]||states[batch.status]||batch.status||'正在读取','runtime-task-status');
    badge.dataset.status=batch.status||'';
    identity.append(title,meta);header.append(identity,badge);
    const progressRow=node('div','','runtime-task-progress'),progress=node('progress');
    progress.setAttribute('aria-label','本批已结束文件数');
    progress.max=Math.max(total,1);progress.value=finished;progress.hidden=!total;
    progressRow.append(progress,node('span',total?`已结束 ${finished} / ${total} 个文件`:'暂无文件'));
    const fileCounts=node('div','','batch-counts');
    renderCounts(fileCounts,counts);
    const actions=node('div','','runtime-task-actions');
    const details=button('查看批次详情',()=>openBatch(project,batch,details));
    actions.append(details);
    card.append(header,progressRow,fileCounts,actions);
    return card;
  }
  function loadRecent(){
    const project=currentProject();if(!listVisible())return Promise.resolve();
    if(!project){
      if(jobsVisible())document.getElementById('ingest-batch-tasks')?.replaceChildren(node('p','请先选择项目。','runtime-task-message'));
      return Promise.resolve();
    }
    if(listRead?.project===project)return listRead.promise;
    const read={project,generation:listGeneration,controller:typeof AbortController==='function'?new AbortController():null};
    const accepts=()=>listRead===read&&read.generation===listGeneration&&project===currentProject()&&listVisible();
    listRead=read;
    read.promise=(async()=>{try{
      const result=await request(base(project)+'?limit=20',undefined,{},read.controller?.signal);if(!accepts())return;
      listError.hidden=true;listError.replaceChildren();
      const batches=result.items||result.batches||[];
      if(jobsVisible()){
        document.getElementById('ingest-batch-tasks')?.replaceChildren(
          ...(batches.length?batches.map(batch=>summaryCard(project,batch)):[node('p','当前项目暂无文档批次。','runtime-task-message')]));
      }
      const cards=[];
      if(batchesVisible()){
        for(const batch of batches){
          const view=batchOverview(project,batch);view.card.hidden=false;cards.push(view.card);
        }
        for(const control of mounted.values())if(control.expanded){
          const index=cards.indexOf(control.card);if(index>=0)cards.splice(index,1);
          cards.unshift(control.card);
        }
        listHost.replaceChildren(...(cards.length?cards:[listEmpty]));
      }
    }catch(e){
      if(!accepts()||e.name==='AbortError')return;
      const message='批次列表读取失败：'+(e.message==='Failed to fetch'?'无法连接服务，请检查连接。':e.message);
      if(batchesVisible()&&root){listError.hidden=false;listError.replaceChildren(node('span',message),button('重新加载',loadRecent));}
      if(jobsVisible()){
        const error=node('p',message,'runtime-task-message error');
        error.setAttribute('role','alert');
        document.getElementById('ingest-batch-tasks')?.replaceChildren(error);
      }
    }
    finally{if(listRead===read)listRead=null;}})();return read.promise;
  }
  function projectChanged(){const project=currentProject();if(project===mountedProject)return;mountedProject=project;
    invalidateList();for(const c of [...mounted.values()])c.stop();overviews.clear();listError.hidden=true;listHost.replaceChildren();document.getElementById('ingest-batch-tasks')?.replaceChildren();loadRecent();}
  document.getElementById('project')?.addEventListener('change',projectChanged);
  document.getElementById('load-jobs')?.addEventListener('click',loadRecent);
  window.RuntimeView?.on('jobs',loadRecent);
  document.addEventListener('workspace:page-changed',visibilityChanged);
  window.IngestBatches={...helpers,ready,loadCapabilities,submit,monitor,loadRecent,projectChanged,visibilityChanged,get capabilities(){return capabilities;}};
})();
