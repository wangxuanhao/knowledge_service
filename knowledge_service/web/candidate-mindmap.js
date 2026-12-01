// 这里只绘制抽取候选及其连接，正式知识的确认仍走本体接收和审核。
/* Candidate-only graph: visual clustering is never written as canonical knowledge. */
(()=>{
  const get=id=>document.getElementById(id);
  const page=document.createElement('section');page.id='tab-candidate-mindmap';page.className='tab hidden';
  page.innerHTML=`<div class="candidate-map-shell">
    <header class="candidate-map-hero"><div><small>DISCOVERY REVIEW · 非正式知识</small><h2>候选脑图</h2><p>开放解析完成后先在这里检查实体、关系、类型分布和来源证据；确认候选整体合理后，进入本体建模层生成并审核草案。发布后未入图的候选也继续保留在这里，无需重新解析原文。</p></div><div class="candidate-map-actions"><button id="refresh-candidate-map" class="secondary">刷新候选</button><button id="goto-ontology-discovery">进入本体建模层</button><button id="goto-formal-mindmap" class="secondary">查看正式脑图</button></div></header>
    <section class="panel candidate-map-controls"><label>候选类型<select id="candidate-map-type"><option value="">全部类型</option></select></label><label>生命周期<select id="candidate-map-status"><option value="">全部状态</option><option value="pending">待纳入</option><option value="included_in_draft">草案中</option><option value="approved">已批准</option><option value="materialized">已物化</option></select></label><label>最多显示节点<input id="candidate-map-limit" type="number" min="1" max="2000" value="500"></label><button id="draw-candidate-map">更新视图</button></section>
    <div id="candidate-map-summary" class="candidate-map-summary"></div>
    <section class="panel"><div class="candidate-map-legend"><span data-state="pending">待纳入</span><span data-state="included_in_draft">草案中</span><span data-state="approved">已批准</span><span data-state="materialized">已物化</span></div><div id="candidate-map-canvas" class="graph-canvas candidate-map-canvas"></div></section>
    <section id="candidate-map-detail" class="panel candidate-map-detail"><p class="subtle">点击候选节点或关系查看出现次数、属性和来源证据。</p></section>
  </div>`;
  document.querySelector('main').append(page);
  // P0（2026-10-04）：候选脑图并入「本体建模层」，不再作为独立侧栏入口插入 nav。
    // 页面本体（渲染候选实体/关系）暂时保留，P1 把「候选 → 待收下虚线节点」接进画布后再删。
    const nav=document.createElement('button');nav.dataset.tab='candidate-mindmap';nav.textContent='候选脑图';
  let chart=null,data=null,request=0;
  const labels={pending:'待纳入',included_in_draft:'草案中',approved:'已批准',materialized:'已物化'};
  const colors={pending:'#d98a29',included_in_draft:'#477dc1',approved:'#25835b',materialized:'#65756e'};
  const stateText=counts=>Object.entries(counts||{}).filter(([,count])=>count).map(([state,count])=>`${labels[state]||state} ${count}`).join(' · ');
  const evidence=sources=>(sources||[]).length?`<div class="candidate-evidence-list">${sources.map(source=>`<article><b>${esc(source.document_title||source.document_id||'未知来源')}</b><small>${esc(source.chunk_id||'')} · 字符 ${esc(source.start_char??'—')}–${esc(source.end_char??'—')} · 置信度 ${esc(source.confidence??'—')}</small><p><b>来源预览：</b>${esc(source.evidence_preview||'未保存证据预览')}</p>${source.evidence_preview_truncated?'<small>预览已截断，完整切片可在本体建模层中查看。</small>':''}</article>`).join('')}</div>`:'<p class="subtle">没有可展示的来源证据。</p>';
  function detail(item,kind){
    const host=get('candidate-map-detail');
    if(kind==='edge'){
      host.innerHTML=`<small>候选关系 · ${esc(stateText(item.status_counts))}</small><h3>${esc(item.type)}</h3><p>累计出现 ${item.occurrence_count} 次。这里只表示开放候选中的重复三元组，不代表关系已经批准。</p>${evidence(item.sources)}`;
      return;
    }
    const attributes=(item.attributes||[]).length?`<div class="candidate-attributes"><h4>属性候选</h4>${item.attributes.map(attribute=>`<span><b>${esc(attribute.name)}</b> = ${esc(JSON.stringify(attribute.value))} <small>${esc(labels[attribute.status]||attribute.status)}</small></span>`).join('')}</div>`:'';
    host.innerHTML=`<small>${esc(item.type)} · ${esc(stateText(item.status_counts))}</small><h3>${esc(item.text)}</h3><p>聚合 ${item.occurrence_count} 个开放候选 · ${item.document_ids.filter(Boolean).length} 份来源文档。该聚合键不是正式实体 ID。</p>${attributes}${evidence(item.sources)}`;
  }
  function render(){
    if(!data)return;
    const type=get('candidate-map-type').value,state=get('candidate-map-status').value;
    const nodes=data.nodes.filter(node=>(!type||node.type===type)&&(!state||(node.status_counts?.[state]||0)>0));
    const ids=new Set(nodes.map(node=>node.id));
    const edges=data.edges.filter(edge=>ids.has(edge.subject_id)&&ids.has(edge.object_id)&&(!state||(edge.status_counts?.[state]||0)>0));
    if(!chart)chart=echarts.init(get('candidate-map-canvas'));chart.clear();chart.off('click');
    if(!nodes.length){get('candidate-map-summary').innerHTML='<div class="discovery-empty">当前筛选下没有候选节点。请继续开放发现或调整筛选。</div>';return;}
    const categories=[...new Set(nodes.map(node=>node.type))];
    // The force layout below is the client half of the candidate-mindmap latency: it
    // runs a simulation over every node and renders a label on every node and edge.
    // Raising 「最多显示节点」 past a few hundred makes this the dominant cost, not the API.
    const layoutDone=kgTime('candidate-mindmap-layout');
    chart.setOption({tooltip:{formatter:param=>{const raw=param.data.raw;if(!raw)return '';return param.dataType==='edge'?`${esc(raw.type)}<br>${raw.occurrence_count} 次候选关系`:`${esc(raw.text)}<br>${esc(raw.type)} · ${raw.occurrence_count} 次`; }},
      // draggable:true 会把拖动吃掉：画布被节点铺满时，几乎每次按下都落在节点上，
// 用户看到的现象就是"画布不能平移"（检索页图谱同一个坑，见 workspace.js 的 bindPanAffordances）。
// 候选图不需要"把节点钉住"，所以直接关掉节点拖动，让拖动＝平移。
series:[{type:'graph',layout:'force',roam:true,draggable:false,focusNodeAdjacency:true,
        force:{repulsion:260,edgeLength:[90,210],gravity:.06},categories:categories.map(name=>({name})),
        data:nodes.map(node=>({id:node.id,name:node.text,category:categories.indexOf(node.type),symbolSize:Math.min(58,24+Math.log2(node.occurrence_count+1)*8),itemStyle:{color:colors[node.status]||colors.pending},raw:node})),
        links:edges.map(edge=>({id:edge.id,source:edge.subject_id,target:edge.object_id,value:edge.type,name:edge.type,lineStyle:{width:Math.min(6,1+Math.log2(edge.occurrence_count+1)),color:colors[edge.status]||colors.pending},raw:edge})),
        edgeSymbol:['none','arrow'],edgeSymbolSize:8,label:{show:true,position:'right',formatter:'{b}',width:110,overflow:'truncate'},edgeLabel:{show:true,formatter:param=>param.data.value,fontSize:10},lineStyle:{curveness:.12,opacity:.58}}]},true);
    chart.on('click',param=>{if(param.data?.raw)detail(param.data.raw,param.dataType==='edge'?'edge':'node');});chart.resize();
    layoutDone({nodes:nodes.length,edges:edges.length});
    const summary=data.summary;get('candidate-map-summary').innerHTML=`<div><strong>${nodes.length}</strong><span>可见实体簇</span></div><div><strong>${edges.length}</strong><span>可见关系簇</span></div><div><strong>${summary.entity_occurrences}</strong><span>实体出现次数</span></div><div><strong>${summary.unresolved_relations}</strong><span>未解析端点</span></div>${data.truncated?'<p>候选规模已截断，请提高节点上限或按类型查看。</p>':''}`;
  }
  async function load(){
    const host=get('candidate-map-summary');if(!current){host.innerHTML='<div class="discovery-empty">请先选择项目。</div>';return;}
    const serial=++request,p=current;host.innerHTML='<div class="discovery-empty">正在聚合候选实体与关系…</div>';
    try{
      const limit=Math.max(1,Math.min(2000,Number(get('candidate-map-limit').value)||500));
      // Compare with `candidate-mindmap-layout` below: if this line dominates, the cost
      // is the server-side candidate aggregation, not the browser force layout.
      const done=kgTime('candidate-mindmap-api');
      const result=await api(endpoint('/ontology-discovery/candidate-mindmap?limit='+limit),undefined,'GET');
      done({limit,nodes:result.nodes.length,edges:result.edges.length});
      if(serial!==request||p!==current)return;data=result;
      const selected=get('candidate-map-type').value,types=[...new Set(data.nodes.map(node=>node.type))].sort();
      get('candidate-map-type').innerHTML='<option value="">全部类型</option>'+types.map(type=>`<option value="${esc(type)}">${esc(type)}</option>`).join('');
      if(types.includes(selected))get('candidate-map-type').value=selected;render();
    }catch(error){host.innerHTML=`<div class="discovery-empty error">${esc(error.message)}</div>`;}
  }
  nav.onclick=()=>{document.querySelectorAll('.tab').forEach(tab=>tab.classList.add('hidden'));page.classList.remove('hidden');document.querySelectorAll('[data-tab]').forEach(button=>button.classList.toggle('active',button===nav));get('title').textContent='候选脑图';get('scope').classList.add('hidden');load();};
  get('refresh-candidate-map').onclick=load;get('draw-candidate-map').onclick=load;
  get('goto-ontology-discovery').onclick=()=>showTab('ontology-model');
  get('goto-formal-mindmap').onclick=()=>document.querySelector('[data-tab="mindmap"]')?.click();
  get('candidate-map-type').onchange=render;get('candidate-map-status').onchange=render;
  get('project').addEventListener('change',()=>{data=null;chart?.clear();get('candidate-map-detail').innerHTML='<p class="subtle">点击候选节点或关系查看出现次数、属性和来源证据。</p>';if(!page.classList.contains('hidden'))load();});
  window.addEventListener('resize',()=>chart?.resize());
})();
