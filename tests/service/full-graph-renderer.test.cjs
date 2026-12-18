const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
function load(withAppearance=false){
  const context={window:{},console,Float32Array,Uint8Array,Map,Set,Math,Array,Error,Uint32Array,performance:{now:()=>0},cancelAnimationFrame(){}};
  vm.createContext(context);
  if(withAppearance)for(const file of ['graph-palette.js','graph-appearance.js'])vm.runInContext(fs.readFileSync(path.join(__dirname,'../../knowledge_service/web',file),'utf8'),context);
  vm.runInContext(fs.readFileSync(path.join(__dirname,'../../knowledge_service/web/full-graph.js'),'utf8'),context);
  return {...context.window.FullGraph,appearance:context.window.GraphAppearance};
}
test('complete graph buffers include every entity independently of label budget',()=>{
  const {GraphDataset}=load();const data=new GraphDataset();
  const rows=Array.from({length:150000},(_,i)=>({id:'e'+i,text:'实体'+i,type:'Thing',version:1,version_id:'v'+i}));
  data.addNodes(rows);
  assert.equal(data.nodeCount,150000);
  assert.equal(data.nodeIndex.get('e149999'),149999);
  assert.equal(data.positions.length,300000);
  assert.equal(data.records[149999].id,'e149999');
});

test('progressive full graph positions fill a disc without shifting earlier pages',()=>{
  const {GraphDataset}=load(),rows=Array.from({length:2400},(_,i)=>({id:'entity-'+i}));
  const data=new GraphDataset();data.addNodes(rows.slice(0,300));
  const first=Array.from(data.positions);data.addNodes(rows.slice(300));
  assert.deepEqual(Array.from(data.positions.slice(0,first.length)),first);
  const quadrants=[0,0,0,0];let inner=0,outer=0;
  for(let i=0;i<data.positions.length;i+=2){
    const x=data.positions[i],y=data.positions[i+1],radius=Math.hypot(x,y);
    assert.ok(radius<=.951,'every entity lies inside the circular footprint');
    if(radius<.475)inner++;
    if(radius>.8)outer++;
    quadrants[(x<0?1:0)+(y<0?2:0)]++;
  }
  assert.ok(inner>480&&inner<720,'the center has density proportional to its area');
  assert.ok(outer>550&&quadrants.every(count=>count>480),'the outer disc fills out in every direction');
});
test('edges preserve record identity, reject missing endpoints and deduplicate pages',()=>{
  const {GraphDataset}=load();const data=new GraphDataset();
  data.addNodes([{id:'a',text:'甲'},{id:'b',text:'乙'}]);
  const edge={id:'r',subject_id:'a',object_id:'b',type:'knows'};
  data.addEdges([edge,edge]);
  assert.equal(data.edgeCount,1);
  assert.equal(data.edges[0].id,'r');
  assert.throws(()=>data.addEdges([{id:'invalid',subject_id:'a',object_id:'c'}]),/端点/);
});
test('conflicting node revision in a resumed page is rejected',()=>{
  const {GraphDataset}=load();const data=new GraphDataset();
  data.addNodes([{id:'a',version_id:'v1',text:'甲'}]);
  assert.throws(()=>data.addNodes([{id:'a',version_id:'v2',text:'改后'}]),/版本/);
});
test('camera world and screen transformations roundtrip after zoom and pan',()=>{
  const {Camera}=load();const camera=new Camera();camera.pan(20,-10,800,600);camera.zoomAt(2,300,200,800,600);
  const screen=camera.worldToScreen(.25,-.37,800,600);
  const world=camera.screenToWorld(...screen,800,600);
  assert.ok(Math.abs(world[0]-.25)<1e-6&&Math.abs(world[1]+.37)<1e-6);
});

test('local topology fits a chain along the available canvas instead of leaving long margins',()=>{
  const {relationshipPositions,GraphDataset}=load(),data=new GraphDataset();
  data.addNodes(Array.from({length:8},(_,i)=>({id:`node-${i}`})));
  data.addEdges(data.records.slice(1).map((row,i)=>({id:`edge-${i}`,subject_id:data.records[i].id,object_id:row.id})));
  function aspect(width,height){
    const positions=Array.from(relationshipPositions(data,width,height));
    const span=axis=>{const values=positions.filter((_,i)=>i%2===axis);return Math.max(...values)-Math.min(...values);};
    return span(0)/span(1);
  }
  assert.ok(aspect(1200,460)>2,'a wide canvas should make room across its width');
  assert.ok(aspect(460,1000)<.65,'a narrow canvas should make room along its height');
});

function labelScene(count){
  const {Renderer,GraphDataset,Camera}=load(),dataset=new GraphDataset(),drawn=[];
  const rows=Array.from({length:count},(_,i)=>({id:'n'+i,text:'Label '+i}));
  const positions=new Float32Array(rows.flatMap((_,i)=>[(i%12)*.13-.8,(Math.floor(i/12)%10)*.15-.7]));
  dataset.addNodes(rows,positions);
  const labelContext={setTransform(){},clearRect(){},measureText:text=>({width:text.length*6}),fillText(text,x,y){drawn.push({text,x,y,width:text.length*6});}};
  const renderer=Object.assign(Object.create(Renderer.prototype),{dataset,camera:new Camera(),selected:-1,dpr:1,width:800,height:600,labelContext});
  return {renderer,drawn};
}

test('small first batch labels are visible at normal scale, avoid overlaps and retain selected names',()=>{
  const {renderer,drawn}=labelScene(120);renderer.selected=119;renderer.drawLabels();
  assert.ok(drawn.length>=20,'normal-scale partial graphs need useful names');
  assert.ok(drawn.length<=50,'small-view names have a fixed budget');
  assert.equal(drawn[0].text,'Label 119','selected entity stays labelled even beyond the ordinary label budget');
  for(let i=0;i<drawn.length;i++)for(let j=i+1;j<drawn.length;j++){
    const a=drawn[i],b=drawn[j];
    assert.ok(a.x+a.width<=b.x||b.x+b.width<=a.x||a.y+16<=b.y||b.y+16<=a.y,'names must not overlap');
  }
});

test('dense normal view retains selected labels only and zoomed labels stay bounded',()=>{
  const {renderer,drawn}=labelScene(801);renderer.drawLabels();assert.equal(drawn.length,0);
  renderer.selected=800;renderer.drawLabels();assert.deepEqual(drawn.map(row=>row.text),['Label 800']);
  drawn.length=0;renderer.camera.scale=10;renderer.drawLabels();assert.ok(drawn.length<=70);
  assert.equal(drawn[0].text,'Label 800');
});

function assertSeparatedLabels(drawn,width,height){
  for(const row of drawn)assert.ok(row.x>=0&&row.x+row.width<=width&&row.y-12>=0&&row.y+4<=height,'every name fits inside the canvas');
  for(let i=0;i<drawn.length;i++)for(let j=i+1;j<drawn.length;j++){
    const a=drawn[i],b=drawn[j];
    assert.ok(a.x+a.width<=b.x||b.x+b.width<=a.x||a.y+16<=b.y||b.y+16<=a.y,'names must not overlap');
  }
}

test('zoom labels reserve the selected name and reject colliding candidates',()=>{
  const {renderer,drawn}=labelScene(801);renderer.camera.scale=10;renderer.selected=800;
  // Many visible entities occupy the same screen area at close zoom.
  renderer.dataset.positions.fill(0);renderer.drawLabels();
  assert.equal(drawn[0].text,'Label 800');
  assert.equal(drawn.length,1,'the selected name reserves its rectangle before nearby entities');
  assertSeparatedLabels(drawn,renderer.width,renderer.height);
});

test('close zoom samples a bounded set of candidates in a large dataset',()=>{
  const {renderer,drawn}=labelScene(801);let projected=0;
  renderer.camera.scale=10;renderer.dataset={nodeCount:300000,positions:new Float32Array(600000).fill(5),records:[]};
  const project=renderer.camera.worldToScreen.bind(renderer.camera);
  renderer.camera.worldToScreen=(...args)=>{projected++;return project(...args);};renderer.drawLabels();
  assert.equal(drawn.length,0);assert.ok(projected<=12000,'label placement must not scan all entities');
});

test('selected labels remain within narrow canvas boundaries',()=>{
  const {renderer,drawn}=labelScene(1);renderer.width=180;renderer.height=90;renderer.selected=0;
  renderer.dataset.records[0].text='Selected entity with a name that exceeds this narrow canvas';
  renderer.dataset.positions.set([1,1]);renderer.drawLabels();
  assert.equal(drawn.length,1);assertSeparatedLabels(drawn,renderer.width,renderer.height);
});

test('the full renderer label toggle clears names including the selected entity',()=>{
  const {renderer,drawn}=labelScene(10);renderer.selected=9;renderer.showLabels=false;renderer.drawLabels();
  assert.equal(drawn.length,0);
});

test('display zoom uses the canvas center and preserves entity positions',()=>{
  const {renderer}=labelScene(10),before=Array.from(renderer.dataset.positions);let requested=0;
  renderer.requestDraw=()=>requested++;renderer.camera.x=.2;renderer.camera.y=-.1;
  assert.equal(typeof renderer.zoom,'function');renderer.zoom(1.5);
  assert.equal(renderer.camera.scale,1.5);assert.equal(renderer.camera.x,.2);assert.equal(renderer.camera.y,-.1);
  assert.deepEqual(Array.from(renderer.dataset.positions),before);assert.equal(requested,1);
});

