const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const {fixture}=require('./fixtures/ledger-ui.cjs');
const web=name=>fs.readFileSync(path.join(__dirname,'../../knowledge_service/web',name),'utf8');
const settle=async()=>{for(let i=0;i<4;i++)await new Promise(resolve=>setImmediate(resolve));};
const deferred=()=>{let resolve;const promise=new Promise(done=>resolve=done);return {promise,resolve};};

test('project picker coalesces its directory reads and refreshes on mutation and session changes',async()=>{
  const env=fixture(),{context,get}=env,reads=[];
  let token='first',answer=deferred();
  context.window.Auth={whenReady:async()=>{},scopeCacheOwner:()=>{const owner=token;return ()=>owner===token;}};
  context.document.getElementById=get;
  context.fetch=async url=>{reads.push(url);const projects=await answer.promise;return {ok:true,text:async()=>JSON.stringify({projects})};};
  vm.runInContext(web('app.js'),context);

  const first=vm.runInContext('projects()',context), second=vm.runInContext('projects()',context);
  await settle();
  assert.deepEqual(reads,['/api/projects?include_counts=false']);
  answer.resolve([{id:'p',name:'原项目'}]);
  await Promise.all([first,second]);
  await vm.runInContext('projects()',context);
  assert.equal(reads.length,1);
  assert.match(get('project').innerHTML,/原项目/);

  answer=deferred();
  const outdated=vm.runInContext('projects({refresh:true})',context);
  const outdatedResult=assert.rejects(outdated,/登录状态已变化/);
  await settle();
  const previousAnswer=answer;
  token='second';answer=deferred();
  const currentDirectory=vm.runInContext('projects()',context);
  answer.resolve([{id:'q',name:'新项目'}]);
  await currentDirectory;
  previousAnswer.resolve([{id:'p',name:'过期项目'}]);
  await outdatedResult;
  assert.equal(reads.length,3);
  assert.match(get('project').innerHTML,/新项目/);
  assert.doesNotMatch(get('project').innerHTML,/过期项目/);
});

for(const hasDocuments of [true,false])test('project cards offer entry before stats finish, using the selected project document probe ('+hasDocuments+')',async()=>{
  const env=fixture(),{context,get}=env,pending=deferred(),opened=[],queries=[];
  const enter=get('enter-project');enter.dataset.switch='p';
  const card=get('project-card');card.dataset.projectId='p';
  const publish=get('project-publication'),counts=get('project-counts');
  card.querySelector=selector=>selector==='.project-publication'?publish:counts;
  const root=get('projects-root');
  root.querySelectorAll=selector=>selector==='[data-switch]'?[enter]:selector==='.project-card'?[card]:[];
  context.document.getElementById=get;
  context.Event=class{};
  context.window.KnowledgeTabs={open:name=>opened.push(name)};
  get('project').dispatchEvent=()=>{};
  context.projects=async()=>[{id:'p',name:'先显示的项目'}];
  context.api=async url=>{queries.push(url);return url==='/api/projects'?pending.promise:{has_documents:hasDocuments};};
  vm.runInContext(web('projects-view.js'),context);

  const loading=context.window.ProjectsView.refresh();
  await settle();
  assert.match(root.innerHTML,/先显示的项目/);
  assert.match(root.innerHTML,/进入项目/);
  assert.match(root.innerHTML,/待获取/);
  const click=enter.onclick;
  await click();
  assert.deepEqual(queries,['/api/projects','/api/projects/p?include_has_documents=true']);
  assert.deepEqual(opened,[hasDocuments?'qa':'sources']);
  pending.resolve({projects:[{id:'p',counts:{documents:3},ontology_publications:1}]});
  await loading;await settle();
  assert.equal(enter.onclick,click,'stats hydration preserves the existing buttons');
  assert.match(counts.innerHTML,/>3<\/strong>/);
  assert.match(publish.textContent,/1 个发布快照/);
});

