const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const {setup,settle}=require('./fixtures/sources-ui.cjs');
const loadComparison=context=>vm.runInContext(fs.readFileSync(path.resolve(__dirname,'../../knowledge_service/web/regulatory-comparison.js'),'utf8'),context);

test('the library opens project sync and confirmed links can be revoked with a reason',async()=>{
  const {context,document}=setup();await settle();
  const host=document.createElement('div');document.body.append(host);
  const article={document_title:'监管办法',text:'提前五天提醒'};
  const rule={document_title:'平台规则',text:'到期五日前告知'};
  let status='not_started',poll,revoke=null;
  context.setTimeout=callback=>{poll=callback;return 1;};
  context.clearTimeout=()=>{};
  context.api=async(url,body)=>{
    if(url.endsWith('/sync')){
      if(body&&status!=='synced')status='waiting_index';
      return {status,created_candidates:status==='synced'?1:0};
    }
    if(url.endsWith('/reviews/pair/revoke')){revoke=body;return {status:'rejected'};}
    if(url.includes('/reviews?')){
      const filter=new URL(url,'http://test').searchParams.get('status');
      return {items:status==='synced'&&!revoke?
        [{id:'pair',status:filter,regulation:article,rule}]:[],next_offset:null};
    }
    throw Error(url);
  };
  loadComparison(context);
  context.TaskReview={open:({view})=>{
    assert.equal(view,'regulatory');
    return context.RegulatoryComparison.renderReviews(host,'project-one',()=>true);
  }};
  const entry=document.querySelector('.regulatory-materials').querySelectorAll('button').find(node=>node.textContent==='法规对照');
  await entry.click();
  const click=text=>host.querySelectorAll('button').find(node=>node.textContent===text).click();
  await click('一键发现映射候选');
  assert.match(host.textContent,/等待本次资料的检索索引/);
  status='synced';await poll();
  assert.match(host.textContent,/确认关联/);
  await click('一键发现映射候选');
  assert.match(host.textContent,/当前映射候选已是最新/);
  const filter=host.querySelector('select');filter.value='confirmed';await filter.dispatch('change');
  await click('撤销关联');
  host.querySelector('textarea').value='选错了规则片段';
  await click('确认撤销');
  assert.equal(revoke.reason,'选错了规则片段');
  assert.match(host.textContent,/此状态下暂无对照记录/);
});

test('incremental LLM review is opt-in for one discovery and survives a list refresh',async()=>{
  const {context,document}=setup();await settle();
  const host=document.createElement('div'),state={},writes=[];
  document.body.append(host);
  let sync={status:'synced',llm_review_enabled:false},poll,fail=false;
  context.setTimeout=callback=>{poll=callback;return 1;};
  context.clearTimeout=()=>{};
  context.api=async(url,body)=>{
    if(url.endsWith('/sync')){
      if(body)writes.push(JSON.parse(JSON.stringify(body)));
      if(fail)throw Error('连接中断');
      return sync;
    }
    if(url.includes('/reviews?'))return {items:[],next_offset:null};
    throw Error(url);
  };
  loadComparison(context);
  const render=()=>context.RegulatoryComparison.renderReviews(host,'project-one',()=>true,null,state);
  const panel=()=>host.querySelector('.regulatory-sync');
  const option=()=>panel().querySelector('input');
  await render();
  assert.equal(option()?.type,'checkbox');
  assert.equal(option().checked,false);
  assert.match(panel().textContent,/仅对新增和换版候选用 LLM 复核/);
  assert.match(panel().textContent,/首次.*历史.*人工/);
  await panel().querySelector('button').click();
  assert.deepEqual(writes,[{}]);
  option().checked=true;await option().dispatch('change');
  await poll();await render();
  assert.equal(option().checked,true);
  sync={status:'waiting_index',llm_review_enabled:true};
  await panel().querySelector('button').click();
  assert.deepEqual(writes,[{},{llm_review:true}]);
  await render();
  assert.equal(option().disabled,true);
  assert.equal(option().checked,true);
  assert.match(panel().textContent,/本轮已开启 LLM 复核/);
  sync.status='interrupted';await poll();
  assert.equal(option().disabled,true);
  fail=true;await panel().querySelector('button').click();
  assert.match(panel().textContent,/连接中断/);
  assert.equal(option().disabled,true);
  assert.equal(option().checked,true);
  fail=false;
  sync.status='synced';await panel().querySelector('button').click();
  assert.match(panel().textContent,/上一轮已开启 LLM 复核/);
  assert.equal(option().disabled,false);
  assert.equal(option().checked,false);
  await panel().querySelector('button').click();
  assert.deepEqual(writes.at(-1),{});
});

