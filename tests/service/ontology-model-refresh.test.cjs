const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function fixture(options = {}) {
  const calls = [], notices = [];
  const rootClasses=new Set();
  const root = { innerHTML: '', querySelectorAll: selector => selector==='[data-om-view]'?(options.viewButtons||[]):[], classList:{toggle(name,on){if(on)rootClasses.add(name);else rootClasses.delete(name);}} };
  const sidebar = { innerHTML: '', querySelectorAll: () => [] };
  const tasks = { innerHTML: '' }, taskButtons = new Map(), workspaceCalls=[];
  const summary = id => ({ classes: [{ id, label: id }, ...(options.twoClasses ? [{ id: 'other', label: 'Other' }] : [])], relations: [], attributes: [] });
  const window = options.catalog ? {OntologyCatalog:require('../../knowledge_service/web/ontology-model-catalog.js')} : {};
  if(options.canvas)window.OntologyCanvas=options.canvas;
  if(options.navigation)window.KnowledgeNavigation={open:options.navigation};
  window.OntologyWorkspace={mount(){},render(){},close(){},open:tab=>workspaceCalls.push(tab)};
  const api = async (url, body, method = 'POST', deadline) => {
    if(url.endsWith('/ontology-discovery?compact=true'))options.captureOverviewDeadline?.(deadline);
    if(deadline && options.gateTimers)return window.RequestDeadline.run(signal=>{options.captureSignal?.(url,signal);return api(url,body,method);},deadline);
    calls.push({ url, method, body });
    if(options.readinessError && url.includes('/publish-readiness'))throw options.readinessError;
    if(url.includes('/stage-availability')){if(options.waitForStage)await options.waitForStage;return options.stageAvailability||{stages:{review:{allowed:true}}};}
    if(url.endsWith('/review-plan')){if(options.waitForPlan)await options.waitForPlan;if(options.failPlan)throw Error('unavailable');return options.reviewPlan||{revision:2,items:[]};}
    if (options.manualDraft && method === 'POST' && url === '/p/ontology-drafts') return {id:'manual',status:'pending',revision:1};
    if (url === '/p/ontology-drafts/manual') return {id:'manual',status:'pending',revision:1,ontology:summary('manual')};
    url = url.replace('?status=pending','');
    if (options.waitForDraftList && url.endsWith('/ontology-drafts') && method === 'GET') await options.waitForDraftList;
    if (options.waitForGeneration && url.endsWith('/ontology-discovery/drafts')) await options.waitForGeneration;
    if (options.waitForFinalization && url.endsWith('/finalize')) await options.waitForFinalization;
    if (options.waitForReadiness && url.includes('/publish-readiness')) await options.waitForReadiness;
    if (options.waitForCommands && url.endsWith('/commands')) {await options.waitForCommands;return {id:'new',status:'pending',revision:3};}
    if (options.commandReceipt && url.endsWith('/commands') && method === 'POST') return options.commandReceipt;
    if (url.includes('/publish-readiness')) return url.includes('view=editing')
      ? options.editingReadiness || {ready:false,validation_checked:false,requires_full_validation:false}
      : options.fullReadiness || {ready:true,validation_checked:true};
    if (options.waitForParents && url.endsWith('/discover-parents')) await options.waitForParents;
    url = url.replace('?compact=true', '').replace('?view=canvas', '');
    if (url === '/p/ontology-drafts/manual') return {id:'manual',status:'pending',revision:1,ontology:summary('manual')};
    if (url.endsWith('/discover-parents')) return { added_count: 0, draft: { id: 'new', status: 'pending', revision: 1 } };
    if (options.waitForOntology && url === '/p/ontology') await options.waitForOntology;
    if(options.ontologyReadFailure&&url==='/p/ontology')throw Error('formal read failed');
    if (url === '/p/ontology-discovery/drafts') return options.mappingOnly
      ? { result_kind: 'mapping_only', run: { id: 'mapped', status: 'ready_to_finalize', result_kind: 'mapping_only' } }
      : { id: 'new', unified_draft_id: 'new', result_kind: 'draft' };
    if (url === '/p/ontology-discovery/runs/mapped/finalize') return { materialized_count: 3, skipped_candidates: [] };
    if (url === '/p/ontology') return { id: 'published', summary: summary('published') };
    if (url === '/p/ontology-discovery' && options.waitForOverview) await options.waitForOverview;
    if (url === '/p/ontology-discovery') return options.discovery || { published: true, latest_run: options.mappingOnly
      ? { id: 'mapped', status: 'ready_to_finalize', result_kind: 'mapping_only' }
      : { unified_draft_id: 'new', status: 'draft_created' } };
    if (url === '/p/ontology-drafts' && options.draftListError) throw Error('草案列表读取失败');
    if (url === '/p/ontology-drafts') return { items: options.olderPending
      ? [{ id: 'old', status: 'pending' }, { id: 'new', status: 'pending' }]
      : [{ id: 'new', status: 'pending' }] };
    if (url === '/p/ontology-drafts/new') return { id: 'new', status: options.terminalDetail||'pending', ontology: summary('new') };
    if (url === '/p/ontology-drafts/old') return { id: 'old', status: 'accepted', ontology: summary('old') };
    return {};
  };
  window.DisplayTime = require('../../knowledge_service/web/display-time.js');
  const context = {
    window, current: 'p', api, endpoint: suffix => '/p' + suffix,
    document: { getElementById: id => options.withRoot && id === 'tab-ontology-model' ? root
      : options.withSidebar && id === 'om-side' ? sidebar : options.withSidebar&&id==='om-candidate-tasks'?tasks
        :tasks.innerHTML.includes(`id="${id}"`)?(taskButtons.has(id)?taskButtons.get(id):taskButtons.set(id,{addEventListener(name,fn){this[name]=fn;}}).get(id)): id==='om-node-display'?options.displayControl||null
        :id==='om-canvas-host'?options.canvasHost||null:id==='om-publication-feedback'?options.feedbackHost||null:null, addEventListener() {},
      createElement:tag=>({tag,children:[],listeners:{},append(...items){this.children.push(...items);},addEventListener(name,fn){this.listeners[name]=fn;}}) },
    status: (message, error) => notices.push({ message, error }), console,
    ...(options.gateTimers || {}),
  };
  if(options.gateTimers){
    context.AbortController=AbortController;
    vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../../knowledge_service/web/request-deadline.js'),'utf8'),context);
    window.RequestDeadline=context.RequestDeadline;
  }
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../../knowledge_service/web/ontology-model.js'), 'utf8'), context);
  return { model: window.OntologyModel, calls, notices, root, sidebar, tasks, taskButtons, workspaceCalls, rootClasses,
    switchProject: value => { context.current = value; } };
}

