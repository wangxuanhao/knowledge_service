const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const {setup,settle}=require('./fixtures/sources-ui.cjs');
const loadComparison=context=>vm.runInContext(fs.readFileSync(path.resolve(__dirname,'../../knowledge_service/web/regulatory-comparison.js'),'utf8'),context);

test('a platform rule can be linked to a chosen regulation without running matching',async()=>{
  const env=setup();await settle();
  const {context,document}=env,host=document.createElement('div');
  document.body.append(host);
  const rule={chunk_version_id:'rule-1',document_title:'平台规则',text:'提前五天提醒'};
  const article={chunk_version_id:'law-1',article_number:'第一条',document_title:'监管办法',text:'到期五日前告知'};
  const calls=[];
  context.api=async(url,body)=>{
    calls.push({url,body});
    if(url.includes('/rule-chunks/'))return {items:[rule]};
    if(url.includes('/sources?'))return {documents:[{id:'law',metadata:{title:'监管办法'}}]};
    if(url.includes('/articles/'))return {items:[article]};
    if(url.endsWith('/manual'))return {status:'confirmed'};
    if(url.includes('/documents/'))return {items:[{status:'confirmed',rule,regulation:article}],next_offset:null};
    throw Error(url);
  };
  loadComparison(context);
  await context.RegulatoryComparison.renderDocument(host,{doc:{id:'rule'},project:'project-one',accepts:()=>true});
  const click=text=>host.querySelectorAll('button').find(node=>node.textContent===text).click();
  await click('手动关联');
  assert.equal(host.querySelector('.regulatory-auto-panel').parentNode.hidden,true);
  await click('查找资料');
  await click('监管办法');
  assert.match(host.querySelector('.regulatory-manual-link').textContent,/到期五日前告知/);
  assert.ok(!host.querySelector('.regulatory-manual-link').querySelector('textarea'));
  await click('确认手动关联');
  assert.deepEqual(JSON.parse(JSON.stringify(calls.find(row=>row.url.endsWith('/manual')).body)),{
    regulation_chunk_version:'law-1',rule_chunk_version:'rule-1',platform:'',
  });
  assert.ok(!calls.some(row=>row.url.endsWith('/match')));
  await click('已关联结果');
  assert.match(host.querySelector('.regulatory-saved').textContent,/已确认对应.*监管办法/);
});

test('selecting a law article exposes the matching rule and confirms it in place',async()=>{
  const env=setup();
  await settle();
  const {context,document}=env,host=document.createElement('div');
  document.body.append(host);
  const requests=[];
  const article={chunk_version_id:'law-10',document_title:'测试法规',article_number:'第十条',text:'明确的证据文字'};
  const candidate={id:'match',status:'pending',regulation_chunk_version:'law-10',regulation:article,platform:'京东',requirement:'',
    rule:{document_title:'平台规则样本',text:'清晰的规则证据'}};
  let confirmed=false;
  context.api=async(url,body,method)=>{
    requests.push({url,body,method});
    if(url.includes('/articles/'))return {items:[{...article,chunk_version_id:'law-1',article_number:'第一条',text:'第一条正文'},article]};
    if(url.endsWith('/regulatory-comparison/match'))return {candidate_count:1,complete:true,match_id:'run'};
    if(url.includes('/reviews?'))return {items:confirmed?[]:[{...candidate,regulation_chunk_version:'unrelated',rule:{text:'其他条款候选'}},candidate],next_offset:null};
    if(url.endsWith('/reviews/match')){confirmed=true;return {status:'confirmed'};}
    if(url.includes('/documents/'))return {items:confirmed?[{...candidate,status:'confirmed'}]:[],next_offset:null};
    throw Error(url);
  };
  loadComparison(context);
  await context.RegulatoryComparison.renderDocument(host,{doc:{id:'law',metadata:{material_category:'regulatory'}},project:'project-one',accepts:()=>true});
  assert.equal(requests.length,1,'the confirmed list is deferred until requested');
  const byText=text=>host.querySelectorAll('button').find(e=>e.textContent===text);
  const search=host.querySelector('.regulatory-article-search');
  assert.ok(search,'the article directory includes a search field');
  search.value='第十条';
  await search.dispatch('input');
  const matches=host.querySelectorAll('.regulatory-article-option');
  assert.equal(matches.length,1);
  await matches[0].click();
  const platform=host.querySelector('.regulatory-platform-input');platform.value='京东';
  await platform.dispatch('input');
  await byText('查找对应规则').click();
  assert.equal(requests.find(row=>row.url.endsWith('/match')).body.chunk_version_id,'law-10');
  assert.match(host.textContent,/平台规则样本/);
  assert.doesNotMatch(host.textContent,/其他条款候选/);
  const rejection=host.querySelector('.regulatory-candidates').querySelector('.regulatory-rejection');
  assert.equal(rejection?.hidden,true);
  await byText('拒绝候选').click();
  assert.equal(rejection.hidden,false);
  await byText('拒绝候选').click();
  assert.equal(rejection.hidden,true);
  await byText('确认关联').click();
  assert.equal(JSON.stringify(requests.find(row=>row.url.endsWith('/reviews/match')).body),'{"status":"confirmed"}');
  assert.match(host.querySelector('.regulatory-saved').textContent,/平台规则样本/);
});

