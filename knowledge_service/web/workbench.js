/* Rich exploration on the new service. No native browser prompt/confirm APIs. */
const wb={epoch:0,chart:null,tree:null,nodes:new Map(),records:new Map(),jobs:new Map()};
const baseScope=scope;
scope=()=>window.WorkspaceContext?baseScope():({...baseScope(),...(window.ApplicabilityUI?.readQueryScope?.()||{})});
const emptyVersionContext=()=>({
  ontologyScope:'all',ontologyIds:null,ontologyVersion:null,source:null,
});
wb.versionContext=emptyVersionContext();
wb.setVersionContext=next=>{
  wb.versionContext={...emptyVersionContext(),...(next||{})};
  document.dispatchEvent(new CustomEvent('version-context:changed',{
    detail:wb.versionContext,
  }));
  return wb.versionContext;
};
wb.clearVersionContext=()=>wb.setVersionContext(emptyVersionContext());
window.wb=wb;
const term=s=>{try{const value=decodeURIComponent(String(s||'').split(/[\/#]/).pop());return value.startsWith('urn:')?value.split(':').pop():value}catch{return String(s||'')}};
const platformGroupLabel=group=>group?.source_scope==='all'?'通用规则':
  group?.source_scope==='unrestricted'?'全部范围':
  group?.source_scope==='unknown'?'范围待确认（不参与确定性答案）':
  '平台：'+(group?.platform||'未命名');
function showTab(name){document.querySelector(`[data-tab="${name}"]`).click();}
// 打开「项目与运行」里的某个分区。合并后 后台任务 / 快照·评测 不再是独立页签，
// 但仍需要一个把用户送到那儿的入口（例如文档提交成功 → 直接看任务日志）。
function showRuntimeView(view){window.RuntimeView?.show(view,{load:false});showTab('runtime');}
function controlsProject(){if(!current)throw Error('请先选择项目');return current;}
// 运行和治理模块共用这个读取入口，默认将已应用知识范围与本次附加条件一起提交。
// 调用方需要独立范围时可关闭继承。额外字段最终覆盖默认范围，便于对特定记录或操作传精确参数。
async function scopedRead(path,extra={}, {inheritScope=true}={}){
  const p=controlsProject(),epoch=wb.epoch,page=window.WorkspaceContext?.page,ticket=window.WorkspaceContext?.ticket(p);
  const body=inheritScope?{...scope(),...extra}:extra;
  const result=await api('/api/projects/'+encodeURIComponent(p)+path,body);
  if(p!==current||epoch!==wb.epoch||(ticket&&!window.WorkspaceContext.accepts(ticket,current,page)))throw Error('项目已切换，旧响应已忽略');
  return result;
}
function discoveryHintHost(canvasId){const canvas=$(canvasId);if(!canvas||!canvas.parentNode)return null;let host=$(canvasId+'-discovery-hint');if(!host){host=document.createElement('div');host.id=canvasId+'-discovery-hint';host.className='discovery-hint';host.hidden=true;canvas.parentNode.insertBefore(host,canvas.parentNode.firstChild);}return host;}
let discoveryHintRequest=0;
async function renderDiscoveryHint(){
  const request=++discoveryHintRequest,p=current,epoch=wb.epoch;
  const visible=id=>{const page=document.getElementById(id);return !!page&&!page.classList.contains('hidden');};
  const canvases=[];
  if(visible('tab-search')||visible('tab-graph'))canvases.push('graph-canvas');
  if(visible('tab-mindmap'))canvases.push('mindmap-canvas');
  const mode=$('project').selectedOptions?.[0]?.dataset?.ontologyMode;
  if(!p||mode!=='discovery'||!canvases.length){
    for(const id of ['graph-canvas','mindmap-canvas']){const host=$(id+'-discovery-hint');if(host)host.hidden=true;}
    return;
  }
  const hosts=canvases.map(discoveryHintHost);
  const stillCurrent=()=>request===discoveryHintRequest&&p===current&&epoch===wb.epoch&&canvases.some(id=>visible(id==='graph-canvas'?'tab-search':'tab-mindmap')||(id==='graph-canvas'&&visible('tab-graph')));
  let data;
  try{data=await api(endpoint('/ontology-discovery'),undefined,'GET');}
  catch(error){if(stillCurrent())hosts.forEach(host=>{if(host)host.hidden=true;});return;}
  if(!stillCurrent())return;
  const pending=data.unpublished_candidate_count||0;
  hosts.forEach(host=>{if(!host)return;if(pending>0){host.hidden=false;host.innerHTML=`<span>开放本体发现：还有 <b>${pending}</b> 条候选待审核或未通过校验。它们仍保留在候选区，不需要重新上传原文。</span><button data-goto-discovery>前往本体建模层 ↗</button>`;host.querySelector('[data-goto-discovery]').onclick=()=>showTab('ontology-model');}else host.hidden=true;});
}
for(const tab of ['graph','search','mindmap'])document.querySelector(`[data-tab="${tab}"]`)?.addEventListener('click',()=>renderDiscoveryHint().catch(()=>{}));
let snapshotGeneration=0,snapshotRequest=0,snapshotRenderedRequest=0;
let snapshotRows=[];
function snapshotViewVisible(){
  const visible=id=>{const panel=document.getElementById(id);return !!panel&&!panel.hidden&&!panel.classList.contains('hidden');};
  return window.RuntimeView?.current==='snapshots'&&visible('tab-runtime')&&visible('tab-evaluation');
}
const oldChange=$('project').onchange;
$('project').onchange=()=>{snapshotGeneration++;snapshotRequest++;snapshotRows=[];$('snapshot-cards').textContent='';$('load-older-snapshots').hidden=true;wb.clearVersionContext();oldChange();wb.records.clear();for(const id of ['dashboard','source-list','source-body','resolve-result','tasks','operations','evaluation-result'])$(id).textContent='';const preferred=$('project').selectedOptions?.[0]?.dataset?.ontologyMode,mode=document.getElementById('extraction-mode');if(preferred&&mode){mode.value=preferred;mode.onchange?.();}wb.tree?.clear();renderDiscoveryHint().catch(()=>{});if(snapshotViewVisible())snapshots().catch(e=>status(e.message,true));};
let dashboardRequest=0;
async function dashboard(){const request=++dashboardRequest,p=current;controlsProject();const r=await api(endpoint('/dashboard'),{});if(request!==dashboardRequest||p!==current)return;

  // 计算成功解析率
  const totalDocs=r.counts.total_documents||r.counts.document;
  const successDocs=r.counts.document;
  const successRate=totalDocs>0?Math.round(successDocs/totalDocs*100):0;

  // 构建指标卡片
  const metrics=[
    {
      key:'document',
      value:successDocs,
      label:'已解析文档',
      icon:'📄',
      highlight:true,
      extra:totalDocs!==successDocs?`/ ${totalDocs}`:'',
      rate:totalDocs!==successDocs?`${successRate}% 成功`:null
    },
    {key:'entity',value:r.counts.entity,label:'实体',icon:'📦'},
    {key:'relation',value:r.counts.relation,label:'关系',icon:'🔗'},
    {key:'chunk',value:r.counts.chunk,label:'原文片段',icon:'📝'}
  ];

  $('dashboard').innerHTML=`
    <div class="dashboard-metrics">
      ${metrics.map(m=>`
        <div class="metric-card ${m.highlight?'highlight':''}">
          <span class="metric-icon">${m.icon}</span>
          <div class="metric-value-row">
            <strong>${m.value}</strong>
            ${m.extra?`<span class="metric-extra">${m.extra}</span>`:''}
          </div>
          <span class="metric-label">${m.label}</span>
          ${m.rate?`<span class="metric-rate">${m.rate}</span>`:''}
        </div>
      `).join('')}
    </div>

    <div class="dashboard-columns">
      <div class="dashboard-section">
        <h3>实体类型</h3>
        ${Object.entries(r.types).length
          ?Object.entries(r.types).map(([k,v])=>`<div class="distribution"><span>${typeHint(k)}</span><b>${v}</b></div>`).join('')
          :'<p class="subtle">暂无实体数据</p>'}
      </div>
      <div class="dashboard-section">
        <h3>关系类型</h3>
        ${Object.entries(r.predicates).length
          ?Object.entries(r.predicates).map(([k,v])=>`<div class="distribution"><span>${typeHint(k)}</span><b>${v}</b></div>`).join('')
          :'<p class="subtle">暂无关系数据</p>'}
      </div>
    </div>

    <p class="subtle" style="margin-top:16px">有效期未知：${r.unknown_validity} 条。旧数据不会用导入时间冒充生效时间。</p>
  `;}
bind('load-dashboard',dashboard);
function initChart(){if(!window.echarts)throw Error('本地图形资源未加载');if(!wb.chart){wb.chart=echarts.init($('graph-canvas'),null,{useCoarsePointer:true,pointerSize:window.matchMedia?.('(pointer:coarse)')?.matches?44:24});wb.chart.on('click',params=>{if(params.dataType==='node'){const row=wb.nodes.get(params.data.id);if(row){$('graph-node').value=row.id;$('graph-detail').innerHTML=card(row,true);$('graph-detail').querySelector('[data-history]').onclick=()=>historyFor(row);$('graph-detail').querySelector('[data-edit]').onclick=()=>editRecord(row);}}});}return wb.chart;}
// 图谱渲染器已收敛到 workspace.js 的 window.drawGraph（唯一实现，见 workspace.js:260）。
// 这里原本还有一份同名的旧 drawGraph 副本（旧样式，没有类型筛选/时间轴/命中描边），
// 它其实永远执行不到——名字槽位被后加载的 workspace.js 覆盖了——却让"改一份另一份还是旧的"反复发生，故作删除。
// #draw-graph、#graph-expand 的绑定同时移交给 workspace.js，避免同一个按钮被两个文件各绑一次。
async function historyFor(row){const p=current;const r=await api(endpoint('/records/'+encodeURIComponent(row.id)+'/history'),undefined,'GET');if(p!==current)return;$('history').textContent=JSON.stringify(r,null,2);showTab('records');}
function editRecord(row){showTab('records');const fields=['id','kind','text','type','metadata','properties','source_id','subject_id','object_id','ontology_id','valid_from','valid_until'];$('revision').value=JSON.stringify(Object.fromEntries(fields.filter(k=>row[k]!==undefined).map(k=>[k,row[k]])),null,2);$('revision-id').value=row.id;$('revision-version').value=row.version;$('keep-id').value=row.id;}
// 图谱入口统一走 workspace.js 的 window.drawGraph；这里显式引用，避免再依赖"后加载文件覆盖全局"的隐式约定。
bind('load-graph',async()=>{showTab('search');await window.drawGraph();});
bind('resolve-entity',async()=>{const r=await scopedRead('/resolve',{text:$('resolve-text').value,threshold:Number($('resolve-threshold').value)});const rows=r.canonical?[r.canonical]:r.candidates;$('resolve-result').innerHTML=`<p>${esc(r.status)} · ${esc(r.backend)}</p>`+rows.map(x=>`<div class="candidate"><strong>${esc(x.text)}</strong> ${typeHint(x.type)} ${x.score!==undefined?'· '+x.score.toFixed(3):''}<small>${esc(x.id)} · v${x.version}</small><button data-keep="${esc(x.id)}">设为保留实体</button> <button data-drop="${esc(x.id)}" class="secondary">设为合并实体</button></div>`).join('');for(const row of rows)wb.records.set(row.id,row);$('resolve-result').querySelectorAll('[data-keep]').forEach(b=>b.onclick=()=>{$('keep-id').value=b.dataset.keep;});$('resolve-result').querySelectorAll('[data-drop]').forEach(b=>b.onclick=()=>{$('drop-id').value=b.dataset.drop;});});
async function latest(id){const p=current;const r=await api(endpoint('/records/'+encodeURIComponent(id)+'/history'),undefined,'GET');if(p!==current)throw Error('项目已切换');return r.versions[r.versions.length-1];}
async function committedKnowledgeChange(projectId,result,kind){
  const failed=await window.KnowledgeChanges?.notify({projectId,records:result.records||[result],kind});
  return failed?' 部分视图刷新失败，请重试刷新。':'';
}
bind('add-alias',async()=>{
  const p=current,id=$('keep-id').value,row=await latest(id);
  const result=await api(endpoint('/aliases'),{entity_id:id,alias:$('alias-name').value,expected_version:row.version});
  const note=await committedKnowledgeChange(p,result,'alias');
  if(p===current)status('别名已保存，消歧可直接命中规范实体。'+note);
});
bind('merge-entities',async()=>{
  if(!$('merge-confirm').checked)throw Error('请先勾选合并确认');
  const p=current,keep=$('keep-id').value,drop=$('drop-id').value;
  if(!window.EntityGovernance)throw Error('实体治理组件未就绪，请刷新后重试');
  const selection=await window.EntityGovernance.prepareMerge(keep,drop);if(selection===null)return;
  const result=await api('/api/projects/'+encodeURIComponent(p)+'/merge',{keep_id:keep,drop_id:drop,
    expected_versions:selection.expected_versions,attribute_winners:selection.attribute_winners,preview_fingerprint:selection.preview_fingerprint});
  const note=await committedKnowledgeChange(p,result,'merge');if(p!==current)return;
  $('merge-confirm').checked=false;status('融合完成；可在「知识台账 → 可撤销的操作」撤销。'+note);await operations();
});
bind('soft-delete',async()=>{
  if(!$('delete-confirm').checked)throw Error('请勾选软删除确认');
  const p=current,id=$('revision-id').value;
  const acceptsEditor=window.captureRecordEditor?.()||(()=>p===current&&$('revision-id').value===id);
  const result=await api(endpoint('/delete'),{record_id:id,expected_version:Number($('revision-version').value)});
  const note=await committedKnowledgeChange(p,result,'delete');if(p!==current)return;
  if(acceptsEditor())$('delete-confirm').checked=false;
  status(`已软删除 ${result.deleted} 条记录（含关联关系）；可在「知识台账 → 可撤销的操作」撤销。`+note);await operations();
});
bind('restore-version',async()=>{
  const p=current,id=$('revision-id').value;
  const acceptsEditor=window.captureRecordEditor?.()||(()=>p===current&&$('revision-id').value===id);
  const result=await api(endpoint('/restore'),{record_id:id,
    version:Number($('restore-number').value),expected_version:Number($('revision-version').value)});
  const note=await committedKnowledgeChange(p,result,'restore');if(p!==current)return;
  if(acceptsEditor())$('revision-version').value=result.version;
  status('历史内容已恢复为新版本 '+result.version+note);
});
async function operations(){const p=current,r=await api(endpoint('/operations'),undefined,'GET');if(p!==current)return;$('operations').innerHTML=r.operations.map(x=>`<div class="candidate"><b>${esc(x.metadata.operation)}</b> · ${esc(window.DisplayTime.format(x.recorded_at))}<small>${esc(x.metadata.operation_id)}</small><button data-undo="${esc(x.metadata.operation_id)}">撤销该操作</button></div>`).join('')||'<p>暂无治理操作。</p>';$('operations').querySelectorAll('[data-undo]').forEach(b=>b.onclick=async()=>{try{const r=await api('/api/projects/'+encodeURIComponent(p)+'/operations/'+b.dataset.undo+'/undo',{});const note=await committedKnowledgeChange(p,r,'undo');if(p!==current)return;status('已恢复 '+r.restored+' 条记录。'+note);await operations();}catch(e){if(p===current)status(e.message,true);}});}
bind('load-operations',operations);
bind('load-sources',async()=>{const r=await scopedRead('/sources');$('source-list').innerHTML=r.documents.map((d,i)=>`<button data-source="${i}" class="source-item">${esc(d.metadata.title||d.metadata.source_file||d.id)}<small>${d.text.length} 字 · ${d.derived_count} 条派生知识</small></button>`).join('');$('source-list').querySelectorAll('[data-source]').forEach(b=>b.onclick=()=>{const d=r.documents[Number(b.dataset.source)];$('source-body').textContent=d.text||'旧项目未保存完整原文；可查片段与原始导入记录。';$('source-title').textContent=d.metadata.title||d.id;});if(r.documents.length)$('source-list').querySelector('button').click();});
bind('draw-mindmap',async()=>{const ontologyScope=wb.ontologyScope?wb.ontologyScope():{};const r=await scopedRead('/mindmap',{...ontologyScope,root_id:$('mindmap-root').value,depth:Number($('mindmap-depth').value)});if(!wb.tree)wb.tree=echarts.init($('mindmap-canvas'));const convert=n=>({name:n.text+(n.predicate?' · '+labelOf(n.predicate):''),id:n.id,children:n.children.map(convert)});wb.tree.setOption({tooltip:{formatter:p=>esc(p.name)},series:[{type:'tree',data:[convert(r.tree)],top:'8%',left:'20%',bottom:'8%',right:'20%',symbolSize:9,roam:true,label:{position:'right',verticalAlign:'middle',align:'left'},leaves:{label:{position:'right',align:'left'}},expandAndCollapse:true,initialTreeDepth:3}]},true);wb.tree.resize();renderDiscoveryHint().catch(()=>{});});
async function jobList(){const r=await api('/api/jobs',undefined,'GET');

  // 统计各状态任务数量
  const stats={queued:0,running:0,completed:0,failed:0,interrupted:0};
  r.jobs.forEach(j=>{if(stats[j.status]!==undefined)stats[j.status]++;});

  // 任务类型图标映射
  const getTaskIcon=(kind)=>{
    if(kind.includes('document')||kind.includes('ingest'))return {class:'document',emoji:'📄'};
    if(kind.includes('import'))return {class:'import',emoji:'📥'};
    if(kind.includes('index')||kind.includes('vector'))return {class:'index',emoji:'🔍'};
    return {class:'other',emoji:'⚙️'};
  };

  // 状态中文映射
  const getStatusLabel=(status)=>{
    const map={queued:'排队中',running:'处理中',completed:'已完成',failed:'失败',interrupted:'已中断',cancelled:'已取消'};
    return map[status]||status;
  };

  // 进度条颜色
  const getProgressClass=(progress)=>{
    if(progress>=100)return 'complete';
    if(progress>=70)return 'high';
    if(progress>=40)return 'medium';
    return 'low';
  };

  // 渲染统计栏
  const statsHtml=`
    <div class="tasks-stats">
      ${stats.queued?`<div class="tasks-stat"><span class="tasks-stat-dot queued"></span><span class="tasks-stat-label">排队</span><span class="tasks-stat-value">${stats.queued}</span></div>`:''}
      ${stats.running?`<div class="tasks-stat"><span class="tasks-stat-dot running"></span><span class="tasks-stat-label">运行中</span><span class="tasks-stat-value">${stats.running}</span></div>`:''}
      ${stats.completed?`<div class="tasks-stat"><span class="tasks-stat-dot completed"></span><span class="tasks-stat-label">完成</span><span class="tasks-stat-value">${stats.completed}</span></div>`:''}
      ${stats.failed?`<div class="tasks-stat"><span class="tasks-stat-dot failed"></span><span class="tasks-stat-label">失败</span><span class="tasks-stat-value">${stats.failed}</span></div>`:''}
    </div>
  `;

  // 渲染任务列表
  const tasksHtml=r.jobs.length?r.jobs.map(j=>{
    const icon=getTaskIcon(j.kind);
    const progress=j.progress||0;
    const progressClass=getProgressClass(progress);
    const logs=(j.logs||[]).map(window.DisplayTime.formatLogLine).join('\n');
    const taskId='task-'+j.id.replace(/[^a-zA-Z0-9]/g,'-');

    return `
      <article class="task-card" data-task-id="${esc(j.id)}">
        <div class="task-header">
          <div class="task-title">
            <div class="task-icon ${icon.class}">${icon.emoji}</div>
            <div>
              <div class="task-name">${esc(j.kind)}</div>
              <div class="task-type">ID: ${esc(j.id.slice(0,12))}...</div>
            </div>
          </div>
          <span class="task-status-badge ${j.status}">
            <span class="task-status-dot"></span>
            ${getStatusLabel(j.status)}
          </span>
        </div>

        <div class="task-progress-section">
          <div class="task-progress-header">
            <span class="task-progress-label">处理进度</span>
            <span class="task-progress-value">${progress}%</span>
          </div>
          <div class="task-progress-bar">
            <div class="task-progress-fill ${progressClass}" style="width:${progress}%"></div>
          </div>
        </div>

        ${logs?`
          <div class="task-logs">
            <div class="task-logs-header">
              <span class="task-logs-title">执行日志</span>
              <button class="task-logs-toggle" onclick="this.nextElementSibling.style.display=this.nextElementSibling.style.display==='none'?'block':'none'">展开/收起</button>
            </div>
            <div class="task-logs-content" style="display:none">${esc(logs)}</div>
          </div>
        `:''}

        ${j.error?`
          <div class="task-error">
            <span class="task-error-icon">⚠️</span>${esc(j.error)}
          </div>
        `:''}

        ${Object.hasOwn(j,'payload')?`
          <div class="task-controls admin-only">
            ${['queued','running'].includes(j.status)?`<button type="button" class="secondary" data-job-action="cancel" data-job-id="${esc(j.id)}">取消任务</button>`:''}
            ${['failed','interrupted'].includes(j.status)?`<button type="button" class="secondary" data-job-action="retry" data-job-id="${esc(j.id)}">重试任务</button>`:''}
            ${j.status==='cancelled'?`<button type="button" class="secondary" data-job-action="resume" data-job-id="${esc(j.id)}">重新排队</button>`:''}
          </div>`:''}

        ${j.result?`
          <div class="task-result">
            <button class="task-result-toggle" onclick="this.nextElementSibling.style.display=this.nextElementSibling.style.display==='none'?'block':'none'">
              📋 查看任务结果
            </button>
            <div class="task-result-content" style="display:none">${esc(JSON.stringify(j.result,null,2).slice(0,30000))}</div>
          </div>
        `:''}
      </article>
    `;
  }).join(''):`
    <div class="tasks-empty">
      <div class="tasks-empty-icon">📭</div>
      <div class="tasks-empty-title">暂无后台任务</div>
      <div class="tasks-empty-text">通过"知识写入"提交文档后，解析任务会在这里显示</div>
    </div>
  `;

  $('tasks').innerHTML=`<div class="tasks-container">${statsHtml}${tasksHtml}</div>`;
  $('tasks').querySelectorAll('[data-job-action]').forEach(button=>{
    button.onclick=async()=>{
      button.disabled=true;
      try{
        const job=await api('/api/jobs/'+encodeURIComponent(button.dataset.jobId)+'/'+button.dataset.jobAction,{},'POST');
        if(['queued','running'].includes(job.status))wb.jobs.set(job.id,job);
        status(job.status==='cancelled'?'取消已受理，将在下一处理检查点停止；已提交知识保留。':'任务已重新排队。');
        await jobList();
      }catch(error){button.disabled=false;status(error.message,true);}
    };
  });
  return r.jobs;
}
function watch(job){wb.jobs.set(job.id,job);jobList();}
bind('load-jobs',jobList);
setInterval(async()=>{if(!wb.jobs.size)return;try{const jobs=await jobList();for(const j of jobs){if(wb.jobs.has(j.id)&&!['queued','running'].includes(j.status)){wb.jobs.delete(j.id);if(j.status==='completed'&&j.result?.project){await projects({refresh:true});const project=$('project');project.value=j.result.project.id;project.dispatchEvent(new Event('change',{bubbles:true}));status('导入完成：'+j.result.project.name+'。进入图谱页查看。');}}}}catch(e){status(e.message,true);}},3000);
function readParseSettings(){
  const settings={chunk_strategy:$('parse-strategy').value,chunk_size:Number($('parse-size').value),chunk_overlap:Number($('parse-overlap').value),extract_attributes:$('extraction-mode').value!=='documents'&&$('parse-attributes').checked,relation_constraint_mode:$('parse-relation-constraints').value,resolve_entities:$('parse-resolve').checked,auto_merge:$('parse-merge').checked,merge_threshold:Number($('parse-threshold').value)};
  if(!Number.isInteger(settings.chunk_size)||settings.chunk_size<100||settings.chunk_size>10000)throw Error('最大字符数需为 100–10000 的整数');
  if(!Number.isInteger(settings.chunk_overlap)||settings.chunk_overlap<0||settings.chunk_overlap>2000||settings.chunk_overlap>=settings.chunk_size)throw Error('重叠字符数需为 0–2000 的整数，且小于最大字符数');
  if(settings.auto_merge&&!settings.resolve_entities)throw Error('请先开启实体消歧，再开启语义合并');
  if(!Number.isFinite(settings.merge_threshold)||settings.merge_threshold<0||settings.merge_threshold>1)throw Error('合并阈值需在 0–1 之间');
  return settings;
}
function documentUploadOptions(document){
  const options={metadata:document.metadata,applicability:document.applicability};
  for(const key of ['document_time_mode','published_at','valid_from','valid_until'])if(document[key])options[key]=document[key];
  return options;
}
const chunkPreviewState={chunks:[],selected:0,trigger:null,session:null,content:null};
function clearChunkPreviewContent(){
  chunkPreviewState.content?.dispose();chunkPreviewState.content=null;
}
function chunkPreviewBackground(active){
  for(const element of [document.querySelector('body>aside'),document.querySelector('body>main')]){
    if(!element)continue;
    if(active)element.setAttribute('inert','');
    else element.removeAttribute('inert');
  }
}
function chunkPreviewFocusable(){
  const drawer=$('chunk-preview').querySelector('.chunk-preview-drawer');
  return [...drawer.querySelectorAll('button:not([disabled]),[href],input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])')]
    .filter(element=>!element.hidden&&element.getAttribute('aria-hidden')!=='true');
}
function closeChunkPreview(){
  clearChunkPreviewContent();
  chunkPreviewState.session=null;
  const host=$('chunk-preview');
  if(host.hidden)return;
  host.hidden=true;
  document.documentElement.classList.remove('chunk-preview-open');
  document.body.classList.remove('chunk-preview-open');
  chunkPreviewBackground(false);
  const trigger=chunkPreviewState.trigger;
  chunkPreviewState.trigger=null;
  if(trigger?.isConnected&&!trigger.disabled)trigger.focus();
}
function openChunkPreview(trigger,view){
  const host=$('chunk-preview');
  chunkPreviewState.trigger=trigger;
  host.dataset.view=view;
  $('chunk-preview-list').hidden=view==='source';
  $('chunk-preview-title').textContent=view==='source'?'原文预览':'切片预览';
  $('chunk-preview-description').textContent=view==='source'?'查看所选资料的图文原文与附件状态。':'查看解析后的切片、数量及原文位置。';
  host.hidden=false;
  document.documentElement.classList.add('chunk-preview-open');
  document.body.classList.add('chunk-preview-open');
  chunkPreviewBackground(true);
  $('chunk-preview-close').focus();
}
function selectChunkPreview(index){
  const chunk=chunkPreviewState.chunks[index];
  if(!chunk)return;
  clearChunkPreviewContent();
  chunkPreviewState.selected=index;
  const buttons=[...$('chunk-preview-list').querySelectorAll('button')];
  buttons.forEach((button,buttonIndex)=>{
    const selected=buttonIndex===index;
    button.classList.toggle('selected',selected);
    if(selected)button.setAttribute('aria-current','true');
    else button.removeAttribute('aria-current');
  });
  const content=$('chunk-preview-content');
  const heading=document.createElement('div');
  heading.className='chunk-preview-current';
  const title=document.createElement('strong');
  title.textContent=`片段 ${index+1}`;
  const meta=document.createElement('span');
  const start=Number(chunk.start_char)||0,end=Number(chunk.end_char)||0;
  meta.textContent=`原文位置 ${start}–${end} · ${Math.max(0,end-start)} 字符`;
  heading.append(title,meta);
  const text=document.createElement('pre');
  text.textContent=String(chunk.text??'');
  content.replaceChildren(heading,text);
}
function renderChunkPreviewSource(result){
  clearChunkPreviewContent();
  const source=result.source_preview,session=chunkPreviewState.session,content=$('chunk-preview-content');
  if(!session||!currentChunkPreviewSession(session))return;
  if(!source){content.textContent=session.documents[session.fileIndex]?.text||'这份资料的原文暂不可用。';return;}
  if(!window.SourceContent){content.textContent='图文预览组件尚未就绪，请刷新页面。';return;}
  const images=new Map(source.images.map(image=>[image.index,image])),blobs=new Map();
  const html=source.html.replace(/<span class="source-image" data-image-index="(\d+)">[\s\S]*?<\/span>/g,(_match,index)=>{
    const image=images.get(Number(index)),asset=source.assets[image?.asset_key];
    if(image?.status==='available'&&asset&&/^[a-f0-9]{64}$/.test(image.asset_key)){
      const url=window.SourceContent.sourceUrl(session.project,'upload-preview','assets/'+image.asset_key);
      if(image.media_type==='video')return '<video controls preload="metadata" src="'+url+'"></video>';
      return '<img src="'+url+'" alt="'+esc(image.alt||'原文图片')+'">';
    }
    const video=image?.media_type==='video';
    return '<span class="source-image-unavailable">'+esc(image?.status==='external'?(video?'外部视频未固化，请提供本地附件':'外链图片，提交后按配置固化'):(video?'视频缺失或不可读':'图片缺失或不可读'))+'</span>';
  });
  const reader=window.SourceContent.createSession({host:content,projectId:session.project,versionId:'upload-preview',
    isCurrent:()=>currentChunkPreviewSession(session)&&chunkPreviewState.content===reader,
    fetcher:async url=>{
      const key=url.slice(url.lastIndexOf('/')+1),asset=source.assets[key];
      if(!asset)return new Response(null,{status:404});
      if(!blobs.has(key))blobs.set(key,new Blob([Uint8Array.from(atob(asset.base64),char=>char.charCodeAt(0))],{type:asset.mime_type}));
      return new Response(blobs.get(key));
    }});
  chunkPreviewState.content=reader;
  reader.mount(html||'<p>这份文档的图文正文为空。</p>');reader.hydrateImages();
}
function renderChunkPreview(result,title){
  clearChunkPreviewContent();
  const chunks=Array.isArray(result?.chunks)?result.chunks:[];
  chunkPreviewState.chunks=chunks;
  chunkPreviewState.selected=0;
  const sourceView=chunkPreviewState.session?.view==='source';
  const summary=$('chunk-preview-summary');
  summary.replaceChildren();
  const labels=[title];
  if(!sourceView)labels.push(`共 ${Number(result?.total)||0} 片`,`本次预览 ${chunks.length} 片`);
  for(const value of labels){
    const chip=document.createElement('span');
    chip.className='chunk-preview-chip';
    chip.textContent=String(value||'未命名内容');
    summary.append(chip);
  }
  if(result?.document_time&&window.DocumentTemporalUI){
    const temporal=document.createElement('div');
    temporal.innerHTML=window.DocumentTemporalUI.render(result.document_time);
    summary.append(temporal);
  }
  if(sourceView&&result?.source_preview){
    const note=document.createElement('p'),images=result.source_preview.images;
    note.className='chunk-preview-media-note';
    const missing=images.filter(image=>image.status==='missing'||image.status==='blocked').length;
    note.textContent=`本份文档有 ${images.length} 处图片引用${missing?'，其中 '+missing+' 处缺失或不可读':''}。图片 OCR 与知识抽取在提交后执行。`;
    if(images.some(image=>image.media_type==='video'))note.textContent='包含视频附件。视频语音转写与知识抽取在正式处理时执行，预览只播放原件。';
    summary.append(note);
  }
  if(!sourceView&&result?.media_note){
    const note=document.createElement('p');note.className='chunk-preview-media-note';note.textContent=result.media_note;summary.append(note);
  }
  const list=$('chunk-preview-list'),content=$('chunk-preview-content');
  list.hidden=sourceView;
  content.setAttribute('aria-busy','false');
  list.replaceChildren();
  content.replaceChildren();
  if(sourceView){renderChunkPreviewSource(result);return;}
  if(!chunks.length){
    const empty=document.createElement('div');
    empty.className='chunk-preview-empty';
    empty.textContent=result?.media_note||'未生成切片，请调整切片设置后重试。';
    content.append(empty);
    return;
  }
  chunks.forEach((chunk,index)=>{
    const button=document.createElement('button');
    button.type='button';
    button.setAttribute('aria-controls','chunk-preview-content');
    const start=Number(chunk.start_char)||0,end=Number(chunk.end_char)||0;
    button.textContent=`片段 ${index+1} · ${Math.max(0,end-start)} 字符 · ${start}–${end}`;
    button.addEventListener('click',()=>selectChunkPreview(index));
    list.append(button);
  });
  selectChunkPreview(0);
}
function currentChunkPreviewSession(session){
  return chunkPreviewState.session===session&&session.project===current&&
    session.queueGeneration===window.DocumentUploadQueue?.generation&&
    (!session.ticket||window.LibraryWorkspace.accepts(session.ticket,session.project));
}
function chunkPreviewMessage(title,message,busy=false){
  clearChunkPreviewContent();
  chunkPreviewState.chunks=[];
  $('chunk-preview-summary').textContent=title;
  $('chunk-preview-list').replaceChildren();
  const content=$('chunk-preview-content'),notice=document.createElement('div');
  notice.className='chunk-preview-empty';notice.textContent=message;
  content.setAttribute('aria-busy',String(busy));
  content.replaceChildren(notice);
}
function renderChunkPreviewPackage(info){
  const host=$('chunk-preview-package');
  host.hidden=!info;
  if(!info)return;
  const count=Number(info.asset_count??info.image_count)||0;
  $('chunk-preview-package-summary').textContent=`一包一份资料 · 正文及 ${count} 附件`;
}
async function selectChunkPreviewFile(index){
  const session=chunkPreviewState.session,doc=session?.documents[index];
  if(!doc||!currentChunkPreviewSession(session))return;
  const previewLabel=session.view==='source'?'原文预览':'切片预览';
  session.fileIndex=index;
  const request=++session.request;
  $('chunk-preview-file').value=String(index);
  $('chunk-preview-file-count').textContent=`${index+1} / ${session.documents.length} 个文件`;
  renderChunkPreviewPackage(session.packages.get(index));
  chunkPreviewMessage(doc.title,session.view==='source'?'正在读取图文原文…':'正在解析文件并生成切片…',true);
  try{
    const key=index;
    let result=session.cache.get(key);
    if(!result){
      let pending=session.pending.get(key);
      if(!pending){
        if(doc.file){
          const form=new FormData();form.append('file',doc.file,doc.file.name);
          form.append('preview_view',session.view);
          form.append('options',JSON.stringify({title:doc.title,...documentUploadOptions(doc),...session.settings}));
          pending=api('/api/projects/'+encodeURIComponent(session.project)+'/documents/upload/preview',form);
        }else pending=api('/api/projects/'+encodeURIComponent(session.project)+'/documents/preview',
          {title:doc.title,text:doc.text,...documentUploadOptions(doc),...session.settings});
        session.pending.set(key,pending);
      }
      try{result=await pending;
        session.cache.set(key,result);
        while(session.cache.size>4)session.cache.delete(session.cache.keys().next().value);
      }
      finally{session.pending.delete(key);}
    }
    if(!currentChunkPreviewSession(session)||request!==session.request)return;
    if(result.package)session.packages.set(index,result.package);
    renderChunkPreviewPackage(result.package);
    renderChunkPreview(result,result.title||doc.title);
    status(previewLabel+'完成');
  }catch(error){
    if(!currentChunkPreviewSession(session)||request!==session.request)return;
    chunkPreviewMessage(doc.title,'预览失败：'+error.message);
    const retry=document.createElement('button');
    retry.type='button';retry.className='secondary';retry.textContent='重试此文件';
    retry.addEventListener('click',()=>selectChunkPreviewFile(index));
    $('chunk-preview-content').append(retry);
    status(previewLabel+'失败：'+doc.title+' · '+error.message,true);
  }
}
function trapChunkPreviewFocus(event){
  const host=$('chunk-preview');
  if(host.hidden)return;
  if(document.querySelector('dialog.source-image-zoom[open]'))return;
  if(event.key==='Escape'){
    event.preventDefault();
    closeChunkPreview();
    return;
  }
  if(event.key!=='Tab')return;
  const focusable=chunkPreviewFocusable();
  if(!focusable.length)return;
  const current=focusable.indexOf(document.activeElement);
  let next=current+(event.shiftKey?-1:1);
  if(current<0)next=event.shiftKey?focusable.length-1:0;
  else if(next<0)next=focusable.length-1;
  else if(next>=focusable.length)next=0;
  event.preventDefault();
  focusable[next].focus();
}
$('chunk-preview-close').addEventListener('click',closeChunkPreview);
$('chunk-preview').addEventListener('click',event=>{if(event.target===$('chunk-preview'))closeChunkPreview();});
document.addEventListener('keydown',trapChunkPreviewFocus);
$('chunk-preview-file').addEventListener('change',()=>selectChunkPreviewFile(Number($('chunk-preview-file').value)));
// 打开原文或切片预览时，先记下项目、预览模式与解析设置，再读取待预览的文件列表。
// 读取回来后核对资料库的打开凭据。后续按文件索引缓存预览，切换草稿或队列后旧请求无法再控制当前页面。
async function startDocumentPreview(view){
  const p=controlsProject(),settings=view==='chunks'?readParseSettings():{};
  const previewTicket=window.LibraryWorkspace?.ticket();
  const documents=await readDocumentBatch(true);
  if(p!==current||(previewTicket&&!window.LibraryWorkspace.accepts(previewTicket,p)))return;
  chunkPreviewState.session={project:p,ticket:previewTicket,queueGeneration:window.DocumentUploadQueue?.generation,
    documents,settings,view,request:0,cache:new Map(),pending:new Map(),packages:new Map()};
  const picker=$('chunk-preview-file');picker.replaceChildren();
  documents.forEach((doc,index)=>{
    const option=document.createElement('option');option.value=String(index);option.textContent=doc.file?.name||doc.title;
    picker.append(option);
  });
  openChunkPreview($(view==='source'?'preview-source':'preview-chunks'),view);
  status(view==='source'?'正在生成原文预览…':'正在生成切片预览…');
  void selectChunkPreviewFile(0);
}
bind('preview-source',()=>startDocumentPreview('source'));
bind('preview-chunks',()=>startDocumentPreview('chunks'));
// 提交前记录提取模式和已发布本体版本，所有文件任务沿用这次用户确认的设置。
// 全是文件且有批量入口时建立处理批次，方便统一查看进度、暂停和重试。兼容路径为每份文件或文本建立独立任务。
// 提交返回表示资料已进入处理队列。抽取成功或失败由后台任务进度和逐文件结果反馈。
bind('ingest',async()=>{
  const project=controlsProject(),mode=document.getElementById('extraction-mode').value,settings=readParseSettings();
  Object.assign(settings,window.IngestOntology.settings(project,mode));
  const ontologyRelease=mode==='ontology'?{...window.IngestOntology.state().release}:null;
  const documents=await readDocumentBatch(),results=$('doc-submit-results');
  results.textContent='';let accepted=0,failed=0;
  if(documents.every(doc=>doc.file)&&window.IngestBatches){
    const uiTicket=window.LibraryWorkspace?.ticket();
    const queueGeneration=window.DocumentUploadQueue?.generation;
    const requested=$('ingest-concurrency')?.value||'auto';
    // 请求等待期间项目或文件队列可能已经切换。只有它们仍与提交时一致才更新当前区域并尝试打开批次视图。
    const batch=await window.IngestBatches.submit(project,documents,{...settings,...documentUploadOptions(documents[0]),extraction_mode:mode,
      requested_concurrency:requested==='auto'?'auto':Number(requested)});
    if(project!==current||queueGeneration!==window.DocumentUploadQueue?.generation)return;
    results.textContent='文件上传完成，批次已开始。可在“处理批次”查看进度、暂停或处理失败文件。';
    window.LibraryWorkspace?.showBatch({projectId:project,batchId:batch.id,ticket:uiTicket});
    status('批次已开始 · '+batch.id);return;
  }
  for(const document of documents){
    const entry=window.document.createElement('p');results.append(entry);
    entry.textContent=document.title+' · 正在提交…';
    try{
      let job;
      if(document.file){
        window.DocumentUploadQueue.setStatus(document.file,'uploading');
        const form=new FormData();form.append('file',document.file,document.file.name);
        form.append('options',JSON.stringify({title:document.title,...documentUploadOptions(document),extraction_mode:mode,...settings}));
        job=await api('/api/projects/'+encodeURIComponent(project)+'/documents/upload/jobs',form);
        window.DocumentUploadQueue.setStatus(document.file,'queued',job.id);
      }else job=await api('/api/projects/'+encodeURIComponent(project)+'/documents/jobs',{title:document.title,text:document.text,...documentUploadOptions(document),extraction_mode:mode,...settings});
      wb.jobs.set(job.id,job);accepted++;entry.textContent=document.title+' · 已加入解析队列 · '+job.id;
      // 提交后在右侧工作区实时看进度（SSE）与抽取结果，不跳后台任务页
      window.IngestResults?.watch(job.id,document.title,{projectId:project,mode,ontologyRelease});
    }catch(error){if(document.file)window.DocumentUploadQueue.setStatus(document.file,'failed',error.message);failed++;entry.textContent=document.title+' · 提交失败：'+error.message;}
  }
  // 提交后留在「知识写入」本页：逐文件结果已写进 #doc-submit-results，不再把人跳到后台任务页。
  if(accepted){
    const view=window.document.createElement('p');
    view.className='ingest-after-submit';
    view.innerHTML='';
    const link=window.document.createElement('button');
    link.type='button';link.className='secondary';link.textContent='查看后台任务进度 ↗';
    link.onclick=()=>{showRuntimeView('jobs');};
    view.append('已提交 '+accepted+' 个文档进入解析队列。想看实时日志可点：');
    view.append(link);
    results.append(view);
  }
  status(`已提交 ${accepted} 个文档，提交失败 ${failed} 个。本页会保留每个文件的提交结果。`,failed>0);
});
async function snapshots(before=null){
  const project=controlsProject(),generation=snapshotGeneration,request=++snapshotRequest;
  const sameProject=()=>project===current&&generation===snapshotGeneration;
  const accepts=()=>sameProject()&&request===snapshotRequest;
  const container=$('snapshot-cards'),more=$('load-older-snapshots');
  container.inert=true;
  more.disabled=true;
  container.setAttribute?.('aria-busy','true');
  let result;
  const page='?limit=32'+(before===null?'':'&before='+encodeURIComponent(before));
  try{result=await api('/api/projects/'+encodeURIComponent(project)+'/snapshots'+page,undefined,'GET');}
  catch(error){if(accepts())throw error;return;}
  finally{if(accepts()){container.inert=false;more.disabled=false;container.removeAttribute?.('aria-busy');}}
  if(!accepts())return;
  snapshotRenderedRequest=request;
  snapshotRows=before===null?result.snapshots:[...snapshotRows,...result.snapshots];
  more.hidden=result.next_cursor==null;
  if(!snapshotRows.length){container.innerHTML='<div class="eval-snapshot-empty"><p>📋</p><p>还没有快照，先保存一个快照</p></div>';return;}
  const items=snapshotRows.map(s=>{const isAuto=s.kind==='auto'||s.name.startsWith('Before restoring ')||s.name.startsWith('恢复前自动备份 · ');let displayName=s.name;if(isAuto)displayName=s.name.replace(/^Before restoring /,'').replace(/^恢复前自动备份 · /,'');return{s,isAuto,displayName};});const nameCounts={};items.forEach(i=>{nameCounts[i.displayName]=(nameCounts[i.displayName]||0)+1;});items.sort((a,b)=>{if(a.isAuto!==b.isAuto)return a.isAuto?1:-1;return new Date(b.s.created_at)-new Date(a.s.created_at);});container.innerHTML='<div class="eval-snapshot-cards">'+items.map(({s,isAuto,displayName})=>{const dt=new Date(s.created_at);const dateStr=window.DisplayTime.format(s.created_at);const diffMs=Date.now()-dt.getTime();let rel='';if(diffMs>=0&&diffMs<60000)rel='刚刚';else if(diffMs<3600000)rel=Math.floor(diffMs/60000)+' 分钟前';else if(diffMs<86400000)rel=Math.floor(diffMs/3600000)+' 小时前';else if(diffMs<2592000000)rel=Math.floor(diffMs/86400000)+' 天前';const badge=isAuto?'<span class="eval-snapshot-badge auto">自动备份</span>':'<span class="eval-snapshot-badge manual">手动快照</span>';const recordCount=s.record_count!=null?'<span class="eval-snapshot-records">· '+s.record_count+' 条记录</span>':'';const idSuffix=nameCounts[displayName]>1?'<span class="eval-snapshot-id">#'+esc(s.id.slice(0,6))+'</span>':'';return '<div class="eval-snapshot-card" data-id="'+esc(s.id)+'"><div class="eval-snapshot-header"><span class="eval-snapshot-name">'+esc(displayName)+'</span>'+badge+'</div><div class="eval-snapshot-meta">'+esc(dateStr)+(rel?' · '+esc(rel):'')+idSuffix+recordCount+'</div><div class="eval-snapshot-actions"><button data-snapshot-restore="'+esc(s.id)+'" class="secondary">恢复</button></div></div>';}).join('')+'</div>';
  const requireContext=()=>{
    if(sameProject()&&snapshotRenderedRequest===request&&!container.inert)return true;
    status('项目或备份列表已变化，请在当前项目重新选择快照。',true);return false;
  };
  more.onclick=more.hidden?null:()=>{
    if(requireContext())return snapshots(result.next_cursor).catch(error=>status(error.message,true));
  };
  container.querySelectorAll('[data-snapshot-restore]').forEach(button=>{
    button.onclick=()=>{
      if(!requireContext())return;
      const id=button.dataset.snapshotRestore,card=button.closest('.eval-snapshot-card'),actions=button.closest('.eval-snapshot-actions');
      if(card.querySelector('.eval-restore-confirm'))return;
      const snap=items.find(item=>item.s.id===id),displayName=snap?snap.displayName:'';
      const warning=document.createElement('div');warning.className='eval-restore-confirm';
      warning.innerHTML='<p>确定按此快照恢复知识记录？<br><span class="subtle">恢复会创建记录新修订，先保存恢复点；不回滚本体发布、原件或索引。</span></p><div class="eval-confirm-actions"><button class="eval-confirm-yes">确认恢复</button><button class="eval-confirm-no secondary">取消</button></div>';
      card.appendChild(warning);warning.scrollIntoView({behavior:'smooth',block:'nearest'});actions.style.display='none';
      warning.querySelector('.eval-confirm-yes').onclick=async()=>{
        if(!requireContext())return;
        const yesBtn=warning.querySelector('.eval-confirm-yes'),noBtn=warning.querySelector('.eval-confirm-no');
        yesBtn.disabled=true;noBtn.disabled=true;yesBtn.textContent='正在恢复…';yesBtn.classList.add('eval-restoring');
        try{
          const restored=await api('/api/projects/'+encodeURIComponent(project)+'/snapshots/'+encodeURIComponent(id)+'/restore',{});
          const refreshFailed=await window.KnowledgeChanges?.notify({projectId:project,records:[],kind:'snapshot-restore'});
          const refreshNote=refreshFailed?' 部分视图刷新失败，请重试刷新。':'';
          if(!sameProject())return;
          warning.textContent='已恢复，正在刷新备份列表…';
          status('已按「'+displayName+'」恢复知识记录；恢复前的记录已保存到「'+(restored.recovery_snapshot_name||'恢复前自动备份')+'」'+refreshNote);
          await snapshots().catch(error=>{
            if(!sameProject())return;
            warning.textContent='已恢复；备份列表刷新失败，请点击“刷新”重试。';
            status('快照已恢复，但备份列表刷新失败：'+error.message,true);
          });
        }catch(error){
          if(!sameProject())return;
          status(error.message,true);yesBtn.disabled=false;noBtn.disabled=false;yesBtn.textContent='确认恢复';yesBtn.classList.remove('eval-restoring');
        }
      };
      warning.querySelector('.eval-confirm-no').onclick=()=>{warning.remove();actions.style.display='';};
    };
  });
}
// 快照与评测并入「项目与运行」：进入该分区就自动读一次快照列表
// （原来要先点一下「刷新」才看得到——合并后的规则是「进这一屏，就把这一屏该给的数据给出来」）。
window.RuntimeView?.on('snapshots',()=>snapshots().catch(e=>status(e.message,true)));
bind('load-snapshots',snapshots);bind('save-snapshot',async()=>{await api(endpoint('/snapshots'),{name:$('snapshot-name').value||'手动快照'});$('snapshot-name').value='';await snapshots();status('项目快照已保存。');});
const evaluationInput=$('gold-json'),evaluationError=$('gold-json-error');
const evaluationButton=$('run-evaluation'),evaluationResult=$('evaluation-result');
let evaluationRevision=0;
function evaluationInputChanged(){
  evaluationRevision++;
  evaluationError.textContent='';
  evaluationInput.removeAttribute('aria-invalid');
  evaluationResult.replaceChildren();
}
function evaluationRunContext(gold){
  const scope=[];
  for(const [key,label] of [['platforms','平台'],['businesses','业务'],['audiences','受众']]){
    const dimension=gold.applicability?.[key];
    if(dimension?.mode==='specific'&&Array.isArray(dimension.values))scope.push(label+'：'+dimension.values.join('、'));
  }
  if(gold.ontology_scope==='ids')scope.push('本体版本：'+(gold.ontology_ids||[]).join('、'));
  if(gold.ontology_scope==='unknown')scope.push('本体版本：未知');
  if(gold.valid_at)scope.push('业务时间：'+window.DisplayTime.format(gold.valid_at)+(gold.include_unknown===false?' · 排除未知起始时间':''));
  if(gold.known_at)scope.push('系统时间：'+window.DisplayTime.format(gold.known_at));
  if(gold.filters)scope.push('已应用 Metadata 条件');
  return ['标准答案：实体 '+gold.entities.length+' 项、关系 '+gold.relations.length+' 项',
    ...(scope.length?scope:['当前项目全部知识'])].join(' · ');
}
evaluationInput.oninput=evaluationInputChanged;
evaluationButton.onclick=async()=>{
  if(evaluationButton.disabled)return;
  evaluationInputChanged();
  const input=evaluationInput.value.trim(),revision=evaluationRevision,project=current;
  const context=window.WorkspaceContext,page=context?.page,ticket=context?.ticket(project);
  const accepts=()=>project===current&&revision===evaluationRevision&&input===evaluationInput.value.trim()&&
    (!ticket||context.accepts(ticket,project,page));
  let validating=true;
  try{
    if(!input)throw Error('请输入标准答案 JSON');
    let parsed;
    try{parsed=JSON.parse(input);}catch(error){throw Error('JSON 格式错误：'+error.message);}
    if(!Array.isArray(parsed?.entities))throw Error('JSON 缺少 entities 数组');
    if(!Array.isArray(parsed?.relations))throw Error('JSON 缺少 relations 数组');
    validating=false;
    evaluationButton.disabled=true;
    evaluationButton.textContent='正在评测…';
    evaluationButton.setAttribute('aria-busy','true');
    const result=await scopedRead('/evaluate',parsed,{inheritScope:false});
    if(!accepts())return;
    evaluationResult.innerHTML='<p class="subtle">'+esc(evaluationRunContext(parsed))+'</p>'+renderEvalResult(result);
  }catch(error){
    if(!accepts())return;
    evaluationError.textContent=error.message;
    if(validating||error.status===422)evaluationInput.setAttribute('aria-invalid','true');
  }finally{
    evaluationButton.disabled=false;
    evaluationButton.textContent='执行评测';
    evaluationButton.removeAttribute('aria-busy');
  }
};
bind('export-project',async()=>{
  const project=controlsProject(),generation=snapshotGeneration;
  status('正在导出项目逻辑数据…');
  const r=await api('/api/projects/'+encodeURIComponent(project)+'/export',undefined,'GET');
  if(project!==current||generation!==snapshotGeneration)return;
  const blob=new Blob([JSON.stringify(r,null,2)],{type:'application/json'});
  const url=URL.createObjectURL(blob),a=document.createElement('a');
  a.href=url;a.download=project+'.json';document.body.appendChild(a);a.click();a.remove();URL.revokeObjectURL(url);
  status('项目逻辑 JSON 已导出。不含原件，不能用于完整灾备恢复。');
});
$('eval-load-example').onclick=()=>{evaluationInput.value=JSON.stringify({entities:["商户","平台","监管部门"],relations:[["商户","onboards","平台"],["商户","complies_with","监管部门"],["平台","oversees","商户"]]},null,2);evaluationInputChanged();status('已载入示例标准答案。');};
function renderEvalResult(r){function metricCard(title,data){const p=typeof data.precision==='number'?data.precision:0;const rl=typeof data.recall==='number'?data.recall:0;const f1=typeof data.f1==='number'?data.f1:0;const pp=Math.round(p*100),rp=Math.round(rl*100),fp=Math.round(f1*100);const cls=v=>v>=80?'':v>=50?' mid':' low';const formatItem=item=>{if(Array.isArray(item))return esc(item.join(' → '));return esc(String(item));};let html='<div class="eval-metric-group"><h3>'+esc(title)+'</h3>';html+='<div class="eval-metric-row">';html+='<div class="eval-metric"><div class="eval-metric-value'+cls(pp)+'">'+pp+'%</div><div class="eval-metric-label">精确率</div><div class="eval-metric-sub">'+(data.predicted||0)+' 中 '+data.true_positive+' 准确</div></div>';html+='<div class="eval-metric"><div class="eval-metric-value'+cls(rp)+'">'+rp+'%</div><div class="eval-metric-label">召回率</div><div class="eval-metric-sub">'+(data.gold||0)+' 中 '+data.true_positive+' 命中</div></div>';html+='<div class="eval-metric"><div class="eval-metric-value'+cls(fp)+'">'+fp+'%</div><div class="eval-metric-label">F1</div></div>';html+='</div>';html+='<div class="eval-progress"><div class="eval-progress-fill'+cls(fp)+'" style="width:'+fp+'%"></div></div>';if(data.missing&&data.missing.length){html+='<div class="eval-list-section"><div class="eval-list-label">漏项 ('+data.missing.length+')</div><div class="eval-list">'+data.missing.map(i=>'<div class="eval-list-item">'+formatItem(i)+'</div>').join('')+'</div></div>';}else{html+='<div class="eval-list-section"><div class="eval-list-label">漏项</div><div class="eval-list-empty">无</div></div>';}if(data.extra&&data.extra.length){html+='<div class="eval-list-section"><div class="eval-list-label">多余 ('+data.extra.length+')</div><div class="eval-list">'+data.extra.map(i=>'<div class="eval-list-item">'+formatItem(i)+'</div>').join('')+'</div></div>';}else{html+='<div class="eval-list-section"><div class="eval-list-label">多余</div><div class="eval-list-empty">无</div></div>';}html+='</div>';return html;}let html='<div class="eval-metrics">'+metricCard('实体',r.entities||{})+metricCard('关系',r.relations||{})+'</div>';html+='<details class="eval-raw-json"><summary>原始 JSON</summary><pre>'+esc(JSON.stringify(r,null,2))+'</pre></details>';return html;}
/* Knowledge chat: one independent request per turn, decoupled from the search workspace. */
(()=>{
  const chat=window.KnowledgeChat={};
  const provenance=window.ProvenanceDrawer;
  const $c=id=>document.getElementById(id);
  const BOUNDARY=/[。！？!?；;]/;
  const GRAPH_HOPS=2;

  // Pure helpers: the SSE contract is tested directly instead of through the network.
  chat.splitSseBuffer=buffer=>{
    const parts=String(buffer??'').split(/\r?\n\r?\n/),rest=parts.pop()??'',events=[];
    for(const block of parts){const parsed=chat.parseSseBlock(block);if(parsed)events.push(parsed);}
    return {events,rest};
  };
  chat.parseSseBlock=block=>{
    let name='message';const data=[];
    for(const line of String(block??'').split(/\r?\n/)){
      if(!line||line.startsWith(':'))continue;
      const at=line.indexOf(':'),field=at<0?line:line.slice(0,at);
      let value=at<0?'':line.slice(at+1);
      if(value.startsWith(' '))value=value.slice(1);
      if(field==='event')name=value;else if(field==='data')data.push(value);
    }
    if(!data.length)return null;
    const raw=data.join('\n');
    try{return {event:name,data:JSON.parse(raw)};}catch{return {event:'malformed',raw};}
  };
  chat.completeSentences=text=>{
    const value=String(text??'');let cut=-1;
    for(let i=0;i<value.length;i++)if(BOUNDARY.test(value[i]))cut=i;
    return cut<0?{announce:'',rest:value}:{announce:value.slice(0,cut+1),rest:value.slice(cut+1)};
  };

  const transcript=$c('qa-transcript'),hero=$c('qa-hero'),input=$c('qa-query'),send=$c('qa');
  const progress=$c('qa-progress'),summary=$c('qa-summary'),live=$c('qa-live');
  let serial=0,busy=false,composing=false,controller=null,evidenceSerial=0;
  let sessionManager=null,preparing=false,communitySubmitting=false;
  function canSubmit(state=sessionManager?.state){
    return !busy&&!preparing&&!state?.loading&&!state?.conflict;
  }
  function syncSend(state=sessionManager?.state){
    send.disabled=!canSubmit(state);
    window.CommunityWorkspace?.setChatAvailable?.(!send.disabled);
  }
  chat.canSubmit=canSubmit;
  // Server conversations own production history; isolated legacy fixtures use local storage.
  const historyKey=()=>'kg_qa_v1_'+current;
  let qaHistory=(()=>{try{const v=JSON.parse(localStorage.getItem(historyKey()));return Array.isArray(v)?v:[];}catch{return [];}})();
  const persist=()=>{
    const project=current,ticket=serial;
    if(sessionManager){sessionManager.save(qaHistory).catch(error=>{if(project===current&&ticket===serial)summary.textContent='会话尚未保存：'+error.message;});return;}
    try{localStorage.setItem(historyKey(),JSON.stringify(qaHistory));}catch{}
  };
  chat.communityHistory=()=>qaHistory.filter(item=>item.scope?.community);
  // 从当前项目和同一问答模式取最近三轮用来理解追问。失败回答不给下一轮作为上下文，问答文字也各有长度上限。
  // 社区问答和普通证据问答使用不同的证据范围，各自选择前文，避免把另一个模式的对话错带给检索。
  function conversationContext(community){
    const turns=[];
    const clip=(value,limit)=>Array.from(String(value||'').trim()).slice(0,limit).join('');
    let answer='';
    for(let index=qaHistory.length-1;index>=0&&turns.length<3;index--){
      const item=qaHistory[index];
      if(item.project_id!==current||Boolean(item.scope?.community)!==community)continue;
      if(item.kind==='assistant')answer=item.error?'':clip(item.text,600);
      if(item.kind==='user'){
        const question=clip(item.text,1000);
        if(question)turns.unshift({question,answer});
        answer='';
      }
    }
    return turns;
  }
  // 社区问答与普通问答共享会话快照，但保留社区范围、模式与层级作为这次消息的参数。
  // 先将用户问题保存到会话，失败时按冲突状态回滚或保留供解决。之后把取消信号交给社区问答调用，结果只归发起时的项目和序号。
  chat.runCommunity=async(body,run)=>{
    if(!chat.canSubmit())return;
    const project=current,mine=++serial,submission=new AbortController();
    const owns=()=>mine===serial&&project===current;
    preparing=true;communitySubmitting=true;controller=submission;syncSend();
    const {scope:range,mode,level,community_ids,generate}=body;
    const submittedScope={community:{...range,mode,level,community_ids,generate}};
    try{
      if(sessionManager)await sessionManager.ensureActive();
      if(!owns())return;
      const context=conversationContext(true);
      const request=context.length?{...body,conversation_context:context}:body;
      qaHistory.push({kind:'user',text:body.question,scope:submittedScope,project_id:project});
      try{
        if(sessionManager)await sessionManager.save(qaHistory,{rollbackOnFailure:true});else persist();
      }catch(error){
        if(owns()){
          if(!sessionManager?.state.conflict)qaHistory.pop();
          window.CommunityWorkspace?.renderHistory?.(chat.communityHistory());
        }
        throw error;
      }
      if(!owns())return;
      const result=await run(request,submission.signal);
      if(!owns()||!result)return;
      qaHistory.push({kind:'assistant',...result,scope:submittedScope,project_id:project});
      persist();
    }catch(error){
      if(owns())throw error;
    }finally{
      if(owns()){preparing=false;communitySubmitting=false;controller=null;syncSend();}
    }
  };
  const evidenceSummary=rows=>(Array.isArray(rows)?rows:[]).map(row=>
    provenance.sanitizeEvidenceSummary({...row,text_preview:row?.text_preview??row?.text}));
  const answerContext=item=>({projectId:current,answerId:item.answer_id,evidence:['evidence','uncertain_references','historical_references','future_references'].flatMap(key=>item[key]||[])});
  const referenceKinds=[['historical_references','历史参考'],['future_references','尚未生效参考'],['uncertain_references','有效性待核对']];
  const platformText=row=>{
    const platforms=(row.applicability||row.metadata?.applicability)?.platforms;
    if(row.source_scope==='all'||platforms?.mode==='all')return '通用规则';
    if(row.query_platform)return '平台：'+row.query_platform;
    if(platforms?.mode==='specific'&&platforms.values?.length)return '平台：'+platforms.values.join('、');
    return '平台范围待确认';
  };
  const validityText=row=>{
    const labels={effective:'本次时点有效',expired:'已失效',not_yet_effective:'尚未生效',unknown:'有效性待核对',conflict:'有效性冲突待核对'};
    const basisLabels={explicit:'明确维护',valid_from:'规范生效时间',valid_until:'规范失效时间',source_validity:'来源有效期',missing_valid_from:'未维护生效时间',published_at:'发布日期推定',unknown:'待核对'};
    return (labels[row.validity_status]||'有效性待核对')
      +' · 生效：'+window.DisplayTime.format(row.valid_from,"未维护")+' · 失效（不含）：'+window.DisplayTime.format(row.valid_until,"未维护")
      +(row.metadata?.published_at?' · 发布：'+window.DisplayTime.format(row.metadata.published_at):'')
      +(row.validity_basis?' · 判定依据：'+(basisLabels[row.validity_basis]||row.validity_basis):'')
      +(row.metadata?.effective_time_source?' · 时间来源：'+(basisLabels[row.metadata.effective_time_source]||row.metadata.effective_time_source):'');
  };
  const exclusionText=row=>{
    const labels={source_validity:'来源文档有效期未通过核对',unknown:'有效性待核对',
      missing_valid_from:'未维护生效时间',missing_exact_source:'缺少可核对的原文版本',
      published_at:'仅有发布日期，尚未确认生效时间',invalid_interval:'生效时间不早于失效时间',
      expired:'已失效',valid_until:'已到失效时间',not_yet_effective:'尚未生效',
      valid_from:'尚未到生效时间',conflict:'有效性信息存在冲突'};
    if(row.validity_status==='unknown'&&(row.source_eligibility||[]).some(source=>!source.valid_from)){
      labels.source_validity='来源文档未维护生效时间';
    }
    const reasons=[...new Set((row.exclusion_reasons||[]).map(reason=>labels[reason]||reason))];
    return '未作为已确认有效规则依据的原因：'+reasons.join('；')
      +(row.usage==='qualified_quote'||row.document_quote_allowed===true?'；可用于文档说明。':'');
  };
  function addSourceEligibility(article,row){
    for(const source of row.source_eligibility||[]){
      const line=document.createElement('p');line.className='qa-source-governance subtle';
      line.textContent='有效期核对：版本 '+(source.governance_version_id||'未提供')+' · 生效：'+window.DisplayTime.format(source.valid_from,"未维护")
        +' · 失效（不含）：'+window.DisplayTime.format(source.valid_until,"未维护")+' · 原文版本：'+(source.document_version_id||'未提供');
      article.append(line);
    }
  }
  function evidenceHeader(row,citation,showPlatform=false){
    const header=document.createElement('div');header.className='qa-evidence-item-header';
    const source=Array.isArray(row.sources)?row.sources[0]:null;
    const title=document.createElement('strong');title.className='qa-evidence-source-title';
    const original=source?.title||source?.document_id||'原文来源未记录';
    title.textContent=window.QaPresentation?.sourceTitle?.(original)||original;
    title.title=original;
    header.append(title,citation);
    const metadata=[source?.version?'文档版本 '+source.version:'',showPlatform?platformText(row):''].filter(Boolean);
    if(metadata.length){
      const note=document.createElement('small');note.className='qa-evidence-source-meta';
      note.textContent=metadata.join(' · ');header.append(note);
    }
    return header;
  }
  function evidenceItemDetails(){
    const details=document.createElement('details');details.className='qa-evidence-item-details';
    const summary=document.createElement('summary');summary.textContent='来源与有效期';details.append(summary);
    return details;
  }
  function appendEvidenceMatch(article,row){
    if(!row.retrieval_match)return;
    const match=provenance.sanitizeEvidenceSummary(row).retrieval_match;
    const labels=match&&window.SourceMatchView?.hitLabels?.(match);
    if(!labels?.length)return;
    const line=document.createElement('p');line.className='qa-evidence-meta subtle qa-retrieval-match';
    line.textContent=labels.join(' · ');article.append(line);
  }
  function appendRetrievalScope(details,payload,platformGroups,warnings){
    const asOf=window.DisplayTime?.format(payload.as_of,'')||'';
    const knownAt=window.DisplayTime?.format(payload.known_at,'')||'';
    const times=[asOf&&'规则判断时点：'+asOf,knownAt&&knownAt!==asOf&&'知识记录截止：'+knownAt].filter(Boolean);
    if(times.length){
      const time=document.createElement('p');time.className='qa-time-context subtle';
      time.textContent=times.join(' · ');details.append(time);
    }
    const groups=platformGroups.map(group=>({group,count:Number(group.evidence_count??group.evidence_rows?.length??group.hits?.length??0)}));
    const hasEvidence=groups.some(({count})=>count>0);
    const emptyUnknown=groups.some(({group,count})=>group.source_scope==='unknown'&&count===0);
    const visibleGroups=groups.filter(({group,count})=>count||!hasEvidence||group.source_scope!=='unknown');
    if(visibleGroups.length){
      const platformBlock=document.createElement('div');platformBlock.className='qa-reasoning-block';
      const head=document.createElement('p');head.className='qa-reasoning-head';head.textContent='各平台找到的有效依据';platformBlock.append(head);
      for(const {group,count} of visibleGroups){
        const line=document.createElement('p');line.className='qa-evidence-meta subtle';
        line.textContent=platformGroupLabel(group)+' · '+(count>0?count+' 条有效依据':'未找到确认有效的依据');
        platformBlock.append(line);
      }
      details.append(platformBlock);
    }
    if(!warnings.length)return;
    const notice=document.createElement('div');notice.className='qa-coverage-warnings';notice.setAttribute('role','status');
    const limits=document.createElement('details');limits.className='qa-retrieval-limits';
    const summary=document.createElement('summary');summary.textContent='检索限制与覆盖说明';limits.append(summary);
    for(const warning of warnings){
      const line=document.createElement('p');
      const text=typeof warning==='string'?warning:JSON.stringify(warning);
      if(!text)continue;
      line.textContent=text.replace(/^None：(?=未检索到该时点确认有效的依据)/,
        emptyUnknown?'范围待确认：':'当前范围：');
      const technical=/^(上下文仅补充|参考检索先在数据库)/.test(text)
        || (visibleGroups.length && text.includes('未检索到该时点确认有效的依据'));
      (technical?limits:notice).append(line);
    }
    if(notice.childElementCount)details.append(notice);
    if(limits.childElementCount>1)details.append(limits);
  }
  function markDraft(turn,failed=false){
    let note=turn.querySelector('.qa-draft-status');
    if(!note){note=document.createElement('p');note.className='qa-draft-status subtle';note.setAttribute('role','status');turn.append(note);}
    note.textContent=failed?'未完成的草稿，未通过最终依据校验':'生成中，尚未完成依据校验';
  }
  // 把原答案、项目和引用号一起保存，恢复历史后仍能指向同一条已给出的证据。
  function frozenCitation(row,projectId,answerId){
    const citation=provenance.sanitizeEvidenceSummary(row).citation;
    const available=answerId&&citation&&row.provenance_ref;
    const link=document.createElement(available?'button':'b');
    link.className='qa-citation';link.textContent='['+(citation||'—')+']';
    if(available){
      link.type='button';link.className+=' secondary provenance-citation';
      link.setAttribute('aria-label','查看引用 '+citation+' 的冻结原文与溯源');
      link.onclick=()=>provenance.open({projectId,answerId,citation,trigger:link});
    }
    return link;
  }

  function markUnresolvedProvenance(turn){
    const note=document.createElement('p');note.className='qa-provenance-unresolved subtle';note.setAttribute('role','status');
    note.textContent='这条回答缺少答案标识，无法定位已冻结的证据链。请重新提问以生成可溯源的回答。';
    turn.append(note);
  }

  const atEnd=()=>{const box=$c('qa-scroll');if(box)box.scrollTop=box.scrollHeight;};
  function addScopeNote(turn,value){const note=document.createElement('small');note.className='qa-submitted-scope subtle';const label=window.ApplicabilityUI?.describe?.(value)||'全项目';note.textContent='提交范围：'+label+(value?.filters?' · 更多字段条件':'')+' · '+(window.TemporalScope?.describe?.(value)||'');turn.append(note);}
  function addTurn(kind,text){
    const turn=document.createElement('li');
    turn.className='qa-turn qa-turn-'+kind;turn.dataset.role=kind;
    if(kind==='user'){const bubble=document.createElement('p');bubble.className='qa-bubble';bubble.textContent=text;turn.append(bubble);}
    else{const answer=document.createElement('div');answer.className='qa-answer';answer.dataset.answer='';turn.append(answer);}
    transcript.append(turn);hero.hidden=true;atEnd();return turn;
  }
  function loadHistory(messages){
    if(Array.isArray(messages))qaHistory=messages;
    else if(!sessionManager){try{const v=JSON.parse(localStorage.getItem(historyKey()));qaHistory=Array.isArray(v)?v:[];}catch{qaHistory=[];}}
    transcript.replaceChildren();
    const knowledgeHistory=qaHistory.filter(item=>!item.scope?.community);
    knowledgeHistory.forEach(item=>{
      const turn=addTurn(item.kind,item.kind==='user'?item.text:'');if(item.kind==='user'&&item.scope)addScopeNote(turn,item.scope);
      if(item.kind==='assistant'){
        const answer=turn.querySelector('.qa-answer');
        turn.dataset.state=item.error?'error':'done';
        if(item.answer_id){
          const evidence=evidenceSummary(item.evidence);
          provenance.decorateAnswer(answer,item.text||'',answerContext({...item,evidence}));
          addEvidence(turn,{...item,evidence});
        }else{
          if(answer)answer.textContent=item.text||'';
          markUnresolvedProvenance(turn);
        }
        window.QaPresentation?.annotate(turn,item);
        if(item.error){
          turn.dataset.state='error';
          markDraft(turn,true);
          const box=document.createElement('div');box.className='qa-error';box.setAttribute('role','alert');
          const t=document.createElement('span');t.className='qa-error-text';t.textContent='回答失败：'+item.error;
          box.append(t);turn.append(box);
        }
      }
    });
    hero.hidden=knowledgeHistory.length>0;
    if(knowledgeHistory.length)atEnd();
    window.CommunityWorkspace?.renderHistory?.(chat.communityHistory());
  }
  function addEvidence(turn,payload){
    let rows=Array.isArray(payload?.evidence)?payload.evidence:[];
    const pendingCount=payload?.structure_pending?.count||0;
    const platformGroups=Array.isArray(payload?.platform_groups)?payload.platform_groups:[];
    // 以前"没有证据"就整块不渲染；现在还要看有没有结构待定的知识 —— 有就得说出来，
    // 否则用户看到的就是"问答没反应"，而真相是"有知识、但概念还没建模"。
    let references=referenceKinds.map(([key,title])=>({key,title,items:Array.isArray(payload?.[key])?payload[key]:[]}));
    const warnings=Array.isArray(payload?.coverage_warnings)?payload.coverage_warnings:[];
    const presentation=window.QaPresentation,expansion=payload?.ontology_expansion;
    const offered=[...rows,...references.flatMap(group=>group.items)];
    const expansionEnabled=!!(expansion&&typeof expansion==='object'&&!Array.isArray(expansion))
      ||offered.some(row=>presentation?.isExpansionRow?.(row));
    let supplementalRows=[],supplementalReferences=[];
    if(expansionEnabled){
      const partition=presentation.partitionExpansion(offered);
      const direct=new Set(partition.direct),supplemental=new Set(partition.supplemental),seen=new Set();
      const take=(items,selected)=>items.filter(row=>{
        if(!selected.has(row)||seen.has(row))return false;
        seen.add(row);return true;
      });
      supplementalRows=take(rows,supplemental);rows=take(rows,direct);
      supplementalReferences=references.map(group=>({...group,items:take(group.items,supplemental)}));
      references=references.map(group=>({...group,items:take(group.items,direct)}));
    }
    const referenceCount=references.reduce((sum,group)=>sum+group.items.length,0);
    if(!rows.length&&!pendingCount&&!platformGroups.length&&!referenceCount&&!warnings.length&&!payload?.as_of&&!expansionEnabled)return;
    const panelId='qa-evidence-'+(++evidenceSerial),block=document.createElement('div');block.className='qa-evidence-block';
    const toggle=document.createElement('button');
    toggle.type='button';toggle.className='qa-evidence-toggle secondary';
    toggle.setAttribute('aria-expanded','false');toggle.setAttribute('aria-controls',panelId);
    const counts=rows.length+' 条回答依据'+(referenceCount?' · '+referenceCount+' 条独立参考':'')+(pendingCount?' · '+pendingCount+' 条结构待定':'');
    toggle.textContent=(expansionEnabled?'直接命中 · ':'查看 ')+counts;
    const panel=document.createElement('div');panel.className='qa-evidence-panel';panel.id=panelId;panel.hidden=true;
    if(expansionEnabled)panel.dataset.expansionGroup='direct';
    const details=document.createElement('details');details.className='qa-evidence-details';
    const detailsLabel=document.createElement('summary');detailsLabel.textContent='本次检索范围';details.append(detailsLabel);
    appendRetrievalScope(details,payload,platformGroups,warnings);
    // 图谱关系路径：命中实体沿现有关系边可到达的多跳路径，不表示 OWL 或逻辑推理。
    const paths=payload?.reasoning_paths||[];
    if(paths.length){
      const reasonBlock=document.createElement('div');reasonBlock.className='qa-reasoning-block';
      const head=document.createElement('p');head.className='qa-reasoning-head';
      head.innerHTML='<b>图谱关系路径</b><span>命中实体沿现有关系边可到达的多跳路径。</span>';
      reasonBlock.append(head);
      for(const path of paths){
        const line=document.createElement('p');line.className='qa-reasoning-path';
        const nodes=[];
        path.steps.forEach((step,index)=>{
          if(index===0)nodes.push(esc(step.from_label||step.from));
          nodes.push('<span class="qa-reasoning-relation">—['+esc(step.relation||'关系')+']→</span> '+esc(step.to_label||step.to));
        });
        line.innerHTML=nodes.join(' ');
        reasonBlock.append(line);
      }
      details.append(reasonBlock);
    }
    const projectId=current,answerId=payload.answer_id;
    let supplement=null;
    if(expansionEnabled){
      supplement=document.createElement('section');supplement.className='qa-ontology-supplement';supplement.dataset.expansionGroup='supplemental';
      const heading=document.createElement('h4');heading.className='ontology-result-heading';heading.textContent='本体扩展补充';supplement.append(heading);
      const pathSummary=presentation.expansionSummary(expansion);
      if(pathSummary){const line=document.createElement('p');line.className='ontology-result-summary';line.textContent=pathSummary;supplement.append(line);}
      const used=Number.isSafeInteger(expansion?.used_hits)&&expansion.used_hits>=0?expansion.used_hits:null;
      const supplementalReferenceCount=supplementalReferences.reduce((sum,group)=>sum+group.items.length,0);
      const offeredCount=document.createElement('p');offeredCount.className='ontology-result-summary';
      offeredCount.textContent=(used===null?'检索补入数未记录':'检索补入 '+used+' 条')+' · 本回答展示 '+supplementalRows.length+' 条回答依据 · '+supplementalReferenceCount+' 条独立参考';
      supplement.append(offeredCount);
      if(!supplementalRows.length&&!supplementalReferenceCount){
        const empty=document.createElement('p');empty.className='ontology-result-empty';
        empty.textContent=used>0?'检索补入 '+used+' 条，本回答没有可展示的扩展依据或参考；补入结果未进入本次回答的依据与独立参考清单。'
          :expansion?.matched===false?'未匹配到可扩展的实体或已发布类名，本次没有扩展依据或参考。'
          :used===0?(expansion?.type_hits>0?'已有类型候选，本次检索未补入新的结果；本回答没有可展示的扩展依据或参考。':'未检索到可补入的类型结果，本回答没有可展示的扩展依据或参考。')
          :'本回答没有可展示的扩展依据或参考；这条记录未保存检索补入数量。';
        supplement.append(empty);
      }
    }
    const evidenceSections=[{target:panel,items:rows},...(supplement?[{target:supplement,items:supplementalRows}]:[])];
    for(const {target,items} of evidenceSections){
      const groups=new Map();
      for(const row of items){
        const label=platformText(row);
        if(!groups.has(label))groups.set(label,[]);
        groups.get(label).push(row);
      }
      for(const [label,groupRows] of groups){
        const section=document.createElement('section');section.className='qa-evidence-group';
        const heading=document.createElement('h4');heading.className='qa-evidence-group-heading';
        heading.textContent=label+' · '+groupRows.length+' 条';section.append(heading);
        for(const [rowIndex,row] of groupRows.entries()){
          const article=document.createElement('article');article.className='qa-evidence-item';
          article.hidden=rowIndex>=3;
          const citation=provenance.sanitizeEvidenceSummary(row).citation;
          const link=document.createElement(answerId&&citation?'button':'b');
          link.className='qa-citation';link.textContent='['+(row.citation||'')+']';
          if(answerId&&citation){
            link.type='button';link.className+=' secondary provenance-citation';
            link.setAttribute('aria-label','查看引用 '+citation+' 的证据溯源');
            link.title='查看原文与溯源';
            link.onclick=()=>provenance.open({projectId,answerId,citation,trigger:link});
          }
          const excerpt=document.createElement('p');excerpt.className='qa-evidence-excerpt';
          const text=row.text_preview??row.text??'';
          excerpt.textContent=presentation?.evidencePreview?.(text)??text;
          const meta=document.createElement('p');meta.className='qa-evidence-meta subtle';
          const applicability=window.ApplicabilityUI?.describe?.(row);
          const inspection=evidenceItemDetails();
          meta.textContent=[row.kind,row.type?labelOf(row.type):'',row.version?'记录版本 '+row.version:'',applicability,
            presentation?.isExpansionRow?.(row)?'类型扩展':''].filter(Boolean).join(' · ');
          article.append(evidenceHeader(row,link),excerpt);
          appendEvidenceMatch(article,row);
          if(meta.textContent)inspection.append(meta);
          if(row.validity_status){const validity=document.createElement('p');validity.className='qa-validity subtle';validity.textContent=validityText(row);inspection.append(validity);}
          addSourceEligibility(inspection,row);
          const sources=Array.isArray(row.sources)?row.sources:[];
          if(sources.length){
            const sourceBox=document.createElement('div');sourceBox.className='qa-source-list';
            const secondarySources=[];
            sources.forEach((source,sourceIndex)=>{
              const excerpt=presentation?.distinctSourceQuote?.(source.quote,text)??(source.quote||'').slice(0,240);
              const sourceApplicability=window.ApplicabilityUI?.describe?.(source);
              if(!sourceIndex&&!excerpt&&(!sourceApplicability||sourceApplicability===applicability))return;
              const sourceItem=document.createElement('section');sourceItem.className='qa-source-item';sourceItem.hidden=sourceIndex>0;
              if(sourceIndex){
                const title=document.createElement('b');title.textContent=source.title||source.document_id||'原文来源未记录';
                sourceItem.append(title);secondarySources.push(sourceItem);
              }
              if(excerpt){const quote=document.createElement('p');quote.textContent=excerpt;sourceItem.append(quote);}
              const metadata=[sourceIndex&&source.version?'文档版本 '+source.version:'',sourceApplicability].filter(Boolean);
              if(metadata.length){
                const sourceMeta=document.createElement('p');sourceMeta.className='qa-evidence-meta subtle';
                sourceMeta.textContent=metadata.join(' · ');sourceItem.append(sourceMeta);
              }
              sourceBox.append(sourceItem);
            });
            if(secondarySources.length){
              const more=document.createElement('button');more.type='button';more.className='qa-source-more secondary';
              const label='另有 '+secondarySources.length+' 个来源';
              more.textContent=label;more.setAttribute('aria-expanded','false');
              more.onclick=()=>{const open=more.getAttribute('aria-expanded')==='true';secondarySources.forEach(node=>node.hidden=open);more.setAttribute('aria-expanded',String(!open));more.textContent=open?label:'收起其他来源';};
              sourceBox.append(more);
            }
            if(sourceBox.childElementCount)inspection.append(sourceBox);
          }else{
            const missing=document.createElement('p');missing.className='qa-source-missing subtle';
            missing.textContent='原文来源缺失，可能来自手工录入或旧记录。';inspection.append(missing);
          }
          article.append(inspection);
          const seed=row.kind==='entity'?row.id:(row.kind==='relation'?row.subject_id:'');
          const actions=document.createElement('div');actions.className='row';
          if(seed){const button=document.createElement('button');button.type='button';button.dataset.evidenceNode=seed;button.textContent='在图谱中查看';actions.append(button);}
          if(actions.childElementCount)article.append(actions);
          section.append(article);
        }
        if(groupRows.length>3){
          const more=document.createElement('button');more.type='button';more.className='qa-evidence-more secondary';
          const label='再看 '+(groupRows.length-3)+' 条依据';
          more.textContent=label;more.setAttribute('aria-expanded','false');
          more.onclick=()=>{const open=more.getAttribute('aria-expanded')==='true';[...section.querySelectorAll('.qa-evidence-item')].slice(3).forEach(node=>node.hidden=open);more.setAttribute('aria-expanded',String(!open));more.textContent=open?label:'收起其余依据';};
          section.append(more);
        }
        target.append(section);
      }
    }
    const referenceGroups=[{target:panel,groups:references},...(supplement?[{target:supplement,groups:supplementalReferences}]:[])];
    for(const referenceGroup of referenceGroups){
      for(const group of referenceGroup.groups){
        if(!group.items.length)continue;
        const section=document.createElement('section');section.className='qa-reference-section';section.dataset.referenceKind=group.key;
        const heading=document.createElement('h4');heading.textContent=group.title+' · '+group.items.length+' 条';section.append(heading);
        for(const row of group.items){
          const article=document.createElement('article');article.className='qa-reference-item';
          const excerpt=document.createElement('p');excerpt.className='qa-evidence-excerpt';
          const text=row.text_preview??row.text??'';
          excerpt.textContent=presentation?.evidencePreview?.(text)??text;
          const use=document.createElement('p');use.className='qa-reference-usage';
          use.textContent=row.usage==='qualified_quote'||row.document_quote_allowed===true?'仅用于文档说明，未作为已确认有效规则依据':'未参与本次回答';
          const meta=document.createElement('p');meta.className='qa-evidence-meta subtle';
          meta.textContent=validityText(row)+' · 记录版本：'+(row.version_id||row.version||'—')+(presentation?.isExpansionRow?.(row)?' · 类型扩展':'');
          const inspection=evidenceItemDetails();inspection.append(meta);
          article.append(evidenceHeader(row,frozenCitation(row,projectId,answerId),true),excerpt);
          appendEvidenceMatch(article,row);
          article.append(use,inspection);
          addSourceEligibility(inspection,row);
          if(row.exclusion_reasons?.length){const reasons=document.createElement('p');reasons.className='qa-reference-exclusions subtle';reasons.textContent=exclusionText(row);inspection.append(reasons);}
          for(const [index,source] of (row.sources||[]).entries()){
            const quote=presentation?.distinctSourceQuote?.(source.quote,text)??source.quote??'';
            if(!index&&!quote)continue;
            const sourceLine=document.createElement('p');sourceLine.className='qa-source-item subtle';
            sourceLine.textContent=[index?(source.title||source.document_id||'冻结原文'):'',index&&source.version?'文档版本 '+source.version:'',quote].filter(Boolean).join(' · ');inspection.append(sourceLine);
          }
          if(!row.provenance_ref||!answerId){const missing=document.createElement('p');missing.className='qa-source-missing subtle';missing.textContent='冻结来源不可用，无法打开历史原文';inspection.append(missing);}
          section.append(article);
        }
        referenceGroup.target.append(section);
      }
    }
    /* C1「结构待定」：这些知识**不是证据**（它们的类型还没进本体），但也不能让它们凭空消失 ——
       用户问的东西可能正好落在它们身上，那就必须显式说出来，并说清"为什么不算、去哪儿补"。
       编号用 P（peer）而不是 E：一眼能看出它不在证据链里，避免有人拿 [P1] 当引用。 */
    const pending=payload?.structure_pending;
    if(pending&&pending.count){
      const block=document.createElement('div');block.className='qa-pending-block';
      const head=document.createElement('p');head.className='qa-pending-head';
      head.innerHTML='<b>另有 '+pending.count+' 条知识涉及本体里还没有的概念（结构待定）</b>'
        +'<span>它们能查、能看原文，但<b>不算正式证据</b>，所以没有编号进上面那份清单。'
        +(pending.terms&&pending.terms.length?'缺的概念：'+esc(pending.terms.join('、'))+'。':'')
        +'去「本体建模层」把概念建出来并发布后，这些知识会自动回到证据链里。</span>';
      block.append(head);
      for(const row of (pending.items||[])){
        const article=document.createElement('article');article.className='qa-pending-item';
        const label=document.createElement('b');label.className='qa-pending-citation';label.textContent='['+row.citation+']';
        const excerpt=document.createElement('p');excerpt.textContent=row.text_preview??row.text??'';
        const meta=document.createElement('p');meta.className='qa-evidence-meta subtle';
        meta.textContent=(row.kind||'')+' · 缺概念：'+((row.terms||[]).join('、')||'—');
        article.append(label,excerpt,meta);
        const seed=row.kind==='entity'?row.id:(row.kind==='relation'?row.subject_id:'');
        if(seed){
          const actions=document.createElement('div');actions.className='row';
          const button=document.createElement('button');button.type='button';button.dataset.evidenceNode=seed;button.textContent='在图谱中查看';
          actions.append(button);article.append(actions);
        }
        block.append(article);
      }
      if(!expansionEnabled&&!rows.length)toggle.textContent='查看 '+pending.count+' 条结构待定的知识';
      panel.append(block);
    }
    if(details.childElementCount>1)panel.append(details);
    toggle.onclick=()=>{const open=toggle.getAttribute('aria-expanded')==='true';toggle.setAttribute('aria-expanded',String(!open));panel.hidden=open;toggle.textContent=(open?'查看 ':'收起 ')+counts;};
    block.append(toggle,panel);if(supplement)block.append(supplement);
    block.querySelectorAll('[data-evidence-node]').forEach(node=>{node.onclick=async()=>{
      // 这次跳转由我们指定"看这个实体"，别让进入检索页的自动补画再抢一次画布：
      // 那条路径会先清空图谱再发全图请求，把刚选中的实体冲掉（契约用例抓到过）。
      window.suppressNextAutoGraph?.();
      showTab('search');
      try{await window.selectEntityDetail(node.dataset.evidenceNode);}catch(error){status(error.message,true);}
      $c('graph-heading')?.focus();
    };});
    block.querySelectorAll('[data-evidence-source]').forEach(node=>{node.onclick=async()=>{
      // P0（2026-10-04）：原文数据源并入「知识写入」，侧栏独立入口已移除；溯源落点待 P1 接入
      // 「知识写入」页的"看解析正文"区。期间点来源按钮不再跳 sources（会 null.click 崩），
      // 改为明确提示，避免静默失效。
      const sourceTab=document.querySelector('[data-tab="sources"]');
      if(!sourceTab){status('原文正文查看将并入「知识写入」（下一期接入）；当前可在检索或知识台账查看该证据的原文片段。');return;}
      sourceTab.click();
      try{await window.selectSource?.(node.dataset.evidenceSource);}catch(error){status(error.message,true);}
        };});
    turn.append(block);
  }
  function showIndexNotice(message,{repair=true}={}){
    const notice=$c('qa-notice'),text=$c('qa-notice-text'),button=$c('qa-build');
    const admin=window.Auth?.isAdmin?.()===true;
    if(button)button.hidden=!repair||!admin;
    if(notice&&text){
      text.textContent=message+(repair&&!admin?' 需要项目管理员修复索引；请联系管理员，修复后重试提问。':'');
      notice.hidden=false;
    }
  }
  function addFailure(turn,message,replay,indexState){
    if(indexState==='catching_up'||message.includes('索引正在追平')){
      showIndexNotice('索引正在同步，请在同步完成后重试提问。',{repair:false});
    }else if(/Milvus|语义|索引|维度/.test(message))showIndexNotice(message);
    turn.dataset.state='error';
    const box=document.createElement('div');box.className='qa-error';box.setAttribute('role','alert');
    const text=document.createElement('span');text.className='qa-error-text';text.textContent='回答失败：'+message;
    const retry=document.createElement('button');retry.type='button';retry.className='qa-retry';retry.textContent='重试';
    retry.onclick=()=>{if(!busy)replay();};
    box.append(text,retry);turn.append(box);retry.focus({preventScroll:true});
  }
  // 按本次提交的范围处理证据、文本和完成事件，防止项目或会话切换后旧流写回界面。
  // 普通问答按「提交时范围」读流。当前项目或筛选发生变化时旧流失去更新资格，对话中的问题与历史证据仍保留提交时的范围。
  // 重试可复用已有答复节点和历史位置，并沿用原请求参数，便于核对同一个问题的恢复结果。
  async function stream(body,turn,historyIndex=qaHistory.length,submittedScope=null){
    if(busy||preparing||sessionManager?.loading||sessionManager?.state.conflict)return;
    try{window.ScopeFields.requireRetrievalScope(body);}
    catch(error){summary.textContent=error.message;progress.textContent='';return;}
    // Chat owns its cancellation generation. A graph repaint is not a change
    // to the chat scope; project/scope controls explicitly reset chat serial.
    const project=current,mine=++serial,scopeTicket=window.WorkspaceContext?.ticket(current,'qa');
    const ownsStream=()=>mine===serial&&project===current&&(!scopeTicket||window.WorkspaceContext.accepts(scopeTicket,current,'qa'));
    const scroll=$c('qa-scroll');
    const followsEnd=()=>{
      const visibleHeight=document.hidden?0:scroll?.clientHeight;
      return visibleHeight>0&&scroll.scrollHeight-visibleHeight-scroll.scrollTop<=8;
    };
    if(turn)provenance.close(false);
    const record={kind:'assistant',text:'',scope:JSON.parse(JSON.stringify(submittedScope||body)),project_id:project};
    // Reserve the retry slot in memory; only terminal answers belong in saved history.
    qaHistory[historyIndex]=record;
    const capture=payload=>{
      for(const key of ['answer_id','retrieval_run_id'])if(typeof payload?.[key]==='string'&&payload[key])record[key]=payload[key];
    };
    busy=true;syncSend();controller=new AbortController();
    progress.textContent='正在检索证据…';summary.textContent='';
    // 开启 LLM 组织答案时，检索完证据后还要等模型生成，明确提示避免误以为卡住
    if(body.generate)progress.textContent='正在检索，找到有效依据后调用模型…';
    const target=turn||addTurn('assistant','');
    target.dataset.state='streaming';target.replaceChildren();
    const answer=document.createElement('div');answer.className='qa-answer';answer.dataset.answer='';target.append(answer);
    markDraft(target);
    if(!document.hidden&&scroll?.clientHeight)atEnd();
    live.textContent='';
    let buffer='',text='',announced=0,frame=null,finished=false,failed=false;
    const isEvidenceDraft=()=>!body.generate&&window.QaPresentation?.isEvidenceTranscript?.({...record,mode:'evidence_only',text});
    const announceSentences=()=>{
      if(announced===text.length)return;
      const {announce}=chat.completeSentences(text.slice(announced));
      if(announce){announced+=announce.length;live.textContent=text.slice(0,announced);}
    };
    const paintDraft=()=>{
      frame=null;
      if(!ownsStream())return;
      // Check before changing the height so readers can scroll back while the answer grows.
      const follow=followsEnd();
      if(isEvidenceDraft())answer.hidden=true;
      else{answer.textContent=text;announceSentences();}
      if(follow)atEnd();
    };
    // 服务发送 SSE 事件：evidence 提前交付可核对的证据与溯源 ID，delta 追加草稿，done 提交完整答案和生成状态。
    // 页面直到收到 done 才标记成功，因为生成器中断时连接也会关闭。error 和无法解析的数据走失败显示。
    const handle=item=>{
      if(item.event==='malformed')throw Error('服务返回了无法解析的流数据');
      if(item.event==='error'){
        const error=Error(item.data?.detail||'回答失败');
        error.indexState=item.data?.index_state;
        throw error;
      }
      if(item.event==='evidence'){
        window.WorkspaceContext?.requireRetrievalMode(body.retrieval_mode,item.data);
        capture(item.data);record.evidence=evidenceSummary(item.data?.evidence);
        if(item.data?.ontology_expansion)record.ontology_expansion=JSON.parse(JSON.stringify(item.data.ontology_expansion));
        for(const [key] of referenceKinds)if(Array.isArray(item.data?.[key]))record[key]=evidenceSummary(item.data[key]);
        for(const key of ['as_of','known_at'])if(typeof item.data?.[key]==='string')record[key]=item.data[key];
        if(Array.isArray(item.data?.coverage_warnings))record.coverage_warnings=item.data.coverage_warnings.slice(0,100);
        const platformGroups=item.data?.platform_groups||[];
        if(platformGroups.length)record.platform_groups=platformGroups.map(group=>({
          platform:group.platform,source_scope:group.source_scope,candidate_count:group.candidate_count,
          evidence_count:Array.isArray(group.evidence_rows)?group.evidence_rows.length:0,
        }));
        // C1：结构待定的知识单列，不进证据清单 —— 但历史重绘时要原样恢复（否则切一次标签就"消失"）。
        record.structure_pending=item.data?.structure_pending||null;
        const follow=followsEnd();
        summary.textContent=item.data?.structure_pending?.count?'另有 '+item.data.structure_pending.count+' 条资料待确认，未用于回答。':'';
        addEvidence(target,{...item.data,answer_id:record.answer_id});
        progress.textContent=body.generate&&record.evidence.length?'模型正在组织答案…':'正在整理检索结果…';
        showRetrievalNotice(item.data);
        if(follow)atEnd();
      }else if(item.event==='delta'){
        const chunk=String(item.data?.text??'');
        text+=chunk;
        if(chunk&&frame===null&&!answer.hidden)frame=window.requestAnimationFrame(paintDraft);
      }else if(item.event==='done'){
        capture(item.data);
        record.generation=item.data?.generation;record.timings_ms=item.data?.timings_ms;record.mode=item.data?.mode;
        record.answer_purpose=item.data?.answer_purpose;record.answer_label=item.data?.answer_label;
        if(typeof item.data?.answer==='string')text=item.data.answer;
        finished=true;
      }
    };
    let request=null,reader=null;
    try{
      request=window.RequestDeadline.create({signal:controller.signal,timeoutMs:45000,message:'问答请求等待超时，提问已保留，请重试。'});
      const response=await request.wait(fetch(endpoint('/qa/stream'),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body),signal:request.signal}));
      if(!response.ok){
        let detail='';
        try{detail=(await request.wait(response.json())).detail||'';}
        catch(error){
          if(request.signal.aborted)throw request.signal.reason;
          try{detail=await request.wait(response.text());}
          catch(error){if(request.signal.aborted)throw request.signal.reason;detail='';}
        }
        throw Error(typeof detail==='string'&&detail?detail:'服务请求失败（HTTP '+response.status+'）');
      }
      // 网络一块字节可能包含半条事件或多条事件。用流式 UTF-8 解码器保留跨块字符，再按 SSE 分隔线解析完整事件。
      // 响应头与后续收包分别设等待上限。每次读取后检查当前会话是否仍拥有这个流，再决定是否把结果拼入页面。
      reader=response.body.getReader();const decoder=new TextDecoder();
      while(true){
        const {done,value}=await request.wait(reader.read(),{timeoutMs:60000,message:'回答等待超时，已收到的内容仍保留，请重试。'});
        if(!ownsStream()){await reader.cancel();throw Error('范围已变化，已停止显示旧回答');}
        if(done)break;
        buffer+=decoder.decode(value,{stream:true});
        const step=chat.splitSseBuffer(buffer);buffer=step.rest;
        for(const item of step.events){handle(item);if(finished)break;}
        if(finished)break;
      }
      if(!finished){
        buffer+=decoder.decode();
        const tail=chat.splitSseBuffer(buffer+'\n\n');
        for(const item of tail.events){handle(item);if(finished)break;}
      }
      // 如果连接在 done 之前中止，即使已收到证据或部分文本也按失败处理。失败界面持久化已有内容并保留重试入口。
      if(!finished)throw Error('回答流提前结束');
      // Terminal state and history settle even while animation frames are paused.
      const follow=followsEnd();
      target.dataset.state='done';progress.textContent='回答完成';
      target.querySelector('.qa-draft-status')?.remove();
      record.text=text;
      answer.hidden=false;
      provenance.decorateAnswer(answer,text,{...answerContext(record),projectId:project});
      if(!record.answer_id)markUnresolvedProvenance(target);
      window.QaPresentation?.annotate(target,record);
      const announcement=target.dataset.result==='evidence'?'检索完成。':text;
      if(live.textContent!==announcement)live.textContent=announcement;
      if(follow)atEnd();
      persist();
    }catch(error){
      if(mine!==serial||project!==current)return;
      const follow=followsEnd();
      failed=true;target.dataset.state='error';progress.textContent='';
      if(!answer.hidden&&!isEvidenceDraft())announceSentences();
      answer.hidden=false;answer.textContent=text;
      markDraft(target,true);
      const emsg=error?.message||String(error);
      record.text=text;record.error=emsg;persist();
      addFailure(target,emsg,()=>stream(body,target,historyIndex,submittedScope),error?.indexState);
      if(follow)atEnd();
    }finally{
      if(frame!==null)window.cancelAnimationFrame(frame);
      request?.close();
      try{reader?.cancel()?.catch(()=>{});}catch{}
      if(mine===serial){busy=false;controller=null;syncSend();if(!failed&&project===current)input.focus({preventScroll:true});}
    }
  }
  async function submit(){
    if(busy||preparing||sessionManager?.loading||sessionManager?.state.conflict)return;
    const query=input.value.trim();if(!query)return;
    const submittedScope=JSON.parse(JSON.stringify(scope()));
    const body={...submittedScope,include_references:$c('qa-include-references')?.checked??true,
      ...window.SearchRelevance?.read('qa'),query,generate:$c('generate').checked,retrieval_mode:$c('qa-mode')?.value||'hybrid',
      ontology_expansion:$c('qa-ontology-expansion')?.checked??false,k_entities:5,k_chunks:5};
    try{window.ScopeFields.requireRetrievalScope(body);}
    catch(error){summary.textContent=error.message;progress.textContent='';return;}
    const project=current,ticket=serial;preparing=true;syncSend();
    try{
      if(sessionManager)await sessionManager.ensureActive();
      if(project!==current||ticket!==serial)return;
      const context=conversationContext(false);
      if(context.length)body.conversation_context=context;
      addScopeNote(addTurn('user',query),submittedScope);qaHistory.push({kind:'user',text:query,scope:submittedScope,project_id:current});input.value='';
      // A failed save must not race a stream401 that would navigate away from a draft.
      if(sessionManager)await sessionManager.save(qaHistory);else persist();
      if(project!==current||ticket!==serial)return;
    }catch(error){if(project===current&&ticket===serial)summary.textContent='会话尚未保存：'+error.message;return;}
    finally{if(project===current&&ticket===serial){preparing=false;syncSend();}}
    stream(body,undefined,qaHistory.length,submittedScope);
  }
  window.clearKnowledgeChat=({notify=false,clearPersist=false}={})=>{
    if(sessionManager&&clearPersist){sessionManager.requestClear().catch(()=>{});return;} // The controller reports errors in the active conversation.
    const had=transcript.childElementCount>0;
    provenance.onProjectChange(current);
    serial++;busy=false;preparing=false;communitySubmitting=false;controller?.abort();controller=null;
    transcript.replaceChildren();live.textContent='';progress.textContent='';summary.textContent='';
    if(sessionManager){
      sessionManager.setProject(current).catch(error=>{summary.textContent=error.message;});
      return;
    }
    if(clearPersist){try{localStorage.removeItem(historyKey());}catch{}}
    loadHistory();
    syncSend();
    if(notify&&had)summary.textContent='范围已变化，已清空当前会话。';
  };
  document.addEventListener('workspace:scope-changed',event=>{if(!['search','qa'].includes(event.detail.page)||communitySubmitting)return;serial++;controller?.abort();controller=null;busy=false;preparing=false;syncSend();progress.textContent='';summary.textContent='筛选已更新，仅影响下一次提问；已有回答保留提交时范围。';});
  $c('qa-composer').addEventListener('submit',event=>{event.preventDefault();submit();});
  $c('qa-clear')?.addEventListener('click',()=>window.clearKnowledgeChat({clearPersist:true,notify:true}));
  $c('qa-community-clear')?.addEventListener('click',()=>window.clearKnowledgeChat({clearPersist:true,notify:true}));
  // Milvus failure is explicit; keyword remains a user-selected independent mode.
  function showRetrievalNotice(payload){
    const notice=$c('qa-notice'),text=$c('qa-notice-text');
    if(!notice||!text)return;
    const errors=payload?.retrieval_errors||{};
    const semanticErrors=Object.entries(errors).filter(([key])=>key==='semantic'||key.endsWith(':semantic')).map(([,value])=>String(value)).join('；');
    const noVector=/语义索引尚未就绪|Embedding model differs|嵌入模型|嵌入维度/.test(semanticErrors);
    if(noVector){
      showIndexNotice(window.Auth?.isAdmin?.()===true?'Milvus 语义索引尚未就绪，本次检索未完成。请构建或修复索引后重新提问。':'Milvus 语义索引尚未就绪，本次检索未完成。');
    }else if(payload?.degraded){
      showIndexNotice(window.Auth?.isAdmin?.()===true?'Milvus 检索未完成。请在「构建与任务」核验连接、模型与索引。':'Milvus 检索未完成。');
    }else{
      notice.hidden=true;
    }
  }
  $c('qa-build')?.addEventListener('click',async()=>{
    const btn=$c('qa-build'),text=$c('qa-notice-text');
    if(!btn||window.Auth?.isAdmin?.()!==true)return;
    btn.disabled=true;
    try{
      await window.ProjectVectorIndex.open(current);
    }catch(e){
      if(text)text.textContent='构建失败：'+(e.message||e);
    }finally{
      btn.disabled=false;
    }
  });
  if(window.QaConversations){
    sessionManager=window.QaConversations.mount({
      getProject:()=>current,getActor:()=>window.Auth?.user()?.id||'auth-disabled',getMessages:()=>qaHistory,
      onBeforeChange:()=>{
        serial++;busy=false;controller?.abort();controller=null;preparing=false;communitySubmitting=false;provenance.close(false);
        transcript.replaceChildren();live.textContent='';progress.textContent='';summary.textContent='';
        window.CommunityWorkspace?.renderHistory?.([]);
      },
      onActivate:messages=>loadHistory(messages),
      onState:syncSend,
      onError:message=>{summary.textContent=message;}
    });
    if(sessionManager)sessionManager.setProject(current).catch(error=>{summary.textContent=error.message;});
    else loadHistory();
  }else loadHistory();
  // ── 自定义下拉：原生 select 的展开面板无法用 CSS 美化，这里用 div 组件替换视觉层 ──
  // 原生 select 保留在 DOM 里（hidden 仅隐藏视觉），submit 仍读 $c('qa-mode').value；
  // 选中后同步 select.value 并派发 change，保持与既有 value 读取/事件契约一致。
  enhanceSelect($c('qa-mode'));
  function enhanceSelect(select){
    if(!select||select.dataset.enhanced)return;
    if(select.closest?.('#qa-settings'))return;
    select.dataset.enhanced='1';
    const wrap=document.createElement('div');wrap.className='ks-select';
    const trigger=document.createElement('button');trigger.type='button';trigger.className='ks-select-trigger';
    trigger.setAttribute('aria-haspopup','listbox');trigger.setAttribute('aria-expanded','false');
    const panel=document.createElement('ul');panel.className='ks-select-panel';panel.setAttribute('role','listbox');panel.hidden=true;
    const currentOpt=()=>select.options[select.selectedIndex];
    const syncTrigger=()=>{
      const opt=currentOpt();
      const label=document.createElement('span');label.className='ks-select-value';label.textContent=opt?opt.textContent:select.value;
      const arrow=document.createElement('span');arrow.className='ks-select-arrow';arrow.setAttribute('aria-hidden','true');
      trigger.replaceChildren(label,arrow);
    };
    const buildPanel=()=>{
      panel.replaceChildren();
      [...select.options].forEach((opt,idx)=>{
        const li=document.createElement('li');li.className='ks-select-option';li.setAttribute('role','option');
        li.dataset.value=opt.value;li.textContent=opt.textContent;
        li.setAttribute('aria-selected',idx===select.selectedIndex?'true':'false');
        li.onclick=()=>{select.value=opt.value;select.dispatchEvent(new Event('change',{bubbles:true}));syncTrigger();close();trigger.focus();};
        panel.append(li);
      });
    };
    const markActive=el=>{panel.querySelectorAll('.ks-select-option').forEach(o=>o.classList.toggle('active',o===el));};
    const open=()=>{buildPanel();panel.hidden=false;wrap.classList.add('open');trigger.setAttribute('aria-expanded','true');
      const cur=panel.querySelector('.ks-select-option[aria-selected="true"]');markActive(cur||panel.firstElementChild);};
    const close=()=>{panel.hidden=true;wrap.classList.remove('open');trigger.setAttribute('aria-expanded','false');};
    const move=delta=>{const opts=[...panel.querySelectorAll('.ks-select-option')];if(!opts.length)return;
      const i=opts.findIndex(o=>o.classList.contains('active'));const next=opts[(i+delta+opts.length)%opts.length];markActive(next);next.scrollIntoView({block:'nearest'});};
    trigger.onclick=e=>{e.preventDefault();panel.hidden?open():close();};
    trigger.onkeydown=e=>{if(e.key==='ArrowDown'||e.key==='Enter'||e.key===' '){e.preventDefault();open();}else if(e.key==='ArrowUp'){e.preventDefault();open();}};
    panel.onkeydown=e=>{
      if(e.key==='Escape'){e.preventDefault();close();trigger.focus();}
      else if(e.key==='ArrowDown'){e.preventDefault();move(1);}
      else if(e.key==='ArrowUp'){e.preventDefault();move(-1);}
      else if(e.key==='Enter'||e.key===' '){e.preventDefault();const a=panel.querySelector('.ks-select-option.active');if(a)a.click();}
    };
    document.addEventListener('click',e=>{if(!wrap.contains(e.target))close();});
    wrap.append(trigger,panel);
    select.insertAdjacentElement('afterend',wrap);
    select.hidden=true;
    syncTrigger();
  }
  document.querySelectorAll('.qa-example').forEach(example=>{example.onclick=()=>{input.value=example.textContent;submit();};});
  input.addEventListener('compositionstart',()=>{composing=true;});
  input.addEventListener('compositionend',()=>{composing=false;});
  input.addEventListener('keydown',event=>{
    if(event.key!=='Enter'||event.shiftKey)return;
    if(composing||event.isComposing||event.keyCode===229)return;
    event.preventDefault();submit();
  });
  const workspaceMenu=$c('qa-app-menu-toggle');
  function setWorkspaceMenu(expanded){
    workspaceMenu.setAttribute('aria-expanded',String(expanded));
    workspaceMenu.closest('aside')?.classList.toggle('qa-nav-open',expanded);
    fit();
  }
  workspaceMenu?.addEventListener('click',()=>setWorkspaceMenu(workspaceMenu.getAttribute('aria-expanded')!=='true'));
  function closeWorkspaceMenu(){
    if(workspaceMenu?.getAttribute('aria-expanded')!=='true')return;
    setWorkspaceMenu(false);
    workspaceMenu.focus({preventScroll:true});
  }
  document.addEventListener('workspace:page-changed',closeWorkspaceMenu);
  document.addEventListener('keydown',event=>{
    if(event.key==='Escape'&&!event.defaultPrevented&&!document.querySelector('dialog[open]'))closeWorkspaceMenu();
  });
  // Keep the composer inside the viewport at every width and above a soft keyboard.
  function fit(){
    const community=$c('community-questions');
    const page=community&&!community.hidden?community:$c('qa-page');if(!page)return;
    const viewport=window.visualViewport,height=viewport?viewport.height:window.innerHeight,offsetTop=viewport?viewport.offsetTop:0;
    const main=document.querySelector('body>main'),bottomPadding=main?parseFloat(getComputedStyle(main).paddingBottom)||0:0;
    page.style.setProperty('--qa-fit',Math.max(0,Math.floor(height+offsetTop-page.getBoundingClientRect().top-Math.max(10,bottomPadding)))+'px');
    $c('qa-workspace')?.style.setProperty('--qa-fit',page.style.getPropertyValue('--qa-fit'));
    page.style.setProperty('--qa-keyboard-inset',Math.max(0,Math.round(window.innerHeight-height-offsetTop))+'px');
  }
  window.addEventListener('resize',fit);
  document.addEventListener('community:question-view-changed',fit);
  window.visualViewport?.addEventListener('resize',fit);
  window.visualViewport?.addEventListener('scroll',fit);
  document.querySelector('[data-tab="qa"]')?.addEventListener('click',()=>setTimeout(fit,0));
  // On mobile the sidebar is above QA; account/navigation updates can move the
  // page without resizing the viewport or the content filter toolbar.
  if(window.ResizeObserver){const observer=new ResizeObserver(fit);for(const host of [$c('scope'),$c('status'),document.querySelector('body>aside'),document.querySelector('main>header')])if(host)observer.observe(host);}
  fit();
})();
window.addEventListener('resize',()=>{wb.chart?.resize();wb.tree?.resize();});
document.querySelectorAll('[data-tab]').forEach(b=>b.addEventListener('click',()=>{setTimeout(()=>{wb.chart?.resize();wb.tree?.resize();},0);}));