test('pending LLM advice stays read-only and shows both quotes, progress or manual fallback',async()=>{
  const {context,document}=setup();await settle();
  const host=document.createElement('div'),writes=[];
  document.body.append(host);
  context.setTimeout=()=>1;context.clearTimeout=()=>{};
  const reviews=['direct','partial','unrelated','uncertain'].map(verdict=>({
    status:'completed',verdict,reason:'<img src=x>核对提醒时间',law_quote:'五日前告知',rule_quote:'提前五天提醒',
    model:'review-model',reviewed_at:'2026-12-17T00:00:00Z',
  }));
  reviews.push({status:'queued'},{status:'running'},{status:'unavailable',reason:'内部异常'},null);
  context.api=async(url,body)=>{
    if(body)writes.push(body);
    if(url.endsWith('/sync'))return {status:'synced'};
    const status=new URL(url,'http://test').searchParams.get('status');
    return {items:reviews.map((llm_review,i)=>({id:String(i),status,llm_review,
      regulation:{document_title:'监管办法',text:'法规原文'},rule:{document_title:'平台规则',text:'规则原文'}})),next_offset:null};
  };
  loadComparison(context);
  await context.RegulatoryComparison.renderReviews(host,'project-one',()=>true);
  const rows=host.querySelectorAll('.regulatory-batch-row');
  for(const [i,title] of ['对应','部分对应','不对应','需核对'].entries())
    assert.match(rows[i].querySelector('summary').textContent,new RegExp('LLM 建议.*'+title));
  assert.match(rows[0].textContent,/仅供参考.*<img src=x>核对提醒时间.*法规引文.*五日前告知.*规则引文.*提前五天提醒.*review-model.*2026/);
  assert.equal(host.querySelector('img'),null);
  assert.match(rows[4].textContent,/排队.*刷新列表/);
  assert.match(rows[5].textContent,/复核中.*刷新列表/);
  assert.match(rows[6].textContent,/不可用.*人工审核/);
  assert.doesNotMatch(rows[6].textContent,/内部异常/);
  assert.doesNotMatch(rows[7].textContent,/LLM/);
  assert.ok(rows.every(row=>!row.querySelector('input').checked));
  assert.equal(writes.length,0);
  const mode=host.querySelectorAll('select')[1];mode.value='quick';await mode.dispatch('change');
  assert.match(host.querySelector('.regulatory-comparison').textContent,/LLM 建议.*五日前告知/);
  const status=host.querySelector('select');status.value='confirmed';await status.dispatch('change');
  assert.doesNotMatch(host.querySelector('.regulatory-comparison').textContent,/LLM/);
});

test('new material waits for the discovery button to be clicked again',async()=>{
  const {context,document}=setup();await settle();
  const host=document.createElement('div');document.body.append(host);
  let status='synced',poll,submissions=0;
  context.setTimeout=callback=>{poll=callback;return 1;};
  context.clearTimeout=()=>{};
  context.api=async(url,body)=>{
    if(url.endsWith('/sync')){
      if(body){submissions+=1;status='queued';}
      return {status,created_candidates:1};
    }
    if(url.includes('/reviews?'))return {items:[],next_offset:null};
    throw Error(url);
  };
  loadComparison(context);
  await context.RegulatoryComparison.renderReviews(host,'project-one',()=>true);
  status='awaiting_request';
  await poll();
  assert.match(host.textContent,/新增或换版资料.*再次点击/);
  assert.equal(submissions,0);
  const button=host.querySelectorAll('button').find(node=>node.textContent==='一键发现映射候选');
  assert.equal(button.disabled,false);
  await button.click();
  assert.equal(submissions,1);
});