test('candidate tasks precede both catalogs outside the closed hierarchy in every view', () => {
  const f=fixture({withRoot:true,withSidebar:true});
  for(const view of ['types','hierarchy','cards']){
    Object.assign(f.model.S,{view,summary:{classes:[],relations:[],attributes:[]},discovery:{published:true,pending_document_count:5,candidate_status_counts:{pending:23,included_in_draft:7}},draft:{id:'draft',status:'pending'}});
    f.model.render();
    const html=f.root.innerHTML;
    assert.ok(html.indexOf('id="om-candidate-tasks"')>=0);
    assert.ok(html.indexOf('id="om-candidate-tasks"')<html.indexOf('id="om-catalog-host"'));
    assert.ok(html.indexOf('id="om-candidate-tasks"')<html.indexOf('<details class="om-hierarchy-directory"'));
    assert.match(html,/<details class="om-hierarchy-directory"><summary>继承导航<\/summary>/);
    assert.match(f.tasks.innerHTML,/来自 5 份资料，共 23 条候选内容待核对/);
    assert.match(f.tasks.innerHTML,/7 个候选已纳入草案/);
    assert.doesNotMatch(f.sidebar.innerHTML,/候选|草案|待核对/);
  }
  f.taskButtons.get('om-view-draft-work').click();
  assert.deepEqual(f.workspaceCalls,['facts']);
  assert.equal(f.calls.length,0,'viewing candidate/draft work never writes or selects a draft');
});

test('a slow candidate overview does not block opening the graph or current draft', async () => {
  let finish;
  const waitForOverview = new Promise(resolve => {finish = resolve;});
  let deadline;
  const f=fixture({withRoot:true,withSidebar:true,waitForOverview,captureOverviewDeadline:d=>{deadline=d;},
    discovery:{published:true,candidate_status_counts:{pending:17,included_in_draft:0}}});
  const reading=f.model.refresh();
  await new Promise(resolve=>setImmediate(resolve));
  assert.ok(deadline.timeoutMs >= 120000);
  assert.equal(f.model.S.loading,false);
  assert.equal(f.model.S.draft.id,'new');
  assert.match(f.tasks.innerHTML,/查看草案与关联知识/);
  assert.match(f.tasks.innerHTML,/按资料处理/);
  assert.doesNotMatch(f.tasks.innerHTML,/暂无待核对候选/);
  finish();await reading;await new Promise(resolve=>setImmediate(resolve));
  assert.match(f.tasks.innerHTML,/17 条候选/);
});

