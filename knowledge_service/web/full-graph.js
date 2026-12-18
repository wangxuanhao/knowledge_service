/* Full entity graph: compact buffers, bounded labels and shared record details. */
(function(root){
  'use strict';
  const tokens=root.GraphAppearance?.tokens||{background:'#ffffff',edge:'#496984',text:'#4e646c',outline:'#ffffff',selected:'#1689e9',nodeOpacity:1,nodeOutlineWidth:1.2,edgeOpacity:.82,edgeWidth:1.8,edgeCurveness:.1,edgeArrowSize:[7,10],selectedEdgeWidth:3};
  const rgb=hex=>new Uint8Array([1,3,5].map(i=>parseInt(hex.slice(i,i+2),16)));
  const fallbackColors=new Map();
  // CSS pixels, independent of backing-store resolution and camera zoom.
  const nodeHitRadius=12,edgeHitRadius=10;
  const curveEdgeLimit=4000,maxCurveControlOffset=40;
  const denseNodeThreshold=4000,recentFilterLimit=2;
  function includeNodeInBounds(bounds,x,y){
    bounds.minX=Math.min(bounds.minX,x);bounds.maxX=Math.max(bounds.maxX,x);
    bounds.minY=Math.min(bounds.minY,y);bounds.maxY=Math.max(bounds.maxY,y);
  }
  const strokeCorners=[[0,-1],[1,-1],[0,1],[0,1],[1,-1],[1,1]];
  function writeStroke(vertices,offset,ax,ay,bx,by){
    for(const [along,side] of strokeCorners){
      vertices[offset++]=ax;vertices[offset++]=ay;
      vertices[offset++]=bx;vertices[offset++]=by;
      vertices[offset++]=along;vertices[offset++]=side;
    }
  }
  function curveControlPoint(ax,ay,bx,by){
    const dx=bx-ax,dy=by-ay,bend=Math.min(tokens.edgeCurveness,maxCurveControlOffset/Math.hypot(dx,dy));
    return [(ax+bx)/2+dy*bend,(ay+by)/2-dx*bend];
  }
  function traceArrow(ctx,ax,ay,bx,by,cx,cy,objectRadius,width,height){
    const [breadth,depth]=tokens.edgeArrowSize,gap=objectRadius+1.5;
    if(bx<-gap||bx>width+gap||by<-gap||by>height+gap||Math.hypot(bx-ax,by-ay)<gap+depth+5)return false;
    const point=t=>{const s=1-t;return [s*s*ax+2*s*t*cx+t*t*bx,s*s*ay+2*s*t*cy+t*t*by];};
    let outside=0,inside=1;
    for(let i=0;i<10;i++){
      const t=(outside+inside)/2,[x,y]=point(t);
      if((x-bx)**2+(y-by)**2>gap*gap)outside=t;else inside=t;
    }
    const t=outside,s=1-t,[x,y]=point(t);
    if(x<0||x>width||y<0||y>height)return false;
    const tx=s*(cx-ax)+t*(bx-cx),ty=s*(cy-ay)+t*(by-cy),length=Math.hypot(tx,ty);
    const dx=tx/length,dy=ty/length,wing=breadth*2/3;
    ctx.moveTo(x,y);
    ctx.lineTo(x-depth*dx-wing*dy,y-depth*dy+wing*dx);
    ctx.lineTo(x-depth*.75*dx,y-depth*.75*dy);
    ctx.lineTo(x-depth*dx+wing*dy,y-depth*dy-wing*dx);
    ctx.closePath();return true;
  }
  function curveFitsAxis(start,control,end,limit){
    const t=(start-control)/(start-2*control+end);
    if(!(t>0&&t<1))return true;
    const extremum=(1-t)**2*start+2*(1-t)*t*control+t*t*end;
    return extremum>=2&&extremum<=limit-2;
  }
  function curveDistanceSquared(x,y,dx,dy,length,maxOffset){
    const along=(x*dx+y*dy)/length,normal=(y*dx-x*dy)/length;
    const bend=Math.min(tokens.edgeCurveness,maxOffset/Math.sqrt(length));
    let t=Math.max(0,Math.min(1,along));
    // Refine the projection onto the quadratic in its tangent/normal frame.
    for(let i=0;i<2;i++){
      const slope=2*bend*(1-2*t),error=2*bend*t*(1-t)-normal;
      t=Math.max(0,Math.min(1,t-(t-along+error*slope)/(1+slope*slope-4*bend*error)));
    }
    return length*((along-t)**2+(normal-2*bend*t*(1-t))**2);
  }
  const smallNodeSize=(size,scale)=>Math.max(12,Math.min(28,size*Math.sqrt(scale)));
  const nodeRGB=record=>{
    if(root.GraphAppearance)return root.GraphAppearance.rgbFor(record);
    const color=root.GraphPalette?.colorFor(record.type||'')||'#0e7c7b';
    if(!fallbackColors.has(color))fallbackColors.set(color,rgb(color));
    return fallbackColors.get(color);
  };
  function canvasPaint(colors){
    const vectors={};
    for(const name of ['background','edge','outline','selected']){
      vectors[name]=Array.from(rgb(colors[name]),value=>value/255);
    }
    return {...colors,vectors};
  }
  function drawName(ctx,text,x,y,paint){
    ctx.strokeStyle=paint.background;ctx.lineWidth=3;ctx.lineJoin='round';
    ctx.strokeText?.(text,x,y);
    ctx.fillText(text,x,y);
  }
  const lightPaint=canvasPaint({...tokens,selectedText:'#233c46',smallSelectedText:'#18181b',minimumEdgeOpacity:.035});
  const darkPaint=canvasPaint({
    background:'#101d27',edge:'#95bdd5',outline:'#243a47',selected:'#72e6d0',
    text:'#b6cbd4',selectedText:'#f0fafb',smallSelectedText:'#f0fafb',
    edgeOpacity:.74,minimumEdgeOpacity:.03
  });
  const goldenAngle=Math.PI*(3-Math.sqrt(5));
  function hashFraction(value){
    let n=2166136261;
    for(let i=0;i<value.length;i++)n=Math.imul(n^value.charCodeAt(i),16777619);
    n=Math.imul(n^(n>>>16),0x7feb352d);
    n=Math.imul(n^(n>>>15),0x846ca68b);
    return ((n^(n>>>16))>>>0)/0x100000000;
  }
  function point(id){
    const key=String(id),angle=2*Math.PI*hashFraction(key);
    // Squared radius is uniform, so the density follows the area of the disc.
    const radius=.95*Math.sqrt(hashFraction(key+'@radius'));
    return [Math.cos(angle)*radius,Math.sin(angle)*radius];
  }
  function orientToViewport(indices,x,y,width,height){
    let bestScale=0,bestCos=1,bestSin=0;
    // Test orientations before fitting so a long chain uses the canvas's long side.
    for(let step=0;step<12;step++){
      const angle=step*Math.PI/12,cos=Math.cos(angle),sin=Math.sin(angle);
      let left=Infinity,right=-Infinity,top=Infinity,bottom=-Infinity;
      for(const i of indices){
        const px=x[i]*cos-y[i]*sin,py=x[i]*sin+y[i]*cos;
        left=Math.min(left,px);right=Math.max(right,px);top=Math.min(top,py);bottom=Math.max(bottom,py);
      }
      const scale=Math.min(width/Math.max(1,right-left),height/Math.max(1,bottom-top));
      if(scale>bestScale*1.01){bestScale=scale;bestCos=cos;bestSin=sin;}
    }
    for(const i of indices){
      const px=x[i]*bestCos-y[i]*bestSin;
      y[i]=x[i]*bestSin+y[i]*bestCos;x[i]=px;
    }
  }
  // A bounded display layout is only used after the manifest certifies a small
  // session. Canonical/worker positions remain untouched for paging and export.
  function relationshipPositions(dataset,width,height,circular=false){
    const count=dataset.nodeCount,degrees=new Uint32Array(count),links=[];
    for(const edge of [...dataset.edges].sort((a,b)=>String(a.id).localeCompare(String(b.id)))){const a=dataset.nodeIndex.get(edge.subject_id),b=dataset.nodeIndex.get(edge.object_id);if(Number.isInteger(a)&&Number.isInteger(b)&&a!==b){degrees[a]++;degrees[b]++;links.push([a,b]);}}
    const connected=[],isolated=[];for(let i=0;i<count;i++)(degrees[i]?connected:isolated).push(i);
    connected.sort((a,b)=>degrees[b]-degrees[a]||String(dataset.records[a].id).localeCompare(String(dataset.records[b].id)));
    isolated.sort((a,b)=>String(dataset.records[a].id).localeCompare(String(dataset.records[b].id)));
    const availableWidth=Math.max(120,width-100),availableHeight=Math.max(100,height-72);
    const isolateWidth=!circular&&isolated.length&&connected.length?Math.min(availableWidth*.3,Math.max(120,Math.ceil(isolated.length/Math.max(1,Math.floor(availableHeight/42)))*106)):0;
    const graphWidth=circular?Math.min(availableWidth,availableHeight):availableWidth-isolateWidth-(isolateWidth?36:0);
    const graphHeight=circular?graphWidth:availableHeight;
    const x=new Float32Array(count),y=new Float32Array(count),dx=new Float32Array(count),dy=new Float32Array(count);
    const ideal=Math.sqrt(Math.max(10000,graphWidth*graphHeight)/Math.max(1,connected.length))*.7;
    connected.forEach((index,order)=>{const angle=order*goldenAngle,radius=ideal*Math.sqrt(order+1);x[index]=Math.cos(angle)*radius;y[index]=Math.sin(angle)*radius;});
    // Fixed iterations and deterministic seeds make append/reload reproducible;
    // the 200-entity manifest gate keeps pairwise work off the progressive path.
    for(let step=0;step<180&&connected.length>1;step++){
      dx.fill(0);dy.fill(0);
      for(let a=0;a<connected.length;a++)for(let b=a+1;b<connected.length;b++){
        const i=connected[a],j=connected[b],vx=x[i]-x[j],vy=y[i]-y[j],distance=Math.max(1,Math.hypot(vx,vy)),force=ideal*ideal/distance;
        const fx=vx/distance*force,fy=vy/distance*force;dx[i]+=fx;dy[i]+=fy;dx[j]-=fx;dy[j]-=fy;
      }
      for(const [a,b] of links){const vx=x[a]-x[b],vy=y[a]-y[b],distance=Math.max(1,Math.hypot(vx,vy)),force=distance*distance/ideal;const fx=vx/distance*force,fy=vy/distance*force;dx[a]-=fx;dy[a]-=fy;dx[b]+=fx;dy[b]+=fy;}
      const temperature=12*(1-step/180)+.25;
      for(const i of connected){dx[i]-=x[i]*.05;dy[i]-=y[i]*.05;const distance=Math.max(1,Math.hypot(dx[i],dy[i])),move=Math.min(distance,temperature);x[i]+=dx[i]/distance*move;y[i]+=dy[i]/distance*move;}
    }
    if(connected.length){
      if(!circular&&connected.length>1)orientToViewport(connected,x,y,graphWidth,graphHeight);
      let minX=Infinity,maxX=-Infinity,minY=Infinity,maxY=-Infinity;for(const i of connected){minX=Math.min(minX,x[i]);maxX=Math.max(maxX,x[i]);minY=Math.min(minY,y[i]);maxY=Math.max(maxY,y[i]);}
      const scale=Math.min(graphWidth/Math.max(1,maxX-minX),graphHeight/Math.max(1,maxY-minY));
      for(const i of connected){x[i]=50+graphWidth/2+(x[i]-(minX+maxX)/2)*scale;y[i]=36+graphHeight/2+(y[i]-(minY+maxY)/2)*scale;}
      // Final screen-space separation protects the readable node diameter when
      // high-degree stars compress nearby leaves during fitting.
      const spacing=circular?36:30;
      for(let step=0;step<32;step++)for(let a=0;a<connected.length;a++)for(let b=a+1;b<connected.length;b++){
        const i=connected[a],j=connected[b],vx=x[j]-x[i],vy=y[j]-y[i],distance=Math.max(.01,Math.hypot(vx,vy));if(distance>=spacing)continue;
        const move=(spacing-distance)/2,fx=vx/distance*move,fy=vy/distance*move;x[i]=Math.max(50,Math.min(50+graphWidth,x[i]-fx));y[i]=Math.max(36,Math.min(36+graphHeight,y[i]-fy));x[j]=Math.max(50,Math.min(50+graphWidth,x[j]+fx));y[j]=Math.max(36,Math.min(36+graphHeight,y[j]+fy));
      }
    }
    const positions=new Float32Array(count*2),unit=Math.min(width,height)/2;
    if(circular){
      const radius=Math.max(0,1-36/Math.max(1,unit));
      // Give the connected core room in proportion to its share of the nodes.
      const core=isolated.length?radius*Math.min(.82,Math.sqrt(connected.length/count)):radius;
      const cx=50+graphWidth/2,cy=36+graphHeight/2;
      const extent=Math.max(1,...connected.map(i=>Math.hypot(x[i]-cx,y[i]-cy)));
      for(const i of connected){positions[i*2]=(x[i]-cx)*core/extent;positions[i*2+1]=(cy-y[i])*core/extent;}
      const inner=connected.length?Math.min(radius,core+24/Math.max(1,unit)):0;
      isolated.forEach((i,order)=>{
        const angle=order*goldenAngle,fraction=count===1?0:(order+.5)/isolated.length;
        const distance=Math.sqrt(inner**2+(radius**2-inner**2)*fraction);
        positions[i*2]=Math.cos(angle)*distance;positions[i*2+1]=Math.sin(angle)*distance;
      });
      return positions;
    }
    const gridLeft=connected.length?width-50-isolateWidth:50,gridWidth=connected.length?isolateWidth:availableWidth,columns=Math.max(1,Math.ceil(Math.sqrt(isolated.length*gridWidth/availableHeight))),rows=Math.ceil(isolated.length/columns);
    isolated.forEach((i,order)=>{x[i]=gridLeft+gridWidth*(order%columns+.5)/columns;y[i]=36+availableHeight*(Math.floor(order/columns)+.5)/Math.max(1,rows);});
    for(let i=0;i<count;i++){positions[i*2]=(x[i]-width/2)/unit;positions[i*2+1]=(height/2-y[i])/unit;}
    return positions;
  }
  class GraphDataset{
    constructor({indexTypes=true}={}){this.records=[];this.edges=[];this.nodeIndex=new Map();this.edgeIndex=new Set();this.positions=new Float32Array(0);this.types=new Map();this.nodeTypes=[];this.indexTypes=indexTypes;}
    get nodeCount(){return this.records.length;}
    get edgeCount(){return this.edges.length;}
    getNeighborIndex(){
      if(!this._neighborIndex){const NeighborIndex=root.GraphExploration?.NeighborIndex;if(!NeighborIndex)throw new Error('GraphExploration 邻居探索模型尚未加载');this._neighborIndex=new NeighborIndex(this);}
      return this._neighborIndex;
    }
    getNeighborIndexAsync({yieldControl=()=>new Promise(resolve=>setTimeout(resolve,0))}={}){
      if(this._neighborIndex)return Promise.resolve(this._neighborIndex);
      if(this._neighborIndexPreparation)return this._neighborIndexPreparation;
      const NeighborIndex=root.GraphExploration?.NeighborIndex;
      if(!NeighborIndex)return Promise.reject(new Error('GraphExploration 邻居探索模型尚未加载'));
      const index=new NeighborIndex(this,{defer:true});
      // Keep the pending index separate from append hooks until it is complete.
      // Starting in a microtask also lets concurrent callers share this promise.
      this._neighborIndexPreparation=Promise.resolve().then(async()=>{
        while(!index.complete){index.sync({maxNodes:4000,maxEdges:4000});if(!index.complete)await yieldControl();}
        this._neighborIndex=this._neighborIndex||index;return this._neighborIndex;
      }).finally(()=>{this._neighborIndexPreparation=null;});
      return this._neighborIndexPreparation;
    }
    addNodes(rows,positions){
      const additions=[];
      rows.forEach((row,i)=>{if(this.nodeIndex.has(row.id)){const old=this.records[this.nodeIndex.get(row.id)];if(old.version_id!==row.version_id)throw new Error('同一会话收到不一致的实体版本');return;}this.nodeIndex.set(row.id,this.records.length);this.records.push(row);const xy=positions?[positions[i*2],positions[i*2+1]]:point(row.id);additions.push(...xy);
        if(this.indexTypes){const type=String(row.type||'');if(!this.types.has(type))this.types.set(type,{nodes:[],edges:[]});const group=this.types.get(type);group.nodes.push(this.records.length-1);this.nodeTypes.push(group);}
      });
      if(additions.length){const next=new Float32Array(this.positions.length+additions.length);next.set(this.positions);next.set(additions,this.positions.length);this.positions=next;}
      this._neighborIndex?.sync();
    }
    addEdges(rows){for(const row of rows){if(this.edgeIndex.has(row.id))continue;const a=this.nodeIndex.get(row.subject_id),b=this.nodeIndex.get(row.object_id);if(a===undefined||b===undefined)throw new Error('关系端点不在同一图谱清单中');this.edgeIndex.add(row.id);this.edges.push(row);
      if(this.indexTypes){const group=this.nodeTypes[a];if(group===this.nodeTypes[b])group.edges.push(this.edges.length-1);}
    }this._neighborIndex?.sync();}
    edgePositions(positions=this.positions,first=0){
      const result=new Float32Array((this.edgeCount-first)*4);
      for(let i=first,offset=0;i<this.edgeCount;i++,offset+=4){
        const edge=this.edges[i],a=this.nodeIndex.get(edge.subject_id)*2,b=this.nodeIndex.get(edge.object_id)*2;
        result[offset]=positions[a];result[offset+1]=positions[a+1];result[offset+2]=positions[b];result[offset+3]=positions[b+1];
      }
      return result;
    }
  }
  // Each projection catches up from its own offsets when it is displayed.
  // The full session dataset remains authoritative for paging and counts.
  class TypeProjection{
    constructor(source,type,predicate=null){this.source=source;this.type=type;this.predicate=predicate;this.dataset=new GraphDataset({indexTypes:false});this.nodes=0;this.edges=0;}
    sync(){
      const source=this.source,group=this.type==null?null:source.types.get(this.type);
      if(this.type==null){
        if(source.nodeCount>this.nodes)this.dataset.addNodes(source.records.slice(this.nodes),source.positions.subarray(this.nodes*2));this.nodes=source.nodeCount;
        if(source.edgeCount>this.edges)this.dataset.addEdges(source.edges.slice(this.edges).filter(row=>!this.predicate||row.type===this.predicate));this.edges=source.edgeCount;return;
      }
      if(!group)return;
      if(group.nodes.length>this.nodes){
        const rows=[],positions=new Float32Array((group.nodes.length-this.nodes)*2);
        for(let i=this.nodes;i<group.nodes.length;i++){const index=group.nodes[i],offset=(i-this.nodes)*2;rows.push(source.records[index]);positions[offset]=source.positions[index*2];positions[offset+1]=source.positions[index*2+1];}
        this.dataset.addNodes(rows,positions);this.nodes=group.nodes.length;
      }
      if(group.edges.length>this.edges)this.dataset.addEdges(group.edges.slice(this.edges).map(index=>source.edges[index]).filter(row=>!this.predicate||row.type===this.predicate));this.edges=group.edges.length;
    }
  }
  class Camera{
    constructor(){this.x=0;this.y=0;this.scale=1;}
    unit(w,h){return Math.min(w,h)/2*this.scale;}
    worldToScreen(x,y,w,h){const unit=this.unit(w,h);return [w/2+(x-this.x)*unit,h/2-(y-this.y)*unit];}
    screenToWorld(x,y,w,h){const unit=this.unit(w,h);return [(x-w/2)/unit+this.x,-(y-h/2)/unit+this.y];}
    pan(dx,dy,w,h){const unit=this.unit(w,h);this.x-=dx/unit;this.y+=dy/unit;}
    zoomAt(factor,x,y,w,h){const before=this.screenToWorld(x,y,w,h);this.scale=Math.max(.15,Math.min(1000,this.scale*factor));const after=this.screenToWorld(x,y,w,h);this.x+=before[0]-after[0];this.y+=before[1]-after[1];}
  }
  class Renderer{
    constructor(host,{onSelect=()=>{},onError=()=>{},onHover=()=>null,onDirectory,canvasTone='light',layoutMode='original',regionTypeLabel,smartEdges=false}={}){
      this.onDirectory=onDirectory;
      this.smartEdges=smartEdges;
      this.host=host;this.dataset=new GraphDataset();this.typeFilter=null;this.typeProjection=null;this.explorationFocus=null;this.camera=new Camera();this.onSelect=onSelect;this.onError=onError;this.onHover=onHover;this.selected=-1;this.selectedEdge=-1;this.hovered=-1;this.showEdges=true;this.showLabels=true;this.destroyed=false;this.pendingFrame=0;this.durations=[];
      host.innerHTML='<canvas class="fg-gl" aria-label="全量实体图谱，可拖动平移和滚轮缩放；拖动实体调整位置" tabindex="0"></canvas><canvas class="fg-labels" aria-hidden="true"></canvas>';
      this.canvas=host.querySelector('.fg-gl');this.labels=host.querySelector('.fg-labels');this.labelContext=this.labels.getContext('2d');
      this.hoverCard=document.createElement('div');this.hoverCard.className='fg-hover-card';this.hoverCard.hidden=true;
      this.hoverCard.innerHTML='<div class="fg-hover-meta"><span class="fg-hover-kind"></span><span class="fg-hover-links"></span></div><p class="fg-hover-name"></p><div class="fg-hover-attributes"></div><p class="fg-hover-id"></p>';host.append(this.hoverCard);
      this.hoverPreview=root.EntityAttributePanel?.createHoverPreview?.();
      this.gl=this.canvas.getContext('webgl',{alpha:false,antialias:false,preserveDrawingBuffer:false,powerPreference:'high-performance'});
      if(!this.gl)throw new Error('当前浏览器无法创建 WebGL，全量模式不可用。可切回局部探索。');
      this.canvasTone=canvasTone;this.syncCanvasTone();
      this.layoutMode=layoutMode==='regions'?'regions':'original';
      this.regionTypeLabel=regionTypeLabel;
      this.setupGL();this.abort=new AbortController();const signal=this.abort.signal;
      let drag=null;
      this.cancelPointerDrag=()=>{drag=null;this.pendingNodeMove=null;};
      this.canvas.addEventListener('pointerdown',e=>{
        if(e.button!==0||e.isPrimary===false)return;
        this.clearHover();const box=this.canvas.getBoundingClientRect(),x=e.clientX-box.left,y=e.clientY-box.top,index=this.dragTarget(this.nearestNode(x,y)),world=this.camera.screenToWorld(x,y,this.width,this.height),positions=this.renderPositions||this.displayDataset.positions;
        drag={x:e.clientX,y:e.clientY,originX:e.clientX,originY:e.clientY,index,dataset:this.displayDataset,moved:false,
          offset:index<0?null:[positions[index*2]-world[0],positions[index*2+1]-world[1]]};
        this.canvas.setPointerCapture(e.pointerId);
      },{signal});
      this.canvas.addEventListener('pointermove',e=>{
        const box=this.canvas.getBoundingClientRect();
        if(!drag){this.hoverAt(e.clientX-box.left,e.clientY-box.top);return;}
        if(drag.dataset!==this.displayDataset){drag=null;this.pendingNodeMove=null;return;}
        if(!drag.moved&&Math.hypot(e.clientX-drag.originX,e.clientY-drag.originY)<5)return;
        drag.moved=true;
        if(drag.index>=0){
          drag.context||=this.beginNodeDrag(drag.index);
          const world=this.camera.screenToWorld(e.clientX-box.left,e.clientY-box.top,this.width,this.height);
          this.pendingNodeMove={context:drag.context,x:world[0]+drag.offset[0],y:world[1]+drag.offset[1]};
        }else this.camera.pan(e.clientX-drag.x,e.clientY-drag.y,this.width,this.height);
        drag.x=e.clientX;drag.y=e.clientY;this.requestDraw();
      },{signal});
      this.canvas.addEventListener('pointerleave',()=>this.clearHover(),{signal});
      this.canvas.addEventListener('pointerup',e=>{
        this.flushNodeMove();
        if(drag&&!drag.moved&&Math.hypot(e.clientX-drag.originX,e.clientY-drag.originY)<5){const box=this.canvas.getBoundingClientRect();this.pick(e.clientX-box.left,e.clientY-box.top);}
        drag=null;if(this.canvas.hasPointerCapture(e.pointerId))this.canvas.releasePointerCapture(e.pointerId);
      },{signal});
      for(const event of ['pointercancel','lostpointercapture'])this.canvas.addEventListener(event,this.cancelPointerDrag,{signal});
      this.canvas.addEventListener('wheel',e=>{e.preventDefault();this.clearHover();const box=this.canvas.getBoundingClientRect();this.camera.zoomAt(Math.exp(-e.deltaY*.0015),e.clientX-box.left,e.clientY-box.top,this.width,this.height);this.requestDraw();},{signal,passive:false});
      this.canvas.addEventListener('dblclick',()=>{if(this.selected<0&&this.selectedEdge<0)this.reset();},{signal});
      this.canvas.addEventListener('webglcontextlost',e=>{e.preventDefault();this.lost=true;this.onError('GPU 上下文丢失，请恢复图谱或切回局部探索。');},{signal});
      this.canvas.addEventListener('webglcontextrestored',()=>{this.lost=false;this.setupGL();this.sync();},{signal});
      this.observer=new ResizeObserver(()=>this.resize());this.observer.observe(host);this.resize();
    }
    clearHover(){
      const redraw=this.hovered>=0&&this.smallSession||this.hoverType!==undefined;
      this.hovered=-1;this.hoverType=undefined;this.hoverPreview?.clear();
      if(this.hoverCard)this.hoverCard.hidden=true;
      if(redraw)this.requestDraw();
    }
    hoverAt(x,y){
      const d=this.displayDataset;
      if(this.smartScene){
        const target=this.labelAt(x,y);
        this.canvas.style.cursor=target?'pointer':'grab';
        if(this.groupOverview&&target?.area){
          if(this.hoverType!==target.area.type){this.hoverType=target.area.type;this.requestDraw();}
          return;
        }
        if(target?.area||target?.edge||this.groupOverview||this.selected>=0||this.selectedEdge>=0||d.nodeCount>100000){this.clearHover();return;}
        // The large view only previews the name already in memory. Never
        // scan relationships or fetch attributes on pointer movement.
        const i=target?.index??this.nearestNode(x,y);
        if(i<0){this.clearHover();return;}
        const card=this.hoverCard,row=d.records[i];
        this.hovered=i;this.canvas.style.cursor='pointer';
        card.querySelector('.fg-hover-kind').textContent=this.regionTypeLabel?.(row.type)||row.type||'实体';
        card.querySelector('.fg-hover-name').textContent=row.text||row.id;
        for(const part of ['links','attributes','id'])card.querySelector('.fg-hover-'+part).textContent='';
        card.hidden=false;
        card.style.left=Math.max(6,x+card.offsetWidth+20<this.width?x+14:x-card.offsetWidth-14)+'px';
        card.style.top=Math.max(6,Math.min(y+12,this.height-card.offsetHeight-6))+'px';
        return;
      }
      this.canvas.style.cursor='';
      // Hover decoration follows the small visible scene; the complete 300k
      // dataset never acquires an extra per-pointer node/edge scan or draw loop.
      if(d.nodeCount>2000||d.edgeCount>4000){this.clearHover();return;}
      const index=this.nearestNode(x,y);
      if(index<0){this.clearHover();return;}
      if(index!==this.hovered){
        this.hovered=index;const row=d.records[index],links=d.edges.filter(edge=>edge.subject_id===row.id||edge.object_id===row.id).length;
        this.hoverCard.querySelector('.fg-hover-kind').textContent=row.type_label||String(row.type||'实体').split(/[\/#:]/).pop();
        this.hoverCard.querySelector('.fg-hover-links').textContent=links+' 条关系';
        this.hoverCard.querySelector('.fg-hover-name').textContent=row.text||row.id;
        this.hoverCard.querySelector('.fg-hover-id').textContent=row.id;
        const attributes=this.hoverCard.querySelector('.fg-hover-attributes');attributes.textContent='属性摘要读取中…';
        const dataset=d;
        const render=(html,error)=>{
          if(this.destroyed||this.hovered!==index||this.displayDataset!==dataset||this.hoverCard.hidden)return;
          if(error)attributes.textContent='属性摘要暂不可用；点击查看详情';
          else attributes.innerHTML=html||'';
        };
        if(this.hoverPreview)this.hoverPreview.show(index,()=>this.onHover(row),render);
        else Promise.resolve(this.onHover(row)).then(render,error=>render(null,error));
        if(this.smallSession)this.requestDraw();
      }
      const card=this.hoverCard;card.hidden=false;
      const width=card.offsetWidth,height=card.offsetHeight;
      card.style.left=Math.max(8,Math.min(x+16,this.width-width-8))+'px';
      card.style.top=Math.max(8,Math.min(y+16,this.height-height-8))+'px';
    }
    setupGL(){
      const gl=this.gl;
      this.invalidateViewCache();this.viewProgram=null;this.viewTexture=null;this.viewLocations=null;this.viewCacheDisabled=false;this.viewCacheError=0;
      this.strokeProgram=null;this.strokeBuffer=null;
      const shader=(type,source)=>{const s=gl.createShader(type);gl.shaderSource(s,source);gl.compileShader(s);if(!gl.getShaderParameter(s,gl.COMPILE_STATUS))throw new Error('GPU 着色器编译失败：'+gl.getShaderInfoLog(s));return s;};
      const vertexSource='attribute vec2 a_position;attribute vec3 a_typeColor;uniform vec2 u_center;uniform vec2 u_scale;uniform float u_size;varying mediump vec3 v_typeColor;void main(){gl_Position=vec4((a_position-u_center)*u_scale,0.,1.);gl_PointSize=u_size;v_typeColor=a_typeColor;}';
      const pointColor='uniform vec4 u_color;uniform bool u_vertexColor;varying mediump vec3 v_typeColor;vec3 pointColor(){return u_vertexColor?v_typeColor:u_color.rgb;}';
      const vertex=shader(gl.VERTEX_SHADER,vertexSource);
      const fragment=shader(gl.FRAGMENT_SHADER,'precision mediump float;'+pointColor+'uniform bool u_point;void main(){if(u_point&&distance(gl_PointCoord,vec2(.5))>.5)discard;gl_FragColor=vec4(pointColor(),u_color.a);}');
      this.program=gl.createProgram();gl.attachShader(this.program,vertex);gl.attachShader(this.program,fragment);gl.linkProgram(this.program);gl.deleteShader(vertex);gl.deleteShader(fragment);if(!gl.getProgramParameter(this.program,gl.LINK_STATUS))throw new Error('GPU 绘制程序创建失败');
      gl.useProgram(this.program);this.locations={position:gl.getAttribLocation(this.program,'a_position'),typeColor:gl.getAttribLocation(this.program,'a_typeColor')};for(const name of ['center','scale','size','color','point','vertexColor'])this.locations[name]=gl.getUniformLocation(this.program,'u_'+name);
      // Outlines are limited to sparse graphs; dense points and large-session
      // relations keep the simpler coverage calculation.
      // Work in physical pixels so the transition stays one pixel wide at any
      // DPR. The sprite has a transparent margin instead of clipping the curve.
      const pv=shader(gl.VERTEX_SHADER,vertexSource),pf=shader(gl.FRAGMENT_SHADER,'precision mediump float;'+pointColor+'uniform highp float u_size;uniform float u_outline;uniform bool u_ring;uniform vec3 u_outlineColor;void main(){float radius=length((gl_PointCoord-vec2(.5))*u_size),outer=(u_size-2.)*.5;float coverage=1.-smoothstep(outer-.5,outer+.5,radius);vec3 color=pointColor();if(u_ring){float inner=outer*.72;coverage*=smoothstep(inner-.5,inner+.5,radius);}else if(u_outline>0.){color=mix(color,u_outlineColor,smoothstep(outer-u_outline-.5,outer-u_outline+.5,radius));}if(coverage<=0.)discard;gl_FragColor=vec4(color,u_color.a*coverage);}');
      this.pointProgram=gl.createProgram();gl.attachShader(this.pointProgram,pv);gl.attachShader(this.pointProgram,pf);gl.linkProgram(this.pointProgram);gl.deleteShader(pv);gl.deleteShader(pf);if(!gl.getProgramParameter(this.pointProgram,gl.LINK_STATUS))throw new Error('实体轮廓绘制程序创建失败');
      this.pointLocations={position:gl.getAttribLocation(this.pointProgram,'a_position'),typeColor:gl.getAttribLocation(this.pointProgram,'a_typeColor')};for(const name of ['center','scale','size','color','ring','outline','outlineColor','vertexColor'])this.pointLocations[name]=gl.getUniformLocation(this.pointProgram,'u_'+name);
      gl.useProgram(this.pointProgram);gl.uniform3f(this.pointLocations.outlineColor,...this.canvasPaint.vectors.outline);
      this.classicBuffers={nodes:gl.createBuffer(),grouped:gl.createBuffer(),edges:{buffer:gl.createBuffer(),capacity:0},colors:null};
      this.denseGeometries=new Map();this.activeGeometry=null;this.bindSceneGeometry(null);
      this.nodeRanges=[];this.syncedDataset=null;gl.enableVertexAttribArray(this.locations.position);gl.enable(gl.BLEND);gl.blendFunc(gl.SRC_ALPHA,gl.ONE_MINUS_SRC_ALPHA);
      this.useNodeColorBuffer=false;
      // Render every relation into one cached world-space layer. Camera
      // motion transforms that complete layer instead of overdrawing millions
      // of long transparent segments on each frame. Entity points remain live.
      const cv=shader(gl.VERTEX_SHADER,'attribute vec2 a_position;uniform vec2 u_center;uniform vec2 u_scale;uniform vec2 u_extent;varying vec2 v_uv;void main(){v_uv=a_position*.5+.5;gl_Position=vec4((a_position*u_extent-u_center)*u_scale,0.,1.);}');
      const cf=shader(gl.FRAGMENT_SHADER,'precision mediump float;uniform sampler2D u_layer;uniform float u_opacity;varying vec2 v_uv;void main(){gl_FragColor=texture2D(u_layer,v_uv)*u_opacity;}');
      this.cacheProgram=gl.createProgram();gl.attachShader(this.cacheProgram,cv);gl.attachShader(this.cacheProgram,cf);gl.linkProgram(this.cacheProgram);gl.deleteShader(cv);gl.deleteShader(cf);
      if(!gl.getProgramParameter(this.cacheProgram,gl.LINK_STATUS))throw new Error('完整关系图层创建失败');
      this.cacheLocations={position:gl.getAttribLocation(this.cacheProgram,'a_position'),center:gl.getUniformLocation(this.cacheProgram,'u_center'),scale:gl.getUniformLocation(this.cacheProgram,'u_scale'),extent:gl.getUniformLocation(this.cacheProgram,'u_extent'),layer:gl.getUniformLocation(this.cacheProgram,'u_layer'),opacity:gl.getUniformLocation(this.cacheProgram,'u_opacity')};
      this.quadBuffer=gl.createBuffer();gl.bindBuffer(gl.ARRAY_BUFFER,this.quadBuffer);gl.bufferData(gl.ARRAY_BUFFER,new Float32Array([-1,-1,1,-1,-1,1,1,1]),gl.STATIC_DRAW);
      this.cacheTexture=gl.createTexture();this.cacheFramebuffer=gl.createFramebuffer();this.cachedDataset=null;this.cachedRelations=0;this.cacheSize=Math.min(2048,gl.getParameter(gl.MAX_TEXTURE_SIZE));this.viewMaxSize=Math.min(4096,gl.getParameter(gl.MAX_TEXTURE_SIZE));gl.bindTexture(gl.TEXTURE_2D,this.cacheTexture);gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,this.cacheSize,this.cacheSize,0,gl.RGBA,gl.UNSIGNED_BYTE,null);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,gl.LINEAR_MIPMAP_LINEAR);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MAG_FILTER,gl.LINEAR);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_S,gl.CLAMP_TO_EDGE);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_T,gl.CLAMP_TO_EDGE);gl.bindFramebuffer(gl.FRAMEBUFFER,this.cacheFramebuffer);gl.framebufferTexture2D(gl.FRAMEBUFFER,gl.COLOR_ATTACHMENT0,gl.TEXTURE_2D,this.cacheTexture,0);if(gl.checkFramebufferStatus(gl.FRAMEBUFFER)!==gl.FRAMEBUFFER_COMPLETE)throw new Error('完整关系图层显存不足');gl.bindFramebuffer(gl.FRAMEBUFFER,null);
    }
    resize(){
      if(this.destroyed||!this.host.clientWidth||!this.host.clientHeight)return;
      const width=this.host.clientWidth,height=this.host.clientHeight,dpr=Math.min(devicePixelRatio||1,2);
      if(this.width===width&&this.height===height&&this.dpr===dpr)return;
      this.clearHover();
      this.invalidateViewCache();this.width=width;this.height=height;this.dpr=dpr;
      for(const canvas of [this.canvas,this.labels]){canvas.width=Math.round(width*dpr);canvas.height=Math.round(height*dpr);canvas.style.width=width+'px';canvas.style.height=height+'px';}
      if(this.dataset.nodeCount&&(this.smallSession||this.layoutMode==='regions'&&!this.regionLayout))this.sync();
      // ResizeObserver runs after rAF. Paint the resized backing store now,
      // otherwise the compositor can present its cleared contents for one frame.
      if(this.pendingFrame)cancelAnimationFrame(this.pendingFrame);this.pendingFrame=0;this.draw();
    }
    get displayDataset(){return this.typeProjection?.dataset||this.dataset;}
    setExplorationFocus(value){
      if(!value){
        if(!this.explorationFocus)return;
        this.explorationFocus=null;if(this.canvas?.style)this.canvas.style.opacity=this.explorationOpacity??'';this.explorationOpacity=null;
      }else{
        const d=this.displayDataset,nodeIndices=[],included=new Set(),edgeEndpoints=new Map();let visited=0;
        // Resolve only the bounded model result. A complete edge-ID map or a
        // scan of d.edges would duplicate the large-session adjacency cost.
        for(const id of value.nodeIds||[]){if(visited++>=200)break;const index=d.nodeIndex.get(id);if(index!==undefined){nodeIndices.push(index);included.add(index);}}
        const records=value.edgeRecords||[];
        for(let i=0;i<Math.min(400,records.length);i++){const edge=records[i];if(!edge||!value.edgeIds?.has(edge.id))continue;const a=d.nodeIndex.get(edge.subject_id),b=d.nodeIndex.get(edge.object_id);if(included.has(a)&&included.has(b))edgeEndpoints.set(edge.id,[a,b]);}
        if(!this.explorationFocus)this.explorationOpacity=this.canvas?.style?.opacity??'';
        this.explorationFocus={dataset:d,nodeIndices,edgeEndpoints};if(this.canvas?.style)this.canvas.style.opacity='0.18';
      }
      if(!this.destroyed)this.requestDraw();
    }
    setTypeFilter(type){
      const next=type==null?null:String(type);if(next===(this.typeFilter??null))return;
      this.typeFilter=next;this.changeProjection();
    }
    setPredicateFilter(predicate){
      const next=predicate||null;if(next===(this.predicateFilter??null))return;
      this.predicateFilter=next;this.changeProjection();
    }
    changeProjection(){
      this.cancelPointerDrag?.();this.clearHover();this.setExplorationFocus(null);
      this.regionSelection=null;
      const type=this.typeFilter??null,predicate=this.predicateFilter??null;
      const previous=this.typeProjection;
      if(previous&&!this.recentProjections?.has(JSON.stringify([previous.type,previous.predicate])))this.dropDenseGeometry(previous.dataset);
      this.typeProjection=null;
      if(type!==null||predicate){
        const dataset=this.dataset;
        const large=dataset.nodeCount>denseNodeThreshold||dataset.edgeCount>curveEdgeLimit;
        if(large){
          const key=JSON.stringify([type,predicate]),projections=this.recentProjections??=new Map();
          const projection=projections.get(key)||new TypeProjection(dataset,type,predicate);
          projections.delete(key);projections.set(key,projection);this.typeProjection=projection;
          if(projections.size>recentFilterLimit){
            const oldest=projections.keys().next().value;
            this.dropDenseGeometry(projections.get(oldest).dataset);projections.delete(oldest);
          }
        }else{
          this.typeProjection=new TypeProjection(dataset,type,predicate);
        }
      }
      this.selected=-1;this.selectedEdge=-1;this.layoutKey=null;this.sync();
    }
    setDataset(dataset,{preserveView=false}={}){
      this.cancelPointerDrag?.();this.pendingNodeMove=null;
      this.retainedPositions=null;
      if(preserveView&&this.smallSession&&this.renderPositions){
        const positions=this.renderPositions;
        this.retainedPositions=new Map(this.displayDataset.records.map((row,i)=>[row.id,positions.slice(i*2,i*2+2)]));
      }
      if(!preserveView)this.manualPositions=new Map();
      this.clearHover();this.setExplorationFocus(null);
      for(const old of this.denseGeometries?.keys()||[])this.dropDenseGeometry(old);
      this.recentProjections?.clear();this.syncedDataset=null;
      if(preserveView)this.regionLayout?.setSource(dataset);
      else this.regionLayout=null;
      this.regionSelection=null;
      this.dataset=dataset;this.typeFilter=null;this.predicateFilter=null;this.typeProjection=null;
      this.selected=-1;this.selectedEdge=-1;this.sessionManifest=null;this.smallSession=false;this.renderPositions=null;this.layoutKey=null;this.sync();
    }
    setSessionManifest(manifest){
      const small=Number.isInteger(manifest?.entity_count)&&manifest.entity_count<=200&&manifest.entity_count>=0&&Number.isInteger(manifest?.relation_count)&&manifest.relation_count<=400&&manifest.relation_count>=0;
      if(this.smallSession!==small||this.sessionManifest?.id!==manifest?.id){this.layoutKey=undefined;if(small&&this.layoutMode!=='regions')this.camera=new Camera();}
      this.sessionManifest=manifest;this.smallSession=small;
    }
    get activeRegions(){return this.layoutMode==='regions'?this.regionLayout:null;}
    get smartScene(){
      return Boolean(this.smartEdges&&this.activeRegions&&!this.explorationFocus&&
        (this.displayDataset.nodeCount>200||this.displayDataset.edgeCount>400));
    }
    get groupOverview(){
      if(!this.smartScene||this.typeFilter!=null||this.directFocus)return false;
      const frame=this.activeRegions.fitBounds;
      const fit=frame?Math.min(1,this.width/(frame.rx*Math.min(this.width,this.height))):1;
      return this.camera.scale<1.8*fit;
    }
    get backgroundEdges(){return this.showEdges&&!this.smartScene;}
    get directFocus(){return this.smartScene&&this.showEdges&&(this.selected>=0||this.selectedEdge>=0);}
    directEdges(){
      const edge=this.displayDataset.edges[this.selectedEdge];
      return edge?[edge]:this.regionSelection?.records||[];
    }
    dragTarget(index){return this.smartScene&&index!==this.selected?-1:index;}
    labelAt(x,y){return this.labelTargets?.find(box=>x>=box.left&&x<=box.right&&y>=box.top&&y<=box.bottom);}
    setSmartEdges(value){
      this.smartEdges=value;this.clearHover();this.invalidateViewCache();this.requestDraw();
    }
    setLayoutMode(mode){
      if(!['regions','original'].includes(mode)||mode===this.layoutMode)return false;
      this.layoutMode=mode;
      this.rebuildLayout();
      return true;
    }
    reflowRegions(){
      if(this.layoutMode!=='regions'||!this.dataset.nodeCount)return false;
      this.regionLayout=null;
      this.rebuildLayout();
      return true;
    }
    rebuildLayout(){
      this.cancelPointerDrag?.();this.clearHover();
      this.manualPositions=null;this.retainedPositions=null;this.regionSelection=null;
      for(const dataset of this.denseGeometries?.keys()||[])this.dropDenseGeometry(dataset);
      this.syncedDataset=null;this.layoutKey=undefined;
      this.sync();this.reset();
    }
    fitRegion(area,maxScale=1000){
      if(!this.width||!this.height)return;
      const unit=Math.min(this.width,this.height)/2;
      this.camera.x=area.x;this.camera.y=area.y;
      this.camera.scale=Math.max(.15,Math.min(maxScale,
        Math.max(1,this.width-28)/(2*area.rx*unit),Math.max(1,this.height-28)/(2*area.ry*unit)));
    }
    focusTypeRegion(type){
      const area=this.activeRegions?.areaForType(type);
      if(!area||this.typeFilter!=null&&this.typeFilter!==type)return false;
      this.clearHover();this.setExplorationFocus(null);
      this.selected=-1;this.selectedEdge=-1;this.regionSelection=null;
      this.fitRegion(area);
      this.requestDraw();
      return true;
    }
    dropDenseGeometry(dataset){
      const geometry=this.denseGeometries?.get(dataset);if(!geometry)return;
      if(!this.lost)for(const storage of [geometry.nodes,geometry.colors,geometry.edges])this.gl.deleteBuffer(storage.buffer);
      this.denseGeometries.delete(dataset);
    }
    bindSceneGeometry(geometry){
      const classic=this.classicBuffers;
      this.activeGeometry=geometry;
      this.nodeBuffer=geometry?.nodes.buffer||classic.nodes;
      this.groupedNodeBuffer=geometry?.nodes.buffer||classic.grouped;
      this.nodeColorBuffer=geometry?.colors.buffer||classic.colors;
      this.edgeBuffer=geometry?.edges.buffer||classic.edges.buffer;
    }
    uploadGrowingBuffer(storage,count,first,stride,dataFrom){
      if(!count)return;
      const gl=this.gl;gl.bindBuffer(gl.ARRAY_BUFFER,storage.buffer);
      if(count>storage.capacity){
        // WebGL 1 cannot copy buffer-to-buffer. Reserve room so most pages
        // write only their tail, and refill the buffer when it finally grows.
        storage.capacity=Math.max(Math.ceil(count*1.25),Math.ceil(storage.capacity*1.5));
        gl.bufferData(gl.ARRAY_BUFFER,storage.capacity*stride,gl.DYNAMIC_DRAW);first=0;
      }
      gl.bufferSubData(gl.ARRAY_BUFFER,first*stride,dataFrom(first));
    }
    syncDenseGeometry(dataset,positions){
      const gl=this.gl;
      let geometry=this.denseGeometries.get(dataset);
      if(!geometry){
        const storage=()=>({buffer:gl.createBuffer(),capacity:0});
        geometry={nodes:storage(),colors:storage(),edges:storage(),nodeCount:0,edgeCount:0,
          bounds:{minX:Infinity,maxX:-Infinity,minY:Infinity,maxY:-Infinity}};
        this.denseGeometries.set(dataset,geometry);
      }
      this.bindSceneGeometry(geometry);this.nodeBounds=geometry.bounds;this.useNodeColorBuffer=true;
      this.nodeGroups=null;this.nodeRanges=[];this.nodeSizes=null;
      if(geometry.nodeCount!==dataset.nodeCount){
        this.uploadGrowingBuffer(geometry.nodes,dataset.nodeCount,geometry.nodeCount,8,first=>positions.subarray(first*2));
        this.uploadGrowingBuffer(geometry.colors,dataset.nodeCount,geometry.nodeCount,3,first=>{
          const colors=new Uint8Array((dataset.nodeCount-first)*3);
          for(let i=first;i<dataset.nodeCount;i++)colors.set(nodeRGB(dataset.records[i]),(i-first)*3);
          return colors;
        });
        for(let i=geometry.nodeCount;i<dataset.nodeCount;i++)includeNodeInBounds(geometry.bounds,positions[i*2],positions[i*2+1]);
        geometry.nodeCount=dataset.nodeCount;
      }
      if(geometry.edgeCount!==dataset.edgeCount){
        this.uploadGrowingBuffer(geometry.edges,dataset.edgeCount,geometry.edgeCount,16,first=>dataset.edgePositions(positions,first));
        geometry.edgeCount=dataset.edgeCount;
      }
    }
    get canvasPaint(){return this.activeCanvasTone==='dark'?darkPaint:lightPaint;}
    syncCanvasTone(){
      const {nodeCount,edgeCount}=this.dataset;
      const dense=nodeCount>800||edgeCount>4000;
      const tone=this.canvasTone==='dark'||(this.canvasTone==='auto'&&dense)?'dark':'light';
      const changed=tone!==(this.activeCanvasTone||'light');
      if(this.activeCanvasTone!==tone){
        this.activeCanvasTone=tone;
        if(this.host?.dataset)this.host.dataset.canvasTone=tone;
      }
      if(changed){this.cachedDataset=null;this.invalidateViewCache();}
      return changed;
    }
    setCanvasTone(tone){
      if(!['auto','light','dark'].includes(tone)||this.canvasTone===tone)return;
      this.canvasTone=tone;
      if(!this.syncCanvasTone()||this.destroyed||this.lost)return;
      if(this.displayDataset.edgeCount)this.buildEdgeCache();
      this.requestDraw();
    }
    sync(){
      if(this.destroyed||this.lost)return;this.typeProjection?.sync();const d=this.displayDataset,replace=this.syncedDataset!==d;
      const paintChanged=this.syncCanvasTone();
      if(this.smallSession&&(d.nodeCount>200||d.edgeCount>400))this.smallSession=false;
      const Layout=root.GraphRegions?.Layout;
      if(this.layoutMode==='regions'&&!this.regionLayout&&Layout&&this.width&&this.height&&this.dataset.nodeCount){
        this.regionLayout=new Layout(this.dataset,{width:this.width,height:this.height});
        this.fitRegion(this.regionLayout.fitBounds);
      }
      const regions=this.activeRegions;
      const key=regions||(this.smallSession?[d.nodeCount,d.edgeCount,this.width,this.height].join(':'):null);
      const layoutChanged=replace||key!==this.layoutKey;
      const source=regions?regions.positionsFor(d):d.positions,positionsChanged=this.positionSource!==source;
      if(layoutChanged||positionsChanged||!this.renderPositions)
        this.renderPositions=key&&!regions?relationshipPositions(d,this.width,this.height,true):source;
      this.positionSource=source;this.layoutKey=key;
      if((layoutChanged||positionsChanged)&&(this.retainedPositions?.size||this.manualPositions?.size)){
        if(this.renderPositions===source)this.renderPositions=source.slice();
        for(const points of [this.retainedPositions,this.manualPositions]){
          if(!points)continue;
          for(const [id,point] of points){const index=d.nodeIndex.get(id);if(index!==undefined)this.renderPositions.set(point,index*2);}
        }
      }
      const positions=this.renderPositions;
      const nodesChanged=replace||layoutChanged||this.syncedNodes!==d.nodeCount,edgesChanged=replace||layoutChanged||this.syncedEdges!==d.edgeCount;
      if(nodesChanged||edgesChanged)this.invalidateViewCache();
      let endpoints;
      if(!this.smallSession&&d.nodeCount>denseNodeThreshold){
        if(layoutChanged&&!replace)this.dropDenseGeometry(d);
        this.syncDenseGeometry(d,positions);
      }else{
        this.bindSceneGeometry(null);
        endpoints=this.syncClassicGeometry(d,positions,layoutChanged,nodesChanged,edgesChanged);
      }
      if(edgesChanged){
        if(d.edgeCount&&d.edgeCount<=curveEdgeLimit)this.syncStrokes(endpoints||d.edgePositions(positions));
        if(layoutChanged)this.cachedDataset=null;
      }
      if(edgesChanged||paintChanged)this.buildEdgeCache();
      this.syncedDataset=d;this.syncedNodes=d.nodeCount;this.syncedEdges=d.edgeCount;this.requestDraw();
    }
    syncClassicGeometry(d,positions,layoutChanged,nodesChanged,edgesChanged){
      const gl=this.gl;
      if(layoutChanged){const sizes=this.smallSession&&root.GraphAppearance?.sizesFor?.(d.records,d.edges);this.nodeSizes=sizes?d.records.map(row=>sizes.get(row.id)||16):null;}
      if(nodesChanged){
        gl.bindBuffer(gl.ARRAY_BUFFER,this.nodeBuffer);gl.bufferData(gl.ARRAY_BUFFER,positions,gl.STATIC_DRAW);
        const regroup=layoutChanged||this.syncedNodes>d.nodeCount,first=regroup?0:this.syncedNodes;
        if(regroup){this.nodeGroups=new Map();this.nodeBounds={minX:Infinity,maxX:-Infinity,minY:Infinity,maxY:-Infinity};}
        // Only new entities are classified in JS. Existing groups are copied
        // with native typed-array operations, never regrouped record by record.
        for(let i=first;i<d.nodeCount;i++){
          const color=nodeRGB(d.records[i]),size=this.nodeSizes?.[i]||16,colorKey=(color[0]<<16)|(color[1]<<8)|color[2],key=this.smallSession?colorKey+':'+size:colorKey;let group=this.nodeGroups.get(key);
          if(!group){group={positions:new Float32Array(32),count:0,size,rgb:color,color:Array.from(color,value=>value/255)};this.nodeGroups.set(key,group);}
          if(group.count*2===group.positions.length){const grown=new Float32Array(group.positions.length*2);grown.set(group.positions);group.positions=grown;}
          group.positions[group.count*2]=positions[i*2];group.positions[group.count*2+1]=positions[i*2+1];group.count++;
          includeNodeInBounds(this.nodeBounds,positions[i*2],positions[i*2+1]);
        }
        const groupedPositions=new Float32Array(d.nodeCount*2);this.nodeRanges=[];let offset=0;
        for(const group of this.nodeGroups.values()){group.first=offset;groupedPositions.set(group.positions.subarray(0,group.count*2),offset*2);this.nodeRanges.push({first:offset,count:group.count,color:group.color,size:group.size});offset+=group.count;}
        gl.bindBuffer(gl.ARRAY_BUFFER,this.groupedNodeBuffer);gl.bufferData(gl.ARRAY_BUFFER,groupedPositions,gl.STATIC_DRAW);
        // Keep a single draw for many types. Small sessions keep per-group
        // sizes, with at most 200 nodes. RGB follows the grouped position order.
        this.useNodeColorBuffer=!this.smallSession&&this.nodeGroups.size>18;
        if(this.useNodeColorBuffer){
          const colors=new Uint8Array(d.nodeCount*3);
          for(const group of this.nodeGroups.values()){
            const end=(group.first+group.count)*3;
            for(let i=group.first*3;i<end;i+=3)colors.set(group.rgb,i);
          }
          this.nodeColorBuffer=this.classicBuffers.colors??=gl.createBuffer();
          gl.bindBuffer(gl.ARRAY_BUFFER,this.nodeColorBuffer);gl.bufferData(gl.ARRAY_BUFFER,colors,gl.STATIC_DRAW);
        }
      }
      if(edgesChanged){
        const storage=this.classicBuffers.edges;
        if(d.edgeCount>curveEdgeLimit){
          const first=layoutChanged||!storage.capacity?0:this.syncedEdges;
          this.uploadGrowingBuffer(storage,d.edgeCount,first,16,start=>d.edgePositions(positions,start));
        }else{
          storage.capacity=0;
          const endpoints=d.edgePositions(positions);
          gl.bindBuffer(gl.ARRAY_BUFFER,this.edgeBuffer);gl.bufferData(gl.ARRAY_BUFFER,endpoints,gl.STATIC_DRAW);
          return endpoints;
        }
      }
    }
    nodeGroupKey(index){
      const color=nodeRGB(this.displayDataset.records[index]),key=(color[0]<<16)|(color[1]<<8)|color[2];
      return this.smallSession?key+':'+(this.nodeSizes?.[index]||16):key;
    }
    beginNodeDrag(index){
      const dataset=this.displayDataset;if(!Number.isInteger(index)||index<0||index>=dataset.nodeCount)return null;
      const geometry=this.activeGeometry;
      let key,group,slot=0;
      // Resolve the existing GPU slot once per gesture; movement itself touches
      // only one node and its incident edges, never reuploads the whole scene.
      if(!geometry){
        key=this.nodeGroupKey(index);group=this.nodeGroups?.get(key);if(!group)return null;
        for(let i=0;i<index;i++)if(this.nodeGroupKey(i)===key)slot++;
      }
      const id=dataset.records[index].id,edges=[];
      dataset.edges.forEach((edge,i)=>{if(edge.subject_id===id||edge.object_id===id)edges.push(i);});
      return {dataset,index,id,key,group,slot,geometry,edges,edgeCount:dataset.edgeCount};
    }
    moveNode(drag,x,y){
      if(this.destroyed||this.lost||!drag||drag.dataset!==this.displayDataset||!Number.isFinite(x)||!Number.isFinite(y))return false;
      if(this.activeGeometry!==drag.geometry||(!this.activeGeometry&&this.nodeGroups?.get(drag.key)!==drag.group)){
        const refreshed=this.beginNodeDrag(drag.dataset.nodeIndex.get(drag.id));if(!refreshed)return false;
        Object.assign(drag,refreshed);
      }
      const gl=this.gl,d=drag.dataset,at=drag.index*2;
      for(let i=drag.edgeCount;i<d.edgeCount;i++){const edge=d.edges[i];if(edge.subject_id===drag.id||edge.object_id===drag.id)drag.edges.push(i);}
      drag.edgeCount=d.edgeCount;
      if(this.renderPositions===this.positionSource||this.renderPositions===d.positions)this.renderPositions=this.renderPositions.slice();
      const p=this.renderPositions;
      p[at]=x;p[at+1]=y;
      (this.manualPositions||=new Map()).set(drag.id,[p[at],p[at+1]]);
      gl.bindBuffer(gl.ARRAY_BUFFER,this.nodeBuffer);gl.bufferSubData(gl.ARRAY_BUFFER,at*4,p.subarray(at,at+2));
      if(drag.group){
        drag.group.positions.set(p.subarray(at,at+2),drag.slot*2);
        gl.bindBuffer(gl.ARRAY_BUFFER,this.groupedNodeBuffer);gl.bufferSubData(gl.ARRAY_BUFFER,(drag.group.first+drag.slot)*8,p.subarray(at,at+2));
      }
      for(const cached of this.denseGeometries.keys())if(cached!==d&&cached.nodeIndex.has(drag.id))this.dropDenseGeometry(cached);
      const vertices=new Float32Array(4),stroke=d.edgeCount<=curveEdgeLimit&&this.strokeBuffer?new Float32Array(36):null;
      for(const i of drag.edges){const edge=d.edges[i],a=d.nodeIndex.get(edge.subject_id)*2,b=d.nodeIndex.get(edge.object_id)*2;
        vertices.set([p[a],p[a+1],p[b],p[b+1]]);
        gl.bindBuffer(gl.ARRAY_BUFFER,this.edgeBuffer);gl.bufferSubData(gl.ARRAY_BUFFER,i*16,vertices);
        if(stroke){writeStroke(stroke,0,...vertices);gl.bindBuffer(gl.ARRAY_BUFFER,this.strokeBuffer);gl.bufferSubData(gl.ARRAY_BUFFER,i*stroke.byteLength,stroke);}
      }
      if(this.nodeBounds)includeNodeInBounds(this.nodeBounds,x,y);
      this.invalidateViewCache();this.cachedDataset=null;
      if(d.edgeCount>curveEdgeLimit)this.buildEdgeCache();
      this.requestDraw();return true;
    }
    flushNodeMove(){const pending=this.pendingNodeMove;this.pendingNodeMove=null;if(pending)this.moveNode(pending.context,pending.x,pending.y);}
    syncStrokes(endpoints){
      // One quad per visible relation, bounded independently of session size.
      const gl=this.gl;
      if(!this.strokeProgram){
        const compile=(type,source)=>{const shader=gl.createShader(type);gl.shaderSource(shader,source);gl.compileShader(shader);if(!gl.getShaderParameter(shader,gl.COMPILE_STATUS))throw new Error('关系轮廓着色器编译失败');return shader;};
        const vertex=compile(gl.VERTEX_SHADER,`
          attribute vec2 a_position,a_target,a_corner;
          uniform vec2 u_center,u_scale,u_viewport;
          uniform float u_width,u_curveness,u_maxBend;
          varying highp vec2 v_segment;
          varying highp float v_length,v_bend;
          void main(){
            vec2 start=(a_position-u_center)*u_scale,end=(a_target-u_center)*u_scale;
            vec2 delta=(end-start)*u_viewport*.5;
            float span=max(length(delta),.001),padding=u_width*.5+1.;
            vec2 tangent=delta/span,normal=vec2(-tangent.y,tangent.x);
            v_length=span;
            v_bend=min(span*u_curveness,u_maxBend);
            v_segment=vec2(a_corner.x*(span+2.*padding)-padding,
              a_corner.y*padding+max(0.,a_corner.y)*v_bend*.5);
            gl_Position=vec4(start+(tangent*v_segment.x+normal*v_segment.y)*2./u_viewport,0.,1.);
          }`);
        const fragment=compile(gl.FRAGMENT_SHADER,`
          precision highp float;
          uniform vec4 u_color;
          uniform float u_width;
          varying vec2 v_segment;
          varying float v_length,v_bend;
          void main(){
            float t=clamp(v_segment.x/v_length,0.,1.);
            float curve=2.*v_bend*t*(1.-t),slope=2.*v_bend*(1.-2.*t)/v_length;
            float sideways=v_segment.y-curve;
            float endDistance=max(max(-v_segment.x,v_segment.x-v_length),0.);
            float distance=endDistance==0.?abs(sideways)*inversesqrt(1.+slope*slope):length(vec2(endDistance,sideways));
            float coverage=1.-smoothstep(u_width*.5-.5,u_width*.5+.5,distance);
            if(coverage<=0.)discard;
            gl_FragColor=vec4(u_color.rgb,u_color.a*coverage);
          }`);
        this.strokeProgram=gl.createProgram();gl.attachShader(this.strokeProgram,vertex);gl.attachShader(this.strokeProgram,fragment);gl.linkProgram(this.strokeProgram);gl.deleteShader(vertex);gl.deleteShader(fragment);if(!gl.getProgramParameter(this.strokeProgram,gl.LINK_STATUS))throw new Error('关系轮廓绘制程序创建失败');
        const p=this.strokeLocations={};for(const name of ['position','target','corner'])p[name]=gl.getAttribLocation(this.strokeProgram,'a_'+name);for(const name of ['center','scale','viewport','width','color','curveness','maxBend'])p[name]=gl.getUniformLocation(this.strokeProgram,'u_'+name);
        this.strokeBuffer=gl.createBuffer();
      }
      const vertices=new Float32Array(endpoints.length*9);
      for(let i=0;i<endpoints.length;i+=4)writeStroke(vertices,i*9,endpoints[i],endpoints[i+1],endpoints[i+2],endpoints[i+3]);
      gl.bindBuffer(gl.ARRAY_BUFFER,this.strokeBuffer);gl.bufferData(gl.ARRAY_BUFFER,vertices,gl.STATIC_DRAW);
    }
    get curveOpacity(){
      if(this.focusNodes||this.selected>=0||this.selectedEdge>=0)return .1;
      return this.canvasPaint.edgeOpacity/Math.sqrt(Math.max(1,this.displayDataset.edgeCount/400));
    }
    drawStrokes(first,count,selected=false){
      const {vectors}=this.canvasPaint;
      const gl=this.gl,p=this.strokeLocations,min=Math.min(this.width,this.height);gl.useProgram(this.strokeProgram);gl.disableVertexAttribArray(this.locations.position);gl.disableVertexAttribArray(this.pointLocations.position);gl.disableVertexAttribArray(this.cacheLocations.position);gl.bindBuffer(gl.ARRAY_BUFFER,this.strokeBuffer);
      for(const [offset,name] of ['position','target','corner'].entries()){gl.enableVertexAttribArray(p[name]);gl.vertexAttribPointer(p[name],2,gl.FLOAT,false,24,offset*8);}
      gl.uniform1f(p.curveness,tokens.edgeCurveness);gl.uniform1f(p.maxBend,maxCurveControlOffset*this.dpr);
      gl.uniform2f(p.center,this.camera.x,this.camera.y);gl.uniform2f(p.scale,min/this.width*this.camera.scale,min/this.height*this.camera.scale);gl.uniform2f(p.viewport,this.canvas.width,this.canvas.height);gl.uniform1f(p.width,(selected?tokens.selectedEdgeWidth:tokens.edgeWidth)*this.dpr);gl.uniform4f(p.color,...(selected?vectors.selected:vectors.edge),selected ? 1 : this.curveOpacity);gl.blendFunc(gl.SRC_ALPHA,gl.ONE_MINUS_SRC_ALPHA);gl.drawArrays(gl.TRIANGLES,first*6,count*6);
      for(const name of ['position','target','corner'])gl.disableVertexAttribArray(p[name]);
    }
    invalidateViewCache(){this.viewSnapshot=null;this.viewStableFrames=0;this.usedViewCache=false;}
    sameViewData(snapshot){
      return snapshot.dataset===this.displayDataset&&snapshot.nodes===this.displayDataset.nodeCount&&snapshot.edges===this.displayDataset.edgeCount&&snapshot.node===(this.selected??-1)&&snapshot.edge===(this.selectedEdge??-1)&&snapshot.showEdges===this.showEdges&&snapshot.width===this.width&&snapshot.height===this.height&&snapshot.pixelWidth===this.canvas.width&&snapshot.pixelHeight===this.canvas.height&&snapshot.dpr===this.dpr;
    }
    canCaptureView(){
      const b=this.nodeBounds,w=this.canvas.width,h=this.canvas.height;
      // Wide/retina surfaces may exceed 2048 on one axis while fitting the same
      // 16MiB pixel-area budget. Keep their original resolution, within GL limits.
      if(this.displayDataset.nodeCount<5000||!b||this.viewCacheDisabled||typeof this.gl.copyTexImage2D!=='function'||w<1||h<1||w>this.viewMaxSize||h>this.viewMaxSize||w*h*4>16*1024*1024)return false;
      const size=this.nodeScreenSize(0);
      const [left,top]=this.camera.worldToScreen(b.minX,b.maxY,this.width,this.height);
      const [right,bottom]=this.camera.worldToScreen(b.maxX,b.minY,this.width,this.height);
      const available=Math.min(left,top,this.width-right,this.height-bottom);
      if(available<size/2+2)return false;
      const d=this.displayDataset,positions=this.renderPositions||d.positions;
      if(this.selected>=0){
        const at=this.selected*2,[x,y]=this.camera.worldToScreen(positions[at],positions[at+1],this.width,this.height),ring=(size+8)/2+1/this.dpr;
        if(x<ring||x>this.width-ring||y<ring||y>this.height-ring)return false;
      }
      // Most views fit with the conservative sag allowance. Near the boundary,
      // check only the bounded curve layer using its actual quadratic extrema.
      if(this.showEdges&&d.edgeCount<=curveEdgeLimit&&available<maxCurveControlOffset/2+2){
        for(const edge of d.edges){
          const a=d.nodeIndex.get(edge.subject_id)*2,b=d.nodeIndex.get(edge.object_id)*2;
          const [ax,ay]=this.camera.worldToScreen(positions[a],positions[a+1],this.width,this.height);
          const [bx,by]=this.camera.worldToScreen(positions[b],positions[b+1],this.width,this.height);
          const [cx,cy]=curveControlPoint(ax,ay,bx,by);
          if(!curveFitsAxis(ax,cx,bx,this.width)||!curveFitsAxis(ay,cy,by,this.height))return false;
        }
      }
      return true;
    }
    setupViewCache(){
      if(this.viewProgram)return true;const gl=this.gl;let vertex,fragment,program;
      try{
        const compile=(type,source)=>{const shader=gl.createShader(type);gl.shaderSource(shader,source);gl.compileShader(shader);if(!gl.getShaderParameter(shader,gl.COMPILE_STATUS)){gl.deleteShader(shader);throw new Error('overview shader');}return shader;};
        vertex=compile(gl.VERTEX_SHADER,'attribute vec2 a_position;uniform vec2 u_scale;uniform vec2 u_offset;varying vec2 v_uv;void main(){v_uv=a_position*.5+.5;gl_Position=vec4(a_position*u_scale+u_offset,0.,1.);}');
        fragment=compile(gl.FRAGMENT_SHADER,'precision mediump float;uniform sampler2D u_layer;varying vec2 v_uv;void main(){gl_FragColor=texture2D(u_layer,v_uv);}');
        program=gl.createProgram();gl.attachShader(program,vertex);gl.attachShader(program,fragment);gl.linkProgram(program);if(!gl.getProgramParameter(program,gl.LINK_STATUS))throw new Error('overview program');
        this.viewLocations={position:gl.getAttribLocation(program,'a_position'),scale:gl.getUniformLocation(program,'u_scale'),offset:gl.getUniformLocation(program,'u_offset'),layer:gl.getUniformLocation(program,'u_layer')};
        this.viewTexture=gl.createTexture();gl.activeTexture(gl.TEXTURE0);gl.bindTexture(gl.TEXTURE_2D,this.viewTexture);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,gl.LINEAR);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MAG_FILTER,gl.LINEAR);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_S,gl.CLAMP_TO_EDGE);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_T,gl.CLAMP_TO_EDGE);this.viewProgram=program;return true;
      }catch(error){if(program)gl.deleteProgram(program);if(this.viewTexture)gl.deleteTexture(this.viewTexture);this.viewTexture=null;this.viewCacheDisabled=true;return false;}
      finally{if(vertex)gl.deleteShader(vertex);if(fragment)gl.deleteShader(fragment);}
    }
    captureView(){
      if(!this.canCaptureView()||!this.setupViewCache())return;
      const gl=this.gl;gl.activeTexture(gl.TEXTURE0);gl.bindTexture(gl.TEXTURE_2D,this.viewTexture);
      // The renderer's alpha:false default framebuffer has no alpha channel.
      try{gl.copyTexImage2D(gl.TEXTURE_2D,0,gl.RGB,0,0,this.canvas.width,this.canvas.height,0);const error=gl.getError?.();if(error){this.viewCacheError=error;this.viewCacheDisabled=true;this.invalidateViewCache();return;}}
      catch(error){this.viewCacheDisabled=true;this.invalidateViewCache();return;}
      this.viewSnapshot={dataset:this.displayDataset,nodes:this.displayDataset.nodeCount,edges:this.displayDataset.edgeCount,node:this.selected??-1,edge:this.selectedEdge??-1,showEdges:this.showEdges,width:this.width,height:this.height,pixelWidth:this.canvas.width,pixelHeight:this.canvas.height,dpr:this.dpr,x:this.camera.x,y:this.camera.y,scale:this.camera.scale};
    }
    drawViewCache(){
      const snapshot=this.viewSnapshot;if(!snapshot)return false;
      if(!this.sameViewData(snapshot)){this.invalidateViewCache();return false;}
      const ratio=this.camera.scale/snapshot.scale,min=Math.min(this.width,this.height),halfX=this.width/(min*snapshot.scale),halfY=this.height/(min*snapshot.scale);
      if(ratio<2/3||ratio>1.5||Math.abs(this.camera.x-snapshot.x)>halfX*.35||Math.abs(this.camera.y-snapshot.y)>halfY*.35)return false;
      const gl=this.gl,l=this.viewLocations;gl.useProgram(this.viewProgram);gl.disableVertexAttribArray(this.locations.position);gl.disableVertexAttribArray(this.pointLocations.position);gl.disableVertexAttribArray(this.cacheLocations.position);gl.enableVertexAttribArray(l.position);gl.bindBuffer(gl.ARRAY_BUFFER,this.quadBuffer);gl.vertexAttribPointer(l.position,2,gl.FLOAT,false,0,0);gl.uniform2f(l.scale,ratio,ratio);gl.uniform2f(l.offset,(snapshot.x-this.camera.x)*min/this.width*this.camera.scale,(snapshot.y-this.camera.y)*min/this.height*this.camera.scale);gl.activeTexture(gl.TEXTURE0);gl.bindTexture(gl.TEXTURE_2D,this.viewTexture);gl.uniform1i(l.layer,0);gl.blendFunc(gl.ONE,gl.ONE_MINUS_SRC_ALPHA);gl.drawArrays(gl.TRIANGLE_STRIP,0,4);this.usedViewCache=true;return true;
    }
    buildEdgeCache(){
      const gl=this.gl,l=this.locations,count=this.displayDataset.edgeCount;
      const paint=this.canvasPaint;
      // Sparse first batches need readable lines. Rebuild only when density
      // crosses a power-of-two bucket; otherwise append the new line segments.
      const bucket=Math.max(0,Math.floor(Math.log2(Math.max(1,count/800))));
      const opacity=Math.max(paint.minimumEdgeOpacity,paint.edgeOpacity/Math.sqrt(2**bucket));
      const bounds=this.nodeBounds,edited=this.manualPositions?.size&&bounds,frame=this.activeRegions?.fitBounds;
      const extent=[Math.max(1,frame?Math.abs(frame.x)+frame.rx:0,edited?Math.max(Math.abs(bounds.minX),Math.abs(bounds.maxX)):0)*1.05,
        Math.max(1,frame?Math.abs(frame.y)+frame.ry:0,edited?Math.max(Math.abs(bounds.minY),Math.abs(bounds.maxY)):0)*1.05];
      const rebuild=this.cachedDataset!==this.displayDataset||this.cacheOpacity!==opacity||this.cachedRelations>count||extent.some((value,i)=>value!==this.cacheExtent?.[i]);
      this.cacheExtent=extent;
      const first=rebuild?0:this.cachedRelations;
      if(!count){this.cachedDataset=null;this.cachedRelations=0;return;}
      if(first===count)return;
      gl.bindFramebuffer(gl.FRAMEBUFFER,this.cacheFramebuffer);gl.viewport(0,0,this.cacheSize,this.cacheSize);
      if(rebuild){gl.clearColor(0,0,0,0);gl.clear(gl.COLOR_BUFFER_BIT);}
      gl.useProgram(this.program);if(this.viewLocations)gl.disableVertexAttribArray(this.viewLocations.position);gl.disableVertexAttribArray(this.cacheLocations.position);gl.disableVertexAttribArray(this.pointLocations.position);gl.enableVertexAttribArray(l.position);gl.bindBuffer(gl.ARRAY_BUFFER,this.edgeBuffer);gl.vertexAttribPointer(l.position,2,gl.FLOAT,false,0,0);gl.uniform2f(l.center,0,0);gl.uniform2f(l.scale,1/extent[0],1/extent[1]);gl.uniform1i(l.point,false);gl.uniform4f(l.color,...paint.vectors.edge,opacity);
      // RGB is premultiplied in the texture, while alpha must remain alpha,
      // not alpha squared. draw() composites that texture with ONE below.
      gl.blendFuncSeparate(gl.SRC_ALPHA,gl.ONE_MINUS_SRC_ALPHA,gl.ONE,gl.ONE_MINUS_SRC_ALPHA);
      gl.drawArrays(gl.LINES,first*2,(count-first)*2);gl.bindFramebuffer(gl.FRAMEBUFFER,null);
      // Keep subpixel lines when the world-space layer is minified on screen.
      gl.bindTexture(gl.TEXTURE_2D,this.cacheTexture);gl.generateMipmap(gl.TEXTURE_2D);
      this.cachedDataset=this.displayDataset;this.cachedRelations=count;this.cacheOpacity=opacity;
    }
    reset(){
      if(this.smartScene){this.selected=-1;this.selectedEdge=-1;this.regionSelection=null;this.clearHover();}
      this.camera=new Camera();if(this.activeRegions)this.fitRegion(this.activeRegions.fitBounds);this.requestDraw();
    }
    zoom(factor){if(!Number.isFinite(factor)||factor<=0)return;this.camera.zoomAt(factor,this.width/2,this.height/2,this.width,this.height);this.requestDraw();}
    requestDraw(){if(!this.pendingFrame&&!this.destroyed)this.pendingFrame=requestAnimationFrame(()=>{this.flushNodeMove();this.pendingFrame=0;this.draw();});}
    draw(){
      if(this.destroyed||this.lost)return;
      const theme=this.canvasPaint.vectors;
      const started=performance.now(),gl=this.gl,l=this.locations,min=Math.min(this.width,this.height);gl.viewport(0,0,this.canvas.width,this.canvas.height);gl.clearColor(...theme.background,1);gl.clear(gl.COLOR_BUFFER_BIT);this.usedViewCache=false;
      if(this.groupOverview||this.drawViewCache()){this.finishFrame(started);return;}
      const active=this.smallSession&&this.hovered>=0?this.hovered:this.selected;
      const focus=this.smallSession&&active>=0?new Set([active]):null;
      if(focus){const id=this.displayDataset.records[active]?.id;for(const edge of this.displayDataset.edges)if(edge.subject_id===id||edge.object_id===id){focus.add(this.displayDataset.nodeIndex.get(edge.subject_id));focus.add(this.displayDataset.nodeIndex.get(edge.object_id));}}
      this.focusIndex=active;this.focusNodes=focus;
      if(this.viewLocations)gl.disableVertexAttribArray(this.viewLocations.position);gl.useProgram(this.program);gl.disableVertexAttribArray(this.pointLocations.position);gl.uniform2f(l.center,this.camera.x,this.camera.y);gl.uniform2f(l.scale,min/this.width*this.camera.scale,min/this.height*this.camera.scale);
      const showCurves=this.displayDataset.edgeCount>0&&this.displayDataset.edgeCount<=curveEdgeLimit&&this.strokeBuffer;
      if(this.backgroundEdges&&showCurves){this.drawStrokes(0,this.displayDataset.edgeCount);
        // A certified small scene can reveal one-hop structure without a force
        // animation. The large-session path never scans edges for focus styling.
        if(this.smallSession&&active>=0){const id=this.displayDataset.records[active]?.id;
          this.displayDataset.edges.forEach((edge,i)=>{if(edge.subject_id===id||edge.object_id===id)this.drawStrokes(i,1,true);});}
      }else if(this.backgroundEdges&&this.displayDataset.edgeCount){
        const c=this.cacheLocations;gl.useProgram(this.cacheProgram);
        gl.uniform1f(c.opacity,this.selected>=0||this.selectedEdge>=0 ? .38 : 1);
        gl.disableVertexAttribArray(l.position);gl.enableVertexAttribArray(c.position);gl.bindBuffer(gl.ARRAY_BUFFER,this.quadBuffer);gl.vertexAttribPointer(c.position,2,gl.FLOAT,false,0,0);gl.uniform2f(c.center,this.camera.x,this.camera.y);gl.uniform2f(c.scale,min/this.width*this.camera.scale,min/this.height*this.camera.scale);gl.uniform2f(c.extent,...this.cacheExtent);gl.activeTexture(gl.TEXTURE0);gl.bindTexture(gl.TEXTURE_2D,this.cacheTexture);gl.uniform1i(c.layer,0);gl.blendFunc(gl.ONE,gl.ONE_MINUS_SRC_ALPHA);gl.drawArrays(gl.TRIANGLE_STRIP,0,4);
      }
      if(this.showEdges&&this.selectedEdge>=0&&this.selectedEdge<this.displayDataset.edgeCount){
        if(showCurves)this.drawStrokes(this.selectedEdge,1,true);else{
        gl.useProgram(this.program);gl.blendFunc(gl.SRC_ALPHA,gl.ONE_MINUS_SRC_ALPHA);gl.disableVertexAttribArray(this.cacheLocations.position);gl.enableVertexAttribArray(l.position);gl.bindBuffer(gl.ARRAY_BUFFER,this.edgeBuffer);gl.vertexAttribPointer(l.position,2,gl.FLOAT,false,0,0);gl.uniform1i(l.point,false);gl.uniform4f(l.color,...theme.selected,1);gl.drawArrays(gl.LINES,this.selectedEdge*2,2);
        }
      }
      const size=this.nodeScreenSize(0);
      const smoothPoints=size>=4,p=smoothPoints?this.pointLocations:l;
      gl.useProgram(smoothPoints?this.pointProgram:this.program);gl.blendFunc(gl.SRC_ALPHA,gl.ONE_MINUS_SRC_ALPHA);gl.disableVertexAttribArray(this.cacheLocations.position);gl.disableVertexAttribArray(l.position);gl.enableVertexAttribArray(p.position);gl.bindBuffer(gl.ARRAY_BUFFER,this.groupedNodeBuffer);gl.vertexAttribPointer(p.position,2,gl.FLOAT,false,0,0);gl.uniform2f(p.center,this.camera.x,this.camera.y);gl.uniform2f(p.scale,min/this.width*this.camera.scale,min/this.height*this.camera.scale);gl.uniform1f(p.size,size*this.dpr+(smoothPoints?2:0));
      if(smoothPoints){
        gl.uniform1i(p.ring,false);gl.uniform1f(p.outline,size>=5?tokens.nodeOutlineWidth*this.dpr:0);
        if(p.outlineColor!=null)gl.uniform3f(p.outlineColor,...theme.outline);
      }else gl.uniform1i(l.point,true);
      if(this.useNodeColorBuffer){
        gl.bindBuffer(gl.ARRAY_BUFFER,this.nodeColorBuffer);gl.enableVertexAttribArray(p.typeColor);gl.vertexAttribPointer(p.typeColor,3,gl.UNSIGNED_BYTE,true,0,0);
        gl.uniform1i(p.vertexColor,true);gl.uniform4f(p.color,0,0,0,1);gl.drawArrays(gl.POINTS,0,this.displayDataset.nodeCount);
        gl.uniform1i(p.vertexColor,false);gl.disableVertexAttribArray(p.typeColor);
      }else for(const range of this.nodeRanges){if(this.smallSession)gl.uniform1f(p.size,smallNodeSize(range.size,this.camera.scale)*this.dpr+2);gl.uniform4f(p.color,...range.color,focus ? .12 : this.smallSession ? tokens.nodeOpacity : 1);gl.drawArrays(gl.POINTS,range.first,range.count);}
      if(focus){gl.bindBuffer(gl.ARRAY_BUFFER,this.nodeBuffer);gl.vertexAttribPointer(p.position,2,gl.FLOAT,false,0,0);for(const i of focus){gl.uniform1f(p.size,this.nodeScreenSize(i)*this.dpr+2);gl.uniform4f(p.color,...Array.from(nodeRGB(this.displayDataset.records[i]),v=>v/255),1);gl.drawArrays(gl.POINTS,i,1);}}
      if(active>=0&&active<this.displayDataset.nodeCount){const ring=this.pointLocations;gl.useProgram(this.pointProgram);gl.disableVertexAttribArray(p.position);gl.enableVertexAttribArray(ring.position);gl.bindBuffer(gl.ARRAY_BUFFER,this.nodeBuffer);gl.vertexAttribPointer(ring.position,2,gl.FLOAT,false,0,0);gl.uniform2f(ring.center,this.camera.x,this.camera.y);gl.uniform2f(ring.scale,min/this.width*this.camera.scale,min/this.height*this.camera.scale);gl.uniform1i(ring.ring,true);gl.uniform1f(ring.outline,0);gl.uniform1f(ring.size,((this.smallSession?this.nodeScreenSize(active):size)+8)*this.dpr+2);gl.uniform4f(ring.color,...theme.selected,1);gl.drawArrays(gl.POINTS,active,1);}
      if(this.viewStableFrames++>0)this.captureView();this.finishFrame(started);
    }
    finishFrame(started){this.drawLabels();this.drawnNodes=this.displayDataset.nodeCount;this.drawnEdges=this.showEdges?this.displayDataset.edgeCount:0;this.durations.push(performance.now()-started);if(this.durations.length>600)this.durations.shift();}
    drawRelationDirections(ctx,d,positions){
      const paint=this.canvasPaint;
      const project=index=>this.camera.worldToScreen(positions[index*2],positions[index*2+1],this.width,this.height);
      const curved=d.edgeCount<=curveEdgeLimit;
      const arrow=edge=>{
        const target=d.nodeIndex.get(edge.object_id);
        const [ax,ay]=project(d.nodeIndex.get(edge.subject_id)),[bx,by]=project(target);
        const [cx,cy]=curved?curveControlPoint(ax,ay,bx,by):[(ax+bx)/2,(ay+by)/2];
        return traceArrow(ctx,ax,ay,bx,by,cx,cy,this.nodeScreenSize(target)/2,this.width,this.height);
      };
      const selected=d.edges[this.selectedEdge];
      const focusId=this.focusNodes?d.records[this.focusIndex]?.id:null;
      const highlighted=selected?[selected]:[];
      if(curved&&this.backgroundEdges){
        ctx.beginPath();let drawn=0;
        for(const edge of d.edges){
          if(edge===selected)continue;
          if(focusId&&(edge.subject_id===focusId||edge.object_id===focusId))highlighted.push(edge);
          else if(arrow(edge)&&++drawn===400)break;
        }
        ctx.fillStyle=paint.edge;ctx.globalAlpha=this.curveOpacity;ctx.fill();
        ctx.globalAlpha=1;
      }
      if(highlighted.length){ctx.beginPath();highlighted.forEach(arrow);ctx.fillStyle=paint.selected;ctx.fill();}
    }
    drawRegionLinks(ctx,regions){
      const project=area=>this.camera.worldToScreen(area.x,area.y,this.width,this.height);
      const related=new Map();
      ctx.save();ctx.lineCap='round';
      for(const {from,to,count} of regions.connections(this.displayDataset)){
        const [x,y]=project(from),[u,v]=project(to);
        const weight=Math.min(1,Math.log2(1+count)/10);
        const active=this.hoverType===from.type||this.hoverType===to.type;
        if(active)related.set(this.hoverType===from.type?to.type:from.type,count);
        ctx.strokeStyle=active?this.canvasPaint.selected:this.canvasPaint.edge;
        ctx.lineWidth=(active?2:1)+3*weight;
        ctx.globalAlpha=this.hoverType===undefined?.23+.4*weight:active?.9:.08;
        ctx.beginPath();ctx.moveTo(x,y);
        ctx.quadraticCurveTo((x+u)/2+(v-y)*.12,(y+v)/2-(u-x)*.12,u,v);ctx.stroke();
      }
      ctx.restore();
      return related;
    }
    drawTypeOverview(ctx,regions){
      const areas=regions.areas(),paint=this.canvasPaint,unit=this.camera.unit(this.width,this.height);
      const related=this.showEdges?this.drawRegionLinks(ctx,regions):null;
      ctx.save();ctx.textBaseline='middle';
      for(const area of areas){
        const [x,y]=this.camera.worldToScreen(area.x,area.y,this.width,this.height);
        const w=Math.min(208,area.rx*unit*2),h=Math.min(68,area.ry*unit*2);
        const left=x-w/2,top=y-h/2,right=left+w,bottom=top+h;
        if(right<0||left>this.width||bottom<0||top>this.height||w<26||h<18)continue;
        const more=area.type===null,compact=w<156||h<52;
        const color=more?paint.selected:'rgb('+Array.from(nodeRGB({type:area.type})).join(',')+')';
        const name=more?'更多类型':this.regionTypeLabel?.(area.type)||area.type||'未知类型';
        ctx.beginPath();ctx.roundRect(left,top,w,h,Math.min(12,h/3));
        ctx.fillStyle=paint.background;ctx.fill();
        ctx.fillStyle=color;ctx.globalAlpha=.055;ctx.fill();ctx.globalAlpha=.45;
        const active=this.hoverType===area.type,links=related?.get(area.type);
        if(active||links)ctx.globalAlpha=1;
        ctx.lineWidth=active?2:1;ctx.strokeStyle=active||links?paint.selected:color;ctx.stroke();ctx.globalAlpha=1;
        const marker=compact?5:Math.min(15,5+Math.log2(area.count+1)*.8);
        const mx=left+(compact?13:29);
        ctx.beginPath();ctx.arc(mx,y,marker,0,Math.PI*2);ctx.fillStyle=color;ctx.fill();
        const tx=left+(compact?24:55),room=right-tx-(compact?6:24);
        const fit=text=>{
          if(ctx.measureText(text).width<=room)return text;
          while(text.length&&ctx.measureText(text+'…').width>room)text=text.slice(0,-1);
          return text?text+'…':'';
        };
        ctx.font='600 '+(compact?13:16)+'px "Microsoft YaHei",sans-serif';
        ctx.fillStyle=paint.selectedText;ctx.fillText(fit(name),tx,y-(h>=40?10:0));
        if(h>=40){
          ctx.font='12px "Microsoft YaHei",sans-serif';ctx.fillStyle=paint.text;
          const count=area.count.toLocaleString();
          const detail=links?links.toLocaleString()+' 条关系':more?area.typeCount.toLocaleString()+' 类'+(compact?'':' · '+count+' 个实体'):count+' 个实体';
          if(links)ctx.fillStyle=paint.selected;
          ctx.fillText(fit(detail),tx,y+11);
        }
        if(!compact){ctx.fillStyle=paint.text;ctx.font='18px sans-serif';ctx.fillText('›',right-18,y);}
        this.labelTargets.push({left,right,top,bottom,area});
      }
      ctx.restore();
      return this.labelTargets;
    }
    drawRegionAreas(ctx,regions){
      if(this.groupOverview)return this.drawTypeOverview(ctx,regions);
      const camera=this.camera,unit=camera.unit(this.width,this.height),occupied=[];
      const areas=this.typeFilter!=null?[regions.areaForType(this.typeFilter)].filter(Boolean):[...regions.areas()];
      if(this.typeFilter==null&&camera.scale>=6&&areas.some(area=>area.type===null)){
        const [left,top]=camera.screenToWorld(0,0,this.width,this.height);
        const [right,bottom]=camera.screenToWorld(this.width,this.height,this.width,this.height);
        areas.push(...regions.visibleSubregions({left,right,bottom,top},24));
      }
      const dark=this.activeCanvasTone==='dark',paint=this.canvasPaint;
      ctx.save();
      for(const area of areas){
        const [x,y]=camera.worldToScreen(area.x,area.y,this.width,this.height),rx=area.rx*unit,ry=area.ry*unit;
        if(!area.count||rx<6||ry<6||x+rx<0||x-rx>this.width||y+ry<0||y-ry>this.height)continue;
        const color=area.type===null?(dark?'#aecad3':'#577880'):'rgb('+Array.from(nodeRGB({type:area.type})).join(',')+')';
        if(!this.smartScene){
          ctx.beginPath();ctx.ellipse(x,y,rx,ry,0,0,2*Math.PI);
          ctx.fillStyle=color;ctx.globalAlpha=dark?.10:.065;ctx.fill();
          ctx.strokeStyle=color;ctx.globalAlpha=dark?.42:.31;ctx.lineWidth=1;ctx.stroke();
        }
        if(rx<25||ry<15)continue;
        let left=Math.max(5,x-rx*.70),top=Math.max(4,y-ry*.75);
        if(left>=this.width-35||top>=this.height-20)continue;
        const room=Math.min(rx*1.42,this.width-left-7);
        const name=area.type===null?'更多类型':this.regionTypeLabel?.(area.type)||String(area.type||'未知类型').split(/[\/#]/).pop();
        const text=area.type===null?name+' · '+area.typeCount.toLocaleString()+' 类':name+' · '+area.count.toLocaleString();
        const drill=this.smartScene&&(area.type===null||rx<this.width*.4&&ry<this.height*.42);
        ctx.font=drill?'600 14px "Microsoft YaHei",sans-serif':'600 12px "Microsoft YaHei",sans-serif';
        let label=text;
        if(ctx.measureText(text).width>room-14){
          label=text.slice(0,32);
          while(label.length>1&&ctx.measureText(label+'…').width>room-14)label=label.slice(0,-1);
          label+='…';
        }
        if(drill)label+='  ›';
        const width=ctx.measureText(label).width+(drill?22:14),height=drill?32:19;
        if(drill&&area.type!==null){left=Math.max(4,x-width/2);top=Math.max(4,y-height/2);}
        const right=left+width,bottom=top+height;
        if(right>this.width-2||occupied.some(box=>left<box.right+3&&right+3>box.left&&top<box.bottom+2&&bottom+2>box.top))continue;
        ctx.globalAlpha=.97;ctx.fillStyle=paint.background;ctx.beginPath();ctx.roundRect(left,top,width,height,drill?8:5);ctx.fill();
        if(drill){
          ctx.strokeStyle=color;ctx.globalAlpha=.8;ctx.stroke();
          this.labelTargets.push({left,right,top,bottom,area});
        }
        ctx.globalAlpha=1;ctx.fillStyle=paint.selectedText;ctx.textBaseline='middle';ctx.fillText(label,left+(drill?11:7),top+height/2);
        occupied.push({left,right,top,bottom});
      }
      ctx.restore();
      return occupied;
    }
    fitDirectLinks(edges){
      if(!edges.length)return;
      const d=this.displayDataset,p=this.renderPositions||d.positions;
      const bounds={minX:Infinity,maxX:-Infinity,minY:Infinity,maxY:-Infinity};
      for(const e of edges)for(const id of [e.subject_id,e.object_id]){
        const i=d.nodeIndex.get(id)*2;
        includeNodeInBounds(bounds,p[i],p[i+1]);
      }
      const {minX,maxX,minY,maxY}=bounds;
      const unit=Math.min(this.width,this.height)/2;
      const scale=Math.min(24,this.width*.72/(unit*(maxX-minX)),this.height*.68/(unit*(maxY-minY)));
      this.camera.x=(minX+maxX)/2;this.camera.y=(minY+maxY)/2;this.camera.scale=Math.max(.15,scale);
    }
    selectedRegionEdges(data){
      const row=data.records[this.selected];
      if(!this.showEdges||!row||!data.edgeCount||!root.GraphExploration)return [];
      let selection=this.regionSelection;
      if(selection?.dataset!==data||selection.id!==row.id)
        selection=this.regionSelection={dataset:data,id:row.id,edgeCount:-1,records:[],pending:false};
      if(!selection.pending&&selection.edgeCount!==data.edgeCount){
        selection.pending=true;
        data.getNeighborIndexAsync().then(index=>{
          if(this.destroyed||this.regionSelection!==selection||data.records[this.selected]!==row)return;
          selection.records=index.focus(row.id,{hops:1,maxNodes:65,maxEdges:64,maxScannedEdges:384}).edgeRecords;
          if(this.smartScene&&selection.edgeCount<0&&this.showEdges)this.fitDirectLinks(selection.records);
          selection.edgeCount=data.edgeCount;this.requestDraw();
        }).catch(()=>{
          selection.edgeCount=data.edgeCount;
        }).finally(()=>{selection.pending=false;});
      }
      return selection.records;
    }
    drawRegionSelection(ctx,data,positions){
      const selectedEdge=this.smartScene&&this.showEdges&&data.edges[this.selectedEdge];
      const edges=selectedEdge?[selectedEdge]:this.selectedRegionEdges(data),related=new Set();
      if(!edges.length&&!(this.smartScene&&this.showEdges&&this.selected>=0))return related;
      const project=i=>this.camera.worldToScreen(positions[i*2],positions[i*2+1],this.width,this.height);
      const curved=data.edgeCount<=curveEdgeLimit;
      ctx.save();ctx.lineCap='round';ctx.strokeStyle=ctx.fillStyle=this.canvasPaint.selected;
      for(const edge of edges){
        const a=data.nodeIndex.get(edge.subject_id),b=data.nodeIndex.get(edge.object_id);
        if(a===undefined||b===undefined||a===b)continue;
        const [ax,ay]=project(a),[bx,by]=project(b);
        const cross=this.activeRegions&&String(data.records[a].type||'')!==String(data.records[b].type||'');
        const [cx,cy]=curved?curveControlPoint(ax,ay,bx,by):[(ax+bx)/2,(ay+by)/2];
        ctx.globalAlpha=1;ctx.lineWidth=tokens.selectedEdgeWidth;ctx.setLineDash(cross?[7,4]:[]);
        ctx.beginPath();ctx.moveTo(ax,ay);
        if(curved)ctx.quadraticCurveTo(cx,cy,bx,by);
        else ctx.lineTo(bx,by);
        ctx.stroke();
        ctx.beginPath();
        const radius=this.smartScene?Math.max(6,this.nodeScreenSize(b)/2):this.nodeScreenSize(b)/2;
        if(traceArrow(ctx,ax,ay,bx,by,cx,cy,radius,this.width,this.height))ctx.fill();
        if(a!==this.selected)related.add(a);
        if(b!==this.selected)related.add(b);
      }
      ctx.setLineDash([]);ctx.globalAlpha=1;
      for(const index of selectedEdge?related:[this.selected,...related]){
        const [x,y]=project(index);ctx.beginPath();ctx.arc(x,y,Math.max(this.smartScene?6:3,this.nodeScreenSize(index)/2),0,Math.PI*2);
        ctx.fillStyle='rgb('+Array.from(nodeRGB(data.records[index])).join(',')+')';ctx.fill();
        ctx.strokeStyle=this.canvasPaint.background;ctx.lineWidth=1;ctx.stroke();
        if(this.smartScene&&index===this.selected){
          ctx.beginPath();ctx.arc(x,y,10,0,Math.PI*2);ctx.strokeStyle=this.canvasPaint.selected;ctx.lineWidth=2;ctx.stroke();
        }
      }
      ctx.restore();
      return related;
    }
    drawLabels(){
      this.labelTargets=[];
      const ctx=this.labelContext,d=this.displayDataset,positions=this.renderPositions||d.positions;ctx.setTransform(this.dpr,0,0,this.dpr,0,0);ctx.clearRect(0,0,this.width,this.height);
      const focused=this.directFocus;
      if(focused){ctx.save();ctx.globalAlpha=.88;ctx.fillStyle=this.canvasPaint.background;ctx.fillRect(0,0,this.width,this.height);ctx.restore();}
      const regions=this.activeRegions,occupied=regions&&!focused?this.drawRegionAreas(ctx,regions):[],areaLabels=occupied.length;
      if(this.explorationFocus){this.drawExplorationFocus(ctx,positions);return;}
      if(this.backgroundEdges&&d.edgeCount&&(d.edgeCount<=curveEdgeLimit||this.selectedEdge>=0))this.drawRelationDirections(ctx,d,positions);
      // Small scenes already emphasize incident curves in WebGL. For larger
      // scenes reuse the bounded neighbor index in either layout.
      const regionNeighbors=focused||(regions||!this.smallSession)&&this.selected>=0?this.drawRegionSelection(ctx,d,positions):null;
      if(this.showLabels===false||this.width<16||this.height<24)return;
      const paint=this.canvasPaint;
      ctx.font=focused?'600 14px "Microsoft YaHei",sans-serif':'12px "Microsoft YaHei",sans-serif';ctx.fillStyle=paint.text;
      if(this.smallSession&&!regions){this.drawSmallLabels(ctx,positions);return;}
      const small=d.nodeCount<=800,budget=(small?50:70)+areaLabels;
      const label=(i,selected=false)=>{
        const [x,y]=this.camera.worldToScreen(positions[i*2],positions[i*2+1],this.width,this.height);
        if(!selected&&(x<0||x>this.width||y<0||y>this.height))return;
        let text=String(d.records[i].text||d.records[i].id).slice(0,45),width=ctx.measureText(text).width;
        if(width>this.width-8){while(text.length&&ctx.measureText(text+'…').width>this.width-8)text=text.slice(0,-1);text+='…';width=ctx.measureText(text).width;}
        const anchor=focused&&x+width+14>this.width?x-width-12:x+8;
        const left=selected?Math.max(4,Math.min(anchor,this.width-width-4)):anchor,top=selected?Math.max(4,Math.min(y-19,this.height-20)):y-19;
        if(!selected&&(left<4||left+width>this.width-4||top<4||top+16>this.height-4||occupied.some(box=>left<box.right+4&&left+width+4>box.left&&top<box.bottom+4&&top+20>box.top)))return;
        if(selected){ctx.shadowColor=paint.background;ctx.shadowBlur=4;ctx.fillStyle=paint.selectedText;}
        drawName(ctx,text,left,top+12,paint);occupied.push({left,right:left+width,top,bottom:top+16});
        if(this.smartScene)this.labelTargets.push({left,right:left+width,top,bottom:top+16,index:i});
        if(selected){ctx.shadowBlur=0;ctx.fillStyle=paint.text;}
      };
      // Reserve the selected name first. Sampling and accepted labels stay
      // bounded even when close zoom leaves most candidates off screen.
      if(this.selected>=0&&this.selected<d.nodeCount)label(this.selected,true);
      if(regionNeighbors){
        let count=0;
        for(const index of regionNeighbors){if(count++>=12)break;label(index);}
      }
      if(focused){
        const edges=this.directEdges();
        ctx.font='12px "Microsoft YaHei",sans-serif';ctx.fillStyle=paint.selected;
        if(!edges.length&&(!d.edgeCount||this.regionSelection?.edgeCount===d.edgeCount)){
          ctx.fillStyle=paint.text;
          drawName(ctx,'当前已加载范围内无直连关系',12,24,paint);
        }
        for(const edge of edges.slice(0,12)){
          const a=d.nodeIndex.get(edge.subject_id)*2,b=d.nodeIndex.get(edge.object_id)*2;
          const [ax,ay]=this.camera.worldToScreen(positions[a],positions[a+1],this.width,this.height);
          const [bx,by]=this.camera.worldToScreen(positions[b],positions[b+1],this.width,this.height);
          const [cx,cy]=d.edgeCount<=curveEdgeLimit?curveControlPoint(ax,ay,bx,by):[(ax+bx)/2,(ay+by)/2];
          const text=String(edge.type_label||this.regionTypeLabel?.(edge.type)||edge.type||'关系').slice(0,18);
          const w=ctx.measureText(text).width,left=(ax+2*cx+bx)/4-w/2,top=(ay+2*cy+by)/4-9;
          if(Math.hypot(ax-bx,ay-by)<w+50||occupied.some(box=>left<box.right+5&&left+w+5>box.left&&top<box.bottom+4&&top+21>box.top))continue;
          drawName(ctx,text,left,top+13,paint);occupied.push({left,right:left+w,top,bottom:top+18});
          this.labelTargets.push({left,right:left+w,top,bottom:top+18,edge});
        }
      }else if(!this.groupOverview&&(small||this.camera.scale>8||this.smartScene)){
        const stride=small?1:Math.max(1,Math.ceil(d.nodeCount/12000));
        const limit=this.smartScene?Math.min(budget,areaLabels+Math.max(6,Math.floor(this.width*this.height/42000))):budget;
        for(let i=0;i<d.nodeCount&&occupied.length<limit;i+=stride)if(i!==this.selected&&!regionNeighbors?.has(i))label(i);
      }
    }
    drawExplorationFocus(ctx,positions){
      const focus=this.explorationFocus,d=this.displayDataset;if(focus.dataset!==d)return;
      const paint=this.canvasPaint;
      const project=index=>this.camera.worldToScreen(positions[index*2],positions[index*2+1],this.width,this.height);
      const radius=index=>this.nodeScreenSize(index)/2;
      ctx.save();ctx.globalAlpha=1;ctx.lineCap='round';
      if(this.showEdges){
        const selected=d.edges[this.selectedEdge]?.id;
        for(const [id,[a,b]] of focus.edgeEndpoints){
          const [ax,ay]=project(a),[bx,by]=project(b),[cx,cy]=curveControlPoint(ax,ay,bx,by);
          ctx.beginPath();ctx.moveTo(ax,ay);ctx.quadraticCurveTo(cx,cy,bx,by);
          const active=id===selected;
          ctx.strokeStyle=active?paint.selected:paint.edge;ctx.lineWidth=active?tokens.selectedEdgeWidth:tokens.edgeWidth;
          ctx.globalAlpha=active?1:paint.edgeOpacity;ctx.stroke();
          ctx.beginPath();
          if(traceArrow(ctx,ax,ay,bx,by,cx,cy,radius(b),this.width,this.height)){
            ctx.fillStyle=ctx.strokeStyle;ctx.fill();
          }
        }
      }
      ctx.globalAlpha=1;
      for(const index of focus.nodeIndices){const [x,y]=project(index);ctx.beginPath();ctx.arc(x,y,radius(index),0,Math.PI*2);ctx.fillStyle='rgb('+Array.from(nodeRGB(d.records[index])).join(',')+')';ctx.fill();ctx.strokeStyle=paint.outline;ctx.lineWidth=tokens.nodeOutlineWidth;ctx.stroke();}
      if(focus.nodeIndices.includes(this.selected)){const [x,y]=project(this.selected);ctx.beginPath();ctx.arc(x,y,radius(this.selected)+4,0,Math.PI*2);ctx.strokeStyle=paint.selected;ctx.lineWidth=2;ctx.stroke();}
      if(this.showLabels!==false&&this.width>=16&&this.height>=24){
        const occupied=[],order=focus.nodeIndices.includes(this.selected)?[this.selected,...focus.nodeIndices.filter(index=>index!==this.selected)]:focus.nodeIndices;let candidates=0;
        ctx.font='12px "Microsoft YaHei",sans-serif';
        for(const index of order){
          if(candidates++>=20)break;const [x,y]=project(index);if(x<0||x>this.width||y<0||y>this.height)continue;
          const selected=index===this.selected,row=d.records[index];let text=String(row.text||row.id).slice(0,45),width=ctx.measureText(text).width;
          if(width>this.width-8){while(text.length&&ctx.measureText(text+'…').width>this.width-8)text=text.slice(0,-1);text+='…';width=ctx.measureText(text).width;}
          const left=selected?Math.max(4,Math.min(x+radius(index)+5,this.width-width-4)):x+radius(index)+5,top=selected?Math.max(4,Math.min(y-19,this.height-20)):y-19;
          if(!selected&&(left<4||left+width>this.width-4||top<4||top+16>this.height-4||occupied.some(box=>left<box.right+4&&left+width+4>box.left&&top<box.bottom+4&&top+20>box.top)))continue;
          ctx.fillStyle=selected?paint.selectedText:paint.text;
          drawName(ctx,text,left,top+12,paint);occupied.push({left,right:left+width,top,bottom:top+16});
        }
      }
      ctx.restore();
    }
    nodeScreenSize(index){
      if(this.smallSession)return smallNodeSize(this.nodeSizes?.[index]||16,this.camera.scale);
      const count=this.displayDataset.nodeCount;
      if(count<=200)return 14;
      const minimum=count<=800?10:count<=denseNodeThreshold?4:3;
      return Math.min(10,Math.max(minimum,Math.sqrt(this.camera.scale)*2));
    }
    drawSmallLabels(ctx,positions){
      const d=this.displayDataset,occupied=[],centers=d.records.map((_,i)=>this.camera.worldToScreen(positions[i*2],positions[i*2+1],this.width,this.height)),order=d.records.map((_,i)=>i);
      const paint=this.canvasPaint;
      const active=this.hovered>=0?this.hovered:this.selected;
      if(active>=0){order.sort((a,b)=>Number(this.focusNodes?.has(b))-Number(this.focusNodes?.has(a)));order.splice(order.indexOf(active),1);order.unshift(active);}
      const overlaps=(a,b,gap=3)=>a.left<b.right+gap&&a.right+gap>b.left&&a.top<b.bottom+gap&&a.bottom+gap>b.top;
      for(const i of order){
        if(occupied.length>=(d.nodeCount<=20?80:20))break;const [x,y]=centers[i],selected=i===active;if(!selected&&(x<0||x>this.width||y<0||y>this.height))continue;
        ctx.font=(selected?'600 ':'')+(root.GraphAppearance?.labelSize?.(d.nodeCount)||12)+'px "Microsoft YaHei",sans-serif';
        let text=String(d.records[i].text||d.records[i].id).slice(0,45),maxWidth=Math.min(selected?340:142,this.width-12);
        if(ctx.measureText(text).width>maxWidth){while(text.length&&ctx.measureText(text+'…').width>maxWidth)text=text.slice(0,-1);text+='…';}
        const radius=this.nodeScreenSize(i)/2,width=ctx.measureText(text).width,candidates=[[x+radius+5,y-8],[x-width/2,y+radius+5],[x-width/2,y-radius-21],[x-radius-width-5,y-8]];
        for(let [left,top] of candidates){
          if(selected){left=Math.max(4,Math.min(left,this.width-width-4));top=Math.max(4,Math.min(top,this.height-20));}
          const box={left,right:left+width,top,bottom:top+16};
          if(!selected&&(left<4||box.right>this.width-4||top<4||box.bottom>this.height-4||occupied.some(other=>overlaps(box,other))||centers.some(([nx,ny],j)=>j!==i&&overlaps(box,{left:nx-this.nodeScreenSize(j)/2,right:nx+this.nodeScreenSize(j)/2,top:ny-this.nodeScreenSize(j)/2,bottom:ny+this.nodeScreenSize(j)/2},1))))continue;
          ctx.globalAlpha=this.focusNodes&&!this.focusNodes.has(i) ? .12 : 1;ctx.fillStyle=selected?paint.smallSelectedText:paint.text;drawName(ctx,text,left,top+12,paint);ctx.globalAlpha=1;occupied.push(box);break;
        }
      }
    }
    nearestNode(x,y){
      if(this.groupOverview)return -1;
      const d=this.displayDataset,positions=this.renderPositions||d.positions,unit=this.camera.unit(this.width,this.height);
      const [wx,wy]=this.camera.screenToWorld(x,y,this.width,this.height),r=(this.smallSession?22:nodeHitRadius)/unit;
      let best=r*r,index=-1;
      const consider=i=>{
        const dx=positions[i*2]-wx,dy=positions[i*2+1]-wy,dist=dx*dx+dy*dy;
        if(dist<best&&(!this.smallSession||dist<(Math.max(nodeHitRadius,this.nodeScreenSize(i)/2+4)/unit)**2)){best=dist;index=i;}
      };
      if(this.directFocus){
        // Only visible endpoints compete for the click, even in a dense cluster.
        if(this.selected>=0)consider(this.selected);
        for(const edge of this.directEdges()){
          consider(d.nodeIndex.get(edge.subject_id));
          consider(d.nodeIndex.get(edge.object_id));
        }
      }else{
        for(let i=0;i<d.nodeCount;i++)consider(i);
      }
      return index;
    }
    pick(x,y){
      const started=performance.now(),d=this.displayDataset,positions=this.renderPositions||d.positions;
      const hit=this.smartScene&&this.labelAt(x,y);
      if(hit?.edge){
        this.selected=-1;this.selectedEdge=d.edges.indexOf(hit.edge);
        this.requestDraw();this.onSelect(hit.edge);return hit.edge;
      }
      if(hit?.area){
        if(hit.area.type===null&&this.onDirectory){this.onDirectory(true);return null;}
        this.selected=-1;this.selectedEdge=-1;this.regionSelection=null;this.clearHover();
        this.fitRegion(hit.area);this.requestDraw();return null;
      }
      const [wx,wy]=this.camera.screenToWorld(x,y,this.width,this.height),unit=this.camera.unit(this.width,this.height);
      const visible=this.smartScene?this.directFocus?this.directEdges():[]:d.edges;
      const index=hit?.index??this.nearestNode(x,y);
      this.selected=index;this.selectedEdge=-1;
      let record=index>=0?d.records[index]:null;
      if(!record&&this.showEdges&&visible.length){
        const radius=edgeHitRadius/unit;
        let nearest=radius**2;
        const curved=d.edgeCount<=curveEdgeLimit,focusEdges=this.explorationFocus?.edgeEndpoints;
        const liveBend=maxCurveControlOffset/unit;
        const cachedBend=this.usedViewCache?liveBend*this.camera.scale/this.viewSnapshot.scale:liveBend;
        for(let i=0;i<visible.length;i++){
          const edge=visible[i],a=d.nodeIndex.get(edge.subject_id)*2,b=d.nodeIndex.get(edge.object_id)*2;
          const ax=positions[a],ay=positions[a+1],dx=positions[b]-ax,dy=positions[b+1]-ay,length=dx*dx+dy*dy;
          const x=wx-ax,y=wy-ay;
          let dist;
          const focused=focusEdges?.has(edge.id);
          if(length&&(curved||focused)){
            // Outside the chord's bounds plus the maximum sag, a click cannot reach the curve.
            const maxOffset=focused?liveBend:cachedBend,margin=radius+maxOffset/2;
            if(x<Math.min(0,dx)-margin||x>Math.max(0,dx)+margin||y<Math.min(0,dy)-margin||y>Math.max(0,dy)+margin)continue;
            dist=curveDistanceSquared(x,y,dx,dy,length,maxOffset);
          }else{
            const t=length?Math.max(0,Math.min(1,(x*dx+y*dy)/length)):0;
            dist=(x-t*dx)**2+(y-t*dy)**2;
          }
          if(dist<nearest){nearest=dist;record=edge;this.selectedEdge=i;}
        }
        if(record&&visible!==d.edges)this.selectedEdge=d.edges.indexOf(record);
      }
      if(!record)this.regionSelection=null;
      this.lastPickMs=performance.now()-started;this.requestDraw();if(record)this.onSelect(record);return record;
    }
    locate(id){const i=this.displayDataset.nodeIndex.get(id);if(i===undefined)return false;const positions=this.renderPositions||this.displayDataset.positions;this.selected=i;this.selectedEdge=-1;this.camera.x=positions[i*2];this.camera.y=positions[i*2+1];this.camera.scale=Math.max(8,this.camera.scale);this.requestDraw();this.onSelect(this.displayDataset.records[i]);return true;}
    focusRecord(record){
      const data=this.displayDataset,relation=record.kind==='relation';
      const edge=relation?data.edges.findIndex(row=>row.id===record.id):-1;
      const index=relation?-1:data.nodeIndex.get(record.id),row=relation?data.edges[edge]:data.records[index];
      if(!row||(record.version_id&&row.version_id!==record.version_id)||(!record.version_id&&record.version!=null&&row.version!==record.version))return false;
      const indices=relation?[data.nodeIndex.get(row.subject_id),data.nodeIndex.get(row.object_id)]:[index];
      if(indices.some(value=>value===undefined))return false;
      const positions=this.renderPositions||data.positions,xs=indices.map(i=>positions[i*2]),ys=indices.map(i=>positions[i*2+1]);
      this.selected=relation?-1:index;this.selectedEdge=edge;
      this.camera.x=(Math.min(...xs)+Math.max(...xs))/2;this.camera.y=(Math.min(...ys)+Math.max(...ys))/2;
      const spanX=Math.max(.08,Math.max(...xs)-Math.min(...xs)),spanY=Math.max(.08,Math.max(...ys)-Math.min(...ys)),unit=Math.max(1,Math.min(this.width,this.height)/2);
      this.camera.scale=Math.min(20,Math.max(.15,Math.min(Math.max(1,this.width-100)/(spanX*unit),Math.max(1,this.height-100)/(spanY*unit))));
      this.requestDraw();return true;
    }
    stats(){return {loaded_entities:this.dataset.nodeCount,loaded_relations:this.dataset.edgeCount,drawn_entities:this.drawnNodes||0,drawn_relations:this.drawnEdges||0,relation_layer:'complete-world-cache',cached_relations:this.cachedRelations||0,node_layer:this.usedViewCache?'complete-view-cache':'live-color-groups',cached_entities:this.viewSnapshot?.nodes||0,view_cache_error:this.viewCacheError||0,layout:this.activeRegions?'type-regions-v1':this.smallSession?'small-relations-v1':'stable-id-v1',canonical_layout:'stable-id-v1',last_pick_ms:this.lastPickMs||0,gpu:this.gl.getParameter(this.gl.RENDERER),context_lost:!!this.lost};}
    destroy(){
      if(this.destroyed)return;this.destroyed=true;this.hoverPreview?.clear();this.setExplorationFocus(null);this.abort.abort();this.observer.disconnect();cancelAnimationFrame(this.pendingFrame);
      for(const dataset of this.denseGeometries?.keys()||[])this.dropDenseGeometry(dataset);
      if(!this.lost){
        const gl=this.gl,classic=this.classicBuffers;
        for(const buffer of [classic.nodes,classic.grouped,classic.edges.buffer,classic.colors,this.strokeBuffer,this.quadBuffer])if(buffer)gl.deleteBuffer(buffer);
        for(const program of [this.strokeProgram,this.cacheProgram,this.viewProgram,this.pointProgram,this.program])if(program)gl.deleteProgram(program);
        gl.deleteTexture(this.cacheTexture);if(this.viewTexture)gl.deleteTexture(this.viewTexture);gl.deleteFramebuffer(this.cacheFramebuffer);
      }
      this.host.innerHTML='';this.dataset=new GraphDataset();this.typeProjection=null;this.typeFilter=null;this.recentProjections?.clear();
      this.regionLayout=null;this.regionSelection=null;
      this.activeGeometry=null;this.nodeGroups=null;this.nodeRanges=[];this.invalidateViewCache();
    }
  }
  function projectChanged(error){
    // Support the same 409 from a server running before the structured reason.
    return error?.status===409&&error.code==='graph_session_invalid'&&
      (error.reason==='project_changed'||error.message.startsWith('项目知识或来源已发生变化'));
  }
  async function request(url,body,signal,headers={}){
    const response=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json',...headers},body:JSON.stringify(body),signal});
    let payload;
    try{payload=await response.json();}
    catch(error){
      if(error.name==='AbortError')throw error;
      const failure=new Error(response.ok?'图谱服务返回了无法解析的数据，请重试。':`图谱读取失败（HTTP ${response.status}），请检查服务状态后重试。`);
      failure.status=response.status;throw failure;
    }
    if(!response.ok){
      const error=new Error(payload.detail||'全量图读取失败');
      error.status=response.status;if(payload.code)error.code=payload.code;if(payload.reason)error.reason=payload.reason;throw error;
    }
    return payload;
  }
  // 分页数据和图布局任务绑定当前会话。切换会话时，上一批异步结果不能再合入画布。
  class SessionLoader{
    constructor(renderer,{onProgress=()=>{},batchSize=400}={}){
      this.renderer=renderer;this.onProgress=onProgress;this.epoch=0;this.state='idle';
      this.batchSize=Math.max(1,Math.min(500,Math.trunc(batchSize)||400));
    }
    progress(){
      if(this.manifest)this.onProgress({stage:this.state,phase:this.phase,manifest:this.manifest,
        entities:this.dataset.nodeCount,relations:this.dataset.edgeCount,automatic:this.automatic,pause_requested:!!this.pauseRequested});
    }
    cancel(){
      this.epoch++;this.automatic=false;this.pauseRequested=false;this.abort?.abort();this.worker?.terminate();this.worker=null;
      this.pending=null;this.automaticRun=null;this.state='cancelled';this.progress();
    }
    pause(){this.automatic=false;this.pauseRequested=!!this.pending;if(this.state==='loading'&&!this.pending)this.state='paused';this.progress();}
    async begin(project,scope){
      this.cancel();const epoch=this.epoch;this.abort=new AbortController();const signal=this.abort.signal;
      this.manifest=null;this.dataset=new GraphDataset();this.renderer.setDataset(this.dataset);
      this.base='/api/projects/'+encodeURIComponent(project)+'/graph-sessions';this.state='loading';
      try{
        // Older servers ignore the header and still return a usable manifest.
        const {first_page:firstPage,...manifest}=await request(this.base,scope,signal,{'Graph-First-Page-Limit':String(this.batchSize)});
        if(epoch!==this.epoch)return null;
        this.manifest=manifest;this.phase=manifest.relation_count===0||firstPage?.kind==='entities'?'entities':'connected';this.cursor=null;
        return await this.next(firstPage);
      }catch(error){if(epoch===this.epoch){this.state='error';this.progress();}throw error;}
    }
    next(firstPage){
      if(this.pending)return this.pending;
      if(this.state==='complete')return Promise.resolve(this.manifest);
      if(!this.manifest||!['loading','paused'].includes(this.state))return Promise.reject(new Error('请重新开始图谱加载。'));
      const epoch=this.epoch,signal=this.abort.signal,manifest=this.manifest,kind=this.phase,cursor=this.cursor;
      const limit=this.automatic?500:this.batchSize;
      this.state='loading';this.progress();
      const pending=(async()=>{
        try{
          const page=await (firstPage??request(this.base+'/'+encodeURIComponent(manifest.id)+'/page',{kind,cursor,limit},signal));
          if(epoch!==this.epoch)return null;
          if(page.session_id!==manifest.id||page.kind!==kind||page.watermark!==manifest.watermark||page.layout_version!==manifest.layout_version)throw new Error('图谱分页与当前会话不一致，请重新开始。');
          const rows=kind==='connected'?page.entities:page.records;
          if(!Array.isArray(rows)||!Array.isArray(page.records))throw new Error('图谱分页缺少实体或关系，请重新开始。');
          // Validate duplicate versions too; only new endpoints need layout work.
          const additions=rows.filter(row=>!this.dataset.nodeIndex.has(row.id));
          const positions=await this.layout(additions,signal);if(epoch!==this.epoch)return null;
          this.dataset.addNodes(additions,positions);this.dataset.addNodes(rows);
          if(kind==='connected')this.dataset.addEdges(page.records);
          this.cursor=page.next_cursor;
          if(!this.cursor){if(kind==='connected'){this.phase='entities';this.cursor=null;}else this.phase='done';}
          this.renderer.sync();
          if(this.phase==='done'){
            // Count-free sessions exhaust both keyset cursors under the same watermark.
            const {nodeCount,edgeCount}=this.dataset;
            if((manifest.entity_count!==null&&nodeCount!==manifest.entity_count)||
              (manifest.relation_count!==null&&edgeCount!==manifest.relation_count))throw new Error('图谱清单计数不一致，请重新加载；未将此图标为完整。');
            this.manifest={...manifest,entity_count:nodeCount,relation_count:edgeCount};
            this.state='complete';this.automatic=false;
          }else this.state='paused';
          this.pauseRequested=false;this.progress();return this.manifest;
        }catch(error){if(epoch===this.epoch){this.state='error';this.automatic=false;this.progress();}throw error;}
        finally{if(epoch===this.epoch&&this.pending===pending)this.pending=null;}
      })();
      this.pending=pending;return pending;
    }
    resume(){
      if(this.state==='complete')return Promise.resolve(this.manifest);
      if(this.automaticRun)return this.automaticRun;
      this.automatic=true;this.pauseRequested=false;const epoch=this.epoch;
      const run=(async()=>{
        try{while(this.automatic&&epoch===this.epoch&&this.state!=='complete'){
          await this.next();if(epoch!==this.epoch)return null;
          // Yield between bounded batches so pan, pause and detail remain live.
          if(this.automatic&&this.state!=='complete')await new Promise(resolve=>requestAnimationFrame(resolve));
        }return this.manifest;}
        finally{if(epoch===this.epoch){this.automaticRun=null;this.automatic=false;this.progress();}}
      })();
      this.automaticRun=run;return run;
    }
    async load(project,scope){const manifest=await this.begin(project,scope);if(!manifest)return null;return this.resume();}
    layout(rows,signal){
      if(signal.aborted)return Promise.reject(new DOMException('加载已取消','AbortError'));
      if(!rows.length||typeof Worker==='undefined')return Promise.resolve(null);
      const id=this.layoutSequence=(this.layoutSequence||0)+1;
      return new Promise((resolve,reject)=>{
        let worker;
        try{if(!this.worker)this.worker=new Worker('/assets/full-graph-worker.js?v=clear-graph-layout-20261126-1-zh1');worker=this.worker;}catch(error){reject(error);return;}
        const cleanup=()=>{signal.removeEventListener('abort',abort);for(const [type,listener] of [['message',receive],['error',failure],['messageerror',failure]])worker.removeEventListener(type,listener);};
        const fail=error=>{cleanup();worker.terminate();if(this.worker===worker)this.worker=null;reject(error);};
        const abort=()=>fail(new DOMException('加载已取消','AbortError'));
        const failure=event=>fail(new Error(event.message||'图谱布局线程失败，请重新加载。'));
        const receive=event=>{if(event.data?.id!==id)return;const positions=event.data.positions;if(!positions||positions.length!==rows.length*2){fail(new Error('图谱布局结果不完整，请重新加载。'));return;}cleanup();resolve(positions);};
        worker.addEventListener('message',receive);worker.addEventListener('error',failure);worker.addEventListener('messageerror',failure);signal.addEventListener('abort',abort,{once:true});
        try{worker.postMessage({id,ids:rows.map(row=>row.id)});}catch(error){fail(error);}
      });
    }
    destroy(){this.cancel();this.renderer.destroy();}
  }
  root.FullGraph={GraphDataset,TypeProjection,Camera,Renderer,SessionLoader,point,relationshipPositions,projectChanged};
})(typeof window!=='undefined'?window:globalThis);