// Record WebGL buffer ownership and validate enabled vertex arrays at draw time.
// Browser checks separately exercise the real GLSL pixels and CPU frame time.
function bufferGL(){
  let next=0,bound=null,program=null,copyError=0,framebuffer=null;
  const buffers=new Map(),attributes=new Map(),enabled=new Set(),uploads=[],subUploads=[],draws=[],deleted=[],uniforms=new Map(),copies=[],deletedTextures=[],framebufferClears=[];
  const gl={ARRAY_BUFFER:1,STATIC_DRAW:2,FLOAT:3,UNSIGNED_BYTE:4,LINES:5,POINTS:6,TRIANGLE_STRIP:7,VERTEX_SHADER:8,FRAGMENT_SHADER:9,COMPILE_STATUS:10,LINK_STATUS:11,MAX_TEXTURE_SIZE:12,FRAMEBUFFER:13,FRAMEBUFFER_COMPLETE:14,RENDERER:15,TRIANGLES:16,RGB:6407,RGBA:6408};
  Object.assign(gl,{
    createBuffer:()=>({id:++next}),bindBuffer:(_,buffer)=>{bound=buffer;},bufferData:(_,data)=>{
      buffers.set(bound,typeof data==='number'?new Uint8Array(data):new data.constructor(data));
      uploads.push({buffer:bound,data:typeof data==='number'?data:new data.constructor(data)});
    },deleteBuffer:buffer=>deleted.push(buffer),
    bufferSubData:(_,offset,data)=>{
      const destination=buffers.get(bound);assert.ok(offset+data.byteLength<=destination.byteLength,'upload fits the allocated buffer');
      new Uint8Array(destination.buffer).set(new Uint8Array(data.buffer,data.byteOffset,data.byteLength),offset);
      subUploads.push({buffer:bound,offset,data:Array.from(data),bytes:data.byteLength});
    },
    createShader:()=>({}),shaderSource(){},compileShader(){},getShaderParameter:()=>true,attachShader(){},linkProgram(){},deleteShader(){},getProgramParameter:()=>true,createProgram:()=>({id:++next}),useProgram:value=>{program=value;},
    getAttribLocation:(_,name)=>({a_position:0,a_target:1,a_corner:2})[name]??1,getUniformLocation:(_,name)=>name,enableVertexAttribArray:index=>enabled.add(index),disableVertexAttribArray:index=>enabled.delete(index),vertexAttrib3f(){},
    vertexAttribPointer:(index,size,type,normalized,stride,offset)=>attributes.set(index,{buffer:bound,size,type,normalized,stride,offset}),
    drawArrays:(mode,first,count)=>{
      if(count)for(const index of enabled){const attr=attributes.get(index),data=buffers.get(attr?.buffer),bytes=attr?.type===gl.UNSIGNED_BYTE?1:4;
        const stride=attr?.stride||attr?.size*bytes,required=attr?.offset+(first+count-1)*stride+attr?.size*bytes;
        assert.ok(data&&data.byteLength>=required,`attribute ${index} must cover all ${first+count} vertices`);
      }
      draws.push({program,mode,first,count,color:uniforms.get('u_color'),uniforms:new Map(uniforms),attributes:new Map(Array.from(enabled,index=>[index,{...attributes.get(index)}]))});
    },
    getParameter:name=>name===gl.MAX_TEXTURE_SIZE?2048:'recording GL',createTexture:()=>({id:++next}),createFramebuffer:()=>({}),checkFramebufferStatus:()=>gl.FRAMEBUFFER_COMPLETE,
    // Model the real alpha:false / ALPHA_BITS=0 framebuffer copy restriction.
    copyTexImage2D:(target,level,format,x,y,width,height)=>{copies.push({format,width,height});if(format!==gl.RGB)copyError=1282;},getError:()=>{const error=copyError;copyError=0;return error;}
  });
  for(const name of ['enable','blendFunc','blendFuncSeparate','bindTexture','texImage2D','texParameteri','bindFramebuffer','framebufferTexture2D','viewport','clearColor','clear','uniform1i','uniform1f','uniform2f','uniform3f','uniform4f','activeTexture','generateMipmap','deleteTexture','deleteFramebuffer','deleteProgram'])gl[name]=()=>{};
  gl.bindFramebuffer=(_,value)=>{framebuffer=value;};
  gl.clear=()=>{if(framebuffer)framebufferClears.push(framebuffer);};
  gl.uniform4f=(location,...values)=>uniforms.set(location,values);
  gl.uniform1i=gl.uniform1f=(location,value)=>uniforms.set(location,value);
  gl.uniform2f=(location,...values)=>uniforms.set(location,values);gl.deleteTexture=texture=>deletedTextures.push(texture);
  return {gl,buffers,uploads,subUploads,draws,deleted,copies,deletedTextures,framebufferClears};
}

function bufferScene(withAppearance=true){
  const {Renderer,GraphDataset,Camera}=load(withAppearance),recording=bufferGL();
  const renderer=Object.assign(Object.create(Renderer.prototype),{gl:recording.gl,dataset:new GraphDataset(),camera:new Camera(),selected:-1,showEdges:true,dpr:1,width:800,height:600,canvas:{width:800,height:600},durations:[],requestDraw(){},drawLabels(){}});
  renderer.setupGL();return {renderer,GraphDataset,...recording};
}

function denseScene(){
  const scene=bufferScene(),dataset=scene.renderer.dataset;
  dataset.addNodes(Array.from({length:6000},(_,i)=>({id:'dense-'+i,type:i<4600?'A':'B'})));
  dataset.addEdges(Array.from({length:6000},(_,i)=>({id:'edge-'+i,type:'knows',subject_id:'dense-0',object_id:'dense-'+i})));
  scene.renderer.sync();return scene;
}

test('dense append uploads only new entity and relation vertices while spare space remains',()=>{
  const {renderer:r,buffers,uploads,subUploads,draws,gl}=denseScene(),d=r.dataset;
  uploads.length=0;subUploads.length=0;draws.length=0;
  d.addNodes([{id:'new',type:'A'}],new Float32Array([.5,-.25]));
  d.addEdges([{id:'new-edge',subject_id:'new',object_id:'dense-0'}]);r.sync();
  assert.equal(uploads.length,0,'an append fits the existing vertex allocations');
  assert.equal(subUploads.reduce((n,row)=>n+row.bytes,0),27,'one position, one color, and two endpoints');
  const nodeBuffer=buffers.get(r.nodeBuffer),edgeBuffer=buffers.get(r.edgeBuffer);
  assert.deepEqual(Array.from(new Float32Array(nodeBuffer.buffer,6000*8,2)),[.5,-.25]);
  assert.deepEqual(Array.from(new Float32Array(edgeBuffer.buffer,6000*16,4)),[.5,-.25,...Array.from(d.positions.slice(0,2))]);
  const cacheDraw=draws.find(draw=>draw.mode===gl.LINES);
  assert.deepEqual([cacheDraw.first,cacheDraw.count],[12000,2],'the world texture receives the new segment');
  r.onSelect=()=>{};assert.ok(r.locate('new'));r.draw();
  assert.equal(r.drawnNodes,6001);assert.equal(r.drawnEdges,6001);
});

test('switching dense filters reuses their projections and buffers and catches up appended members',()=>{
  const {renderer:r,uploads,subUploads,deleted}=denseScene(),canonical=r.dataset,allBuffer=r.nodeBuffer;
  r.setTypeFilter('A');const a=r.displayDataset,aBuffer=r.nodeBuffer;
  r.setPredicateFilter('knows');const knows=r.displayDataset,knowsBuffer=r.nodeBuffer;
  uploads.length=0;subUploads.length=0;
  r.setPredicateFilter(null);
  assert.ok(r.displayDataset===a);assert.equal(r.nodeBuffer,aBuffer);
  r.setTypeFilter(null);assert.ok(r.displayDataset===canonical);assert.equal(r.nodeBuffer,allBuffer);
  assert.equal(uploads.length+subUploads.length,0,'returning to warmed scenes reuses GPU vertex data');
  canonical.addNodes([{id:'new-a',type:'A'},{id:'new-b',type:'B'}]);
  canonical.addEdges([{id:'known',type:'knows',subject_id:'dense-0',object_id:'new-a'},{id:'other',type:'other',subject_id:'dense-0',object_id:'new-a'}]);r.sync();
  r.setTypeFilter('A');r.setPredicateFilter('knows');
  assert.ok(r.displayDataset===knows);assert.equal(r.nodeBuffer,knowsBuffer);
  assert.equal(knows.nodeIndex.has('new-a'),true);assert.equal(knows.nodeIndex.has('new-b'),false);
  assert.equal(knows.edges.at(-1).id,'known');assert.equal(knows.edgeIndex.has('other'),false);
  r.setPredicateFilter('other');assert.ok(deleted.includes(aBuffer),'a third dense filter releases the least recently used buffers');
  r.setTypeFilter(null);r.setPredicateFilter(null);
  assert.equal(r.nodeBuffer,allBuffer,'filter eviction keeps the canonical buffers');
});

test('the first edge in an empty dense projection clears the preceding scene from the world texture',()=>{
  const {renderer:r,framebufferClears}=denseScene();
  r.setPredicateFilter('new-predicate');assert.equal(r.displayDataset.edgeCount,0);
  const previous=framebufferClears.length;
  r.dataset.addEdges([{id:'new-predicate-edge',type:'new-predicate',subject_id:'dense-0',object_id:'dense-1'}]);r.sync();
  assert.equal(r.cachedRelations,1);
  assert.equal(framebufferClears.length,previous+1,'the previous scene cannot bleed into an empty filter as it grows');
});

test('a filter started on a small first page releases its dense buffers after switching away',()=>{
  const {renderer:r,deleted}=bufferScene(),d=r.dataset;
  d.addNodes(Array.from({length:1200},(_,i)=>({id:'first-'+i,type:'A'})));r.sync();r.setTypeFilter('A');
  d.addNodes(Array.from({length:3000},(_,i)=>({id:'later-'+i,type:'A'})));r.sync();
  const buffer=r.nodeBuffer;r.setTypeFilter(null);
  assert.ok(deleted.includes(buffer),'the earlier uncached filter cannot outlive its selection');
});