test('permanent candidate tasks distinguish loading, failed reads, unknown counts and empty work', () => {
  const f=fixture({withRoot:true,withSidebar:true});
  f.model.S.loading=true;f.model.render();assert.match(f.tasks.innerHTML,/正在加载/);
  f.model.S.loading=false;f.model.render();assert.match(f.tasks.innerHTML,/读取失败|读不到/);
  f.model.S.discovery={published:false,candidate_count:4};f.model.render();
  assert.match(f.tasks.innerHTML,/待核对候选数量尚未读取/);assert.doesNotMatch(f.tasks.innerHTML,/暂无待核对候选|共 0 条/);
  f.model.S.discovery={published:false,pending_document_count:0,candidate_status_counts:{pending:0,included_in_draft:0}};f.model.render();
  assert.match(f.tasks.innerHTML,/暂无待核对候选/);assert.match(f.tasks.innerHTML,/尚未发布本体/);
  assert.doesNotMatch(f.sidebar.innerHTML,/候选|草案|待核对/);
});

test('included candidate work offers explicit draft choice and preserves draft read failures', () => {
  const f=fixture({withRoot:true,withSidebar:true});
  Object.assign(f.model.S,{discovery:{published:true,candidate_status_counts:{pending:0,included_in_draft:8}},draftChoices:[{id:'a'},{id:'b'}]});
  f.model.render();assert.match(f.tasks.innerHTML,/选择草案继续审核/);f.taskButtons.get('om-view-draft-work').click();
  assert.equal(f.model.S.draft,null);assert.deepEqual(f.workspaceCalls,['definitions']);assert.equal(f.calls.length,0);
  f.model.S.draftLoadError='工作草案列表读取失败，请重试后再保存。';f.model.render();
  assert.match(f.tasks.innerHTML,/草案列表读取失败/);assert.doesNotMatch(f.tasks.innerHTML,/当前没有未发布/);
});

test('selecting from any model entry point focuses the canvas after rendering, but term cards do not move it',()=>{
  const events=[],f=fixture({withRoot:true,canvas:{mount(){},render(){events.push('render');},focus(iri){events.push(iri);}}});
  f.model.S.summary={classes:[{id:'urn:A'}],relations:[],attributes:[]};
  f.model.S.view='types';f.model.select('urn:A');
  assert.deepEqual(events.slice(-2),['render','urn:A']);
  events.length=0;f.model.S.view='cards';f.model.select('urn:A');
  assert.deepEqual(events,['render']);
});

test('review eligibility is available while publication readiness is still loading',async()=>{
  let release;const f=fixture({waitForReadiness:new Promise(done=>release=done),reviewPlan:{revision:2,items:[{auto_approvable:true}]}});
  f.model.S.draft={id:'new',revision:2,submitted_at:'now'};
  const reading=f.model.refreshDraftState();
  try{
    for(let i=0;i<30;i++)await Promise.resolve();
    assert.equal(f.model.S.reviewGateLoading,false);
    assert.equal(f.model.S.stageAvailability.stages.review.allowed,true);
    assert.equal(f.model.S.reviewPlan.items.length,1);
    assert.equal(f.model.S.gatesLoading,true);
  }finally{release();await reading;}
});

test('confirmed publication adopts its official snapshot without waiting or blanking during reconciliation',async()=>{
  let release;const f=fixture({waitForOntology:new Promise(done=>release=done)});
  f.model.S.draft={id:'new',revision:2,status:'pending'};f.model.S.showingDraft=true;
  const version={id:'published',created_at:'2026-10-26T04:00:00Z',summary:{classes:[{id:'saved'}]},metadata:{version:1,publication:{note:'approved',receipt:{facts:{added:118}}}}};
  const receipt=f.model.acceptPublication(version,{projectId:'p',draftId:'new',revision:2});
  assert.ok(receipt);assert.equal(f.model.S.draft,null);assert.equal(f.model.S.summary.classes[0].id,'saved');
  assert.equal(f.model.S.publication.createdAt,version.created_at);assert.equal(f.calls.length,0);
  const syncing=f.model.refreshPublished(receipt);assert.equal(f.model.S.loading,false);assert.equal(f.model.S.summary.classes[0].id,'saved');
  release();await syncing;assert.equal(f.model.S.publication.refreshState,'complete');
});

test('a saved command draws the returned revision without rereading the whole workspace', async () => {
  const ontology = {classes:[{id:'parent'},{id:'child',parents:['parent']}],relations:[],attributes:[]};
  const commandReceipt = {id:'new',status:'pending',revision:3,base_ontology_id:'published',ontology};
  const f = fixture({commandReceipt});
  Object.assign(f.model.S, {
    ontologyId:'published', draft:{id:'new',status:'pending',revision:2}, showingDraft:true,
  });
  await f.model.sendCommand({action:'add_parent',target_iri:'child',value:'parent'});
  assert.equal(f.model.S.draft.revision, 3);
  assert.equal(f.model.S.summary, ontology);
  assert.equal(f.model.S.graph.edges.length, 1);
  assert.deepEqual(f.calls.map(call => call.url), [
    '/p/ontology-drafts/new/commands',
    '/p/ontology-drafts/stage-availability?draft_id=new',
    '/p/ontology-drafts/new/publish-readiness?view=editing',
  ]);
});