test('the regulatory list opens clauses directly and keeps entity duplicate actions out of document-only details',async()=>{
  const doc={id:'law',version_id:'record-law',metadata:{material_category:'regulatory',title:'法规样本',status:'completed',extraction_mode:'documents'},text:'法规正文'};
  const env=setup({documents:[doc]});await settle();
  const {context}=env,originalApi=context.api,calls=[];
  loadComparison(context);
  context.openDocumentDuplicateReview=()=>{throw Error('documents-only sources have no entity duplicate action');};
  context.api=(url,...rest)=>{
    calls.push(url);
    if(url.includes('/articles/'))return Promise.resolve({items:[{chunk_version_id:'law-1',article_number:'第一条',text:'第一条正文'}]});
    return originalApi(url,...rest);
  };
  await env.refresh.click();
  const entry=env.list.querySelector('.source-clause-link');
  assert.ok(entry);
  const before=calls.length;
  await entry.click();
  assert.deepEqual(calls.slice(before),['/api/projects/project-one/regulatory-comparison/articles/law']);
  assert.match(env.document.getElementById('regulatory-reading-drawer').textContent,/第一条正文/);
  await env.rows()[0].click();
  assert.doesNotMatch(env.get('source-meta').textContent,/查找重复实体|查重本文件/);
});

test('automatic matching selects all numbered articles and resumes at the first unfinished one',async()=>{
  const env=setup();
  await settle();
  const {context,document}=env,host=document.createElement('div');
  document.body.append(host);
  const items=[
    {chunk_version_id:'heading',text:'第一章 总则'},
    {chunk_version_id:'law-1',article_number:'第一条',text:'第一条正文'},
    {chunk_version_id:'law-2',article_number:'第二条',text:'第二条正文'},
    {chunk_version_id:'law-3',article_number:'第三条',text:'第三条正文'}
  ];
  const calls=[];
  let partial=true;
  context.api=async(url,body)=>{
    if(url.includes('/articles/'))return {items};
    if(url.endsWith('/regulatory-comparison/match')){
      calls.push(body);
      if(body.chunk_version_id==='law-2'&&partial)return {complete:false,candidate_count:1};
      return {complete:true,candidate_count:2};
    }
    if(url.includes('/reviews?')){
      assert.match(url,/platform=%E4%BA%AC%E4%B8%9C/);
      return {items:[],next_offset:null};
    }
    throw Error(url);
  };
  loadComparison(context);
  const options={doc:{id:'law',metadata:{material_category:'regulatory'}},project:'project-one',accepts:()=>true};
  await context.RegulatoryComparison.renderDocument(host,options);
  const runButton=()=>host.querySelector('.regulatory-auto-start');
  const platform=host.querySelector('.regulatory-auto-platform');
  assert.ok(runButton());
  platform.value='京东';
  await runButton().click();
  assert.deepEqual(calls.map(x=>x.chunk_version_id),['law-1','law-2']);
  assert.match(host.querySelector('.regulatory-auto-status').textContent,/1 \/ 3/);
  partial=false;
  await runButton().click();
  assert.deepEqual(calls.map(x=>x.chunk_version_id),['law-1','law-2','law-2','law-3']);
  assert.ok(calls.every(x=>x.platform==='京东'));
  assert.match(host.querySelector('.regulatory-auto-status').textContent,/3 \/ 3/);
  await host.querySelector('.regulatory-auto-review').click();
});
