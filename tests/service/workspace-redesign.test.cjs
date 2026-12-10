const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const file=path.resolve(__dirname,'../../knowledge_service/web/workspace-context.js');
const context=fs.existsSync(file)?require(file):{};
test('search and QA share the applied scope within one project',()=>{
  assert.equal(typeof context.createStore,'function','page context store is missing');
  const store=context.createStore();
  store.edit('a','qa',{filters:{field:'metadata.city',op:'eq',value:'杭州'}});
  assert.equal(store.read('a','qa').filters,null);
  store.apply('a','qa');
  assert.equal(store.read('a','qa').filters.value,'杭州');
  assert.equal(store.read('a','search').filters.value,'杭州');
  assert.equal(store.read('a','sources').filters,null);
  assert.equal(store.read('b','qa').filters,null);
  assert.equal(store.read('a','runtime').filters,null);
  assert.equal(store.read('a','ontology-model').filters,null);
  const previous = store.ticket('a','qa');
  store.reset('a','search');
  assert.equal(store.read('a','qa').filters,null);
  assert.equal(store.accepts(previous,'a','qa'),false);
});
test('cancelled drafts cannot affect requests, invalid JSON preserves applied scope',()=>{
  const store=context.createStore();
  store.edit('a','search',{filters:{and:[{field:'x',op:'eq',value:1}]}});store.apply('a','search');
  store.edit('a','search',{filters:'{bad'});
  assert.throws(()=>store.apply('a','search'),/JSON/);
  assert.equal(store.read('a','search').filters.and[0].value,1);
  store.cancel('a','search');
  assert.deepEqual(store.draft('a','search'),store.read('a','search'));
});
test('request tickets reject project/page/scope generations including A B A changes',()=>{
  const store=context.createStore();
  const ticket=store.ticket('a','search');
  store.edit('a','search',{applicability:{platforms:{mode:'specific',values:['甲']}}});store.apply('a','search');
  store.reset('a','search');
  assert.equal(store.accepts(ticket,'a','search'),false);
  assert.equal(store.accepts(store.ticket('a','qa'),'b','qa'),false);
  assert.equal(store.accepts(store.ticket('a','qa'),'a','sources'),false);
});
test('explicit transfer copies compatible scope, removal and project deletion erase only owned state',()=>{
  const store=context.createStore();
  store.edit('a','sources',{filters:{field:'metadata.region',op:'eq',value:'华东'},known_at:'2025-01-01'});store.apply('a','sources');
  store.copy('a','sources','qa');
  assert.equal(store.read('a','qa').filters.value,'华东');
  store.reset('a','sources');assert.equal(store.read('a','qa').filters.value,'华东');
  store.removeProject('a');assert.equal(store.read('a','qa').filters,null);
});
test('project creation is empty and account protections preserve own display name only',()=>{
  assert.equal(typeof context.projectPayload,'function');
  assert.deepEqual(context.projectPayload('  新项目  '),{name:'新项目',ontology_mode:'discovery',use_default_ontology:false});
  assert.throws(()=>context.projectPayload(' '),/名称/);
  assert.deepEqual(context.accountPolicy({id:'me',role:'admin'},{id:'me',role:'admin'}),{edit:true,role:false,status:false,password:false,delete:false});
  assert.equal(context.accountPolicy({id:'a',role:'admin'},{id:'s',role:'superadmin'}).edit,false);
  assert.equal(context.accountPolicy({id:'s',role:'superadmin'},{id:'t',role:'superadmin'}).delete,false);
  assert.equal(context.accountPolicy({id:'v',role:'viewer'},{id:'a',role:'admin'}).edit,false);
});
test('semantic and hybrid results require the requested Milvus channel without fallback',()=>{
  assert.equal(typeof context.requireRetrievalMode,'function');
  assert.throws(()=>context.requireRetrievalMode('hybrid',{active_mode:'keyword',degraded:true}),/Milvus/);
  assert.throws(()=>context.requireRetrievalMode('semantic',{active_modes:['keyword']}),/Milvus/);
  assert.doesNotThrow(()=>context.requireRetrievalMode('keyword',{active_mode:'keyword'}));
  assert.doesNotThrow(()=>context.requireRetrievalMode('hybrid',{active_mode:'hybrid'}));
});
test('applied scopes survive a page reload in the login session and logout clears them',()=>{
  const values=new Map(),storage={getItem:key=>values.get(key),setItem:(key,value)=>values.set(key,value),removeItem:key=>values.delete(key)};
  const first=context.createStore(storage);first.edit('a','qa',{filters:{field:'x',op:'eq',value:1}});first.apply('a','qa');
  const restored=context.createStore(storage);assert.equal(restored.read('a','qa').filters.value,1);
  restored.clear();assert.equal(context.createStore(storage).read('a','qa').filters,null);
});