test('failed post-publication reads preserve success and retry only reads',async()=>{
  const f=fixture({ontologyReadFailure:true});f.model.S.draft={id:'new',revision:2,status:'pending'};
  const receipt=f.model.acceptPublication({id:'published',summary:{classes:[{id:'saved'}]},metadata:{version:1}}, {projectId:'p',draftId:'new',revision:2});
  await f.model.refreshPublished(receipt);assert.equal(receipt.refreshState,'error');assert.equal(f.model.S.ontologyId,'published');
  await f.model.refreshPublished(receipt);assert.ok(f.calls.every(call=>call.method==='GET'));assert.equal(f.model.S.draft,null);
});

test('publication reconciliation cannot replace a new draft or historical preview opened while reads run',async()=>{
  for(const preview of [false,true]){
    let release;const f=fixture({waitForOntology:new Promise(done=>release=done)});f.model.S.draft={id:'new',revision:2,status:'pending'};
    const receipt=f.model.acceptPublication({id:'published',summary:{classes:[{id:'saved'}]},metadata:{version:1}},{projectId:'p',draftId:'new',revision:2});
    const syncing=f.model.refreshPublished(receipt);f.model.S.summary={classes:[{id:'keep'}]};
    if(preview)f.model.S.preview={id:'historic'};else f.model.S.draft={id:'next',revision:3,status:'pending'};
    release();await syncing;assert.equal(f.model.S.summary.classes[0].id,'keep');
    if(!preview)assert.equal(f.model.S.draft.id,'next');
  }
});

test('publication reconciliation replaces pre-publication candidate counts without stale waiting prompts',async()=>{
  const f=fixture({discovery:{published:true,candidate_status_counts:{included_in_draft:0,pending:0}}});
  f.model.S.draft={id:'new',revision:2,status:'pending'};f.model.S.discovery={candidate_status_counts:{included_in_draft:118}};
  const receipt=f.model.acceptPublication({id:'published',summary:{classes:[]},metadata:{version:1}},{projectId:'p',draftId:'new',revision:2});
  assert.equal(f.model.S.discovery,null);await f.model.refreshPublished(receipt);
  assert.equal(f.model.S.discovery.candidate_status_counts.included_in_draft,0);
});

test('dismissing the saved receipt does not cancel its independent page synchronization',async()=>{
  let release;const host={children:[],replaceChildren(){this.children=[];},append(...items){this.children.push(...items);},setAttribute(){}};
  const f=fixture({feedbackHost:host,waitForOntology:new Promise(done=>release=done),discovery:{published:true,candidate_status_counts:{pending:0}}});
  f.model.S.draft={id:'new',revision:2,status:'pending'};
  const receipt=f.model.acceptPublication({id:'published',summary:{classes:[]},metadata:{version:1}},{projectId:'p',draftId:'new',revision:2});
  const syncing=f.model.refreshPublished(receipt);host.children.find(item=>item.textContent==='收起').listeners.click();
  release();await syncing;assert.equal(receipt.refreshState,'complete');assert.equal(f.model.S.discovery.candidate_status_counts.pending,0);assert.equal(host.hidden,true);
});

const feedbackHost=()=>({children:[],replaceChildren(){this.children=[];},append(...items){this.children.push(...items);},setAttribute(){}});
test('publication feedback separates the saved version, linked facts and every index receipt state',()=>{
  for(const [status,label] of [[undefined,'未提供索引状态'],['not_requested','未请求构建'],['queued','已排队'],['pending','已排队'],['running','构建中'],['completed','已完成'],['failed','构建失败'],['future-status','未提供索引状态']]){
    const host=feedbackHost(),f=fixture({withRoot:true,feedbackHost:host});f.model.S.draft={id:'new',revision:2,status:'pending'};
    const index=status?{status}:undefined;
    const receipt=f.model.acceptPublication({id:'release-v2',metadata:{version:2,publication:{receipt:{facts:{selected:3,added:2,reused:1,skipped:0},index}}}}, {projectId:'p',draftId:'new',revision:2});
    const text=host.children.map(node=>node.textContent).join(' ');
    assert.match(text,/正式版本已生效/);assert.match(text,/关联知识.*新增 2.*复用 1.*跳过 0/);
    assert.ok(text.includes('索引（本次发布回执快照）：'+label),status);
    assert.equal(receipt.index?.status,status);
    if(status!=='completed')assert.doesNotMatch(text,/索引.*已完成/);
    assert.equal(f.calls.length,0,'feedback never starts an index build');
    const hasTask=host.children.some(node=>node.textContent==='查看构建任务');
    assert.equal(hasTask,['queued','pending','running','completed','failed'].includes(status));
  }
});