test('dense buffer growth and context restoration preserve manually moved relation endpoints',()=>{
  const {renderer:r,buffers,uploads}=denseScene(),d=r.dataset;
  const all=r.nodeBuffer;r.setTypeFilter('A');
  assert.ok(r.moveNode(r.beginNodeDrag(1),.5,-.25));r.setTypeFilter(null);
  assert.notEqual(r.nodeBuffer,all,'a manual move invalidates the dormant scene geometry');
  const beforeGrow=r.nodeBuffer;uploads.length=0;
  d.addNodes(Array.from({length:2000},(_,i)=>({id:'growing-'+i,type:'A'})));
  d.addEdges(Array.from({length:2000},(_,i)=>({id:'growing-edge-'+i,subject_id:'dense-1',object_id:'growing-'+i})));r.sync();
  assert.equal(r.nodeBuffer,beforeGrow);assert.equal(uploads.filter(row=>typeof row.data==='number').length,3);
  const endpoint=()=>Array.from(new Float32Array(buffers.get(r.edgeBuffer).buffer,16,4)).slice(2);
  assert.deepEqual(endpoint(),[.5,-.25]);
  r.setupGL();r.sync();r.draw();
  assert.notEqual(r.nodeBuffer,beforeGrow);assert.deepEqual(endpoint(),[.5,-.25]);
  assert.equal(r.drawnNodes,8000);assert.equal(r.drawnEdges,8000);
});

test('manual node drag updates only the node and incident GPU buffers without rebuilding the scene',()=>{
  const {renderer,buffers,uploads,subUploads}=bufferScene();
  renderer.dataset.addNodes([{id:'a',type:'A'},{id:'b',type:'B'},{id:'c',type:'A'}],new Float32Array([0,0,.1,.2,.4,.5]));
  renderer.dataset.addEdges([{id:'ab',subject_id:'a',object_id:'b'},{id:'ac',subject_id:'a',object_id:'c'}]);renderer.sync();
  const records=JSON.stringify(renderer.dataset.records),before=Array.from(renderer.renderPositions),uploadCount=uploads.length;
  const drag=renderer.beginNodeDrag(1);
  assert.ok(renderer.moveNode(drag,.7,.8));
  const after=Array.from(renderer.renderPositions);
  assert.deepEqual(after.slice(0,2),before.slice(0,2));assert.deepEqual(after.slice(4),before.slice(4));
  assert.ok(Math.abs(after[2]-.7)<1e-6&&Math.abs(after[3]-.8)<1e-6);
  assert.equal(uploads.length,uploadCount,'drag must not reupload all entities or all edges');
  assert.equal(subUploads.filter(row=>row.buffer===renderer.edgeBuffer).length,1,'only the incident relation changes');
  assert.ok(Math.abs(buffers.get(renderer.nodeBuffer)[2]-.7)<1e-6);
  assert.deepEqual(Array.from(buffers.get(renderer.edgeBuffer)).slice(4),[before[0],before[1],before[4],before[5]]);
  assert.equal(JSON.stringify(renderer.dataset.records),records,'moving a display node never edits knowledge records');
  assert.deepEqual(Array.from(renderer.dataset.positions),before,'canonical worker layout stays separate from the manual view');
  renderer.dataset.addNodes([{id:'d',type:'A'}],new Float32Array([-.1,-.2]));renderer.sync();
  assert.ok(Math.abs(renderer.renderPositions[2]-.7)<1e-6,'later batches preserve the manual view');
});

test('manual node positions survive small layout and type changes but reset for a new dataset',()=>{
  const {renderer,GraphDataset}=bufferScene();
  renderer.dataset.addNodes([{id:'a',type:'A'},{id:'b',type:'B'}]);renderer.dataset.addEdges([{id:'ab',subject_id:'a',object_id:'b'}]);
  renderer.setSessionManifest({id:'manual',entity_count:2,relation_count:1});renderer.sync();
  renderer.moveNode(renderer.beginNodeDrag(0),.25,.4);
  renderer.width=940;renderer.height=700;renderer.sync();
  assert.ok(Math.abs(renderer.renderPositions[0]-.25)<1e-6);
  renderer.setTypeFilter('A');assert.ok(Math.abs(renderer.renderPositions[1]-.4)<1e-6);
  renderer.setTypeFilter(null);assert.ok(Math.abs(renderer.renderPositions[0]-.25)<1e-6);
  const old=renderer.beginNodeDrag(0),next=new GraphDataset();next.addNodes([{id:'a',type:'A'}],new Float32Array([-.2,-.3]));renderer.setDataset(next);
  assert.equal(renderer.moveNode(old,1,1),false,'an expired drag cannot move a replacement dataset');
  assert.ok(Math.abs(renderer.renderPositions[0]+.2)<1e-6);
});

test('knowledge refresh preserves the positions of surviving nodes across a merge',()=>{
  const {renderer,GraphDataset}=bufferScene();
  renderer.dataset.addNodes([{id:'keep'},{id:'drop'},{id:'neighbor'}]);
  renderer.dataset.addEdges([{id:'link',subject_id:'drop',object_id:'neighbor'}]);
  renderer.setSessionManifest({id:'before',entity_count:3,relation_count:1});renderer.sync();
  renderer.moveNode(renderer.beginNodeDrag(0),.3,.4);
  const before=Array.from(renderer.renderPositions);
  const after=new GraphDataset();after.addNodes([{id:'neighbor'},{id:'keep'}]);
  after.addEdges([{id:'link',subject_id:'keep',object_id:'neighbor'}]);
  renderer.setDataset(after,{preserveView:true});
  renderer.setSessionManifest({id:'after',entity_count:2,relation_count:1});renderer.sync();
  assert.deepEqual(Array.from(renderer.renderPositions),[...before.slice(4,6),...before.slice(0,2)]);
});

test('overview arrowhead uses the relation color and ends beside the object with labels off',()=>{
  const {renderer}=labelScene(2),points=[];
  renderer.dataset.addEdges([{id:'back',subject_id:'n1',object_id:'n0'}]);
  renderer.showLabels=false;renderer.showEdges=true;
  Object.assign(renderer.labelContext,{beginPath(){},moveTo(x,y){points.push([x,y]);},lineTo(x,y){points.push([x,y]);},closePath(){},fill(){}});
  renderer.drawLabels();
  assert.equal(points.length,4);
  assert.ok(points[0][0] < points[1][0] && points[0][0] < points[2][0]);
  const [x,y]=renderer.camera.worldToScreen(...renderer.dataset.positions.slice(0,2),renderer.width,renderer.height);
  const tipGap=Math.hypot(points[0][0]-x,points[0][1]-y)-renderer.nodeScreenSize(0)/2;
  assert.ok(tipGap>=0&&tipGap<=3,`arrow tip gap: ${tipGap}`);
  assert.equal(renderer.labelContext.fillStyle,load(true).appearance.tokens.edge);
});

test('overlapping curves soften as the graph grows and recede further on selection',()=>{
  const {renderer:r,draws}=bufferScene();
  r.dataset.addNodes([{id:'a'},{id:'b'}],new Float32Array([-.5,0,.5,0]));
  r.dataset.addEdges(Array.from({length:2000},(_,i)=>({id:'e'+i,subject_id:'a',object_id:'b'})));
  r.sync();
  const opacity=()=>draws.findLast(row=>row.program===r.strokeProgram&&row.count===12000).color[3];
  r.draw();const normal=opacity();
  assert.ok(normal>=.3&&normal<.55);
  r.selected=0;r.draw();assert.ok(opacity()<normal/2);
});

test('dense navigation pans past unselected dots, drills into types and keeps a raw-edge option',()=>{
  const {renderer:r}=denseScene();
  r.layoutMode='regions';r.regionLayout={fitBounds:{x:0,y:0,rx:1,ry:1}};
  r.smartEdges=true;
  assert.equal(r.groupOverview,true);
  assert.equal(r.dragTarget(8),-1);
  r.selected=8;assert.equal(r.dragTarget(8),8);
  assert.equal(r.dragTarget(2),-1);
  r.selected=-1;r.camera.scale=5;assert.equal(r.groupOverview,false);
  assert.equal(r.backgroundEdges,false);
  r.smartEdges=false;assert.equal(r.backgroundEdges,true);
  r.camera.scale=1;assert.equal(r.groupOverview,false);
});

test('selecting a dense relation keeps both ends clickable above faded background dots',()=>{
  const {renderer:r,drawn}=labelScene(220),d=r.dataset;
  Object.assign(r,{smartEdges:true,layoutMode:'regions',regionLayout:{},showEdges:true,selectedEdge:0});
  d.positions.set([-.5,0,.5,0,.51,0]);
  d.addEdges([{id:'e',type:'links',subject_id:'n0',object_id:'n1'}]);
  Object.assign(r.labelContext,{save(){},restore(){},fillRect(){},setLineDash(){},beginPath(){},moveTo(){},lineTo(){},
    quadraticCurveTo(){},arc(){},stroke(){},closePath(){},fill(){}});
  r.drawLabels();
  assert.deepEqual(drawn.map(row=>row.text),['Label 0','Label 1','links']);
  assert.equal(r.nearestNode(553,300),1);
  r.selectedEdge=-1;r.selected=0;r.regionSelection={records:[d.edges[0]]};
  assert.equal(r.nearestNode(553,300),1);
  assert.equal(r.nearestNode(400,300),-1);
});

test('large overview uses type targets instead of ellipses and never picks hidden entities',()=>{
  const {renderer:r,drawn}=labelScene(220);
  const areas=[{type:'A',count:200,x:-.5,y:0,rx:.4,ry:.4},{type:null,count:20,typeCount:19,x:.5,y:0,rx:.4,ry:.4}];
  let opened=false;
  Object.assign(r,{smartEdges:true,layoutMode:'regions',regionLayout:{areas:()=>areas},showEdges:false,selectedEdge:-1,
    onDirectory:()=>{opened=true;},requestDraw(){},clearHover(){}});
  Object.assign(r.labelContext,{save(){},restore(){},fillRect(){},beginPath(){},roundRect(){},arc(){},stroke(){},fill(){}});
  r.drawLabels();
  assert.equal(r.labelTargets.length,2);assert.equal(r.nearestNode(160,510),-1);
  assert.ok(drawn.some(row=>row.text.includes('更多类型')));
  r.pick(550,300);assert.equal(opened,true);assert.equal(r.camera.scale,1);
  r.pick(250,300);assert.ok(r.camera.scale>1.8);
});