test('legacy search and QA scopes prefer configured search filters and keep QA-only filters',()=>{
  const search={filters:{field:'type',op:'eq',value:'SearchType'}}, qa={filters:{field:'type',op:'eq',value:'QAType'}};
  const storage={getItem:()=>JSON.stringify([
    [JSON.stringify(['a','search']),search],[JSON.stringify(['a','qa']),qa],
    [JSON.stringify(['b','qa']),qa],[JSON.stringify(['b','search']),{}],
  ])};
  const store=context.createStore(storage);
  assert.deepEqual(store.read('a','qa').filters,search.filters);
  assert.deepEqual(store.read('b','search').filters,qa.filters);
});

test('scope store rejects obsolete list dimensions and ignores obsolete session entries',()=>{
  const stored=new Map([['kg_workspace_scope_v1',JSON.stringify([
    [JSON.stringify(['a','search']),{applicability:{platforms:['旧值']}}]])]]);
  const store=context.createStore({getItem:key=>stored.get(key),setItem(){}});
  assert.equal(store.read('a','search').applicability,undefined);
  store.edit('a','search',{applicability:{platforms:['旧值']}});
  assert.throws(()=>store.apply('a','search'),/适用范围/);
  assert.equal(store.read('a','search').applicability,undefined);
});

test('scope option lookups coalesce and never reuse another login session',async()=>{
  const vm=require('node:vm');let session='first',calls=0,finish;
  const window={Auth:{scopeCacheOwner(){const owner=session;return ()=>session===owner;}}};
  vm.runInNewContext(fs.readFileSync('knowledge_service/web/workspace-context.js','utf8'),{window});
  const lookup=window.WorkspaceContext.createLookup();
  const first=lookup.read('same scope',()=>{calls++;return new Promise(resolve=>{finish=resolve;});});
  assert.strictEqual(lookup.read('same scope',()=>{throw Error('unexpected duplicate request');}),first);
  await Promise.resolve();
  session='second';
  const current={platforms:['current project value']};
  assert.strictEqual(await lookup.read('same scope',()=>{calls++;return current;}),current);
  finish({platforms:['abandoned request value']});await first;
  assert.strictEqual(lookup.peek('same scope'),current);
  assert.equal(calls,2);
  window.WorkspaceContext.invalidateLookups();
  assert.equal(lookup.peek('same scope'),undefined);
});

test('scope UI restores applied state without importing hidden form values',()=>{
  const vm=require('node:vm'),store=context.createStore();
  const applied={field:'metadata.city',op:'eq',value:'杭州'};
  store.edit('a','search',{filters:applied});store.apply('a','search');
  const fields=new Map();
  const get=id=>{
    if(!fields.has(id))fields.set(id,{value:'',open:false,textContent:'',
      classList:{toggle(){}},replaceChildren(){},append(){},prepend(){},
      setAttribute(){},addEventListener(){},focus(){}});
    return fields.get(id);
  };
  get('filters').value=JSON.stringify({field:'metadata.city',op:'eq',value:'旧输入'});
  const bridge={page:'search',store,createLookup:context.createLookup,isContentPage:()=>true,read:project=>store.read(project,'search'),
    material:project=>store.read(project,'search').material,
    register(value){value.restore();}};
  vm.runInNewContext(fs.readFileSync('knowledge_service/web/workspace-context-ui.js','utf8'),{
    window:{
      WorkspaceContext:bridge,
      TemporalScope:require('../../knowledge_service/web/temporal-scope.js'),
      ScopeFields:require('../../knowledge_service/web/scope-fields.js'),
      DisplayTime:require('../../knowledge_service/web/display-time.js'),
    },
    document:{getElementById:get,addEventListener(){},createElement:()=>({})},
    current:'a',showRuntimeView(){},Date,JSON,Object,Array,Error,
  });
  assert.deepEqual(store.read('a','search').filters,applied);
  assert.deepEqual(JSON.parse(get('filters').value),applied);
});