test('index feedback remains its receipt snapshot after page reads and only navigates the current receipt project',async()=>{
  const host=feedbackHost(),opened=[],f=fixture({withRoot:true,feedbackHost:host,navigation:async(target,args)=>opened.push({target,...args})});
  f.model.S.draft={id:'new',revision:2,status:'pending'};
  const index={status:'queued',task_id:'build-a'},version={id:'release-v2',metadata:{version:2,publication:{receipt:{index}}}};
  const receipt=f.model.acceptPublication(version,{projectId:'p',draftId:'new',revision:2});
  const oldButton=host.children.find(node=>node.textContent==='查看构建任务');assert.ok(oldButton);
  index.status='completed';await f.model.refreshPublished(receipt);
  assert.equal(receipt.index.status,'queued');assert.match(host.children.map(node=>node.textContent).join(' '),/索引（本次发布回执快照）：已排队/);
  await oldButton.listeners.click();assert.deepEqual(opened,[{target:'jobs',projectId:'p'}]);assert.ok(f.calls.every(call=>call.method==='GET'));
  f.switchProject('q');await oldButton.listeners.click();assert.equal(opened.length,1);
  f.switchProject('p');f.model.S.draft={id:'next',revision:3};
  f.model.acceptPublication({id:'release-v3',metadata:{version:3,publication:{receipt:{index:{status:'running'}}}}},{projectId:'p',draftId:'next',revision:3});
  await oldButton.listeners.click();assert.equal(opened.length,1,'an older receipt cannot navigate on behalf of a newer release');
});

test('late review stage and plan cannot replace a newly selected project',async()=>{
  let release;const wait=new Promise(done=>release=done),f=fixture({waitForStage:wait,waitForPlan:wait});
  f.model.S.draft={id:'new',revision:2,submitted_at:'now'};const reading=f.model.refreshDraftState();
  f.switchProject('next');f.model.S.draft={id:'next',revision:2};release();await reading;
  assert.equal(f.model.S.stageAvailability,null);assert.equal(f.model.S.reviewPlan,null);
});

test('review plan failure remains retryable without losing a valid review stage',async()=>{
  const f=fixture({failPlan:true});f.model.S.draft={id:'new',revision:2,submitted_at:'now'};
  await f.model.refreshDraftState();assert.equal(f.model.S.stageAvailability.stages.review.allowed,true);
  assert.equal(f.model.S.reviewPlan,null);assert.equal(f.model.S.reviewPlanLoading,false);assert.match(f.model.S.reviewLoadError,/失败/);
});

test('multiple pending drafts require an explicit workspace selection before any write',async()=>{
  const f=fixture({olderPending:true});await f.model.refresh();
  assert.equal(f.model.S.draft,null);
  await assert.rejects(f.model.ensureDraft(),/多份.*选择/);
  assert.ok(!f.calls.some(call=>call.method==='POST'));
});

test('initial loading paints the shell before starting the graph renderer in its visible host',async()=>{
  let complete;const pending=new Promise(resolve=>complete=resolve),host={hidden:true},mounts=[];
  const canvas={render(){},mount(target){mounts.push({target,hidden:target?.hidden});}};
  const f=fixture({withRoot:true,canvas,canvasHost:host,waitForOntology:pending});
  const refresh=f.model.refresh();
  assert.ok(f.root.innerHTML.includes('om-canvas-host'),'loading shell is available immediately');
  assert.equal(mounts.length,0,'network loading must not synchronously initialize the graph renderer');
  complete();await refresh;
  assert.equal(mounts.length,1);assert.equal(mounts[0].target,host);assert.equal(mounts[0].hidden,false);
});
test('a failed draft list read cannot prepare an accidental new draft',async()=>{
  const f=fixture({draftListError:true});
  await assert.rejects(f.model.ensureDraft(),/草案列表读取失败/);
  assert.ok(!f.calls.some(call=>call.method==='POST'));
});
test('a Turtle import opened from the published base creates its own draft with the source change',async()=>{
  const f=fixture({manualDraft:true});
  f.model.S.ontologyId='published';
  const command={action:'diff_turtle',edited_turtle:'@prefix ex: <urn:ex:> .'};
  await f.model.sendCommand(command,{project:'p',ontologyId:'published',draftId:null});
  const writes=f.calls.filter(call=>call.method==='POST');
  assert.deepEqual(writes.map(call=>call.url),['/p/ontology-drafts']);
  assert.equal(writes[0].body.base_ontology_id,'published');
  assert.deepEqual(writes[0].body.initial_command,command);
});