test('Neo4j verification waits for the overview disclosure and supports manual checks',async()=>{
  const env=fixture(),{context,get}=env,reads=[],loaders=new Map();
  const panel=get('storage-panel'),output=get('storage-output'),check=get('storage-check');
  check.dataset.storage='check';panel.open=false;
  panel.querySelector=()=>output;panel.querySelectorAll=()=>[check];
  get('tab-dashboard').appendChild=()=>{};
  get('project').selectedOptions=[{textContent:'Project'}];
  context.document.getElementById=get;
  context.document.createElement=()=>panel;
  context.window.RuntimeView={on:(name,fn)=>loaders.set(name,fn)};
  context.api=async url=>{reads.push(url);return {connected:true,database:'neo4j'};};
  vm.runInContext(web('storage.js'),context);
  await loaders.get('overview')?.();
  assert.deepEqual(reads,[]);

  panel.open=true;
  for(const fn of panel.events.toggle||[])await fn();
  assert.deepEqual(reads,['/api/storage/neo4j/check','/api/projects/p/storage/neo4j']);
  assert.match(output.textContent,/连接正常/);
  await check.onclick();
  assert.equal(reads.at(-1),'/api/storage/neo4j/check');
  assert.equal(reads.length,3);
});

test('project cards stay idle at startup and still load on project page entry',async()=>{
  const env=fixture(),{context,get}=env;
  get('tab-projects').className='hidden';context.window.Auth={whenReady:()=>Promise.resolve()};
  context.projects=async()=>{env.calls.push({url:'/api/projects?include_counts=false'});return [];};
  vm.runInContext(web('projects-view.js'),context);await settle();assert.equal(env.calls.length,0);
  get('tab-projects').className='';await context.window.ProjectsView.refresh();
  assert.equal(env.calls.length,1);assert.match(get('projects-root').innerHTML,/id="projects-find"/);
});

test('project cards show Beijing time to the second and a fallback for missing dates',async()=>{
  const env=fixture(),{context,get}=env;
  get('tab-projects').className='hidden';
  context.window.Auth={whenReady:()=>Promise.resolve()};
  context.projects=async()=>[
    {id:'p',name:'项目一',created_at:'2026-11-02T06:30:24.524765Z'},
    {id:'q',name:'项目二'},
  ];
  context.api=async()=>({projects:[]});
  vm.runInContext(web('projects-view.js'),context);
  get('tab-projects').className='';
  await context.window.ProjectsView.refresh();
  const html=get('projects-root').innerHTML;
  assert.match(html,/创建于 2026年11月02日 14:30:24/);
  assert.match(html,/创建于 —/);
  assert.doesNotMatch(html,/T06:30|524765|Invalid Date/);
});

test('explicit project management refresh waits for authentication without an eager startup read',async()=>{
  const env=fixture(),{context}=env,auth=deferred();
  context.window.Auth={whenReady:()=>auth.promise};
  context.projects=async()=>{env.calls.push({url:'/api/projects?include_counts=false'});return [];};
  vm.runInContext(web('projects-view.js'),context);
  const loading=context.window.ProjectsView.refresh();await settle();
  assert.equal(env.calls.length,0);
  auth.resolve();await loading;assert.equal(env.calls.length,1);
});

for(const id of ['apply-scope','reset-scope'])test('ledger '+id+' loads once through its scope event',async()=>{
  const env=fixture(),{get,events,calls}=env;
  get(id).onclick=()=>{for(const handler of events['workspace:scope-changed'])handler({detail:{page:'records'}});};
  await get(id).click();await settle();
  assert.equal(calls.filter(call=>call.url.endsWith('/records/page')&&call.body.limit===50).length,1);
});