test('fitting direct links includes distant endpoints and ignores unrelated entities',()=>{
  const {renderer:r}=labelScene(4);
  r.dataset.positions.set([-.6,.4,.6,-.4,-.3,0,9,9]);
  r.selected=0;r.camera.scale=12;
  r.fitDirectLinks([{subject_id:'n0',object_id:'n1'},{subject_id:'n2',object_id:'n0'}]);
  assert.ok(r.camera.scale>1);
  for(const i of [0,1,2]){
    const [x,y]=r.camera.worldToScreen(...r.dataset.positions.slice(i*2,i*2+2),r.width,r.height);
    assert.ok(x>30&&x<r.width-30&&y>30&&y<r.height-30);
  }
});

test('dense overview keeps a visible cached layer in both themes',()=>{
  const {renderer,draws}=denseScene();
  for(const tone of ['dark','light']){
    renderer.setCanvasTone(tone);renderer.sync();
    assert.ok(renderer.cacheOpacity>=.25&&renderer.cacheOpacity<.6,'6000 edges need a translucent but visible layer');
    const opacity=()=>draws.findLast(row=>row.program===renderer.cacheProgram).uniforms.get('u_opacity');
    renderer.selected=-1;renderer.draw();assert.equal(opacity(),1);
    renderer.selected=0;renderer.draw();assert.ok(opacity()<=.5);
  }
});

test('dense original layout draws directed one-hop highlights with names off',()=>{
  const {renderer}=labelScene(801),d=renderer.dataset;
  d.addEdges(Array.from({length:4001},(_,i)=>({id:'e'+i,subject_id:'n0',object_id:'n2'})));
  renderer.selected=0;renderer.showEdges=true;renderer.showLabels=false;
  renderer.selectedRegionEdges=()=>[d.edges[0]];
  const strokes=[],arrows=[];
  Object.assign(renderer.labelContext,{save(){},restore(){},setLineDash(){},beginPath(){},moveTo(){},lineTo(){},arc(){},
    stroke(){strokes.push(this.lineWidth);},closePath(){arrows.push(this.fillStyle);},fill(){}});
  renderer.drawLabels();
  assert.ok(strokes[0]>=2.5);
  assert.equal(arrows.length,1);
});

test('manual node drag keeps dense relation endpoints visible outside the fixed overview texture',()=>{
  const {renderer,draws,gl}=bufferScene();
  renderer.dataset.addNodes([{id:'a',type:'A'},{id:'b',type:'B'}],new Float32Array([0,0,.1,.1]));
  renderer.dataset.addEdges(Array.from({length:4001},(_,i)=>({id:'edge-'+i,subject_id:'a',object_id:'b'})));renderer.sync();
  renderer.moveNode(renderer.beginNodeDrag(0),2,1.5);draws.length=0;renderer.draw();
  assert.ok(renderer.cacheExtent[0]>=2&&renderer.cacheExtent[1]>=1.5,'updated relation texture must contain edited geometry');
  assert.ok(draws.some(draw=>draw.mode===gl.TRIANGLE_STRIP&&draw.count===4),'dense view keeps its cached relation layer');
  assert.ok(!draws.some(draw=>draw.mode===gl.LINES&&draw.count===8002),'later camera frames do not overdraw every dense relationship');
});

test('manual node drag includes new incident edges appended during the same gesture',()=>{
  const {renderer,buffers}=bufferScene();
  renderer.dataset.addNodes([{id:'a'},{id:'b'}],new Float32Array([0,0,.1,.1]));renderer.sync();
  const drag=renderer.beginNodeDrag(0);renderer.moveNode(drag,.5,.5);
  renderer.dataset.addEdges([{id:'ab',subject_id:'a',object_id:'b'}]);renderer.sync();
  assert.ok(renderer.moveNode(drag,.8,.9));
  const edge=buffers.get(renderer.edgeBuffer);
  assert.ok(Math.abs(edge[0]-.8)<1e-6&&Math.abs(edge[1]-.9)<1e-6,'new relationship follows the dragged node');
});

test('changing a certified small manifest to a large scene refreshes drag buffer groups',()=>{
  const {renderer}=bufferScene();renderer.dataset.addNodes([{id:'a'},{id:'b'}]);
  renderer.setSessionManifest({id:'small',entity_count:2,relation_count:0});renderer.sync();
  renderer.setSessionManifest({id:'large',entity_count:5000,relation_count:6000});renderer.sync();
  assert.ok(renderer.beginNodeDrag(0),'large scene must use its numeric color groups after the small gate changes');
});

test('manual node drag rebinds its GPU slot if the small layout resizes during the gesture',()=>{
  const {renderer,buffers}=bufferScene();
  renderer.dataset.addNodes([{id:'a'},{id:'b'}]);renderer.dataset.addEdges([{id:'ab',subject_id:'a',object_id:'b'}]);
  renderer.setSessionManifest({id:'small-resize',entity_count:2,relation_count:1});renderer.sync();
  const drag=renderer.beginNodeDrag(0);renderer.moveNode(drag,.25,.3);
  renderer.width=960;renderer.height=720;renderer.sync();
  assert.ok(renderer.moveNode(drag,.6,.7));
  assert.ok(Math.abs(buffers.get(renderer.edgeBuffer)[0]-.6)<1e-6);
});

test('canonical type indexes count unique entities and index only within-type relationships',()=>{
  const {GraphDataset}=load(),data=new GraphDataset();
  const rows=[{id:'a',type:'urn:A',type_label:'同名类型'},{id:'b',type:'urn:B',type_label:'同名类型'},
    {id:'c',type:'urn:A'},{id:'unknown'}];
  data.addNodes(rows);data.addNodes(rows);
  const edges=[{id:'aa',subject_id:'a',object_id:'c'},{id:'ab',subject_id:'a',object_id:'b'},
    {id:'bb',subject_id:'b',object_id:'b'}];
  data.addEdges(edges);data.addEdges(edges);
  assert.deepEqual([...data.types.keys()],['urn:A','urn:B','']);
  assert.deepEqual(Array.from(data.types.get('urn:A').nodes),[0,2]);
  assert.deepEqual(Array.from(data.types.get('urn:A').edges),[0]);
  assert.deepEqual(Array.from(data.types.get('urn:B').edges),[2]);
  assert.equal([...data.types.values()].reduce((sum,g)=>sum+g.nodes.length,0),4);
});

test('an active type projection adds only new indexed members and preserves canonical identities and coordinates',()=>{
  const {GraphDataset,TypeProjection}=load(),data=new GraphDataset();
  const a={id:'a',type:'A'},b={id:'b',type:'B'},c={id:'c',type:'A'};
  data.addNodes([a,b],new Float32Array([-.5,.3,.6,-.4]));
  const view=new TypeProjection(data,'A');view.sync();
  assert.equal(view.dataset.records[0],a);assert.deepEqual(Array.from(view.dataset.positions),Array.from(data.positions.slice(0,2)));
  data.addNodes([c,{id:'d',type:'B'}],new Float32Array([.2,.8,.9,-.9]));
  const edge={id:'ac',subject_id:'a',object_id:'c'};data.addEdges([edge,{id:'ab',subject_id:'a',object_id:'b'}]);
  let oldReads=0;data.records=new Proxy(data.records,{get(target,key){if(/^\d+$/.test(String(key))&&Number(key)<2)oldReads++;return Reflect.get(target,key);}});
  view.sync();assert.equal(oldReads,0,'appending must not scan previously indexed entity records');
  assert.deepEqual(Array.from(view.dataset.records,row=>row.id),['a','c']);assert.equal(view.dataset.edges[0],edge);
  assert.deepEqual(Array.from(view.dataset.positions),[-.5,Math.fround(.3),Math.fround(.2),Math.fround(.8)]);
  const positions=view.dataset.positions;view.sync();assert.equal(view.dataset.positions,positions,'unchanged frames must not copy projection buffers');
});

test('rendered type selection filters drawing picking locating and caches while retaining the full loading dataset',()=>{
  const {renderer:r}=bufferScene(),source=r.dataset;
  source.addNodes([{id:'a',type:'A'},{id:'b',type:'B'},{id:'c',type:'A'}],new Float32Array([-.6,0,.6,0,0,.6]));
  source.addEdges([{id:'ac',subject_id:'a',object_id:'c'},{id:'ab',subject_id:'a',object_id:'b'}]);r.sync();r.draw();
  r.onSelect=()=>{};r.setTypeFilter('A');r.draw();
  assert.equal(r.dataset,source);assert.equal(source.nodeCount,3);assert.equal(source.edgeCount,2);
  assert.deepEqual(Array.from(r.displayDataset.records,n=>n.id),['a','c']);
  assert.equal(r.stats().loaded_entities,3);assert.equal(r.stats().drawn_entities,2);assert.equal(r.stats().drawn_relations,1);
  assert.equal(r.cachedDataset,r.displayDataset);assert.equal(r.cachedRelations,1,'a type view cannot reuse the complete relationship layer');
  assert.equal(r.locate('b'),false);assert.equal(r.pick(...r.camera.worldToScreen(.6,0,r.width,r.height)),null);
  assert.equal(r.pick(...r.camera.worldToScreen(-.6,0,r.width,r.height)),source.records[0]);
  source.addNodes([{id:'d',type:'A'},{id:'hidden',type:'B'}]);source.addEdges([{id:'ad',subject_id:'a',object_id:'d'}]);r.sync();r.draw();
  assert.equal(r.displayDataset.nodeCount,3);assert.equal(r.stats().loaded_entities,5);assert.equal(r.stats().drawn_relations,2);
  r.setTypeFilter(null);r.draw();assert.equal(r.displayDataset,source);assert.equal(r.stats().drawn_entities,5);assert.equal(r.cachedRelations,3);
  r.setTypeFilter('missing');r.draw();assert.equal(r.stats().drawn_entities,0);assert.equal(r.stats().drawn_relations,0);assert.equal(r.locate('a'),false);
  r.setDataset(new (load().GraphDataset)());assert.equal(r.typeFilter,null);assert.equal(r.displayDataset.nodeCount,0);
});