test('a Turtle editor cannot switch to an updated draft revision when saving',async()=>{
  const f=fixture();
  Object.assign(f.model.S,{ontologyId:'published',showingDraft:true,draft:{id:'new',revision:3,status:'pending'}});
  await assert.rejects(f.model.sendCommand({action:'diff_turtle'},
    {project:'p',ontologyId:'published',draftId:'new',revision:2}),/修订已变化/);
  assert.equal(f.calls.length,0);
});
test('a completed command cannot replace a different draft selected during the write',async()=>{
  let release;const f=fixture({waitForCommands:new Promise(done=>{release=done;})});
  f.model.S.draft={id:'new',status:'pending',revision:2};const writing=f.model.sendCommand({action:'add_parent'});
  for(let i=0;i<10;i++)await Promise.resolve();f.model.S.draft={id:'other',status:'pending',revision:4};release();
  await assert.rejects(writing,/已保存|目标.*变化/);assert.equal(f.model.S.draft.id,'other');
});
for(const status of ['accepted','rejected'])test(`a fetched ${status} draft cannot remain the editable unpublished work projection`,async()=>{
  const f=fixture({terminalDetail:status});f.model.S.draft={id:'new',status:'pending',revision:2};await f.model.refresh();
  assert.equal(f.model.S.draft,null);assert.equal(f.model.S.showingDraft,false);assert.equal(f.model.S.summary.classes[0].id,'published');
  assert.equal(f.calls.filter(call=>call.url==='/p/ontology'&&call.method==='GET').length,2,'terminal transition requires a fresh formal release read');
});

test('the type view compiles connected property cards without changing inheritance or business endpoints', () => {
  const f=fixture({catalog:true});
  f.model.S.summary={classes:[{id:'p',label:'Parent'},{id:'c',label:'Child',parents:['p']}],
    attributes:[{id:'field',label:'名称',domain:['c'],range:['xsd:string'],required:true}],
    relations:[{id:'relation',label:'关联',domain:['c'],range:['p']}]};
  const before=JSON.stringify(f.model.S.summary),graph=f.model.compileGraph();
  assert.equal(f.model.S.view,'types');
  assert.equal(graph.nodes.find(node=>node.id==='c').attributes[0].datatype,'string');
  assert.equal(graph.edges.find(edge=>edge.kind==='inherit').source,'p');
  assert.equal(graph.edges.find(edge=>edge.kind==='relation').source,'c');
  assert.equal(graph.edges.find(edge=>edge.kind==='relation').termIri,'relation');
  assert.equal(JSON.stringify(f.model.S.summary),before);
});

test('selecting a definition opens a dismissible inspector without changing the chosen term', () => {
  const f=fixture({withRoot:true});
  f.model.S.summary={classes:[{id:'a'}],relations:[],attributes:[]};
  f.model.select('a');
  assert.ok(f.rootClasses.has('om-inspector-open'));
  f.model.setInspector(false);
  assert.equal(f.rootClasses.has('om-inspector-open'),false);
  assert.equal(f.model.S.selected,'a');
  assert.equal(f.calls.length,0);
});

test('a rebuilt shell reflects the retained layout and compact display choice', () => {
  const buttons=['types','hierarchy','cards'].map(view=>({dataset:{omView:view},on:false,
    addEventListener(){},classList:{toggle(_name,value){buttons.find(button=>button.dataset.omView===view).on=value;}}}));
  const display={value:'cards',addEventListener(){}};
  const f=fixture({withRoot:true,viewButtons:buttons,displayControl:display});
  f.model.S.view='hierarchy';f.model.S.nodeDisplay='compact';f.model.render();
  assert.equal(buttons.find(button=>button.on)?.dataset.omView,'hierarchy');
  assert.equal(display.value,'compact');
  assert.equal(display.disabled,false);
  f.model.S.view='cards';f.model.render();assert.equal(display.disabled,true);
});

test('history previews reject draft preparation and commands before any request', async () => {
  const f = fixture();
  f.model.S.preview = { id: 'historic', version: 1 };
  f.model.S.draft = { id: 'pending', status: 'pending', revision: 2 };
  await assert.rejects(f.model.ensureDraft(), /历史.*只读/);
  await assert.rejects(f.model.sendCommand({ action: 'retire_term', target_iri: 'urn:test:A' }), /历史.*只读/);
  assert.equal(f.calls.length, 0);
});




test('incremental candidate action is visibly disabled while viewing history', async () => {
  const f = fixture({ withRoot: true, withSidebar: true, discovery: {
    published: true, candidate_status_counts: { pending: 3 },
  } });
  await f.model.refresh();
  f.model.S.preview = { id: 'historic', version: 1 };
  f.model.select(null);
  assert.match(f.tasks.innerHTML, /id="om-generate-draft-inline"[^>]*disabled/);
});