test('ledger requests the page before fetching category totals in one request',async()=>{
  const env=fixture();
  await env.context.window.refreshKnowledgeLedger();
  await settle();
  const counts=env.calls.filter(call=>call.url.endsWith('/records/counts'));
  assert.equal(counts.length,1);
  assert.deepEqual(Array.from(counts[0].body.kinds),['entity','relation','attribute','chunk']);
  const page=env.calls.find(call=>call.url.endsWith('/records/page')&&call.body.limit===50);
  assert.equal(page.body.include_total,false);
  assert.ok(env.calls.indexOf(page)<env.calls.indexOf(counts[0]));
  assert.equal(env.calls.filter(call=>call.url.endsWith('/records/page')&&call.body.limit===1).length,0);
  assert.equal(env.calls.filter(call=>call.url.endsWith('/ontologies?metadata_only=true')).length,1);
});

test('project settings select the target runtime section before activating its loaders',async()=>{
  const source=web('projects-view.js'),nodes=new Map(),loads=[],modelSettings=[];let active='overview';
  const get=id=>{if(!nodes.has(id))nodes.set(id,{value:'',focus(){},select(){},dispatchEvent(){}});return nodes.get(id);};
  const runtime={show(view,options={}){active=view;if(options.load!==false)loads.push(view);}};
  const context=vm.createContext({projectsCache:[{id:'p',name:'Project'}],selectProject:id=>{get('project').value=id;},document:{activeElement:get('settings-trigger')},
    openModal:()=>({overlay:{querySelector:selector=>get(selector)},close(){}}),openDelete(){},esc:value=>value,
    window:{RuntimeView:runtime,ProjectModelConfig:{open:(...args)=>modelSettings.push(args)},KnowledgeTabs:{open(){runtime.show(active);}}}});
  vm.runInContext(source.slice(source.indexOf('  function openRename('),source.indexOf('  function openDelete(')),context);
  context.openRename('p');await get('#project-backup').onclick();assert.deepEqual(loads,['snapshots']);assert.equal(get('project').value,'p');
  context.openRename('p');get('#project-model-config').onclick();
  assert.deepEqual(modelSettings,[['p','Project',get('settings-trigger')]]);
});

function batches({realRuntime=false}={}){
  const env=fixture(),{context,get,events}=env,calls=[],timers=new Map(),library={active:false,mode:'upload'};
  const prototype=Object.getPrototypeOf(get('project'));
  Object.defineProperty(prototype,'childElementCount',{get(){return this.children.length;}});
  prototype.prepend=function(...children){this.children.unshift(...children);};
  prototype.remove=function(){this.removed=true;};
  prototype.removeChild=function(child){this.children.splice(this.children.indexOf(child),1);};
  prototype.insertBefore=function(child,before){
    if(this.children.includes(child))this.removeChild(child);
    this.children.splice(before===null?this.children.length:this.children.indexOf(before),0,child);
  };
  context.document.getElementById=get;
  get('project').value='p';get('tab-ingest').className='hidden';get('tab-runtime').className='hidden';get('tab-jobs').className='hidden';
  context.window.LibraryWorkspace={snapshot:()=>library};
  context.window.RuntimeView={current:'overview',on(name,fn){this[name]=fn;}};
  if(realRuntime){
    for(const id of ['body','tab-runtime','tab-dashboard','tab-jobs','tab-evaluation']){
      const node=get(id);node.classList.toggle=(name,on)=>{
        const values=new Set(node.className.split(' ').filter(Boolean));if(on)values.add(name);else values.delete(name);node.className=[...values].join(' ');
      };
    }
    context.document.body=get('body');const originalQuery=context.document.querySelector;
    context.document.querySelector=selector=>selector==='[data-tab="runtime"]'?get('runtime-nav'):originalQuery(selector);
    vm.runInContext(web('runtime-view.js'),context);
  }
  context.window.DocumentUploadQueue={generation:0,setCapabilities(){},setStatus(){}};
  let next=0;context.setTimeout=(fn,delay)=>{const id=++next;timers.set(id,{fn,delay});return id;};context.clearTimeout=id=>timers.delete(id);
  context.AbortController=AbortController;
  const batch={id:'b',status:'running',total_items:1,requested_concurrency:'auto',effective_concurrency:1,counts:{running:1}};
  let respond=async url=>url==='/api/ingest/capabilities'?{concurrency_choices:['auto',1]}:
    url.endsWith('?limit=20')?{items:[batch]}:url.includes('/items?')?{batch,items:[],next_cursor:null}:batch;
  context.fetch=async(url,options)=>{calls.push({url,options});const data=await respond(url,options);return {ok:true,json:async()=>data};};
  vm.runInContext(web('ingest-batches.js'),context);
  const api=context.window.IngestBatches;
  context.window.LibraryWorkspace.open=()=>{drawer();void api.loadRecent();};
  const visibility=()=>api.visibilityChanged?.();
  function drawer(active=true,mode='batches'){library.active=active;library.mode=mode;get('tab-ingest').className=active?'':'hidden';visibility();}
  function jobs(active=true){get('tab-runtime').className=active?'':'hidden';get('tab-jobs').className=active?'':'hidden';context.window.RuntimeView.current=active?'jobs':'overview';visibility();}
  function change(project){get('project').value=project;for(const handler of get('project').events.change||[])handler();}
  function page(name){for(const handler of events['workspace:page-changed']||[])handler({detail:{page:name}});}
  const descendants=node=>[node,...node.children.flatMap(descendants)];
  const details=()=>descendants(get('ingest-batches')).filter(node=>node.dataset.batchId==='b');
  return {...env,api,calls,timers,batch,drawer,jobs,change,page,details,descendants,respond(fn){respond=fn;}};
}