test('unknown entity type selection remains separate from all types and bounded labels cannot expose hidden entities',()=>{
  const {renderer:r}=bufferScene(),source=r.dataset,drawn=[];
  source.addNodes([{id:'unknown',text:'未知'},{id:'typed',type:'A',text:'隐藏实体'}],new Float32Array([0,0,.5,.5]));r.sync();r.setTypeFilter('');
  r.labelContext={setTransform(){},clearRect(){},measureText:text=>({width:text.length*12}),fillText:text=>drawn.push(text)};
  r.drawLabels=load().Renderer.prototype.drawLabels;r.drawLabels();
  assert.deepEqual(drawn,['未知']);assert.equal(r.displayDataset.nodeCount,1);r.setTypeFilter(null);assert.equal(r.displayDataset.nodeCount,2);
});

test('switching equal-sized dense types invalidates the previous complete overview and relation textures',()=>{
  const {renderer:r}=bufferScene(),source=r.dataset;
  source.addNodes(Array.from({length:10000},(_,i)=>({id:'typed-'+i,type:i<5000?'A':'B'})));
  source.addEdges([{id:'aa',subject_id:'typed-0',object_id:'typed-1'},{id:'bb',subject_id:'typed-5000',object_id:'typed-5001'}]);
  r.sync();r.draw();r.draw();assert.ok(r.viewSnapshot);const all=r.viewSnapshot;
  r.setTypeFilter('A');assert.equal(r.viewSnapshot,null);r.draw();r.draw();const a=r.viewSnapshot;
  assert.ok(a&&a.dataset!==all.dataset);assert.equal(r.cachedRelations,1);
  r.setTypeFilter('B');assert.equal(r.viewSnapshot,null);r.draw();r.draw();assert.ok(r.viewSnapshot);
  assert.notEqual(r.viewSnapshot.dataset,a.dataset);assert.equal(r.displayDataset.edges[0].id,'bb');
  r.setTypeFilter(null);r.draw();assert.equal(r.displayDataset,source);assert.equal(r.cachedRelations,2);
});

function smallRelationshipScene(){
  const scene=bufferScene(),{renderer}=scene;
  renderer.width=1100;renderer.height=600;renderer.canvas.width=1100;
  renderer.dataset.addNodes(Array.from({length:73},(_,i)=>({id:'entity-'+i,text:'Entity '+i,type:'Type'+i%3})));
  const pairs=[...Array.from({length:24},(_,i)=>[0,i+1]),...Array.from({length:14},(_,i)=>[25,i+26]),...Array.from({length:7},(_,i)=>[40+i,41+i])];
  renderer.dataset.addEdges(pairs.map(([a,b],i)=>({id:'relation-'+i,subject_id:'entity-'+a,object_id:'entity-'+b})));
  renderer.setSessionManifest?.({id:'small-session',entity_count:73,relation_count:45});renderer.sync();return scene;
}

const canvasPath={beginPath(){},moveTo(){},lineTo(){},closePath(){},fill(){}};

test('small full-graph names leave the underlying relationships visible',()=>{
  const {renderer}=smallRelationshipScene();let plates=0,names=0,halos=0;
  renderer.labelContext={...canvasPath,setTransform(){},clearRect(){},measureText:text=>({width:text.length*6}),
    fillRect(){plates++;},strokeText(){halos++;},fillText(){names++;}};
  load().Renderer.prototype.drawLabels.call(renderer);
  assert.equal(halos,names,'letters remain legible where lines run behind them');
  assert.ok(names>0);assert.equal(plates,0,'entity names must not erase relationship lines with opaque backplates');
});

test('selecting a small-graph entity emphasizes its own relationships only',()=>{
  const {renderer,draws}=smallRelationshipScene();renderer.selected=0;renderer.draw();
  const width=load(true).appearance.tokens.selectedEdgeWidth;
  const highlighted=draws.filter(row=>row.program===renderer.strokeProgram&&row.uniforms.get('u_width')===width);
  assert.equal(highlighted.length,24,'only the selected hub’s 24 relationships receive the focus stroke');
});

test('known small full graphs show readable nodes and nearby related entities at overview scale',()=>{
  const {renderer,draws}=smallRelationshipScene();renderer.draw();
  const sizes=draws.filter(row=>row.mode===renderer.gl.POINTS).map(row=>row.uniforms.get('u_size'));
  assert.ok(sizes.length&&sizes.every(size=>size>=16&&size<=24),'interactive small graph entities use 14–22px plus antialias margins');
  const positions=renderer.renderPositions||renderer.dataset.positions,unit=renderer.camera.unit(renderer.width,renderer.height);
  for(let i=0;i<positions.length;i+=2)assert.ok(Math.hypot(positions[i],positions[i+1])<=.89,'small graphs fit a circle on wide canvases');
  const lengths=renderer.dataset.edges.map(edge=>{const a=renderer.dataset.nodeIndex.get(edge.subject_id)*2,b=renderer.dataset.nodeIndex.get(edge.object_id)*2;return Math.hypot(positions[a]-positions[b],positions[a+1]-positions[b+1])*unit;});
  assert.ok(lengths.reduce((sum,value)=>sum+value,0)/lengths.length<130,'relationship layout must replace the long hash-scattered edges');
  let closest=Infinity;for(let a=0;a<73;a++)for(let b=a+1;b<73;b++)closest=Math.min(closest,Math.hypot(positions[a*2]-positions[b*2],positions[a*2+1]-positions[b*2+1])*unit);
  assert.ok(closest>=20,'overview entities need enough separation to remain individually visible: '+closest);
  const stats=renderer.stats();assert.equal(stats.layout,'small-relations-v1');assert.equal(stats.canonical_layout,'stable-id-v1');assert.equal(stats.drawn_entities,73);assert.equal(stats.drawn_relations,45);
});

test('small full graphs with only isolated entities fill a circle instead of a rectangular grid',()=>{
  const {renderer}=bufferScene();renderer.width=1200;renderer.height=600;
  renderer.dataset.addNodes(Array.from({length:120},(_,i)=>({id:'isolated-'+i})));
  renderer.setSessionManifest({id:'isolated-circle',entity_count:120,relation_count:0});renderer.sync();
  const radii=[];
  for(let i=0;i<renderer.renderPositions.length;i+=2){
    radii.push(Math.hypot(renderer.renderPositions[i],renderer.renderPositions[i+1]));
  }
  assert.ok(Math.max(...radii)<=.89&&Math.max(...radii)>.8);
  assert.ok(radii.filter(radius=>radius<.45).length>=25,'isolated entities also use the interior');
});

test('sparse node and selected ring sprites reserve one physical pixel outside each circular edge',()=>{
  for(const dpr of [1,1.25,2]){
    const {renderer,draws}=smallRelationshipScene();renderer.dpr=dpr;renderer.selected=0;renderer.draw();
    const points=draws.filter(row=>row.mode===renderer.gl.POINTS),normal=points[0],ring=points.at(-1);
    assert.equal(normal.uniforms.get('u_size'),renderer.nodeRanges[0].size*dpr+2,'node antialias coverage must fit inside its sprite at DPR '+dpr);
    assert.equal(ring.uniforms.get('u_size'),(renderer.nodeScreenSize(0)+8)*dpr+2,'the selected ring needs the same unclipped physical-pixel margin');
  }
});

test('known small relationships use bounded screen-space stroke geometry and preserve selected edge identity',()=>{
  const {renderer,draws,uploads,buffers}=smallRelationshipScene();renderer.selectedEdge=7;renderer.draw();
  const strokes=draws.filter(row=>row.program===renderer.strokeProgram);
  assert.equal(strokes.length,2,'the relation layer and selected relation use coverage strokes');
  assert.equal(strokes[0].count,45*6);assert.equal(strokes[1].first,7*6);assert.equal(strokes[1].count,6);
  assert.ok(strokes.every(row=>row.mode===renderer.gl.TRIANGLES));
  const edge=renderer.dataset.edges[7],a=renderer.dataset.nodeIndex.get(edge.subject_id)*2,b=renderer.dataset.nodeIndex.get(edge.object_id)*2,positions=renderer.renderPositions;
  assert.deepEqual(Array.from(buffers.get(renderer.strokeBuffer).slice(7*36,7*36+4)),[positions[a],positions[a+1],positions[b],positions[b+1]],'strokes connect the display positions of the exact existing relationship');
  const count=uploads.length;renderer.draw();assert.equal(uploads.length,count,'camera frames reuse relation stroke geometry');
});

test('small relationship coverage buffers recover after context restoration and are disposed',()=>{
  const {renderer,deleted,buffers}=smallRelationshipScene(),old=renderer.strokeBuffer;
  assert.equal(buffers.get(old).byteLength,45*6*6*4,'stroke data is bounded by six vertices per relationship');
  renderer.setupGL();renderer.sync();assert.notEqual(renderer.strokeBuffer,old);assert.equal(buffers.get(renderer.strokeBuffer).byteLength,45*6*6*4);
  const current=renderer.strokeBuffer;renderer.abort={abort(){}};renderer.observer={disconnect(){}};renderer.host={};renderer.pendingFrame=0;renderer.destroy();
  assert.ok(deleted.includes(current),'destroy releases the optional small relationship buffer');
});