test('empty-history candidate generation controls are visibly disabled too', async () => {
  const f = fixture({ withRoot: true, withSidebar: true });
  await f.model.refresh();
  f.model.S.preview = { id: 'empty-history', version: 1 };
  f.model.S.summary = null;
  f.model.S.discovery = { published: false, candidate_count: 2 };
  f.model.select(null);
  assert.match(f.tasks.innerHTML, /id="om-generate-draft"[^>]*disabled/);
  assert.doesNotMatch(f.sidebar.innerHTML, /id="om-infer-hierarchy"/);
  assert.match(f.root.innerHTML, /发现父类/);
});

test('explicit draft creation selects the created draft without replacing another pending draft', async () => {
  const f = fixture({manualDraft:true});
  f.model.S.draft={id:'new',status:'pending'};
  await f.model.createDraft();
  assert.equal(f.model.S.draft.id,'manual');
  assert.equal(f.model.S.showingDraft,true);
  assert.equal(f.calls.find(call=>call.method==='POST'&&call.url==='/p/ontology-drafts').body.base_ontology_id,'published');
});

test('ensuring a draft cannot write its state into a project selected during the request', async () => {
  let release;
  const waitForDraftList = new Promise(resolve => { release = resolve; });
  const f = fixture({ waitForDraftList });
  const ensuring = f.model.ensureDraft();
  f.switchProject('next'); release();
  await assert.rejects(ensuring, /项目.*切换/);
  assert.equal(f.model.S.draft, null);
  assert.equal(f.calls.length, 1);
});

test('parent discovery remains available and repeatable without new candidates', async () => {
  const f = fixture({ withRoot: true, twoClasses: true, discovery: { published: true,
    candidate_status_counts: { pending: 0, included_in_draft: 110 } } });
  await f.model.refresh();
  assert.match(f.root.innerHTML, /id="om-discover-parents"/);
  await f.model.discoverParents();
  await f.model.discoverParents();
  assert.equal(f.calls.filter(c => c.url.endsWith('/discover-parents')).length, 2);
  assert.ok(!f.calls.some(c => c.url.endsWith('/ontology-discovery/drafts')));
  assert.match(f.notices.at(-1).message, /没有.*新增/);
});

test('parent discovery ignores double clicks while one model request is running', async () => {
  let release;
  const waitForParents = new Promise(resolve => { release = resolve; });
  const f = fixture({ twoClasses: true, waitForParents });
  await f.model.refresh();
  const first = f.model.discoverParents();
  const second = f.model.discoverParents();
  for (let i = 0; i < 20; i++) await Promise.resolve();
  try { assert.equal(f.calls.filter(c => c.url.endsWith('/discover-parents')).length, 1); }
  finally { release(); await Promise.all([first, second]); }
  assert.equal(f.model.S.discoveringParents, false);
});

test('parent discovery leaves candidate browsing available and does not reload the project on a no-op', async () => {
  let release;
  const waitForParents = new Promise(resolve => { release = resolve; });
  const f = fixture({ withRoot: true, withSidebar: true, twoClasses: true, waitForParents, discovery: {
    published: true, candidate_status_counts: { pending: 10, included_in_draft: 100 },
  } });
  await f.model.refresh();
  const ontologyReads = () => f.calls.filter(call => call.url === '/p/ontology').length;
  const before = ontologyReads();
  const run = f.model.discoverParents();
  try {
    assert.doesNotMatch(f.tasks.innerHTML, /id="om-generate-draft-inline"[^>]*disabled/);
  } finally {
    release();
    await run;
  }
  assert.equal(ontologyReads(), before);
});



test('new candidates exclude candidates already included in the pending draft', async () => {
  const f = fixture({ withRoot: true, withSidebar: true, discovery: {
    published: true, unpublished_candidate_count: 340,
    candidate_status_counts: { pending: 230, included_in_draft: 110 }, pending_document_count: 5,
  } });
  await f.model.refresh();
  assert.match(f.tasks.innerHTML, /来自 5 份资料，共 230 条候选内容待核对/);
  assert.doesNotMatch(f.tasks.innerHTML, /共 340 条/);
  assert.match(f.tasks.innerHTML, /从资料候选补充本体/);
  assert.doesNotMatch(f.tasks.innerHTML, /将整理成|选择候选并完善结构/);
});

test('missing source and lifecycle counts remain unknown in the candidate guide',async()=>{
  const f=fixture({withRoot:true,withSidebar:true,discovery:{published:false,candidate_count:4,unpublished_candidate_count:4}});
  await f.model.refresh();f.model.S.summary=null;f.model.render();
  assert.match(f.tasks.innerHTML,/资料数量待核对，待核对候选数量尚未读取/);
  assert.doesNotMatch(f.tasks.innerHTML,/来自 0 份|共 4 条|将整理成/);
});