test('hidden batch module readiness, refresh and project changes issue no reads',async()=>{
  const env=batches();await env.api.ready;await env.api.loadRecent();env.change('q');await settle();
  assert.equal(env.calls.length,0);assert.equal(env.timers.size,0);
});

test('batch candidate action keeps the selected batch scope instead of opening a project pool',async()=>{
  const env=batches(),opened=[];env.batch.settings={extraction_mode:'discovery'};env.batch.counts={completed:1};env.batch.status='completed';
  env.context.window.Auth={isAdmin:()=>true};env.context.window.KnowledgeNavigation={open:async()=>{}};env.context.window.OntologyIntake={open:async scope=>opened.push(scope)};
  env.drawer();await env.api.ready;await env.api.loadRecent();
  const all=()=>env.descendants(env.get('ingest-batches'));
  await all().find(node=>node.textContent==='查看批次详情').onclick();await settle();
  const action=all().find(node=>node.textContent==='核对本批次候选');assert.ok(action);await action.onclick();await settle();
  assert.equal(opened[0].batchId,'b');assert.equal(opened[0].documentId,undefined);
});

test('real runtime section changes invalidate a prior jobs visit before reopening',async()=>{
  const env=batches({realRuntime:true}),old=deferred(),fresh=deferred();let reads=0;
  env.respond(()=>++reads===1?old.promise:fresh.promise);
  env.context.window.RuntimeView.show('jobs');
  env.context.window.RuntimeView.show('overview');const aborted=env.calls[0].options.signal.aborted;
  env.context.window.RuntimeView.show('jobs');const reopenedReads=env.calls.length;
  fresh.resolve({items:[{...env.batch,status:'completed',counts:{completed:1}}]});await settle();
  old.resolve({items:[env.batch]});await settle();
  assert.equal(aborted,true,'leaving the jobs section must abort its pending list');
  assert.equal(reopenedReads,2,'reopening jobs must read a fresh list');
  const labels=env.descendants(env.get('ingest-batch-tasks')).map(node=>node.textContent).join(' ');
  assert.match(labels,/完成/);assert.doesNotMatch(labels,/处理中/);
});

