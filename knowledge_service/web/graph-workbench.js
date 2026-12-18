/* Interactive layout and local path exploration; never changes stored knowledge. */
(() => {
  const session=GraphInteraction.createSession();
  let state=null,path=null,host=null,toggle=null,scopeStamp='',generation=0,closeBound=false,revealFrame=0,cullFrame=0,cullTimer=0,textMeasure=null;
  let wheelFrame=0,wheelInputs=[];
  const $=id=>document.getElementById(id);
  function roam(chart,type,payload){
    const series=chart.getModel().getSeriesByIndex(0);
    // ECharts graphRoam is registered with update:'none': dispatching it alone
    // changes the model but leaves the rendered group still. Reuse the bundled
    // GraphView controller so transforms, symbol scales, edges and labels follow
    // the same path as a native wheel/pan, without rebuilding the graph data.
    chart.getViewOfSeriesModel(series)._controller.trigger(type,payload);
  }
  const clampZoom=value=>Math.min(4,Math.max(.2,value));
  function clearWheel(){
    if(wheelFrame)cancelAnimationFrame(wheelFrame);
    wheelFrame=0;wheelInputs=[];
  }
  function flushWheel(chart){
    if(!wheelInputs.length||state?.chart!==chart)return;
    const inputs=wheelInputs;
    clearWheel();
    if($('graph-stage')?.dataset.graphMode==='full')return;
    const initial=Number(chart.getModel().getSeriesByIndex(0).get('zoom'))||1;
    let zoom=initial,dx=0,dy=0;
    for(const {factor,x,y} of inputs){
      const next=clampZoom(zoom*factor),scale=next/zoom;
      dx=scale*dx+(1-scale)*x;
      dy=scale*dy+(1-scale)*y;
      zoom=next;
    }
    // Compose each clamped zoom around its own pointer. A unit scale can
    // still translate the camera when zoom-in and zoom-out anchors differ.
    const scale=zoom/initial;
    if(Math.abs(1-scale)<1e-8){
      if(dx||dy)roam(chart,'pan',{dx,dy});
    }else{
      roam(chart,'zoom',{scale,originX:dx/(1-scale),originY:dy/(1-scale)});
    }
  }
  function capture(){
    if(!state)return;
    const data=state.chart.getModel()?.getSeriesByIndex(0)?.getData();
    if(!data)return;
    const nodes=[];
    for(let i=0;i<data.count();i++){
      const point=data.getItemLayout(i),item=data.getRawDataItem(i);
      if(point&&item)nodes.push({id:item.id,x:point[0],y:point[1]});
    }
    session.remember(state.project,nodes);
  }
  function positions(graph,project,reset=false){
    if(!reset)capture();
    // Use the same bounded topology layout as the full renderer. Remembered
    // manual positions still win; large neighborhoods keep the linear seed path.
    const element=$('graph-canvas'),width=element?.clientWidth||1000,height=element?.clientHeight||600;
    const remembered=graph.nodes.map(node=>session.position(project,node.id));
    const layout=remembered.some(point=>!point)&&graph.nodes.length<=200&&graph.edges.length<=400&&window.FullGraph?.relationshipPositions
      ?window.FullGraph.relationshipPositions({records:graph.nodes,edges:graph.edges,nodeCount:graph.nodes.length,
        nodeIndex:new Map(graph.nodes.map((node,index)=>[node.id,index]))},width,height):null;
    const unit=Math.min(width,height)/2;
    return graph.nodes.map((node,index)=>{
      const point=remembered[index];
      const angle=index*2.399963229728653,radius=100*Math.sqrt(index);
      return {...node,x:point?.[0]??(layout?layout[index*2]*unit:Math.cos(angle)*radius),y:point?.[1]??(layout?-layout[index*2+1]*unit:Math.sin(angle)*radius)};
    });
  }
  function viewport(project,scope,nodes){
    if(!state||state.hiddenLayout||state.project!==project||JSON.stringify(scope)!==state.scope)return {};
    flushWheel(state.chart);
    return nodes.length?preserveTransform(nodes,state.chart):{};
  }
  function bounds(nodes,width,height){
    const xs=nodes.map(n=>n.x),ys=nodes.map(n=>n.y);
    const spanX=Math.max(2,Math.max(...xs)-Math.min(...xs)),spanY=Math.max(2,Math.max(...ys)-Math.min(...ys));
    const scale=Math.min(Math.max(1,width-120)/spanX,Math.max(1,height-100)/spanY);
    const w=spanX*scale,h=spanY*scale;
    return {left:(width-w)/2,top:(height-h)/2,width:w,height:h,right:null,bottom:null};
  }
  function cullNames(){
    if(!state?.labelsEnabled||!window.GraphAppearance?.avoidLabelOverlap)return;
    const chart=state.chart,element=chart.getDom(),width=element.clientWidth,height=element.clientHeight;
    const series=chart.getModel().getSeriesByIndex(0);if(!width||!height||!series?.coordinateSystem?.dataToPoint)return;
    const data=series.option.data||[],zoom=series.get('zoom')||1;
    const preferred=state.locatedIds||[],pathCandidates=path&&GraphAppearance.labelsFor(state.styles.data,path.nodes);
    const candidates=new Set([...preferred,...(pathCandidates||state.candidates)]);
    // At close range any node in view can earn a label through collision checks.
    if(zoom>1&&!path)for(const node of data)candidates.add(node.id);
    textMeasure||=document.createElement('canvas').getContext('2d');textMeasure.font=(GraphAppearance.labelSize?.(data.length)||12)+'px sans-serif';
    const factor=(zoom-1)*(series.get('nodeScaleRatio')??.6)+1;
    const visible=GraphAppearance.avoidLabelOverlap(data,candidates,{project:node=>series.coordinateSystem.dataToPoint([node.x,node.y]),
      measure:text=>textMeasure.measureText(text).width,width,height,limit:50,size:node=>{const size=node.symbolSize||20;return (Array.isArray(size)?size:[size,size]).map(n=>n*factor);}});
    if(path)for(const id of path.nodes)if(pathCandidates.has(id))visible.add(id);
    for(const node of data)if(preferred.includes(node.id)){
      const [x,y]=series.coordinateSystem.dataToPoint([node.x,node.y]);
      if(x>=0&&x<width&&y>=0&&y<height)visible.add(node.id);
    }
    if(data.some(node=>node.label?.show!==visible.has(node.id)))chart.setOption({series:[{data:data.map(node=>({...node,label:{...node.label,show:visible.has(node.id)}}))}]});
  }
  function screenBox(element){
    const box=element.getBoundingRect().clone(),transform=element.getComputedTransform();
    if(transform)box.applyTransform(transform);
    return box;
  }
  function cullEdgeLabels(){
    const {chart}=state,series=chart.getModel().getSeriesByIndex(0);
    if(!series?.option.edgeLabel?.show)return;
    const {clientWidth:width,clientHeight:height}=chart.getDom();
    if(!width||!height)return;
    const occupied=[],nodes=series.getData(),edges=series.getEdgeData(),labels=[];
    nodes.each(i=>{
      const symbol=nodes.getItemGraphicEl(i)?.getSymbolPath();
      if(!symbol)return;
      occupied.push(screenBox(symbol));
      const text=symbol.getTextContent();
      if(text&&!text.ignore)occupied.push(screenBox(text));
    });
    edges.each(i=>{
      const line=edges.getItemGraphicEl(i),text=line?.getTextContent();
      if(!text?.style.text)return;
      const hidden=text.ignore;
      if(hidden){
        // ECharts skips positioning ignored text. Measure it with the current curve and camera.
        text.ignore=false;line.markRedraw();line.beforeUpdate();
      }
      labels.push({id:edges.getId(i),box:screenBox(text)});
      text.ignore=hidden;
    });
    const preferred=new Set(path?.steps.map(step=>step.edge.id)||state.focus?.edgeIds);
    labels.sort((a,b)=>Number(preferred.has(b.id))-Number(preferred.has(a.id))||a.box.width*a.box.height-b.box.width*b.box.height);
    const shown=new Set();
    for(const {id,box} of labels){
      const {x,y,width:w,height:h}=box;
      if(x<2||y<2||x+w>width-2||y+h>height-2)continue;
      if(occupied.some(b=>x<b.x+b.width+3&&x+w+3>b.x&&y<b.y+b.height+3&&y+h+3>b.y))continue;
      occupied.push(box);shown.add(id);
    }
    const links=series.option.links;
    if(links.some(link=>(link.label?.show!==false)!==shown.has(link.id))){
      chart.setOption({series:[{links:links.map(link=>({...link,label:{...link.label,show:shown.has(link.id)?undefined:false}}))}]});
    }
  }
  function queueCull(delay=0){
    if(cullFrame)cancelAnimationFrame(cullFrame);cullFrame=0;
    if(cullTimer)clearTimeout(cullTimer);cullTimer=0;
    const current=state,serial=generation;if(!current)return;
    const schedule=()=>{cullTimer=0;cullFrame=requestAnimationFrame(()=>{
      cullFrame=0;if(state===current&&serial===generation){cullNames();cullEdgeLabels();}
    });};
    if(delay)cullTimer=setTimeout(schedule,delay);else schedule();
  }
  function preserveTransform(nodes,chart){
    const transform=chart.getModel().getSeriesByIndex(0).coordinateSystem.transform;
    const zoom=chart.getModel().getSeriesByIndex(0).get('zoom')||1;
    let minX=Math.min(...nodes.map(n=>n.x)),maxX=Math.max(...nodes.map(n=>n.x));
    let minY=Math.min(...nodes.map(n=>n.y)),maxY=Math.max(...nodes.map(n=>n.y));
    if(minX===maxX){minX--;maxX++;}if(minY===maxY){minY--;maxY++;}
    const center=[(minX+maxX)/2,(minY+maxY)/2],sx=transform[0]/zoom,sy=transform[3]/zoom;
    // Encode the existing pixel transform into the new data bounds. Moving an
    // outermost node must not rescale or move every other node on mouse release.
    const tx=transform[4]-sx*center[0]*(1-zoom),ty=transform[5]-sy*center[1]*(1-zoom);
    return {left:tx+minX*sx,top:ty+minY*sy,width:(maxX-minX)*sx,height:(maxY-minY)*sy,
      right:null,bottom:null,center,zoom};
  }
  function commitDrag(){
    capture();if(!state)return;
    const option=state.chart.getModel().getSeriesByIndex(0).option;
    const nodes=option.data.map(node=>{
      const point=session.position(state.project,node.id);
      return point?{...node,x:point[0],y:point[1]}:node;
    });
    state.chart.setOption({series:[{...preserveTransform(nodes,state.chart),data:nodes}]});
    queueCull();
  }
  function fit(chart){
    flushWheel(chart);
    capture();
    queueCull();
    const data=chart.getModel()?.getSeriesByIndex(0)?.getData();if(!data)return;
    const current=chart.getModel().getSeriesByIndex(0).option;
    // Keep raw coordinates and disable simulation; ECharts fits their bounding box.
    const nodes=current.data.map((item,i)=>{
      const point=data.getItemLayout(i);return point?{...item,x:point[0],y:point[1]}:item;
    });
    chart.setOption({series:[{layout:'none',...bounds(nodes,chart.getWidth(),chart.getHeight()),center:null,zoom:1,data:nodes}]});
    capture();
  }
  function highlight(){
    if(!state)return;
    if(!path&&!state.focus&&!state.highlighted)return;
    capture();
    const selected=new Set(path?.nodes||[]),edges=new Set(path?.steps.map(s=>s.edge.id)||[]);
    const labelIds=path&&state.labelsEnabled?(window.GraphAppearance?
      GraphAppearance.labelsFor(state.styles.data,[...selected]):new Set([...selected,...state.styles.data.filter(n=>n.label?.show!==false).map(n=>n.id)].slice(0,50))):new Set();
    const data=state.styles.data.map(node=>{
      const point=session.position(state.project,node.id);
      return {...node,...(point?{x:point[0],y:point[1]}:{}),label:!state.labelsEnabled?{...node.label,show:false}:path?{...node.label,show:labelIds.has(node.id)}:node.label,itemStyle:{...node.itemStyle,
        ...(state.focus?{opacity:state.focus.nodeIds.has(node.id)?1:.12}:{}),
        ...(path?{opacity:selected.has(node.id)?1:state.focus?.nodeIds.has(node.id)?1:.25,...(selected.has(node.id)?{borderColor:'#167d79',borderWidth:3}:{})}:{})}};
    });
    const links=state.styles.links.map(edge=>({...edge,lineStyle:{...edge.lineStyle,
      ...(state.focus?{opacity:state.focus.edgeIds.has(edge.id)?1:.06,...(state.focus.edgeIds.has(edge.id)?{color:window.GraphAppearance?.tokens.selected??'#1689e9',width:window.GraphAppearance?.tokens.selectedEdgeWidth??3}:{})}:{}),
      ...(path?{opacity:edges.has(edge.id)?1:.12,...(edges.has(edge.id)?{color:'#167d79',width:3}:{})}:{})}}));
    state.chart.setOption({series:[{data,links,emphasis:{focus:path?'none':'adjacency'}}]});
    state.highlighted=Boolean(path||state.focus);
    queueCull();
  }
  function clearPath(message='已清除路径高亮。'){
    path=null;highlight();if($('graph-path-result'))$('graph-path-result').textContent=message;
  }
  function showExactPath(value){
    if(!state)return false;
    if(!value?.nodes.length){clearPath();return true;}
    const nodes=new Map(state.graph.nodes.filter(node=>!node.virtual&&node.kind==='entity').map(node=>[node.id,node]));
    const edges=new Map(state.graph.edges.filter(edge=>!edge.virtual&&edge.kind==='relation').map(edge=>[edge.id,edge]));
    const steps=value.steps.map(step=>({step,edge:edges.get(step.relation_id)}));
    const valid=value.nodes.every(id=>nodes.has(id))&&steps.every(({step,edge})=>{
      const backward=step.direction==='backward';
      return edge&&edge.subject_id===(backward?step.to:step.from)&&edge.object_id===(backward?step.from:step.to)&&
        (!step.relation_version_id||edge.version_id===step.relation_version_id)&&
        (!step.from_version_id||nodes.get(step.from)?.version_id===step.from_version_id)&&
        (!step.to_version_id||nodes.get(step.to)?.version_id===step.to_version_id);
    });
    if(!valid){clearPath('画布无法完整定位这条路径，请查看邻域检索详情。');return false;}
    path={nodes:value.nodes,steps};
    highlight();
    if($('graph-path-result'))$('graph-path-result').textContent='当前高亮邻域检索中的关系路径。';
    return true;
  }
  const name=id=>state.graph.nodes.find(n=>n.id===id)?.text||id;
  function button(text,action){const el=document.createElement('button');el.type='button';el.className='secondary';el.textContent=text;el.onclick=action;return el;}
  function search(){
    if(!state)return;
    const from=$('graph-path-from').value,to=$('graph-path-to').value;
    if(!from||!to){clearPath('请选择起点和终点。');return;}
    if(from===to){clearPath('请选择两个不同的实体。');return;}
    path=GraphPaths.findPath(state.graph,from,to,{directed:$('graph-path-direction').value==='directed',maxHops:Number($('graph-path-hops').value)});
    highlight();const result=$('graph-path-result');result.replaceChildren();
    if(!path){result.textContent='当前已加载图谱及所选方向、跳数内未找到路径；不代表全库没有关联。';return;}
    const summary=document.createElement('p');summary.textContent=`当前图内最短路径 · ${path.steps.length} 跳；关系链不代表因果或规则证明。`;result.append(summary);
    const chain=document.createElement('ol');chain.className='graph-path-chain';result.append(chain);
    function stepRow(control,kind){const row=document.createElement('li');row.className='graph-path-'+kind;row.append(control);chain.append(row);}
    stepRow(button(name(from),()=>state.inspect(state.graph.nodes.find(n=>n.id===from))),'node');
    for(const step of path.steps){
      const label=step.edge.type_label||step.edge.text||step.edge.type||'关系';
      const edge=button(`${step.reverse?'←':'→'} ${label}${step.reverse?'（逆向经过）':''}`,()=>state.inspect(step.edge));
      edge.dataset.pathEdge=step.edge.id;edge.title='查看这条关系的原文、版本和有效期';stepRow(edge,'edge');
      stepRow(button(name(step.to),()=>state.inspect(state.graph.nodes.find(n=>n.id===step.to))),'node');
    }
  }
  function syncTools(){
    if(!host)return;
    toggle?.setAttribute('aria-expanded',String(host.open));
    host.closest('.inspector-rail')?.classList.toggle('is-path-open',host.open);
  }
  function openTools(){host.open=true;syncTools();host.scrollIntoView({block:'nearest'});}
  function ensureTools(){
    if(host?.isConnected)return;
    host=document.createElement('details');host.id='graph-path-tools';host.className='graph-path-tools';
    host.innerHTML='<summary>路径循迹 · 当前已加载图谱</summary><p class="subtle">选择两个实体寻找关联链；只搜索当前画布显示的事实，可点路径上的关系查看证据。</p><div class="graph-path-controls"><label>起点<select id="graph-path-from" aria-label="路径起点"></select></label><label>终点<select id="graph-path-to" aria-label="路径终点"></select></label><label>方向<select id="graph-path-direction"><option value="directed">按关系箭头</option><option value="any">忽略方向</option></select></label><label>最大跳数<select id="graph-path-hops"><option>1</option><option>2</option><option selected>3</option><option>4</option><option>5</option><option>10</option></select></label></div><div class="graph-path-actions"></div><div id="graph-path-result" role="status" aria-live="polite"></div>';
    host.querySelector('.graph-path-actions').append(button('寻找路径',search),button('清除路径',()=>clearPath()));
    for(const id of ['graph-path-from','graph-path-to','graph-path-direction','graph-path-hops'])host.querySelector('#'+id).onchange=()=>clearPath('条件已改变，请重新寻找路径。');
    $('graph-detail').before(host);
    host.addEventListener('toggle',syncTools);
    toggle=button('路径循迹',()=>{host.open=!host.open;syncTools();if(host.open)host.scrollIntoView({block:'nearest'});});
    toggle.classList.add('graph-tool-button');
    toggle.id='graph-path-toggle';toggle.setAttribute('aria-controls','graph-path-tools');toggle.setAttribute('aria-expanded','false');
    document.querySelector('.graph-tool-actions').prepend(toggle);
    const close=$('detail-drawer-close');
    if(close&&!closeBound){close.addEventListener('click',()=>{if(host){host.open=false;syncTools();}});closeBound=true;}
    const relayout=button('重新布局',()=>{
      if(!state)return;clearWheel();session.clear();path=null;
      const nodes=positions(state.graph,state.project,true);
      const byId=new Map(nodes.map(n=>[n.id,n]));
      const data=state.styles.data.map(n=>({...n,...byId.get(n.id)}));
      state.chart.setOption({series:[{data,links:state.styles.links,
        ...bounds(data,state.chart.getWidth(),state.chart.getHeight()),center:null,zoom:1,
        emphasis:{focus:'adjacency'}}]});
      state.highlighted=false;capture();clearPath('已按画布尺寸重新布局。');
      queueCull();
    });
    relayout.id='graph-relayout';relayout.title='按关系和画布尺寸重新排列节点';$('graph-reset-view').after(relayout);
  }
  // 挂载时把局部图、当前项目和详情回调绑定在一起，使画布交互沿用创建该视图时的范围。
  function mount(chart,graph,project,inspect,scope,options={}){
    clearWheel();
    chart.__maintenanceResetGesture?.();
    const option=chart.getModel().getSeriesByIndex(0).option;
    const scopeKey=JSON.stringify(scope),preserved=state?.chart===chart&&state.project===project&&state.scope===scopeKey&&!state.hiddenLayout;
    ensureTools();state={chart,graph,project,inspect,scope:scopeKey,labelsEnabled:option.label?.show!==false,
      hiddenLayout:(!chart.getDom().clientWidth||!chart.getDom().clientHeight)&&!preserved,
      candidates:new Set(option.data.filter(node=>node.label?.show!==false).map(node=>node.id)),
      styles:{data:option.data,links:option.links},highlighted:false};generation++;
    const stamp=JSON.stringify([project,scope,
      graph.nodes.map(n=>[n.id,n.version_id,n.version,n.type,n.text]),
      graph.edges.map(e=>[e.id,e.version_id,e.version,e.subject_id,e.object_id,e.type,e.text])]);
    if(stamp!==scopeStamp){
      const valid=options.preservePath&&preserved&&path&&path.nodes.every(id=>graph.nodes.some(node=>node.id===id))&&path.steps.every(step=>graph.edges.some(edge=>edge.id===step.edge.id));
      if(!valid)clearPath('图谱或范围已变化，请重新选择路径。');scopeStamp=stamp;
    }
    const nodes=graph.nodes.filter(n=>!n.virtual&&n.kind!=='attribute_value');
    const labelCounts=new Map();for(const node of nodes)labelCounts.set(node.text,(labelCounts.get(node.text)||0)+1);
    for(const id of ['graph-path-from','graph-path-to']){
      const select=$(id),previous=select.value;select.replaceChildren(new Option('选择实体…',''));
      for(const node of nodes){
        const duplicate=labelCounts.get(node.text)>1;
        const option=new Option((node.text||node.id)+(duplicate?' · '+node.id:''),node.id);
        option.title=node.id;select.append(option);
      }
      if(nodes.some(n=>n.id===previous))select.value=previous;
    }
    host.querySelectorAll('select,button').forEach(el=>el.disabled=nodes.length<2);
    highlight();
    if(!chart.__maintenanceGestures){
      chart.__maintenanceGestures=true;
      const zr=chart.getZr();
      // Native graph roam checks the fitted plot rectangle, leaving canvas
      // margins unresponsive. Own wheel input across this chart's entire host;
      // capture prevents a second zoom from ZRender's native wheel handler.
      chart.getDom().addEventListener('wheel',event=>{
        if(state?.chart!==chart||$('graph-stage')?.dataset.graphMode==='full'||!Number.isFinite(event.deltaY)||!event.deltaY)return;
        event.preventDefault();event.stopPropagation();
        const box=chart.getDom().getBoundingClientRect(),unit=event.deltaMode===1?16:event.deltaMode===2?box.height:1;
        const factor=Math.exp(-Math.max(-2000,Math.min(2000,event.deltaY*unit))*.0015);
        wheelInputs.push({factor,x:event.clientX-box.left,y:event.clientY-box.top});
        if(!wheelFrame)wheelFrame=requestAnimationFrame(()=>{wheelFrame=0;flushWheel(chart);});
      },{capture:true,passive:false});
      chart.on('graphroam',()=>{if(state?.chart===chart)queueCull(120);});
      let pan=null;
      const queued=GraphInteraction.createPanQueue({apply:(dx,dy)=>{
        if(state?.chart===chart)roam(chart,'pan',{dx,dy});
      }});
      chart.__maintenanceResetGesture=()=>{queued.clear();pan=null;session.release();};
      zr.on('mousedown',event=>{
        if(state?.chart!==chart)return;
        flushWheel(chart);
        queued.clear();pan=null;
        session.press(event.offsetX,event.offsetY);
        if(!event.target)pan=[event.offsetX,event.offsetY];
      });
      zr.on('mousemove',event=>{
        session.move(event.offsetX,event.offsetY);
        if(pan){
          queued.move(event.offsetX-pan[0],event.offsetY-pan[1]);
          pan=[event.offsetX,event.offsetY];
        }
      });
      const release=()=>{const panning=Boolean(pan);if(panning)queued.flush();pan=null;
        if(session.release()&&!panning&&state?.chart===chart)commitDrag();};
      zr.on('mouseup',release);
      zr.on('globalout',release);
      if(typeof ResizeObserver!=='undefined'){
        const element=chart.getDom();
        let size=element.clientWidth+':'+element.clientHeight;
        chart.__maintenanceResizeObserver=new ResizeObserver(()=>{
          if(state?.chart!==chart)return;
          const element=chart.getDom();
          // A hidden graph is not a one-pixel viewport. Keep its last valid
          // bounds and label layout until it is visible again.
          if(!element.clientWidth||!element.clientHeight)return;
          const next=element.clientWidth+':'+element.clientHeight;
          if(next===size)return;size=next;
          capture();
          if(chart.getWidth()!==element.clientWidth||chart.getHeight()!==element.clientHeight)chart.resize({width:'auto',height:'auto'});
          const data=chart.getModel().getSeriesByIndex(0)?.option.data||[];
          if(data.length)chart.setOption({series:[bounds(data,chart.getWidth(),chart.getHeight())]});
          queueCull();
        });
        chart.__maintenanceResizeObserver.observe(chart.getDom());
      }
    }
    // Commit coordinates in session after layout; generation prevents stale work.
    const serial=generation;requestAnimationFrame(()=>{if(serial===generation)capture();});
    queueCull();
  }
  function selection(row){
    if(state?.locatedIds){state.locatedIds=null;queueCull();}
    const onCanvas=Boolean(state&&row.kind==='entity'&&state.graph.nodes.some(n=>n.id===row.id));
    if($('graph-stage')?.dataset.graphMode!=='full')window.GraphExplorer?.select(onCanvas?row:null);
    const actions=$('graph-detail')?.querySelector('.evidence-actions');
    if(!onCanvas||!actions)return;
    for(const [id,label] of [['graph-path-from','设为路径起点'],['graph-path-to','设为路径终点']]){
      actions.append(button(label,()=>{
        openTools();$(id).value=row.id;clearPath('已设置'+(id.endsWith('from')?'起点':'终点')+'，选择另一端后寻找路径。');
      }));
    }
  }
  function zoom(chart,factor,origin){
    flushWheel(chart);
    const current=Number(chart.getModel().getSeriesByIndex(0).get('zoom'))||1;
    if(!Number.isFinite(factor)||factor<=0)return current;
    const next=clampZoom(current*factor);
    if(next!==current)roam(chart,'zoom',{scale:next/current,
      originX:origin?.[0]??chart.getWidth()/2,originY:origin?.[1]??chart.getHeight()/2});
    return next;
  }
  function setLabels(show){
    if(!state)return;
    state.labelsEnabled=Boolean(show);
    const data=state.chart.getModel().getSeriesByIndex(0).option.data.map(node=>({...node,label:{...node.label,
      show:state.labelsEnabled&&state.candidates.has(node.id)?undefined:false}}));
    state.chart.setOption({series:[{data,label:{show:state.labelsEnabled},emphasis:{label:{show:state.labelsEnabled}},select:{label:{show:state.labelsEnabled}}}]});
    if(path||state.focus)highlight();
    queueCull();
  }
  function setEdgeLabels(show){
    if(!state)return;
    const {chart,graph}=state;
    chart.setOption({series:[{edgeLabel:{show:show&&graph.nodes.length<=20},emphasis:{edgeLabel:{show}},select:{edgeLabel:{show}}}]});
    if(show){queueCull();return;}
    // Drop cached emphasis text so hovering cannot revive labels while the setting is off.
    const edges=chart.getModel().getSeriesByIndex(0).getEdgeData();
    edges.each(i=>edges.getItemGraphicEl(i)?.removeTextContent());
  }
  function reveal(){
    if(!state)return;
    if(revealFrame)cancelAnimationFrame(revealFrame);
    const current=state,serial=generation;
    revealFrame=requestAnimationFrame(()=>{
      revealFrame=0;
      if(state!==current||serial!==generation)return;
      const chart=current.chart,element=chart.getDom(),width=element.clientWidth,height=element.clientHeight;
      if(!width||!height)return;
      // Numeric dimensions persist in ZRender and make later resize() calls
      // ignore the responsive DOM size. Reset both axes to automatic sizing.
      if(chart.getWidth()!==width||chart.getHeight()!==height)chart.resize({width:'auto',height:'auto'});
      if(current.hiddenLayout){
        const data=chart.getModel().getSeriesByIndex(0)?.option.data||[];
        if(data.length)chart.setOption({series:[{...bounds(data,width,height),center:null,zoom:1}]});
        current.hiddenLayout=false;
      }
      const show=$('graph-labels')?.checked??current.labelsEnabled;
      if(show!==current.labelsEnabled)setLabels(show);
      else queueCull();
    });
  }
  function setFocus(value){if(!state)return;state.focus=value;highlight();}
  function locate(id){
    if(!state)return false;
    flushWheel(state.chart);
    const series=state.chart.getModel().getSeriesByIndex(0),node=series.option.data.find(row=>row.id===id);
    if(!node)return false;const [x,y]=series.coordinateSystem.dataToPoint([node.x,node.y]);
    roam(state.chart,'pan',{dx:state.chart.getWidth()/2-x,dy:state.chart.getHeight()/2-y});queueCull();return true;
  }
  function focusRecord(row){
    if(!state)return false;
    flushWheel(state.chart);
    const chart=state.chart,series=chart.getModel().getSeriesByIndex(0);
    const records=row.kind==='relation'?state.graph.edges:state.graph.nodes;
    const index=records.findIndex(record=>record.id===row.id&&
      (row.version_id?record.version_id===row.version_id:row.version==null||record.version===row.version));
    if(index<0)return false;
    if(row.kind!=='relation'){
      state.locatedIds=[row.id];
      zoom(chart,Math.max(1,1/(Number(series.get('zoom'))||1)));
      if(!locate(row.id))return false;
      chart.dispatchAction({type:'select',seriesIndex:0,dataIndex:index});
      return true;
    }
    const edge=records[index],points=[edge.subject_id,edge.object_id].map(id=>series.option.data.find(node=>node.id===id));
    if(points.some(node=>!node))return false;
    state.locatedIds=[edge.subject_id,edge.object_id];
    const pixels=points.map(node=>series.coordinateSystem.dataToPoint([node.x,node.y]));
    const spanX=Math.abs(pixels[0][0]-pixels[1][0]),spanY=Math.abs(pixels[0][1]-pixels[1][1]);
    const factor=Math.min(2,Math.max(.05,Math.min(Math.max(1,chart.getWidth()-120)/Math.max(1,spanX),Math.max(1,chart.getHeight()-100)/Math.max(1,spanY))));
    roam(chart,'zoom',{scale:factor,originX:chart.getWidth()/2,originY:chart.getHeight()/2});
    const updated=chart.getModel().getSeriesByIndex(0),center=points.map(node=>updated.coordinateSystem.dataToPoint([node.x,node.y]));
    roam(chart,'pan',{dx:chart.getWidth()/2-(center[0][0]+center[1][0])/2,dy:chart.getHeight()/2-(center[0][1]+center[1][1])/2});
    chart.dispatchAction({type:'highlight',seriesIndex:0,dataType:'edge',dataIndex:index});queueCull();return true;
  }
  function clear(){window.GraphExplorer?.clear();generation++;clearWheel();if(revealFrame)cancelAnimationFrame(revealFrame);revealFrame=0;if(cullFrame)cancelAnimationFrame(cullFrame);cullFrame=0;if(cullTimer)clearTimeout(cullTimer);cullTimer=0;state?.chart.__maintenanceResetGesture?.();state=null;path=null;scopeStamp='';session.clear();if(host){host.open=false;syncTools();host.remove();host=null;}toggle?.remove();toggle=null;$('graph-relayout')?.remove();}
  window.GraphWorkbench={positions,viewport,bounds,mount,fit,zoom,setLabels,setEdgeLabels,setFocus,showExactPath,locate,focusRecord,reveal,selection,canClick:()=>session.canClick(),clear};
})();