test('source scope uses the active library vocabulary and ignores stale results',async()=>{
  const vm=require('node:vm'),fields=new Map(),requests=[];
  let category='regulatory',bridge;
  function element(tag){
    const node={tag,open:false,value:'',children:[],events:{},classList:{toggle(){}},setAttribute(){},focus(){},prepend(){},
      addEventListener(name,callback){this.events[name]=callback;},
      get firstChild(){return this.children[0];},
      append(...children){this.children.push(...children);},
      replaceChildren(...children){this.children=children;},
      querySelector(selector){
        this.queries??=new Map();
        if(!this.queries.has(selector))this.queries.set(selector,element());
        return this.queries.get(selector);
      },
      querySelectorAll(selector){return this.children.filter(child=>child.tag===selector);}};
    return node;
  }
  const get=id=>{if(!fields.has(id))fields.set(id,element());return fields.get(id);};
  const window={
    WorkspaceContext:{page:'sources',createLookup:context.createLookup,isContentPage:()=>true,
      read:()=>({}),material:()=>undefined,sourceCategory:()=>category,register(value){bridge=value;bridge.restore();}},
    TemporalScope:require('../../knowledge_service/web/temporal-scope.js'),
    ScopeFields:require('../../knowledge_service/web/scope-fields.js'),
    ApplicabilityUI:{readQueryScope:()=>({})},
  };
  vm.runInNewContext(fs.readFileSync('knowledge_service/web/workspace-context-ui.js','utf8'),{
    window,document:{getElementById:get,createElement:element,addEventListener(){}},current:'project',
    endpoint:path=>'/api/projects/project'+path,api:url=>new Promise((resolve,reject)=>requests.push({url,resolve,reject})),
  });
  const settle=()=>new Promise(resolve=>setImmediate(resolve));
  const options=()=>get('query-businesses').querySelector('.scope-choice-options').children;
  const labels=()=>options().map(row=>row.children[1]).filter(Boolean);
  get('scope-toggle').onclick();
  await settle();
  assert.equal(get('scope-applicability').open,true);
  assert.match(requests[0].url,/\\?material_category=regulatory$/);

  category='platform_rule';
  bridge.restore();
  get('scope-toggle').onclick();
  await settle();
  assert.match(requests[1].url,/\\?material_category=platform_rule$/);
  requests[1].resolve({businesses:['平台值']});
  requests[0].reject(Error('过期的请求失败'));
  await settle();
  assert.deepEqual(labels(),['平台值','待确认']);
  assert.ok(options().every(row=>!row.textContent?.includes('读取失败')));

  category='regulatory';
  bridge.restore();
  get('scope-toggle').onclick();
  await settle();
  assert.deepEqual(labels(),['待确认']);
  const longLabel='网络交易平台经营者资质审查与网络餐饮食品安全管理';
  requests[2].resolve({businesses:['法规值',longLabel]});
  await settle();
  assert.deepEqual(labels(),['法规值',longLabel,'待确认']);

  const search=get('scope-businesses-query'),choices=options().slice();
  choices[0].firstChild.checked=true;
  search.value='资质审查';
  search.events.input();
  assert.equal(choices[0].hidden,false,'keep an already-selected value visible');
  assert.equal(choices[1].hidden,false,'match text inside a long label');
  choices[0].firstChild.checked=false;
  search.events.input();
  assert.equal(choices[0].hidden,true);
  assert.equal(choices[2].hidden,false,'keep the unknown option available');
});