test('runtime batch summaries lead with the processing mode and keep file progress and the detail link',async()=>{
  const env=batches(),opened=[];
  env.batch.id='batch-123456';env.batch.settings={extraction_mode:'documents'};
  env.batch.created_at='2026-11-23T01:00:00Z';env.batch.total_items=3;
  env.batch.counts={completed:1,running:1,needs_attention:1};
  env.context.window.LibraryWorkspace.openBatch=async options=>opened.push(options);
  env.jobs();await env.api.loadRecent();
  const host=env.get('ingest-batch-tasks'),nodes=env.descendants(host);
  assert.equal(nodes.find(node=>node.className==='runtime-task-title').textContent,'仅文档检索');
  assert.equal(nodes.find(node=>node.className==='runtime-task-meta').textContent,'批次 #batch-12 · 2026年11月23日 09:00:00');
  const progress=nodes.find(node=>node.tagName==='progress');
  assert.equal(progress.max,3);assert.equal(progress.value,2);
  assert.ok(nodes.some(node=>node.textContent==='已结束 2 / 3 个文件'));
  await nodes.find(node=>node.textContent==='查看批次详情').onclick();
  assert.equal(opened[0].projectId,'p');assert.equal(opened[0].batchId,'batch-123456');
  assert.equal(env.calls.length,1);
});

test('runtime batch list distinguishes an empty project from a failed read',async()=>{
  const env=batches();env.jobs();
  env.respond(async()=>({items:[]}));await env.api.loadRecent();
  const labels=()=>env.descendants(env.get('ingest-batch-tasks')).map(node=>node.textContent).join(' ');
  assert.match(labels(),/当前项目暂无文档批次/);
  env.respond(async()=>{throw Error('服务暂不可用');});await env.api.loadRecent();
  assert.match(labels(),/批次列表读取失败.*服务暂不可用/);
  assert.doesNotMatch(labels(),/当前项目暂无文档批次/);
});

for(const surface of ['jobs','drawer'])test(surface+' batch summaries do not fan out to details or items',async()=>{
  const env=batches();env[surface]();await env.api.loadRecent();await settle();
  assert.deepEqual(env.calls.map(call=>call.url),['/api/projects/p/ingest-batches?limit=20']);
  assert.equal(env.timers.size,0);assert.equal(env.details().length,0);
  const host=env.get(surface==='jobs'?'ingest-batch-tasks':'ingest-batches');
  assert.ok(env.descendants(host).some(node=>node.textContent==='查看批次详情'));
});

test('concurrent visible batch list reads share one request and failed reads can retry',async()=>{
  const env=batches(),gate=deferred();env.drawer();env.respond(()=>gate.promise);
  const first=env.api.loadRecent(),second=env.api.loadRecent();assert.equal(env.calls.length,1);
  gate.resolve({items:[]});await Promise.all([first,second]);
  env.respond(async()=>{throw Error('temporary');});await env.api.loadRecent();
  env.respond(async()=>({items:[]}));await env.api.loadRecent();assert.equal(env.calls.length,3);
});

test('selecting a summary in an open drawer reads details without reloading the list',async()=>{
  const env=batches();env.drawer();
  env.respond(async url=>url.endsWith('?limit=20')?{items:[env.batch]}:
    url.includes('/items?')?{batch:env.batch,items:[{id:'i',status:'running',original_name:'规则.md',stage:'reusing_chunks',progress:10}]}:env.batch);
  await env.api.loadRecent();
  const view=env.descendants(env.get('ingest-batches')).find(node=>node.textContent==='查看批次详情');
  await view.onclick();await settle();
  assert.equal(env.calls.filter(call=>call.url.endsWith('?limit=20')).length,1);
  assert.equal(env.calls.filter(call=>call.url.includes('/items?')).length,1);
  const stage=env.descendants(env.get('ingest-batches')).find(node=>node.className==='batch-file-stage');
  assert.equal(stage.textContent,'当前阶段：复用已解析切片 · 10%');
});

