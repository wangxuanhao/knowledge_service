// 索引面板复用项目级状态。构建由后台自动推进，面板仅在需要刷新进度时轮询。
/* Shared index status; normal updates are automatic. */
(function(global){
  const jobActive=job=>['queued','running','retry_wait'].includes(job?.status);
  function shouldPoll({open,hidden,state}){return Boolean(open&&!hidden&&['building','leased','not_built','requires_rebuild','failed'].includes(state));}
  function indexStatus(result,error){
    const view=(label,tone,detail,progress=null)=>({label,tone,detail,progress});
    if(error)return view('向量索引状态读取失败','attention','稍后自动重试，也可打开检索索引刷新。');
    if(!result)return view('正在读取向量索引','working','正在核对当前项目的检索状态。');
    const {state,job,watermark,applied_seq:applied}=result;
    const remaining=Number.isSafeInteger(watermark)&&Number.isSafeInteger(applied)?Math.max(0,watermark-applied):null;
    if(result.automatic===false)return view('向量检索未启用','attention','当前服务未配置向量索引。');
    if(state==='ready'&&Number.isSafeInteger(watermark)&&applied===watermark){
      return view('向量检索可用','ready','当前项目可以使用语义和混合检索。');
    }
    if(result.searchable){
      const served=result.search_applied_seq??applied;
      const waiting=Number.isSafeInteger(watermark)&&Number.isSafeInteger(served)?Math.max(0,watermark-served):null;
      const detail=waiting>0?`还有 ${waiting} 项变更待同步。`:'后台正在更新检索索引。';
      const progress=job?.status==='running'&&Number.isFinite(job.progress)?job.progress:null;
      return view('已索引资料可检索','working',detail,progress);
    }
    if(job?.status==='retry_wait')return view('向量索引等待重试','attention','后台将自动重试，重试完成后可使用语义和混合检索。');
    if(job?.status==='queued')return view('向量索引排队中','working','等待后台处理，完成后会自动更新状态。');
    if(state==='failed'||state==='requires_rebuild'||job?.status==='failed'){
      return view('向量索引需要恢复','attention','可在检索索引中查看原因和恢复操作。');
    }
    if(state==='not_built')return view('向量索引等待建立','working','有正式知识后由后台建立索引。');
    if(state==='building'||state==='leased'||state==='ready'){
      const progress=job?.status==='running'&&Number.isFinite(job.progress)&&job.progress>=0&&job.progress<=100?job.progress:null;
      const detail=job?.status==='running'&&job.stage?job.stage
        :remaining>0?`还有 ${remaining} 项变更待同步。`:'后台正在处理索引变更。';
      return view('向量索引同步中','working',detail,progress);
    }
    return view('向量索引状态待核对','attention','可在检索索引中重新读取状态。');
  }

  function createMonitor({read,render,schedule=setTimeout,cancel=clearTimeout}){
    let project='',visible=false,result=null,failed=false,request=null,timer=null,generation=0;
    let counts=false,requestCounts=false;
    function stop(){
      generation++;
      request=null;
      cancel(timer);
      timer=null;
    }
    function load(){
      if(!visible||!project)return;
      const stamp=generation;
      if(request){
        if(!counts||requestCounts)return request;
        return request.then(()=>stamp===generation&&counts?load():undefined);
      }
      cancel(timer);
      timer=null;
      requestCounts=counts;
      request=read(project,requestCounts).then(value=>{
        if(stamp!==generation)return;
        result=value;
        failed=false;
      }).catch(()=>{
        if(stamp!==generation)return;
        result=null;
        failed=true;
      }).finally(()=>{
        if(stamp!==generation)return;
        request=null;
        render(result,failed);
        const status=indexStatus(result,failed);
        const settled=status.tone==='ready'||result?.automatic===false;
        const empty=result?.state==='not_built'&&!result.job&&(result.has_indexable_records===false||
          result.record_counts&&Object.values(result.record_counts).every(count=>count===0));
        const state=result?.state==='ready'?'building':result?.state;
        if(jobActive(result?.reconciliation)||!settled&&!empty&&(!result||shouldPoll({open:visible,hidden:false,state}))){
          timer=schedule(load,status.tone==='attention'?15000:5000);
        }
      });
      return request;
    }
    function sync(nextProject,nextVisible,{refresh=false,invalidate=false,includeCounts=false}={}){
      const changed=project!==nextProject,resuming=!visible&&nextVisible;
      if(changed||invalidate||visible&&!nextVisible)stop();
      if(changed||invalidate){result=null;failed=false;}
      project=nextProject;
      visible=nextVisible;
      counts=includeCounts;
      if(!project||!visible)return;
      render(result,failed);
      if(changed||resuming||refresh||invalidate||!result&&!timer)return load();
    }
    return {sync};
  }
  if(typeof module!=='undefined'&&module.exports)module.exports={shouldPoll,indexStatus,createMonitor};
  if(!global.document)return;
  const project=()=>document.getElementById('project')?.value||'';
  const readStatus=(projectId,includeCounts)=>api('/api/projects/'+encodeURIComponent(projectId)+
    '/indexes/status?include_counts='+includeCounts,undefined,'GET',
    {timeoutMs:10000,message:'读取检索索引状态超时。'});
  const indicators=()=>[...document.querySelectorAll('[data-vector-index-view]')];
  let active=null;
  function paint(result,failed){
    const {label,tone,detail,progress}=indexStatus(result,failed);
    for(const host of indicators()){
      const button=host.querySelector('[data-search-index]');
      if(button.textContent!==label)button.textContent=label;
      button.title=detail+' 点击查看检索索引。';
      host.dataset.tone=tone;
      const stage=host.querySelector('.project-vector-stage');
      const text=detail+(progress===null?'':` ${progress}%`);
      if(stage.textContent!==text)stage.textContent=text;
    }
    active?.update(result,failed);
  }
  const monitor=createMonitor({read:readStatus,render:paint});
  function refresh(options){
    const selected=project(),nodes=indicators();
    if(active&&active.projectId!==selected)active.close();
    for(const node of nodes)node.hidden=!selected;
    const visible=Boolean(selected&&!document.hidden&&(active||nodes.some(node=>node.getClientRects().length>0)));
    return monitor.sync(selected,visible,{...options,includeCounts:Boolean(active)});
  }

  function mount(parent,{compact=true}={}){
    if(!parent||parent.querySelector(':scope > [data-vector-index-view]'))return;
    const host=document.createElement('span'),button=document.createElement('button'),stage=document.createElement('span');
    host.className='project-vector-status'+(compact?' is-compact':'');
    host.dataset.vectorIndexView='';
    button.type='button';button.className='secondary';button.dataset.searchIndex='';
    button.textContent='正在读取向量索引';button.setAttribute('aria-live','polite');
    button.addEventListener('click',()=>open(project()).catch(error=>{if(typeof status==='function')status(error.message,true);}));
    stage.className='project-vector-stage';
    host.append(button,stage);parent.append(host);
    void refresh();
  }
  async function open(projectId){
    if(!projectId||projectId!==project())throw Error('请先选择项目');active?.close();
    const overlay=document.createElement('div');overlay.className='projects-modal-overlay active';
    overlay.innerHTML=`<section class="projects-modal management-drawer search-index-dialog" role="dialog" aria-modal="true" aria-labelledby="vector-index-title">
      <header class="projects-modal-header"><h3 id="vector-index-title">检索索引</h3><button type="button" data-close aria-label="关闭">×</button></header>
      <div class="projects-modal-body">
        <p data-state role="status">正在读取索引状态…</p>
        <dl data-counts class="search-index-counts"></dl>
        <progress data-progress max="100" hidden aria-label="索引构建进度"></progress>
        <p data-stage role="status" aria-live="polite"></p><p data-message role="status" aria-live="polite"></p>
        <section class="search-index-check" data-check-section>
          <h4>一致性校验</h4>
          <div class="search-index-check-fields">
            <label>校验范围
              <select data-check-scope>
                <option value="recent">最近 512 项变更</option>
                <option value="document">指定文档的切片</option>
                <option value="batch">指定上传批次的切片</option>
                <option value="full">全量校验</option>
              </select>
            </label>
            <label data-check-key-label hidden><span data-check-key-name>文档 ID</span><input type="text" data-check-key maxlength="256"></label>
          </div>
          <div class="search-index-check-actions">
            <button type="button" data-check disabled>开始校验</button>
            <button type="button" data-repair class="secondary" hidden disabled>补齐所列差异</button>
          </div>
          <p data-check-status role="status" aria-live="polite"></p>
          <details data-check-details hidden><summary>查看差异</summary><ul data-check-differences></ul></details>
        </section>
      </div>
      <footer class="projects-modal-footer"><button type="button" data-build class="secondary" disabled>重建全部检索索引</button><button type="button" data-refresh class="secondary">刷新状态</button></footer>
    </section>`;
    document.body.append(overlay);
    const base='/api/projects/'+encodeURIComponent(projectId)+'/indexes',q=s=>overlay.querySelector(s);
    const previousFocus=document.activeElement;
    let closed=false,busy=false,canBuild=false,canCheck=false,checkJob=null;
    q('[data-check-section]').hidden=Boolean(global.Auth&&!Auth.isAdmin());
    function message(text,error=false){if(!closed){q('[data-message]').textContent=text;q('[data-message]').classList.toggle('error',error);}}
    function close(){
      if(closed)return;
      closed=true;
      document.removeEventListener('keydown',keyboard);
      overlay.remove();
      if(active?.close===close)active=null;
      previousFocus?.focus?.();
    }
    function syncButton(){
      const scope=q('[data-check-scope]').value;
      const keyed=scope==='document'||scope==='batch';
      q('[data-check-key-label]').hidden=!keyed;
      q('[data-check-key-name]').textContent=scope==='batch'?'上传批次 ID':'文档 ID';
      q('[data-build]').disabled=busy||!canBuild||(global.Auth&&!Auth.isAdmin())||jobActive(checkJob);
      q('[data-check]').disabled=busy||!canCheck||jobActive(checkJob)||(keyed&&!q('[data-check-key]').value.trim());
      const repair=q('[data-repair]');
      repair.hidden=!checkJob?.result?.differences?.length||checkJob.result.repair_pending;
      repair.disabled=repair.hidden||busy||!canCheck||jobActive(checkJob);
    }
    function update(result,failed){
      if(closed||project()!==projectId)return;
      const view=indexStatus(result,failed);
      q('[data-state]').textContent=view.label;
      q('[data-counts]').replaceChildren();
      if(result?.record_counts){
        for(const [kind,label] of [['chunk','文档切片'],['entity','实体实例'],['relation','关系'],['attribute','属性']]){
          const term=document.createElement('dt'),value=document.createElement('dd');term.textContent=label;
          value.textContent=(result.indexed_record_counts?.[kind]||0)+' 条已索引 / '+(result.record_counts?.[kind]||0)+' 条当前记录';q('[data-counts]').append(term,value);
        }
      }
      canBuild=Boolean(result&&result.automatic!==false&&!jobActive(result.job)&&!['building','leased'].includes(result.state));
      canCheck=result?.state==='ready';
      checkJob=result?.reconciliation;
      q('[data-progress]').hidden=view.progress===null;
      if(view.progress!==null)q('[data-progress]').value=view.progress;
      q('[data-stage]').textContent=result?.state==='building'&&Number.isSafeInteger(result.verified_seq)
        ?`${view.detail} · 已核验到事件 ${result.verified_seq}` : view.detail;
      const audit=checkJob?.result;
      const displayTime=checkJob?.completed_at?new Date(checkJob.completed_at).toLocaleString('zh-CN'):'';
      let checkMessage=canCheck?'':'索引追平后可以手动校验。';
      if(jobActive(checkJob))checkMessage=checkJob.stage||'校验任务已排队';
      else if(checkJob?.error)checkMessage=checkJob.error;
      else if(audit){
        const checked=audit.checked_records!==undefined?`${audit.checked_records} 条记录`:`${audit.checked_vectors} 条向量`;
        checkMessage=audit.repair_pending?'差异补齐已登记，等待同步和复核。'
          :`${displayTime} · 已核对 ${checked} · ${audit.difference_count} 条记录存在差异`;
        if(audit.difference_count>audit.differences?.length)checkMessage+='，下方显示前 20 条。';
      }
      q('[data-check-status]').textContent=checkMessage;
      const list=q('[data-check-differences]');
      list.replaceChildren(...(audit?.differences||[]).map(diff=>{
        const item=document.createElement('li');
        item.textContent=diff.error
          ?`${diff.record_id} · ${diff.missing} 条向量缺失 · ${diff.error}`
          :`${diff.record_id} · 缺失 ${diff.missing} · 多余 ${diff.extra} · 版本或内容不符 ${diff.different}`;
        return item;
      }));
      q('[data-check-details]').hidden=!list.children.length;
      const encodingFailures=result?.encoding_failure_count||0;
      const warning=result?.last_error||(encodingFailures
        ?`${encodingFailures} 条记录有向量化失败，可通过一致性校验查看和补齐。`:'');
      message(warning,Boolean(warning));syncButton();
    }
    function keyboard(event){
      if(event.key==='Escape'){close();void refresh();}
      if(event.key==='Tab'){
        const nodes=[...overlay.querySelectorAll('button:not(:disabled),input,select,summary,[tabindex="0"]')]
          .filter(node=>node.getClientRects().length),first=nodes[0],last=nodes.at(-1);
        if(event.shiftKey&&document.activeElement===first){event.preventDefault();last?.focus();}
        else if(!event.shiftKey&&document.activeElement===last){event.preventDefault();first?.focus();}
      }
    }
    const dismiss=()=>{close();void refresh();};
    document.addEventListener('keydown',keyboard);
    q('[data-close]').onclick=dismiss;overlay.addEventListener('click',e=>{if(e.target===overlay)dismiss();});
    active={projectId,close,update};
    q('[data-refresh]').onclick=()=>refresh({refresh:true});
    q('[data-check-scope]').onchange=syncButton;
    q('[data-check-key]').oninput=syncButton;
    async function submitCheck(path,body){
      busy=true;syncButton();
      try{
        await api(base+path,body);
        await refresh({invalidate:true});
      }catch(error){if(!closed)q('[data-check-status]').textContent=error.message;}
      finally{busy=false;if(!closed)syncButton();}
    }
    q('[data-check]').onclick=()=>submitCheck('/check',{
      scope:q('[data-check-scope]').value,identifier:q('[data-check-key]').value.trim()||null,
    });
    q('[data-repair]').onclick=()=>submitCheck('/check/'+encodeURIComponent(checkJob.id)+'/repair',{});
    q('[data-build]').onclick=async()=>{
      busy=true;syncButton();
      try{
        const task=await api(base+'/rebuild',{});
        if(closed)return;
        if(typeof watch==='function')watch(task);
        await refresh({invalidate:true});
      }catch(error){message(error.message,true);}
      finally{busy=false;if(!closed)syncButton();}
    };
    q('[data-close]').focus();
    await refresh({refresh:true});
    return {close:dismiss};
  }
  function install(){
    for(const selector of ['#tab-sources .source-actions-row','#tab-search .retrieval-query-panel .searchbar','#qa-page .qa-page-actions','#tab-records .records-actions-row']){
      mount(document.querySelector(selector));
    }
    document.addEventListener('visibilitychange',()=>refresh({refresh:true}));
    document.addEventListener('workspace:page-changed',()=>refresh({refresh:true}));
    document.addEventListener('ontology-model:published',event=>{
      if(event.detail?.projectId===project())void refresh({invalidate:true});
    });
  }
  global.ProjectVectorIndex={open,mount,refresh,shouldPoll};
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',install,{once:true});else install();
})(typeof window==='undefined'?globalThis:window);