test('small relationship layout is deterministic, display-only, and used by picking and locating',()=>{
  const {renderer}=smallRelationshipScene(),other=smallRelationshipScene().renderer,canonical=Array.from(renderer.dataset.positions);
  assert.notEqual(renderer.renderPositions,renderer.dataset.positions,'display layout keeps immutable session positions intact');
  assert.deepEqual(Array.from(renderer.renderPositions),Array.from(other.renderPositions));
  const index=10,x=renderer.renderPositions[index*2],y=renderer.renderPositions[index*2+1];renderer.onSelect=()=>{};
  assert.equal(renderer.pick(...renderer.camera.worldToScreen(x,y,renderer.width,renderer.height)),renderer.dataset.records[index]);
  assert.equal(renderer.locate('entity-10'),true);assert.equal(renderer.camera.x,x);assert.equal(renderer.camera.y,y);
  assert.deepEqual(Array.from(renderer.dataset.positions),canonical);
});

test('small first pages of large or unknown sessions retain the original positions and point path',()=>{
  for(const manifest of [null,{id:'large-session',entity_count:300000,relation_count:1500000}]){
    const {renderer}=bufferScene();renderer.dataset.addNodes(Array.from({length:73},(_,i)=>({id:'entity-'+i})));
    const canonical=renderer.dataset.positions,before=Array.from(canonical);if(manifest)renderer.setSessionManifest?.(manifest);renderer.sync();
    assert.equal(renderer.renderPositions||canonical,canonical);assert.deepEqual(Array.from(canonical),before);
    assert.equal(renderer.strokeProgram,null,'unknown and large sessions do not create the small relation shader');
    assert.equal(renderer.strokeBuffer,null,'unknown and large sessions do not upload the small relation geometry');
  }
});

test('small overview labels use the relationship positions and keep useful names without collisions',()=>{
  const {renderer}=smallRelationshipScene(),drawn=[];
  renderer.labelContext={...canvasPath,setTransform(){},clearRect(){},measureText:text=>({width:text.length*6}),fillText(text,x,y){drawn.push({text,x,y,width:text.length*6});}};
  renderer.drawLabels=load().Renderer.prototype.drawLabels;renderer.selected=72;renderer.drawLabels();
  assert.equal(drawn[0].text,'Entity 72');assert.ok(drawn.length>=8&&drawn.length<=20,'a constellation overview keeps a limited set of readable names: '+drawn.length);
  assertSeparatedLabels(drawn,renderer.width,renderer.height);
  drawn.length=0;renderer.showLabels=false;renderer.drawLabels();assert.equal(drawn.length,0);
});

test('selected small-graph entity keeps its full law name at overview scale',()=>{
  const {renderer}=smallRelationshipScene(),drawn=[],name='《中华人民共和国电子商务法》';
  renderer.dataset.records[72].text=name;renderer.selected=72;
  renderer.labelContext={...canvasPath,setTransform(){},clearRect(){},measureText:text=>({width:text.length*12}),fillText(text){drawn.push(text);}};
  renderer.drawLabels=load().Renderer.prototype.drawLabels;renderer.drawLabels();
  assert.equal(drawn[0],name,'the selected law must remain readable instead of being shortened like nearby labels');
});

test('small display layout refreshes geometry on append and canvas resize without moving canonical positions',()=>{
  const {renderer,buffers,uploads}=smallRelationshipScene(),canonical=Array.from(renderer.dataset.positions),first=renderer.renderPositions;
  renderer.sync();assert.equal(renderer.renderPositions,first,'camera/stable sync never runs layout again');
  renderer.dataset.addEdges([{id:'last-relation',subject_id:'entity-1',object_id:'entity-25'}]);renderer.sync();
  assert.notEqual(renderer.renderPositions,first,'a new relationship updates the small graph topology');
  assert.deepEqual(Array.from(buffers.get(renderer.nodeBuffer)),Array.from(renderer.renderPositions));
  assert.deepEqual(Array.from(buffers.get(renderer.edgeBuffer)),Array.from(renderer.dataset.edgePositions(renderer.renderPositions)));
  const afterAppend=renderer.renderPositions;renderer.width=800;renderer.height=400;renderer.sync();
  assert.notEqual(renderer.renderPositions,afterAppend);assert.deepEqual(Array.from(renderer.dataset.positions),canonical);
  const count=uploads.length;renderer.draw();renderer.draw();assert.equal(uploads.length,count,'camera frames do not regenerate the small display layout');
});

test('small graph topology is independent of node and relationship page order',()=>{
  const {renderer,GraphDataset}=smallRelationshipScene(),other=bufferScene().renderer,data=new GraphDataset();
  data.addNodes([...renderer.dataset.records].reverse());data.addEdges([...renderer.dataset.edges].reverse());other.width=1100;other.height=600;other.setDataset(data);
  other.setSessionManifest({id:'same-scope',entity_count:73,relation_count:45});other.sync();
  for(const [id,a] of renderer.dataset.nodeIndex){const b=data.nodeIndex.get(id);assert.deepEqual(Array.from(renderer.renderPositions.slice(a*2,a*2+2)),Array.from(other.renderPositions.slice(b*2,b*2+2)));}
});

function assertGroupedNodes(renderer,buffers,draws,appearance){
  const points=draws.filter(row=>row.mode===renderer.gl.POINTS),expected=new Map(),seen=new Set();
  renderer.dataset.records.forEach((record,i)=>expected.set(Array.from(renderer.dataset.positions.slice(i*2,i*2+2)).join(','),Array.from(appearance.rgbFor(record),value=>value/255)));
  assert.ok(points.length>0&&points.length<=18,'the palette bounds normal node draw calls');
  assert.equal(points.reduce((sum,row)=>sum+row.count,0),renderer.dataset.nodeCount,'each entity is drawn exactly once');
  for(const draw of points){
    assert.equal(draw.attributes.size,1,'the simple shader only needs positions');
    const attribute=draw.attributes.values().next().value;assert.equal(attribute.buffer,renderer.groupedNodeBuffer);
    const positions=buffers.get(attribute.buffer);
    for(let i=draw.first;i<draw.first+draw.count;i++){
      const key=Array.from(positions.slice(i*2,i*2+2)).join(',');
      assert.ok(expected.has(key)&&!seen.has(key),'grouping preserves each original entity position exactly once');
      assert.deepEqual(draw.color,[...expected.get(key),1]);seen.add(key);
    }
  }
}

test('bounded uniform-color groups preserve canonical colors through append and dataset replacement',()=>{
  const {renderer,GraphDataset,buffers,uploads,draws}=bufferScene(),{appearance}=load(true);
  renderer.dataset.addNodes([{id:'a',type:'Person',type_label:'人'},{id:'b',type:'Company',type_label:'企业'}]);renderer.sync();
  assert.ok(renderer.nodeRanges?.length,'sync prepares bounded color ranges');
  renderer.draw();assertGroupedNodes(renderer,buffers,draws,appearance);draws.length=0;
  assert.deepEqual(Array.from(buffers.get(renderer.nodeBuffer)),Array.from(renderer.dataset.positions),'selection keeps the original record-order position buffer');
  renderer.dataset.addNodes([{id:'c',type:'Person'}]);renderer.sync();
  const before=Array.from(renderer.dataset.positions),uploadCount=uploads.length;renderer.draw();assertGroupedNodes(renderer,buffers,draws,appearance);draws.length=0;
  renderer.draw();assert.equal(uploads.length,uploadCount,'camera draws reuse grouped position uploads');draws.length=0;
  assert.deepEqual(Array.from(renderer.dataset.positions),before);
  const replacement=new GraphDataset();replacement.addNodes([{id:'x',type:'Company'},{id:'y',type:'Person'},{id:'z',type:'Company'}]);renderer.setDataset(replacement);
  assert.deepEqual(Array.from(buffers.get(renderer.nodeBuffer)),Array.from(replacement.positions));
  renderer.draw();assertGroupedNodes(renderer,buffers,draws,appearance);
});

test('dense palette groups stay bounded and selection retains original record indices',()=>{
  const {renderer,buffers,draws}=bufferScene(),{appearance}=load(true),types=['','KS_ATTRIBUTE_VALUE',...Array.from({length:128},(_,i)=>'Type'+i)];
  renderer.dataset.addNodes(Array.from({length:1200},(_,i)=>({id:'node'+i,type:types[i%types.length]})),new Float32Array(Array.from({length:2400},(_,i)=>i/2400)));
  renderer.sync();renderer.draw();
  const points=draws.filter(row=>row.mode===renderer.gl.POINTS);
  assert.equal(points.length,1,'large type sets need one draw for normal points');
  const [normal]=points;
  assert.equal(normal.count,renderer.dataset.nodeCount);
  assert.equal(normal.program,renderer.pointProgram,'four-pixel points use the circular shader');
  assert.equal(normal.uniforms.get('u_vertexColor'),true);
  const color=normal.attributes.get(renderer.pointLocations.typeColor);
  assert.equal(color.normalized,true);
  assert.equal(color.type,renderer.gl.UNSIGNED_BYTE);
  const positions=buffers.get(normal.attributes.get(renderer.pointLocations.position).buffer),colors=buffers.get(color.buffer);
  const expected=new Map(renderer.dataset.records.map((record,i)=>[renderer.dataset.positions[i*2],appearance.rgbFor(record)]));
  assert.equal(new Set(renderer.dataset.records.map(record=>Array.from(appearance.rgbFor(record)).join(','))).size,types.length);
  for(let i=0;i<normal.count;i++)assert.deepEqual(Array.from(colors.slice(i*3,i*3+3)),Array.from(expected.get(positions[i*2])));
  renderer.dataset.records=new Proxy(renderer.dataset.records,{get(target,key,receiver){if(/^\d+$/.test(String(key)))throw new Error('camera frames cannot read per-node styles');return Reflect.get(target,key,receiver);}});
  draws.length=0;renderer.selected=1199;renderer.draw();
  const ring=draws.filter(row=>row.mode===renderer.gl.POINTS).at(-1);
  assert.equal(ring.first,1199);assert.equal(ring.count,1);assert.equal(ring.program,renderer.pointProgram);
  assert.equal(ring.attributes.get(renderer.pointLocations.position).buffer,renderer.nodeBuffer);
  assert.equal(ring.attributes.size,1,'the selection ring uses its uniform color');
});