test('pending pairs advance locally after review and can be narrowed to the same regulation',async()=>{
  const {context,document}=setup();await settle();
  context.setTimeout=()=>1;
  context.clearTimeout=()=>{};
  const host=document.createElement('div');document.body.append(host);
  const rows=[{id:'one',text:'第一条规则'},{id:'two',text:'第二条规则'}].map(row=>({
    id:row.id,status:'pending',regulation_document_id:'law',
    regulation:{document_title:'监管办法',text:'监管条款'},rule:{document_title:'平台规则',text:row.text},
  }));
  const reads=[],decisions=[];
  context.api=async(url,body)=>{
    if(url.endsWith('/sync'))return {status:'synced',created_candidates:2};
    if(url.includes('/reviews?')){reads.push(url);return {items:rows,next_offset:null};}
    if(url.endsWith('/reviews/one')){decisions.push(body);return {status:'confirmed'};}
    throw Error(url);
  };
  loadComparison(context);
  await context.RegulatoryComparison.renderReviews(host,'project-one',()=>true,null,{mode:'quick'});
  const click=text=>host.querySelectorAll('button').find(node=>node.textContent===text).click();
  assert.match(host.textContent,/第一条规则/);
  assert.doesNotMatch(host.textContent,/第二条规则/);
  await click('下一条');
  assert.match(host.textContent,/第二条规则/);
  await click('上一条');
  assert.equal(reads.length,1);
  await click('确认关联');
  assert.equal(decisions[0].status,'confirmed');
  assert.match(host.textContent,/第二条规则/);
  assert.doesNotMatch(host.textContent,/第一条规则/);
  assert.equal(reads.length,1);
  await click('只看此法规');
  assert.match(reads.at(-1),/[?&]document_id=law(?:&|$)/);
});

test('article and date checks are advisory in both review modes',async()=>{
  const {context,document}=setup();await settle();
  context.setTimeout=()=>1;context.clearTimeout=()=>{};
  const host=document.createElement('div');document.body.append(host);
  const pairs=[
    ['学校、幼儿园应当制定突发事件应急预案','禁止向未成年人出售烟酒'],
    ['为实施义务教育而编写出版教科书','本协议已经构成著作权法所规定的书面协议'],
    ['电信业务经营者应建立内部安全保障制度','禁止盗接他人电信线路'],
    ['禁止向未成年人销售烟、酒。','禁止向未成年人出售烟酒'],
    ['商品交易','平台规则'],
  ].map(([law,rule],i)=>({id:String(i),status:'pending',
    regulation:{document_title:i===4?'某市召开合规指导会':'相关法规',text:law},
    rule:{document_title:i===2?'【已失效】禁发规则':'规则',text:rule}}));
  const writes=[];
  context.api=async(url,body)=>{
    if(body){writes.push(body);return {confirmed_ids:body.ids,skipped_ids:[]};}
    if(url.endsWith('/sync'))return {status:'running',created_candidates:43};
    return {items:pairs,next_offset:null};
  };
  loadComparison(context);
  await context.RegulatoryComparison.renderReviews(host,'project-one',()=>true);
  const rows=host.querySelectorAll('.regulatory-batch-row');
  assert.equal(rows.length,5);
  assert.match(rows[0].querySelector('summary').textContent,/核对条文/);
  assert.match(rows[0].textContent,/校园应急/);
  assert.match(rows[1].textContent,/教科书/);
  assert.match(rows[2].textContent,/内部安全保障/);
  assert.match(rows[2].textContent,/历史版本/);
  assert.doesNotMatch(rows[3].textContent,/核对条文/);
  assert.match(rows[4].textContent,/材料性质/);
  assert.equal(writes.length,0);
  const all=host.querySelector('.regulatory-select-page');
  all.checked=true;await all.dispatch('change');
  await host.querySelectorAll('button').find(b=>b.textContent==='一键关联已选').click();
  assert.equal(JSON.stringify(writes),JSON.stringify([{ids:['0','1','2','3','4']}]));
  await context.RegulatoryComparison.renderReviews(host,'project-one',()=>true,null,{mode:'quick'});
  assert.match(host.textContent,/校园应急/);
  assert.ok(host.querySelectorAll('button').find(b=>b.textContent==='确认关联'));
});

test('batch review sends only selected eligible IDs and reports skipped candidates',async()=>{
  const {context,document}=setup();await settle();
  context.setTimeout=()=>1;
  context.clearTimeout=()=>{};
  const host=document.createElement('div');document.body.append(host);
  const candidate={status:'pending',regulation:{document_title:'监管办法',text:'条款原文'},
    rule:{document_title:'平台规则',text:'规则原文'}};
  const requests=[];
  context.api=async(url,body)=>{
    if(url.endsWith('/sync'))return {status:'synced',created_candidates:3};
    if(url.endsWith('/reviews/confirm-selected')){
      requests.push(body);return {confirmed_ids:['one'],skipped_ids:['two']};
    }
    if(url.includes('/reviews?'))return {items:requests.length?[]:[
      {...candidate,id:'one'},{...candidate,id:'two'},
      {...candidate,id:'scope',scope_review:{status:'needs_review'}},
    ],next_offset:null};
    throw Error(url);
  };
  loadComparison(context);
  await context.RegulatoryComparison.renderReviews(host,'project-one',()=>true);
  const submit=host.querySelectorAll('button').find(node=>node.textContent==='一键关联已选');
  assert.equal(submit.disabled,true);
  const all=host.querySelector('.regulatory-select-page');
  all.checked=true;
  await all.dispatch('change');
  assert.equal(submit.disabled,false);
  await submit.click();
  assert.equal(JSON.stringify(requests),JSON.stringify([{ids:['one','two']}]));
  assert.match(host.textContent,/已关联 1 条.*跳过 1 条/);
});