test('canvas refresh finishes while slow readiness remains independently pending', async () => {
  let release;
  const waitForReadiness = new Promise(resolve => { release = resolve; });
  const f = fixture({ waitForReadiness });
  const refreshing = f.model.refresh();
  try {
    for (let i = 0; i < 30; i++) await Promise.resolve();
    assert.equal(f.model.S.loading, false);
    assert.equal(f.model.S.gatesLoading, true);
    assert.equal(f.model.S.graph.nodes[0].id, 'new');
    assert.ok(f.calls.some(c => c.url.includes('/publish-readiness')));
    assert.equal(await Promise.race([refreshing.then(()=>true),new Promise(resolve=>setImmediate(()=>resolve(false)))]),true,
      'a committed edit must not keep its saving status pending on publication readiness');
  } finally { release(); await refreshing;for(let i=0;i<30;i++)await Promise.resolve(); }
  assert.equal(f.model.S.gatesLoading, false);
});

test('preparing an existing draft does not wait for publication projections before allowing its write',async()=>{
  let release;const f=fixture({waitForReadiness:new Promise(resolve=>release=resolve)});
  const preparing=f.model.ensureDraft();
  try{
    assert.equal(await Promise.race([preparing.then(()=>true),new Promise(resolve=>setImmediate(()=>resolve(false)))]),true);
  }finally{release();await preparing;}
});

test('editing readiness never triggers full validation unless the server requests it',async()=>{
  const f=fixture();f.model.S.draft={id:'new',status:'pending',revision:1};
  await f.model.refreshDraftState();
  assert.ok(f.calls.some(call=>call.url.endsWith('/publish-readiness?view=editing')));
  assert.ok(!f.calls.some(call=>call.url.endsWith('/publish-readiness')));
  const eligible=fixture({editingReadiness:{ready:false,requires_full_validation:true}});
  eligible.model.S.draft={id:'new',status:'pending',revision:1};
  await eligible.model.refreshDraftState();
  assert.equal(eligible.calls.filter(call=>call.url.endsWith('/publish-readiness')).length,1);
  assert.equal(eligible.model.S.readiness.validation_checked,true);
});

test('HTTP rejection identifies the failing gate without claiming a timeout',async()=>{
  const f=fixture({readinessError:Object.assign(Error('类型冲突'),{status:422})});
  f.model.S.draft={id:'new',status:'pending',revision:2};await f.model.refreshDraftState();
  assert.match(f.model.S.gateLoadError,/编辑阶段发布清单.*422.*类型冲突/);
  assert.doesNotMatch(f.model.S.gateLoadError,/超时|限定时间/);assert.equal(f.model.S.readiness,null);
});

test('a stalled gate read exits loading, preserves canvas and exposes a retryable error',async()=>{
  let release,signal;const timers=new Set();const f=fixture({captureSignal:(url,s)=>{if(url.includes('publish-readiness'))signal=s;},waitForReadiness:new Promise(resolve=>release=resolve),gateTimers:{
    setTimeout(fn){timers.add(fn);return fn;},clearTimeout(fn){timers.delete(fn);}}});
  const refreshing=f.model.refresh();
  try{
    for(let i=0;i<30;i++)await Promise.resolve();
    assert.equal(f.model.S.graph.nodes[0].id,'new');
    assert.ok(timers.size>0,'gate requests must have a bounded wait');
    for(const timer of [...timers])timer();
    for(let i=0;i<30;i++)await Promise.resolve();
    assert.equal(f.model.S.gatesLoading,false);
    assert.match(f.model.S.gateLoadError,/编辑阶段发布清单.*15 秒/);
    assert.equal(signal.aborted,true);
    assert.notEqual(f.model.S.readiness?.ready,true);
  }finally{release();await refreshing;for(let i=0;i<30;i++)await Promise.resolve();}
});

test('opens the modeling shell before slow network reads finish', async () => {
  let release;
  const waitForOntology = new Promise(resolve => { release = resolve; });
  const f = fixture({ withRoot: true, waitForOntology });
  const refreshing = f.model.refresh();
  try { assert.match(f.root.innerHTML, /om-canvas-host/); }
  finally { release(); await refreshing; }
});

test('refresh replaces a cached accepted draft with the current pending draft', async () => {
  const f = fixture();
  f.model.S.draft = { id: 'old', status: 'accepted' };
  await f.model.refresh();
  assert.equal(f.model.S.draft.id, 'new');
  assert.equal(f.model.S.graph.nodes[0].id, 'new');
});

test('first entry keeps formal structure visible until multiple pending drafts are explicitly selected', async () => {
  const f = fixture({ olderPending: true });
  await f.model.refresh();
  assert.equal(f.model.S.draft, null);
  assert.equal(f.model.S.showingDraft,false);
  assert.equal(f.model.S.summary.classes[0].id,'published');
});