test('line and cached relation draws do not read beyond grouped entity positions',()=>{
  const {renderer,GraphDataset,draws}=bufferScene();renderer.dataset.addNodes([{id:'a',type:'Person'},{id:'b',type:'Company'}]);
  renderer.dataset.addEdges(Array.from({length:5001},(_,i)=>({id:'r'+i,subject_id:'a',object_id:'b'})));
  renderer.sync();renderer.draw();
  const normal=draws.filter(row=>row.mode===renderer.gl.POINTS);
  assert.equal(normal.reduce((sum,row)=>sum+row.count,0),2,'normal color groups retain every entity');
  assert.ok(normal.every(row=>row.attributes.size===1),'relations and nodes require only a position attribute');
  renderer.showEdges=false;renderer.draw();
  const sparse=new GraphDataset();sparse.addNodes([{id:'a',type:'Person'},{id:'b',type:'Company'}]);
  sparse.addEdges(Array.from({length:3},(_,i)=>({id:'s'+i,subject_id:'a',object_id:'b'})));
  renderer.setDataset(sparse);renderer.showEdges=true;renderer.draw();
});

for(const edgeCount of [3,5001])test('relation picking highlights only its existing edge vertices with '+edgeCount+' relations',()=>{
  const {renderer,GraphDataset,draws}=bufferScene(),selections=[];
  renderer.onSelect=record=>selections.push(record);
  const nodes=[{id:'a',type:'Person'},{id:'b',type:'Person'},{id:'c',type:'Company'},{id:'d',type:'Company'}];
  renderer.dataset.addNodes(nodes,new Float32Array([-.8,0,.8,0,-.8,.6,.8,.6]));
  const relation={id:'picked-relation',subject_id:'a',object_id:'b',type:'knows'};
  renderer.dataset.addEdges(Array.from({length:edgeCount},(_,i)=>i===1?relation:{id:'other-'+i,subject_id:'c',object_id:'d'}));renderer.sync();draws.length=0;
  let edgeReads=0;renderer.dataset.edges=new Proxy(renderer.dataset.edges,{get(target,key,receiver){
    if(['indexOf','find','findIndex'].includes(key))throw new Error('selection must keep the winning edge index during its existing scan');
    if(/^\d+$/.test(String(key)))edgeReads++;return Reflect.get(target,key,receiver);
  }});
  const pick=(x,y)=>renderer.pick(...renderer.camera.worldToScreen(x,y,renderer.width,renderer.height));
  const edgeY=edgeCount>4000?0:20/renderer.camera.unit(renderer.width,renderer.height);
  assert.equal(pick(0,edgeY),relation);assert.equal(selections.at(-1),relation);assert.equal(renderer.selected,-1);assert.equal(renderer.selectedEdge,1);
  assert.equal(edgeReads,edgeCount,'relation selection uses its existing single candidate scan');
  renderer.draw();assert.equal(edgeReads,edgeCount,'highlight drawing does not rescan relation records');
  const dense=edgeCount>4000,mode=dense?renderer.gl.LINES:renderer.gl.TRIANGLES;
  const lines=draws.filter(row=>row.mode===mode),overlay=lines.at(-1);
  assert.equal(lines.length,dense?1:2);assert.equal(overlay.first,dense?2:6);assert.equal(overlay.count,dense?2:6);
  assert.equal(overlay.attributes.get(renderer.locations.position).buffer,dense?renderer.edgeBuffer:renderer.strokeBuffer);
  assert.equal(overlay.attributes.size,dense?1:3);
  assert.deepEqual(overlay.color,[22/255,137/255,233/255,1]);
  assert.ok(draws.indexOf(overlay)<draws.findIndex(row=>row.mode===renderer.gl.POINTS),'nodes render above the relation overlay');
  draws.length=0;renderer.showEdges=false;renderer.draw();assert.equal(draws.filter(row=>row.mode===mode).length,0);
  renderer.showEdges=true;assert.equal(pick(-.8,0),nodes[0]);assert.equal(renderer.selectedEdge,-1);
  pick(0,edgeY);assert.equal(pick(-1.2,-.8),null);assert.equal(renderer.selectedEdge,-1);
  pick(0,edgeY);renderer.locate('a');assert.equal(renderer.selectedEdge,-1);
  renderer.camera.scale=1;renderer.camera.x=0;renderer.camera.y=0;pick(0,edgeY);
  const replacement=new GraphDataset();replacement.addNodes(nodes);renderer.setDataset(replacement);assert.equal(renderer.selectedEdge,-1);
});

for(const scale of [.25,1,4])for(const dpr of [1,2])test(`graph click targets keep their CSS-pixel tolerance at zoom ${scale} and DPR ${dpr}`,()=>{
  const {renderer}=bufferScene(),selected=[];
  renderer.dpr=dpr;renderer.camera.scale=scale;renderer.onSelect=row=>selected.push(row);
  const nodes=[{id:'a',kind:'entity'},{id:'b',kind:'entity'}];
  const relation={id:'ab',kind:'relation',subject_id:'a',object_id:'b'};
  renderer.dataset.addNodes(nodes,new Float32Array([-.4,0,.4,0]));renderer.dataset.addEdges([relation]);renderer.sync();
  const middle=renderer.camera.worldToScreen(0,0,renderer.width,renderer.height);
  middle[1]-=Math.min(.8*.1*renderer.camera.unit(renderer.width,renderer.height),40)/2;
  assert.equal(renderer.pick(middle[0],middle[1]+9),relation,'a thin line is selectable inside its 10px CSS halo');
  assert.equal(renderer.selectedEdge,0);assert.equal(selected.at(-1),relation);
  assert.equal(renderer.pick(middle[0],middle[1]+11),null,'blank space outside the halo does not select a relationship');
  const node=renderer.camera.worldToScreen(-.4,0,renderer.width,renderer.height);
  assert.equal(renderer.pick(node[0],node[1]+11),nodes[0],'a node has at least a 24px click target');
  assert.equal(renderer.selectedEdge,-1,'node priority clears the previous relationship');
  renderer.showEdges=false;
  assert.equal(renderer.pick(middle[0],middle[1]+9),null,'hidden relationships remain unselectable');
});

test('larger graph hit targets still choose the closest existing relationship',()=>{
  const {renderer}=bufferScene();renderer.onSelect=()=>{};
  renderer.dataset.addNodes([{id:'a'},{id:'b'},{id:'c'},{id:'d'}],new Float32Array([-.5,0,.5,0,-.5,.04,.5,.04]));
  const lower={id:'lower',subject_id:'a',object_id:'b'},upper={id:'upper',subject_id:'c',object_id:'d'};
  renderer.dataset.addEdges([lower,upper]);renderer.sync();
  const [x,y]=renderer.camera.worldToScreen(0,0,renderer.width,renderer.height);
  assert.equal(renderer.pick(x,y-23),upper,'overlapping halos resolve by distance rather than input order');
  assert.equal(renderer.selectedEdge,1);
});

test('reciprocal relationships follow distinct arcs and continue to meet a dragged node',()=>{
  const {renderer,buffers}=bufferScene();renderer.onSelect=()=>{};
  renderer.dataset.addNodes([{id:'a'},{id:'b'}],new Float32Array([-.8,0,.8,0]));
  const forward={id:'forward',subject_id:'a',object_id:'b'},reverse={id:'reverse',subject_id:'b',object_id:'a'};
  renderer.dataset.addEdges([forward,reverse]);renderer.sync();
  const pick=(x,y)=>renderer.pick(x,y);
  assert.equal(pick(400,280),forward);assert.equal(pick(400,320),reverse);assert.equal(pick(400,300),null);
  renderer.moveNode(renderer.beginNodeDrag(0),-.4,0);
  assert.equal(pick(460,282),forward);assert.equal(pick(460,318),reverse);
  const vertices=buffers.get(renderer.strokeBuffer);
  assert.deepEqual(Array.from(vertices.slice(0,4)),Array.from(renderer.renderPositions));
  assert.deepEqual(Array.from(vertices.slice(36,40)),[...renderer.renderPositions.slice(2),...renderer.renderPositions.slice(0,2)]);
});

test('small graph nodes keep a readable diameter after zooming out',()=>{
  const {renderer}=smallRelationshipScene();renderer.camera.scale=.15;
  for(let i=0;i<renderer.dataset.nodeCount;i++)assert.ok(renderer.nodeScreenSize(i)>=12);
});

test('context restoration refreshes grouped positions and destroy disposes their buffer',()=>{
  const {renderer,buffers,deleted}=bufferScene();renderer.dataset.addNodes([{id:'a',type:'Person'}]);renderer.sync();
  const before=renderer.groupedNodeBuffer;assert.ok(buffers.get(before) instanceof Float32Array);
  const expected=Array.from(buffers.get(before));renderer.setupGL();renderer.sync();
  assert.notEqual(renderer.groupedNodeBuffer,before);assert.deepEqual(Array.from(buffers.get(renderer.groupedNodeBuffer)),expected);
  const current=renderer.groupedNodeBuffer;renderer.abort={abort(){}};renderer.observer={disconnect(){}};renderer.host={};renderer.pendingFrame=0;
  renderer.destroy();
  assert.ok(deleted.includes(current),'the grouped position buffer belongs to the renderer lifecycle');
});

test('a renderer loaded without appearance helpers still prepares usable color groups',()=>{
  const {renderer,buffers}=bufferScene(false);renderer.dataset.addNodes([{id:'a',type:'Person'}]);renderer.sync();
  assert.ok(buffers.get(renderer.groupedNodeBuffer) instanceof Float32Array);assert.equal(renderer.nodeRanges.length,1);
});