test('expanded batch concurrency is summarized by its progress without exposing the editor',async()=>{
  const env=batches();env.drawer();
  env.batch.total_items=3;
  env.batch.requested_concurrency='auto';
  env.batch.effective_concurrency=4;
  env.batch.can_configure_concurrency=true;
  env.context.window.Auth={isAdmin:()=>true};
  const details=env.api.monitor('p',env.batch);await details.refresh();
  const overview=details.card.children.find(node=>node.className==='batch-overview');
  const nodes=env.descendants(overview);
  assert.ok(nodes.some(node=>node.textContent==='本批并发 自动 · 上限 3 份'));
  assert.equal(nodes.find(node=>node.textContent==='调整并发')['aria-expanded'],'false');
  assert.equal(nodes.find(node=>node.className==='batch-capacity-editor').hidden,true);
});

test('a document link polls its exact file and can return to the full batch',async()=>{
  const env=batches();
  env.drawer();
  env.respond(async url=>url.includes('item_id=file-on-later-page')?
    {batch:env.batch,items:[{id:'file-on-later-page',status:'running',original_name:'目标资料.md',stage:'ocr',progress:42}]}:
    url.includes('/items?')?{batch:env.batch,items:[{id:'other',status:'queued',original_name:'同批其他文件.md'}]}:env.batch);
  env.api.monitor('p',{id:'b'},{itemId:'file-on-later-page'});
  await settle();
  const nodes=()=>env.descendants(env.get('ingest-batches'));
  assert.ok(env.calls.some(call=>call.url.includes('item_id=file-on-later-page')));
  assert.ok(nodes().some(node=>node.textContent==='目标资料.md'));
  assert.ok(nodes().some(node=>node.textContent==='当前阶段：图像识别 · 42%'));
  await nodes().find(node=>node.textContent==='查看本批全部文件').onclick();
  assert.ok(nodes().some(node=>node.textContent==='同批其他文件.md'));
  env.drawer(false);
  assert.equal(env.timers.size,0);
});

test('batch file rows request a summary and read just the selected result on click',async()=>{
  const env=batches();
  env.batch.status='completed';env.batch.settings={extraction_mode:'discovery'};
  const item={id:'completed-file',status:'completed',original_name:'规则.md',document_id:'doc',run_id:'run'};
  const saved={...item,result:{run_id:'run',document:{id:'doc',text:'完整正文'}}};
  const reviews=[],opened=[];
  env.respond(async url=>url.includes('summary_only=true')?{batch:env.batch,items:[item]}:{items:[saved]});
  env.context.window.Auth={isAdmin:()=>true};
  env.context.window.KnowledgeNavigation={open:async()=>{}};
  env.context.window.OntologyIntake={open:async options=>reviews.push(options)};
  env.context.window.IngestResults={showBatchItem:async (summary,options)=>{
    assert.equal(summary,item);
    opened.push(await options.loadItem());
  }};
  env.drawer();
  const details=env.api.monitor('p',env.batch);await details.refresh();
  assert.equal(env.calls.length,1);
  assert.match(env.calls[0].url,/summary_only=true/);
  const buttons=()=>env.descendants(details.card);
  await buttons().find(node=>node.textContent==='核对候选与完善结构').onclick();
  assert.equal(reviews[0].runId,'run');
  assert.equal(env.calls.length,1);
  await buttons().find(node=>node.textContent==='查看本次抽取结果').onclick();
  assert.equal(env.calls.length,2);
  assert.match(env.calls[1].url,/\/items\?limit=1&item_id=completed-file$/);
  assert.deepEqual(opened,[saved]);
});