test('batch review can find a regulation or rule by name before reviewing any candidate',async()=>{
  const {context,document}=setup();await settle();
  context.setTimeout=()=>1;
  const host=document.createElement('div');document.body.append(host);
  const reads=[],lookups=[];
  const candidate={id:'pair',status:'pending',regulation:{document_title:'退货办法',text:'法规原文'},
    rule:{document_title:'七天无理由退货服务规范',text:'规则原文'}};
  context.api=async(url,body)=>{
    if(url.endsWith('/sync'))return {status:'synced'};
    const params=new URL(url,'http://test').searchParams;
    if(url.includes('/sources?')){
      lookups.push({params,filters:body.filters});
      return {documents:params.get('query')==='退货办法'
        ?[{id:'law',metadata:{title:'退货办法'}}]
        :[{id:'rule',metadata:{title:'七天无理由退货服务规范'}}]};
    }
    if(url.includes('/reviews?')){reads.push(params);return {items:[candidate],next_offset:null};}
    throw Error(url);
  };
  loadComparison(context);
  await context.RegulatoryComparison.renderReviews(host,'project-one',()=>true);
  const picker=host.querySelector('.regulatory-review-document-picker');
  assert.ok(picker,'document search is available in batch review');
  const search=picker.querySelector('input'),type=picker.querySelector('select');
  const click=(container,text)=>container.querySelectorAll('button').find(node=>node.textContent===text).click();
  search.value='退货办法';
  await click(picker,'查找资料');
  assert.equal(lookups[0].filters.value,'regulatory');
  await click(picker,'退货办法');
  assert.equal(reads.at(-1).get('document_id'),'law');
  assert.equal(reads.at(-1).get('offset'),'0');
  assert.ok(host.querySelector('.regulatory-batch-toolbar'));
  type.value='rule';await type.dispatch('change');
  search.value='七天无理由';
  await click(picker,'查找资料');
  assert.equal(lookups[1].filters.or[0].value,'platform_rule');
  await click(picker,'七天无理由退货服务规范');
  assert.equal(reads.at(-1).get('document_id'),'rule');
  const status=host.querySelector('select');status.value='confirmed';await status.dispatch('change');
  assert.equal(reads.at(-1).get('document_id'),'rule');
  assert.equal(reads.at(-1).get('status'),'confirmed');
  await click(host,'显示项目全部对照');
  assert.equal(reads.at(-1).has('document_id'),false);
});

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
  assert.ok(host.querySelector('.regulatory-manual-link').textContent.includes('监管办法'));
  assert.equal(host.querySelector('.regulatory-platform-input').closest('.regulatory-assisted')?.tagName,'DETAILS');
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