function overviewScene({outlier=false,extent=.8}={}){
  const scene=bufferScene(),{renderer}=scene,positions=new Float32Array(10000);
  for(let i=0;i<5000;i++){positions[i*2]=(i%100)/99*extent*2-extent;positions[i*2+1]=Math.floor(i/100)/49*extent*2-extent;}
  if(outlier)positions[0]=4;
  renderer.dataset.addNodes(Array.from({length:5000},(_,i)=>({id:'overview'+i,type:'Type'+i%3})),positions);
  renderer.dataset.addEdges([{id:'overview-edge',subject_id:'overview0',object_id:'overview4999'}]);renderer.sync();return scene;
}

function warmOverview(scene){scene.renderer.draw();scene.renderer.draw();scene.draws.length=0;}

test('manual selected ring outside the viewport cannot enter the complete-view cache',()=>{
  const {renderer}=overviewScene();renderer.selected=0;
  renderer.moveNode(renderer.beginNodeDrag(0),(renderer.width/2-5)/renderer.camera.unit(renderer.width,renderer.height),0);
  assert.equal(renderer.canCaptureView(),false,'cache eligibility must use the manual display coordinates');
});

test('complete overview cache reuses one affine quad with exact dataset counts',()=>{
  const scene=overviewScene(),{renderer,copies,draws}=scene;renderer.draw();assert.equal(copies.length,0,'append frames avoid copying a new bitmap each batch');
  renderer.draw();assert.equal(copies.length,1,'a stable complete overview is copied once');draws.length=0;
  const original=new (load().Camera)();renderer.camera.pan(12,6,800,600);renderer.camera.zoomAt(1.2,400,300,800,600);renderer.draw();
  assert.equal(draws.length,1);assert.equal(draws[0].program,renderer.viewProgram);assert.equal(copies.length,1);
  const scale=draws[0].uniforms.get('u_scale'),offset=draws[0].uniforms.get('u_offset');
  for(const [x,y] of [[-.8,-.8],[.35,.6],[.8,.8]]){
    const [oldX,oldY]=original.worldToScreen(x,y,800,600),[expectedX,expectedY]=renderer.camera.worldToScreen(x,y,800,600);
    const nextX=(((oldX/800*2-1)*scale[0]+offset[0])+1)*400,nextY=(1-((1-oldY/600*2)*scale[1]+offset[1]))*300;
    assert.ok(Math.abs(nextX-expectedX)<1e-5&&Math.abs(nextY-expectedY)<1e-5,'cached pixels follow the camera world mapping');
  }
  const stats=renderer.stats();assert.equal(stats.node_layer,'complete-view-cache');assert.equal(stats.cached_entities,5000);
  assert.equal(stats.drawn_entities,5000);assert.equal(stats.drawn_relations,1);
  renderer.dataset.records=new Proxy(renderer.dataset.records,{get(target,key,receiver){if(/^\d+$/.test(String(key)))throw new Error('overview frames cannot scan records');return Reflect.get(target,key,receiver);}});
  renderer.draw();assert.equal(copies.length,1);
});

test('opaque overview copies use a compatible RGB destination format',()=>{
  const scene=overviewScene(),{renderer,gl,copies}=scene;warmOverview(scene);
  assert.equal(copies[0].format,gl.RGB,'alpha:false framebuffer cannot copy into RGBA');
  assert.equal(renderer.stats().view_cache_error,0);renderer.draw();assert.equal(renderer.stats().node_layer,'complete-view-cache');
});

test('wide high-DPI overview caches preserve physical pixels within the same area budget',()=>{
  for(const [width,height] of [[2560,960],[2808,1340]]){
    const scene=overviewScene(),{renderer,copies}=scene;
    renderer.viewMaxSize=4096;renderer.width=width/2;renderer.height=height/2;
    renderer.canvas.width=width;renderer.canvas.height=height;renderer.dpr=2;
    warmOverview(scene);assert.equal(copies.length,1,'a wide viewport within 16MiB must retain the complete cache');
    assert.equal(copies[0].width,width);assert.equal(copies[0].height,height,'capture at original physical resolution');
  }
  const scene=overviewScene();scene.renderer.viewMaxSize=4096;
  scene.renderer.canvas.width=3000;scene.renderer.canvas.height=1600;
  warmOverview(scene);assert.equal(scene.copies.length,0,'the unchanged 16MiB area budget still limits allocation');
});

test('a cropped node, deep zoom, or oversized canvas always keeps exact live groups',()=>{
  for(const kind of ['cropped','deep','size','unsupported']){
    const scene=overviewScene({outlier:kind==='cropped'}),{renderer,gl,draws,copies}=scene;
    if(kind==='deep')renderer.camera.scale=10;
    if(kind==='size')renderer.canvas.width=4097;
    if(kind==='unsupported')gl.copyTexImage2D=undefined;
    renderer.draw();renderer.draw();draws.length=0;renderer.draw();
    assert.equal(copies.length,0,kind+' must not capture an incomplete or unsupported scene');
    assert.ok(draws.some(row=>row.mode===gl.POINTS));assert.equal(renderer.stats().node_layer,'live-color-groups');
  }
});

test('actual short graph canvases can cache the full stable layout and selected ring',()=>{
  for(const height of [280,400])for(const selected of [-1,0]){
    const scene=overviewScene({extent:.95}),{renderer,copies,draws}=scene;renderer.height=height;renderer.canvas.height=height;renderer.selected=selected;
    warmOverview(scene);assert.equal(copies.length,1,'all centers and the selected ring fit at '+height+'px');renderer.draw();
    assert.equal(draws.length,1);assert.equal(draws[0].program,renderer.viewProgram);
  }
});

test('complete overview caching accounts for a curve that leaves the node bounds',()=>{
  const {renderer}=overviewScene();
  renderer.moveNode(renderer.beginNodeDrag(0),-.8,.96);
  renderer.moveNode(renderer.beginNodeDrag(4999),.8,.96);
  assert.equal(renderer.canCaptureView(),false,'a visible pair of endpoints can still have a clipped arc');
  renderer.showEdges=false;
  assert.equal(renderer.canCaptureView(),true);
});

test('overview texture allocation errors disable only the optional cache',()=>{
  const scene=overviewScene(),{renderer,gl,draws,copies}=scene;gl.getError=()=>1285;warmOverview(scene);renderer.draw();
  assert.equal(copies.length,1);assert.ok(draws.some(row=>row.mode===gl.POINTS));assert.equal(renderer.stats().cached_entities,0);
  assert.equal(renderer.stats().node_layer,'live-color-groups');assert.equal(renderer.stats().view_cache_error,1285);
});

test('overview cache invalidates selection, edges, dimensions, append and replacement',()=>{
  for(const change of ['node','edge','visibility','size','dpr','append','relation','replace','restore']){
    const scene=overviewScene(),{renderer,draws,GraphDataset,copies}=scene;warmOverview(scene);assert.equal(copies.length,1);
    if(change==='node')renderer.selected=5;
    if(change==='edge')renderer.selectedEdge=0;
    if(change==='visibility')renderer.showEdges=false;
    if(change==='size')renderer.canvas.width=801;
    if(change==='dpr')renderer.dpr=2;
    if(change==='append'){renderer.dataset.addNodes([{id:'new',type:'Type1'}],new Float32Array([4,0]));renderer.sync();}
    if(change==='relation'){renderer.dataset.addEdges([{id:'new-edge',subject_id:'overview1',object_id:'overview2'}]);renderer.sync();}
    if(change==='replace'){const d=new GraphDataset();d.addNodes(renderer.dataset.records,renderer.dataset.positions);renderer.setDataset(d);}
    if(change==='restore'){renderer.setupGL();renderer.sync();}
    renderer.draw();assert.ok(draws.some(row=>row.mode===renderer.gl.POINTS),change+' must render live on invalidation');
    assert.equal(renderer.stats().node_layer,'live-color-groups');assert.equal(renderer.stats().cached_entities,0);
  }
});

test('deep zoom falls back live and the complete cached overview can be reused on return',()=>{
  const scene=overviewScene(),{renderer,draws}=scene;warmOverview(scene);renderer.camera.scale=8;renderer.draw();
  assert.ok(draws.some(row=>row.mode===renderer.gl.POINTS));draws.length=0;renderer.camera.scale=1;renderer.draw();
  assert.equal(draws.length,1);assert.equal(draws[0].program,renderer.viewProgram);
});

test('destroy releases the bounded overview texture',()=>{
  const scene=overviewScene(),{renderer,deletedTextures}=scene;warmOverview(scene);const texture=renderer.viewTexture;
  assert.ok(texture);renderer.abort={abort(){}};renderer.observer={disconnect(){}};renderer.host={};renderer.pendingFrame=0;renderer.destroy();
  assert.ok(deletedTextures.includes(texture));
});

test('bounded exploration overlay preserves the real complete-view cache and clearing restores its canvas',()=>{
  const scene=overviewScene(),{renderer,draws,copies}=scene;renderer.selected=0;warmOverview(scene);
  assert.ok(renderer.viewSnapshot);renderer.canvas.style={opacity:''};const geometry=[];
  renderer.labelContext={setTransform(){},clearRect(){},save(){},restore(){},beginPath(){},moveTo(){},lineTo(){},closePath(){this.path='arrow';},quadraticCurveTo(){geometry.push('edge');},arc(){this.path='node';},stroke(){},fill(){geometry.push(this.path);}};
  renderer.drawLabels=load().Renderer.prototype.drawLabels;renderer.showLabels=false;
  const nodes=['overview0','overview4999'],edge=renderer.dataset.edges[0];
  renderer.setExplorationFocus({nodeIds:new Set(nodes),edgeIds:new Set([edge.id]),edgeRecords:[edge]});renderer.draw();
  assert.deepEqual(geometry,['edge','arrow','node','node']);assert.equal(draws.length,1);assert.equal(draws[0].program,renderer.viewProgram);
  assert.equal(renderer.stats().node_layer,'complete-view-cache');assert.equal(renderer.stats().drawn_entities,5000);assert.equal(renderer.stats().drawn_relations,1);assert.equal(copies.length,1);
  assert.equal(renderer.canvas.style.opacity,'0.18');renderer.setExplorationFocus(null);assert.equal(renderer.canvas.style.opacity,'');
});