test('expanding and reloading a batch keeps its files inside a single batch card',async()=>{
  const env=batches();env.drawer();await env.api.loadRecent();
  const cards=()=>env.descendants(env.get('ingest-batches')).filter(node=>node.className.split(' ').includes('ingest-batch-card'));
  const original=cards()[0],view=env.descendants(original).find(node=>node.textContent==='查看批次详情');
  await view.onclick();await settle();
  assert.equal(cards().length,1,'detail must expand within the existing summary, not create a second card');
  assert.equal(cards()[0],original);
  await env.api.loadRecent();
  assert.equal(cards().length,1,'a list refresh must not duplicate an expanded batch');
  assert.equal(cards()[0],original);
});

test('batch polling keeps unchanged rows and preserves collapsed diagnostics when a row changes',async()=>{
  const env=batches();env.drawer();
  const failed={id:'failed',original_name:'失败.md',status:'needs_attention',error_code:'timeout',auto_retry_count:1};
  const working={id:'working',original_name:'处理中.md',status:'running',stage:'ocr',progress:1};
  let items=[failed,working];
  env.respond(async()=>({batch:env.batch,items}));
  const details=env.api.monitor('p',env.batch);
  const rows=()=>env.descendants(details.card).filter(node=>node.className==='batch-item');
  const diagnostics=row=>row.children.find(node=>node.tagName==='details');
  await details.refresh();
  const original=rows();
  diagnostics(original[0]).open=false;
  items=[failed,{...working,progress:2}];await details.refresh();
  assert.equal(rows()[0],original[0]);
  assert.notEqual(rows()[1],original[1]);
  items=[{...failed,auto_retry_count:2},items[1]];await details.refresh();
  assert.equal(diagnostics(rows()[0]).open,false);
});

test('collapsing a batch stops polling and reopening the drawer leaves it collapsed',async()=>{
  const env=batches();env.drawer();await env.api.loadRecent();
  const view=env.descendants(env.get('ingest-batches')).find(node=>node.textContent==='查看批次详情');
  await view.onclick();await settle();assert.equal(env.timers.size,1);
  assert.equal(view['aria-expanded'],'true');assert.equal(view.textContent,'收起文件');
  await view.onclick();await settle();
  assert.equal(view['aria-expanded'],'false');assert.equal(env.timers.size,0);
  const reads=env.calls.length;env.drawer(false);env.drawer();await settle();
  assert.equal(env.calls.length,reads,'a collapsed batch must not start hidden detail requests');
  await view.onclick();await settle();assert.equal(env.timers.size,1);
});

test('opening another batch collapses the old files and keeps only the selected poller',async()=>{
  const env=batches(),second={...env.batch,id:'c'};env.drawer();
  env.respond(async url=>url.endsWith('?limit=20')?{items:[env.batch,second]}:
    url.includes('/items?')?{batch:url.includes('/c/')?second:env.batch,items:[]}:env.batch);
  await env.api.loadRecent();
  const views=env.descendants(env.get('ingest-batches')).filter(node=>node.textContent==='查看批次详情');
  await views[0].onclick();await settle();
  await views[1].onclick();await settle();
  assert.equal(views[0]['aria-expanded'],'false');assert.equal(views[1]['aria-expanded'],'true');
  assert.equal(env.timers.size,1);
});

test('collapsing an in-flight batch ignores its response without hiding the overview',async()=>{
  const env=batches(),pending=deferred();env.drawer();await env.api.loadRecent();
  const view=env.descendants(env.get('ingest-batches')).find(node=>node.textContent==='查看批次详情');
  env.respond(()=>pending.promise);await view.onclick();
  const request=env.calls.at(-1);await view.onclick();
  assert.equal(request.options.signal.aborted,true);
  pending.resolve({batch:{...env.batch,status:'completed'},items:[]});await settle();
  assert.equal(env.calls.filter(call=>call.url.includes('/items?')).length,1);
  assert.equal(view['aria-expanded'],'false');assert.equal(env.details()[0].hidden,false);
});

