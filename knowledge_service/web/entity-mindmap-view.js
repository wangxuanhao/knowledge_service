/* Card-based tree presentation. Requests and scope ownership stay in EntityMindmap. */
(function(root,factory){
  const api=factory();if(typeof module==='object'&&module.exports)module.exports=api;else root.EntityMindmapView=api;
})(typeof window==='object'?window:globalThis,()=>{
  const edgeColor='#8aada7',pathColor='#bd742b';
  const escapeHtml=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const richText=value=>String(value??'').replace(/[{}|]/g,c=>({'{':'｛','}':'｝','|':'｜'}[c]));
  const units=char=>char.codePointAt(0)>255?2:1;
  function wrapName(value,limit=22,maxLines=2){
    const chars=Array.from(String(value||'未命名实体').replace(/\s+/g,' ').trim()),lines=[];
    let line='',width=0;
    for(let i=0;i<chars.length;i++){
      const char=chars[i],size=units(char);
      if(width+size>limit){
        if(lines.length===maxLines-1){
          while(width>limit-2){const last=Array.from(line).pop();line=line.slice(0,-last.length);width-=units(last);}
          lines.push(line.trimEnd()+'…');return lines.join('\n');
        }
        lines.push(line.trim());line='';width=0;
      }
      line+=char;width+=size;
    }
    lines.push(line.trim());
    if(lines.length===2){
      const widthOf=text=>Array.from(text).reduce((n,char)=>n+units(char),0);
      // Avoid leaving a closing book-title mark or a single CJK character alone.
      while(widthOf(lines[1])<8&&widthOf(lines[0])>widthOf(lines[1])+2){
        const last=Array.from(lines[0]).pop();lines[0]=lines[0].slice(0,-last.length);lines[1]=last+lines[1];
      }
    }
    return lines.join('\n');
  }
  function prepareTree(source){
    function copy(node,key,depth){
      const children=(node.children||[]).map((child,i)=>copy(child,key+'.'+i,depth+1));
      return {id:key,entityId:node.id,name:node.text||'未命名实体',type:node.type,
        predicate:node.predicate,direction:node.direction,children,collapsed:children.length>0&&depth>=2};
    }
    const tree=copy(source,'mindmap-root',0);
    const secondLevelLeaves=tree.children.reduce((n,node)=>n+Math.max(1,node.children.length),0);
    if(secondLevelLeaves>7)tree.children.forEach(node=>{node.collapsed=node.children.length>0;});
    return tree;
  }
  function layout(tree,canvasWidth,canvasHeight,vertical=false){
    let total=0,visible=0,depth=0;
    const leafParents=[];
    function visit(node,level,shown,parent=null){
      total++;
      if(shown){visible++;depth=Math.max(depth,level);if(node.collapsed||!node.children.length)leafParents.push(parent);}
      node.children.forEach(child=>visit(child,level+1,shown&&!node.collapsed,node.id));
    }
    visit(tree,0,true);
    // ECharts' tidy tree gives cousins twice the separation of siblings. Reserve
    // that same span, so a pair of siblings never gets squeezed by other branches.
    let span=leafParents[0]===leafParents.at(-1)?1:2;
    for(let i=1;i<leafParents.length;i++)span+=leafParents[i]===leafParents[i-1]?1:2;
    const compact=canvasWidth<=560;
    if(vertical){
      const step=Math.max(compact?100:144,Math.min(192,(canvasHeight-144)/Math.max(1,depth)));
      const width=span*(compact?126:244),height=Math.max(1,depth*step);
      return {width,height,left:(canvasWidth-width)/2,top:Math.max(72,(canvasHeight-height)/2),total,visible};
    }
    const margin=compact?67:132;
    const step=Math.max(compact?123:244,Math.min(288,(canvasWidth-2*margin)/Math.max(1,depth)));
    const width=Math.max(1,depth*step),height=Math.max(120,span*(compact?90:118));
    return {width,height,left:Math.max(margin,(canvasWidth-width)/2),top:(canvasHeight-height)/2,total,visible};
  }
  function cardSize(compact,isRoot){
    return compact?(isRoot?[106,80]:[98,76]):(isRoot?[228,106]:[208,102]);
  }
  function create({chart,host,summary,empty,buttons,zoomLabel,labelOf=value=>value||'实体',colorFor=()=> '#548e88',onInspect=()=>{},onHover=null}){
    let tree=null,truncated=false,vertical=false,styledZoom=1,roamFrame=null;
    let indexed=null,focusedId=null,viewFrame=null,autoFit=true,drag=null,suppressClick=false,hoverSerial=0;
    const Model=globalThis.EntityMindmapModel;
    const nodes=new Map(),listeners=new Set(),pathNodes=new Set(),pathEdges=new Set();
    const svgNS='http://www.w3.org/2000/svg',document=host.ownerDocument;
    const arrows=document.createElementNS(svgNS,'svg');
    arrows.classList.add('mindmap-edge-arrows');arrows.setAttribute('aria-hidden','true');host.append(arrows);
    function notify(type){listeners.forEach(listener=>listener({type}));}
    function changed(){
      if(!tree||viewFrame!==null)return;
      viewFrame=requestAnimationFrame(()=>{viewFrame=null;drawArrows();notify('view');});
    }
    function syncTools(){
      Object.values(buttons).forEach(button=>{button.disabled=!tree;});
      zoomLabel.textContent=tree?Math.round((chart.getOption().series?.[0]?.zoom||1)*100)+'%':'100%';
    }
    function styled(node,isRoot=false,scale=1){
      const compact=host.clientWidth<=560,dimensions=cardSize(compact,isRoot);
      const color=isRoot?'#15534f':colorFor(node.type),type=labelOf(node.type)||'实体',textWidth=(dimensions[0]-(compact?14:32))*scale;
      const relation=isRoot?'根实体':(node.predicate?labelOf(node.predicate):'关联实体');
      const branches=node.children.length?` · ${node.collapsed?'＋':'−'} ${node.children.length} 个分支`:'';
      const marked=node.id===focusedId||pathNodes.has(node.id),onPath=pathEdges.has(node.id);
      return {...node,children:node.children.map(child=>styled(child,false,scale)),
        symbol:'path://M12 0H196Q208 0 208 12V90Q208 102 196 102H12Q0 102 0 90V12Q0 0 12 0Z',symbolSize:dimensions,
        itemStyle:{color:isRoot?'#15534f':marked?'#fff4df':'#ffffff',borderColor:marked?'#bd742b':isRoot?'#15534f':color+'80',borderWidth:marked?2.5*scale:isRoot?0:1.2*scale,
          shadowColor:'rgba(21,66,66,.08)',shadowBlur:10*scale,shadowOffsetY:3*scale},
        lineStyle:{color:onPath?pathColor:edgeColor,width:(onPath?2.8:1.6)*scale,opacity:(pathEdges.size&&!onPath)? .4:1},
        label:{position:'inside',align:'center',verticalAlign:'middle',width:textWidth,
          formatter:`{relation|${richText(wrapName(relation,compact?14:27,1))}}\n{name|${richText(wrapName(node.name,compact?12:isRoot?26:22))}}\n{meta|${richText(wrapName(type+branches,compact?16:29,1))}}`,
          rich:{relation:{align:'left',width:textWidth,fontSize:11*scale,fontWeight:600,color:isRoot?'#cce3df':color,lineHeight:(compact?15:20)*scale},
            name:{align:'left',width:textWidth,fontSize:(compact?14:15)*scale,fontWeight:600,color:isRoot?'#ffffff':'#173f3d',lineHeight:(compact?18:22)*scale},
            meta:{align:'left',width:textWidth,fontSize:11*scale,color:isRoot?'#cce3df':'#536e68',lineHeight:(compact?15:20)*scale}}},
        emphasis:{itemStyle:{borderColor:isRoot?'#15534f':color,borderWidth:2*scale,shadowBlur:14*scale}}};
    }
    function syncView(){
      if(!tree)return;
      const {zoom=1,center}=chart.getOption().series[0];
      if(zoom===styledZoom)return;
      styledZoom=zoom;
      // ECharts keeps tree labels in screen pixels; scale all card typography
      // with the same camera zoom as the symbols, spacing and relationship lines.
      chart.setOption({series:[{id:'entity-mindmap-tree',zoom,center,data:[styled(tree,true,zoom)],
        lineStyle:{width:1.6*zoom},emphasis:{lineStyle:{width:2*zoom}}}]});
      syncTools();
    }
    function draw(keepView=false,animate=true,topologyChanged=false){
      if(!tree||!host.clientWidth||!host.clientHeight)return;
      const prior=keepView?chart.getOption().series?.[0]:null;
      const zoom=prior?.zoom||1;styledZoom=zoom;
      // Rebuild both ends of removed edges when collapsing several levels at once.
      if(topologyChanged)chart.clear();
      chart.resize();
      const geometry=layout(tree,host.clientWidth,host.clientHeight,vertical);
      chart.setOption({animation:animate,animationDuration:220,animationDurationUpdate:220,animationEasingUpdate:'cubicOut',
        aria:{enabled:true},tooltip:{trigger:'item',confine:true,borderColor:'#d3e3e0',padding:14,
          textStyle:{fontFamily:'"Microsoft YaHei",sans-serif',fontSize:12,color:'#234e49'},
          formatter:({data},ticket,callback)=>{
            let relation=data.predicate?labelOf(data.predicate):'';
            const parent=nodes.get(indexed.parents.get(data.id));
            if(parent&&data.direction==='incoming')relation=`${data.name} —${relation}→ ${parent.name}`;
            if(parent&&data.direction==='outgoing')relation=`${parent.name} —${relation}→ ${data.name}`;
            const html=`<div style="max-width:280px;white-space:normal;overflow-wrap:anywhere"><b>${escapeHtml(data.name)}</b><br>${escapeHtml(labelOf(data.type)||'实体')}${relation?'<br>'+escapeHtml(relation):''}${data.children.length?'<br>点击'+(data.collapsed?'展开':'收起')+' '+data.children.length+' 个分支':'<br>点击查看属性'}</div>`;
            if(onHover&&typeof callback==='function'){
              const epoch=++hoverSerial,owner=tree;
              Promise.resolve(onHover({id:data.entityId,text:data.name,type:data.type})).then(summary=>{if(epoch===hoverSerial&&owner===tree)callback(ticket,html+(summary||''));}).catch(()=>{});
            }
            return html;
          }},
        series:[{id:'entity-mindmap-tree',type:'tree',layout:'orthogonal',orient:vertical?'TB':'LR',data:[styled(tree,true,zoom)],
          left:geometry.left,top:geometry.top,width:geometry.width,height:geometry.height,
          right:null,bottom:null,roam:false,nodeScaleRatio:1,scaleLimit:{min:.01,max:2},zoom,center:prior?.center||null,
          expandAndCollapse:false,initialTreeDepth:-1,edgeShape:'curve',
          lineStyle:{color:edgeColor,width:1.6*zoom,curveness:.45},
          emphasis:{focus:'none',scale:false,lineStyle:{color:'#428e84',width:2*zoom}},
        }]},{notMerge:true});
      summary.textContent=`已显示 ${geometry.visible} / ${geometry.total} 个节点${truncated?' · 部分结果，请缩小深度继续探索':''}`;
      empty.hidden=true;syncTools();
      changed();
    }
    function onClick(event){
      if(suppressClick)return;
      const node=nodes.get(event.data?.id);if(!node)return;
      onInspect({id:node.entityId,text:node.name,type:node.type});
      if(!node.children.length)return;
      node.collapsed=!node.collapsed;draw(true,!autoFit,true);if(autoFit)fit();
    }
    function onRoam(){
      syncTools();
      changed();
      if(!tree||roamFrame!==null||chart.getOption().series[0].zoom===styledZoom)return;
      // Let the native wheel handler finish its transform before re-rendering.
      roamFrame=requestAnimationFrame(()=>{roamFrame=null;syncView();});
    }
    chart.on('click',onClick);chart.on('treeroam',onRoam);chart.on('rendered',changed);
    const observer=typeof ResizeObserver==='function'?new ResizeObserver(()=>{draw(true,false);if(autoFit)fit();}):null;
    observer?.observe(host);
    // Native tree roaming only starts within ECharts' series rectangle. Own the
    // camera gestures on the host so blank margins work too, including a drag
    // that leaves the canvas. Keep ECharts click/tooltip handling for cards.
    const input=new AbortController(),signal=input.signal,touches=new Map();
    let pinch=null;
    function touchFrame(){
      const [a,b]=[...touches.values()];
      return {x:(a.x+b.x)/2,y:(a.y+b.y)/2,distance:Math.max(1,Math.hypot(a.x-b.x,a.y-b.y))};
    }
    function endDrag(event){
      const touch=touches.get(event.pointerId);
      if(touch){
        touches.delete(event.pointerId);pinch=null;
        suppressClick=!!(suppressClick||drag?.moved);drag=null;host.classList.remove('is-panning');
        const remaining=touches.values().next().value;
        if(remaining)drag={...remaining,startX:remaining.x,startY:remaining.y,moved:true};
        if(touch.capture.hasPointerCapture(event.pointerId))touch.capture.releasePointerCapture(event.pointerId);
        return;
      }
      if(!drag||event.pointerId!==drag.id)return;
      const capture=drag.capture;suppressClick=drag.moved;drag=null;host.classList.remove('is-panning');
      if(capture.hasPointerCapture(event.pointerId))capture.releasePointerCapture(event.pointerId);
    }
    host.addEventListener('pointerdown',event=>{
      if(!tree||event.button!==0)return;
      const capture=event.target;
      if(event.pointerType==='touch'){
        if(touches.size>=2)return;
        touches.set(event.pointerId,{id:event.pointerId,capture,x:event.clientX,y:event.clientY});
        capture.setPointerCapture(event.pointerId);
        if(touches.size>1){pinch=touchFrame();drag=null;suppressClick=true;autoFit=false;host.classList.remove('is-panning');return;}
      }else if(event.isPrimary===false)return;
      suppressClick=false;drag={id:event.pointerId,capture,x:event.clientX,y:event.clientY,startX:event.clientX,startY:event.clientY,moved:false};
      capture.setPointerCapture(event.pointerId);
    },{signal});
    host.addEventListener('pointermove',event=>{
      const touch=touches.get(event.pointerId);
      if(touch){
        touch.x=event.clientX;touch.y=event.clientY;
        if(touches.size>1){
          const next=touchFrame(),box=host.getBoundingClientRect();
          chart.dispatchAction({type:'treeRoam',seriesIndex:0,zoom:next.distance/pinch.distance,
            originX:pinch.x-box.left,originY:pinch.y-box.top});
          syncView();pan(next.x-pinch.x,next.y-pinch.y);pinch=next;return;
        }
      }
      if(!drag||event.pointerId!==drag.id)return;
      if(!drag.moved&&Math.hypot(event.clientX-drag.startX,event.clientY-drag.startY)<4)return;
      drag.moved=true;suppressClick=true;autoFit=false;host.classList.add('is-panning');
      pan(event.clientX-drag.x,event.clientY-drag.y);
      drag.x=event.clientX;drag.y=event.clientY;
    },{signal});
    for(const event of ['pointerup','pointercancel','lostpointercapture'])host.addEventListener(event,endDrag,{signal});
    host.addEventListener('wheel',event=>{
      if(!tree)return;event.preventDefault();autoFit=false;
      const box=host.getBoundingClientRect(),unit=event.deltaMode===1?16:event.deltaMode===2?host.clientHeight:1;
      chart.dispatchAction({type:'treeRoam',seriesIndex:0,zoom:Math.exp(-event.deltaY*unit*.0015),
        originX:event.clientX-box.left,originY:event.clientY-box.top});
      syncView();
    },{signal,passive:false});
    function geometry(){
      const result={nodes:[],width:host.clientWidth,height:host.clientHeight};
      if(!tree)return result;
      const series=chart.getModel().getSeriesByIndex(0),data=series.getData(),zoom=Number(series.get('zoom'))||1;
      data.each(index=>{
        const raw=data.getRawDataItem(index),element=data.getItemGraphicEl(index);
        if(!nodes.has(raw?.id)||!element)return;
        const point=element.transformCoordToGlobal(0,0);
        if(!point.every(Number.isFinite))return;
        const [width,height]=cardSize(host.clientWidth<=560,raw.id===tree.id);
        result.nodes.push({id:raw.id,name:raw.name,x:point[0],y:point[1],width:width*zoom,height:height*zoom});
      });
      return result;
    }
    function drawArrows(){
      const series=chart.getModel()?.getSeriesByIndex(0);
      if(!series)return;
      const data=series.getData(),zoom=Number(series.get('zoom'))||1;
      const axis=vertical?1:0,compact=host.clientWidth<=560;
      const fragment=document.createDocumentFragment();
      data.each(index=>{
        const node=nodes.get(data.getRawDataItem(index)?.id);
        if(node?.direction!=='incoming'&&node?.direction!=='outgoing')return;
        // Use the rendered curve so arrows follow ECharts' zoom, pan and transitions.
        const edge=data.getItemGraphicEl(index)?.__edge;
        if(!edge?.pointAt)return;
        const incoming=node.direction==='incoming';
        const point=t=>edge.transformCoordToGlobal(...edge.pointAt(incoming?1-t:t));
        const start=point(0),end=point(1);
        const parentIsRoot=indexed.parents.get(node.id)===tree.id;
        const [parentWidth,parentHeight]=cardSize(compact,parentIsRoot),[childWidth,childHeight]=cardSize(compact,false);
        const span=vertical?parentHeight+childHeight:parentWidth+childWidth;
        const gap=Math.abs(end[axis]-start[axis])-span*zoom/2;
        if(gap<=0)return;
        const pad=Math.min(2,gap*.15);
        const halfWidth=(incoming?parentWidth:childWidth)*zoom/2+pad;
        const halfHeight=(incoming?parentHeight:childHeight)*zoom/2+pad;
        let outside=0,inside=1;
        for(let i=0;i<12;i++){
          const t=(outside+inside)/2,[x,y]=point(t);
          if(Math.abs(x-end[0])>halfWidth||Math.abs(y-end[1])>halfHeight)outside=t;else inside=t;
        }
        const [x,y]=point(outside),[nextX,nextY]=point(Math.min(1,outside+.01));
        const angle=Math.atan2(nextY-y,nextX-x)*180/Math.PI;
        const scale=Math.min(1.25,Math.max(.65,Math.sqrt(zoom)),gap/9);
        const arrow=document.createElementNS(svgNS,'polygon');
        arrow.setAttribute('points','0,0 -7,-2.8 -5.25,0 -7,2.8');
        arrow.setAttribute('transform',`translate(${x} ${y}) rotate(${angle}) scale(${scale})`);
        const onPath=pathEdges.has(node.id);
        arrow.setAttribute('fill',onPath?pathColor:edgeColor);
        if(pathEdges.size&&!onPath)arrow.setAttribute('opacity','.4');
        fragment.append(arrow);
      });
      arrows.replaceChildren(fragment);
    }
    function pan(dx,dy){
      if(!tree||!Number.isFinite(dx)||!Number.isFinite(dy))return;
      chart.dispatchAction({type:'treeRoam',seriesIndex:0,dx,dy});
      const {center}=chart.getOption().series[0];
      chart.setOption({series:[{id:'entity-mindmap-tree',center}]});changed();
    }
    function frame(ids,fit=false){
      let visible=geometry().nodes.filter(node=>ids.includes(node.id));if(!visible.length)return;
      if(fit){
        const left=Math.min(...visible.map(n=>n.x-n.width/2)),right=Math.max(...visible.map(n=>n.x+n.width/2));
        const top=Math.min(...visible.map(n=>n.y-n.height/2)),bottom=Math.max(...visible.map(n=>n.y+n.height/2));
        const current=chart.getOption().series[0].zoom||1;
        const zoom=Math.min(1,Math.max(.01,current*Math.min((host.clientWidth-64)/Math.max(1,right-left),(host.clientHeight-64)/Math.max(1,bottom-top))));
        chart.dispatchAction({type:'treeRoam',seriesIndex:0,zoom:zoom/current,originX:host.clientWidth/2,originY:host.clientHeight/2});
        syncView();visible=geometry().nodes.filter(node=>ids.includes(node.id));
      }
      pan(host.clientWidth/2-(Math.min(...visible.map(n=>n.x-n.width/2))+Math.max(...visible.map(n=>n.x+n.width/2)))/2,
        host.clientHeight/2-(Math.min(...visible.map(n=>n.y-n.height/2))+Math.max(...visible.map(n=>n.y+n.height/2)))/2);
    }
    function fit(){if(tree&&host.clientWidth&&host.clientHeight)frame([...nodes.keys()],true);}
    function reveal(id){Model.reveal(indexed,id).forEach(parent=>{nodes.get(parent).collapsed=false;});}
    const view={
      render(result){
        tree=prepareTree(result.tree);truncated=!!result.truncated;nodes.clear();
        indexed=Model.indexTree(tree);indexed.nodes.forEach((node,id)=>nodes.set(id,node));
        focusedId=null;pathNodes.clear();pathEdges.clear();autoFit=true;draw(false,false);fit();notify('render');
      },
      zoom(factor){
        if(!tree)return;
        autoFit=false;
        chart.dispatchAction({type:'treeRoam',seriesIndex:0,zoom:factor,originX:host.clientWidth/2,originY:host.clientHeight/2});
        syncView();
      },
      reset(){autoFit=false;draw(false,false);},
      fit(){autoFit=true;draw(true,false);fit();},
      setAllExpanded(expanded){
        if(!tree?.children.length)return;
        nodes.forEach(node=>{node.collapsed=!expanded&&node.children.length>0;});
        autoFit=true;draw(false,false,true);fit();
      },
      expandLayer(){
        let layer=tree?[tree]:[];
        while(layer.length){
          const folded=layer.filter(node=>node.collapsed);
          if(folded.length){
            folded.forEach(node=>{
              node.collapsed=false;
              node.children.forEach(child=>{child.collapsed=child.children.length>0;});
            });
            autoFit=true;draw(false,false,true);fit();return;
          }
          layer=layer.flatMap(node=>node.children);
        }
      },
      isVertical(){return vertical;},
      toggleOrientation(){
        if(!tree)return;
        vertical=!vertical;autoFit=true;draw(false,false,true);fit();
      },
      getTree(){return tree;},
      snapshot(){return tree?{tree:JSON.parse(JSON.stringify(tree)),truncated}:null;},
      geometry,pan(dx,dy){autoFit=false;pan(dx,dy);},
      subscribe(listener){listeners.add(listener);return ()=>listeners.delete(listener);},
      focus(id){
        if(!nodes.has(id))return false;
        autoFit=false;
        focusedId=id;reveal(id);draw(true,false);frame([id]);return true;
      },
      trace(fromId,toId){
        autoFit=false;
        const path=tree?Model.pathBetween(indexed,fromId,toId):null;
        pathNodes.clear();pathEdges.clear();focusedId=null;
        if(!path){if(tree)draw(true,false);return null;}
        path.nodeIds.forEach(id=>{pathNodes.add(id);reveal(id);});path.edgeIds.forEach(id=>pathEdges.add(id));
        draw(true,false);frame(path.nodeIds,true);return path;
      },
      clearTrace(){pathNodes.clear();pathEdges.clear();if(tree)draw(true,false);},
      clear(){
        for(const pointerId of [...touches.keys()])endDrag({pointerId});
        if(drag)endDrag({pointerId:drag.id});
        tree=null;indexed=null;focusedId=null;nodes.clear();pathNodes.clear();pathEdges.clear();
        if(roamFrame!==null){cancelAnimationFrame(roamFrame);roamFrame=null;}
        if(viewFrame!==null){cancelAnimationFrame(viewFrame);viewFrame=null;}
        chart.clear();arrows.replaceChildren();summary.textContent='选择根实体，开始探索关系';empty.hidden=false;syncTools();notify('clear');
      },
      destroy(){
        for(const pointerId of [...touches.keys()])endDrag({pointerId});
        if(drag)endDrag({pointerId:drag.id});input.abort();
        observer?.disconnect();arrows.remove();chart.off('click',onClick);chart.off('treeroam',onRoam);chart.off('rendered',changed);
        if(roamFrame!==null)cancelAnimationFrame(roamFrame);if(viewFrame!==null)cancelAnimationFrame(viewFrame);listeners.clear();
      },
    };
    return view;
  }
  return {prepareTree,layout,wrapName,escapeHtml,create};
});