test('a confirmed mapping can replace its rule with selected evidence in a single request',async()=>{
  const {context,document}=setup();await settle();
  context.setTimeout=()=>1;
  context.clearTimeout=()=>{};
  const host=document.createElement('div');document.body.append(host);
  const article={chunk_version_id:'law-1',document_title:'监管办法',article_number:'第一条',text:'监管条款'};
  const oldRule={chunk_version_id:'rule-old',document_title:'原规则',text:'错误片段'};
  const newRule={chunk_version_id:'rule-new',document_title:'正确规则',text:'正确片段'};
  let replacement;
  context.api=async(url,body)=>{
    if(url.endsWith('/sync'))return {status:'synced'};
    if(url.includes('/reviews?'))return {items:[{id:'pair',status:'confirmed',can_replace:true,regulation:article,
      rule:replacement?newRule:oldRule}],next_offset:null};
    if(url.includes('/sources?'))return {documents:[{id:'new',metadata:{title:'正确规则'}}]};
    if(url.endsWith('/rule-chunks/new'))return {items:[newRule]};
    if(url.endsWith('/reviews/pair/replace')){replacement=body;return {status:'confirmed'};}
    throw Error(url);
  };
  loadComparison(context);
  await context.RegulatoryComparison.renderReviews(host,'project-one',()=>true,null,{status:'confirmed'});
  const click=text=>host.querySelectorAll('button').find(node=>node.textContent===text)?.click();
  await click('更正关联');
  assert.ok(host.textContent.includes('更换平台规则'));
  await click('更换平台规则');
  await click('正确规则');
  await click('保存更正');
  assert.deepEqual(JSON.parse(JSON.stringify(replacement)),{regulation_chunk_version:'law-1',rule_chunk_version:'rule-new'});
  assert.match(host.textContent,/正确片段/);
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
  assert.equal(requests.length,1,'the document opens with the saved results only');
  assert.match(requests[0].url,/\/documents\//);
  const byText=text=>host.querySelectorAll('button').find(e=>e.textContent===text);
  await byText('手动关联').click();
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

test('the regulatory list opens its comparison drawer and keeps entity duplicate actions out of document-only details',async()=>{
  const doc={id:'law',version_id:'record-law',metadata:{material_category:'regulatory',title:'法规样本',status:'completed',extraction_mode:'documents'},text:'法规正文'};
  const env=setup({documents:[doc]});await settle();
  const {context}=env,originalApi=context.api,calls=[];
  loadComparison(context);
  context.openDocumentDuplicateReview=()=>{throw Error('documents-only sources have no entity duplicate action');};
  context.api=(url,...rest)=>{
    calls.push(url);
    if(url.includes('/articles/'))return Promise.resolve({items:[{chunk_version_id:'law-1',article_number:'第一条',text:'第一条正文'}]});
    if(url.includes('/regulatory-comparison/documents/'))return Promise.resolve({items:[],next_offset:null});
    return originalApi(url,...rest);
  };
  await env.refresh.click();
  const entry=env.list.querySelector('.source-clause-link');
  assert.ok(entry);
  const before=calls.length;
  await entry.click();
  assert.deepEqual(calls.slice(before),['/api/projects/project-one/regulatory-comparison/documents/law?offset=0']);
  const drawer=env.document.getElementById('regulatory-reading-drawer');
  await drawer.querySelectorAll('button').find(node=>node.textContent==='手动关联').click();
  assert.match(drawer.textContent,/第一条正文/);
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
    if(url.includes('/documents/'))return {items:[],next_offset:null};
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
  await host.querySelectorAll('button').find(node=>node.textContent==='自动匹配').click();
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


test('review distinguishes cumulative hits, cross-border scope, permits and standards',async()=>{
  const {context,document}=setup();await settle();
  context.setTimeout=()=>1;context.clearTimeout=()=>{};
  const host=document.createElement('div');document.body.append(host);
  const pairs=[
    ['跨境电子商务零售进口监管通知','防止虚假交易','服务商不得虚假交易'],
    ['跨境电子商务零售进口监管通知','防止虚假交易','跨境商家不得虚假交易'],
    ['GB/T 35409-2017 商家入驻审核规范','食品类许可','食品经营许可证'],
    ['食品经营许可和备案管理办法','申请食品经营许可，应当提交下列材料','商家入驻需提供食品经营许可证'],
    ['某市民生访谈','核实登记信息','登记'],
    ['食品安全法','第六十条 相关事项。 第六十一条 管理要求。','销售要求'],
  ].map(([title,law,rule],i)=>({id:String(i),status:'pending',
    regulation:{document_title:title,text:law},rule:{document_title:'平台规则',text:rule}}));
  pairs[4].unready_sources=['regulation'];
  context.api=async url=>url.endsWith('/sync')?{status:'synced',checked_chunks:12,created_candidates:7}:{items:pairs,next_offset:null};
  loadComparison(context);
  await context.RegulatoryComparison.renderReviews(host,'project-one',()=>true);
  const rows=host.querySelectorAll('.regulatory-batch-row');
  assert.match(host.textContent,/累计生成.*待审核/);
  assert.match(rows[0].textContent,/核对跨境/);
  assert.doesNotMatch(rows[1].textContent,/核对跨境/);
  assert.match(rows[2].textContent,/推荐性标准/);
  assert.match(rows[3].textContent,/申请许可/);
  assert.match(rows[4].textContent,/材料性质/);
  assert.match(rows[5].textContent,/跨条/);
  assert.match(rows[4].textContent,/法规资料未就绪/);
  assert.ok(!rows[4].querySelectorAll('button').some(b=>b.textContent==='确认关联'));
  assert.equal(Array.from(rows).filter(row=>row.querySelector('input')).length,5);
  assert.equal(rows.length,6);
});