test('only explicit visible detail loading starts its current items page and polling',async()=>{
  const env=batches();env.drawer();const detail=env.api.monitor('p',env.batch);await detail.refresh();await settle();
  assert.equal(env.calls.filter(call=>call.url.endsWith('/b')).length,0);
  assert.equal(env.calls.filter(call=>call.url.includes('include_batch=true')).length,1);
  assert.equal(env.calls.filter(call=>call.url.includes('/items?')).length,1);assert.equal(env.timers.size,1);
  env.drawer(false);assert.equal(env.timers.size,0);
  env.drawer();await settle();assert.equal(env.calls.length,2);assert.equal(env.timers.size,1);
});

for(const state of ['paused','needs_attention','interrupted','completed','completed_with_errors','cancelled'])test(state+' detail stops automatic polling',async()=>{
  const env=batches();env.batch.status=state;env.drawer();await env.api.monitor('p',env.batch).refresh();await settle();
  assert.equal(env.calls.length,1);assert.equal(env.timers.size,0);
});

for(const boundary of ['close','leave','project'])test(boundary+' invalidates an in-flight batch and files response',async()=>{
  const env=batches(),old=deferred();env.drawer();env.respond(()=>old.promise);
  const loading=env.api.monitor('p',env.batch).refresh();assert.equal(env.calls.length,1);
  if(boundary==='project'){env.change('q');env.change('p');}
  else if(boundary==='close')env.drawer(false);
  else{env.get('tab-ingest').className='hidden';env.page('records');}
  assert.equal(env.calls[0].options.signal?.aborted,true);
  old.resolve({batch:{...env.batch,status:'completed'},items:[]});await loading;await settle();
  assert.equal(env.calls.filter(call=>!call.url.endsWith('?limit=20')).length,1);assert.equal(env.timers.size,0);
  assert.equal(env.details()[0]?.dataset.status,undefined);
});

test('a list response from a closed and reopened drawer cannot populate the new visit',async()=>{
  const env=batches(),old=deferred();env.drawer();env.respond(()=>old.promise);
  const before=env.api.loadRecent();env.drawer(false);env.drawer();
  env.respond(async()=>({items:[]}));await env.api.loadRecent();
  old.resolve({items:[env.batch]});await before;
  assert.equal(env.calls[0].options.signal?.aborted,true);
  assert.equal(env.descendants(env.get('ingest-batches')).some(node=>node.textContent==='查看批次详情'),false);
});

test('reopened detail accepts the new read and rejects the previous visit response',async()=>{
  const env=batches(),old=deferred(),latest=deferred();env.drawer();env.respond(()=>old.promise);
  const first=env.api.monitor('p',env.batch).refresh();env.drawer(false);
  env.respond(()=>latest.promise);env.drawer();
  latest.resolve({batch:{...env.batch,status:'paused'},items:[]});await settle();
  old.resolve({batch:{...env.batch,status:'running'},items:[]});await first;await settle();
  assert.equal(env.calls.filter(call=>call.url.includes('/items?')).length,2);
  assert.equal(env.details()[0].dataset.status,'paused');assert.equal(env.timers.size,0);
});

test('upload submission obtains capabilities on use and starts server work without hidden monitoring',async()=>{
  const env=batches(),parts=[];
  env.context.FormData=class{append(...args){parts.push(args);}};
  env.context.crypto={randomUUID:()=> 'upload-key'};
  env.respond(async url=>url==='/api/ingest/capabilities'?{concurrency_choices:['auto']}:
    url.endsWith('/files')?{id:'item'}:{...env.batch,settings:{extraction_mode:'documents'}});
  await env.api.submit('p',[{file:{name:'file.txt'},title:'File',metadata:{}}],{extraction_mode:'documents'});
  assert.deepEqual(env.calls.map(call=>call.url),['/api/ingest/capabilities','/api/projects/p/ingest-batches','/api/projects/p/ingest-batches/b/files','/api/projects/p/ingest-batches/b/start']);
  assert.equal(parts.length,2);assert.equal(env.timers.size,0);
});
