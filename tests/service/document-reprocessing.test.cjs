const {test}=require('node:test');
const assert=require('node:assert/strict');
const {setup,documentRow,settle}=require('./fixtures/sources-ui.cjs');

async function openReprocessing(env){
  const pending=env.tab('处理记录').click();
  env.requests.at(-1).resolve({runs:[]});await pending;
  const panel=env.get('source-meta').querySelector('.source-reprocess');
  assert.equal(panel.hidden,true);
  await env.get('source-meta').querySelector('.source-run-actions').querySelectorAll('button').find(button=>button.textContent==='重新处理').click();
  assert.equal(panel.hidden,false);
  env.requests.length=0;
  return panel;
}

const adaptiveCapabilities={discovery_context:{default_window_tokens:18000,min_window_tokens:1024,max_window_tokens:262144}};

test('bulk discovery selects and validates the adaptive window before submitting',async()=>{
  const env=setup({ingestCapabilities:{...adaptiveCapabilities,discovery_token_counting:true,bulk_reprocessing_concurrency:true,
    concurrency_choices:['auto',1,2,4,8],server_concurrency_limit:4}});await settle();
  await env.get('source-batch-select').click();
  const all=env.get('source-batch-all');all.checked=true;await all.dispatch('change');
  await env.get('source-batch-review').click();await settle();
  const mode=env.get('source-batch-extraction-context'),budget=env.get('source-batch-window-tokens');
  const concurrency=env.get('source-batch-concurrency');
  assert.deepEqual(concurrency.querySelectorAll('option').map(option=>option.value),['auto','1','2']);
  concurrency.value='1';
  assert.equal(mode.value,'chunks');
  assert.equal(budget.disabled,true);
  mode.value='adaptive';await mode.dispatch('change');
  assert.equal(budget.placeholder,'18000');
  const hint=env.get('source-batch-extraction-hint').textContent;
  assert.match(hint,/优先按模型的 Token 数计算/);
  assert.doesNotMatch(hint,/DSV4/);
  budget.value='100';await env.get('source-batch-submit').click();
  assert.equal(env.requests.length,0);
  assert.equal(budget.getAttribute('aria-invalid'),'true');
  budget.value='24000';
  const pending=env.get('source-batch-submit').click();await settle();
  assert.equal(env.requests[0].body.extraction_context,'adaptive');
  assert.equal(env.requests[0].body.extraction_window_tokens,24000);
  assert.equal(env.requests[0].body.requested_concurrency,1);
  env.requests[0].resolve({batch:{id:'configured'},accepted_count:2,skipped:[]});await pending;
});

test('single document can test adaptive discovery and old servers withhold its options',async()=>{
  const env=setup({ingestCapabilities:adaptiveCapabilities});await settle();await env.rows()[0].click();
  const panel=await openReprocessing(env),mode=panel.querySelector('select');
  mode.value='discovery';await mode.dispatch('change');await settle();
  const context=env.get('source-reprocess-extraction-context');
  context.value='adaptive';await context.dispatch('change');
  assert.match(env.get('source-reprocess-extraction-hint').textContent,/按 UTF-8 字节估算/);
  const pending=panel.querySelector('button').click();await settle();
  assert.equal(env.requests[0].body.extraction_context,'adaptive');
  assert.equal(env.requests[0].body.extraction_window_tokens,undefined);
  env.requests[0].resolve({batch:{id:'b'},item:{id:'i'}});await pending;
  const old=setup();await settle();await old.rows()[0].click();
  const oldPanel=await openReprocessing(old),oldMode=oldPanel.querySelector('select');
  oldMode.value='discovery';await oldMode.dispatch('change');await settle();
  assert.equal(old.get('source-reprocess-extraction-context').disabled,true);
  assert.match(oldPanel.textContent,/当前服务版本.*只支持逐片抽取/);
});

test('saved source offers three explicit reprocessing modes and explains the OCR rebuild boundary',async()=>{
  const env=setup(),destinations=[];env.context.LibraryWorkspace.openBatch=options=>destinations.push(options);await settle();await env.rows()[0].click();
  assert.equal(env.get('source-meta').querySelector('.source-run-tools').hidden,true);
  const panel=await openReprocessing(env);
  const modes=panel.querySelector('select').querySelectorAll('option');
  assert.deepEqual(modes.map(option=>option.value),['documents','discovery','ontology']);
  assert.match(panel.textContent,/仅文档检索/);assert.match(panel.textContent,/开放发现/);assert.match(panel.textContent,/使用项目本体/);
  assert.match(panel.textContent,/OCR.*重新处理.*切片.*索引/);
  const control=panel.querySelector('select');control.value='discovery';await control.dispatch('change');
  assert.match(panel.querySelector('#source-reprocess-mode-note').textContent,/待核对/);
  control.value='documents';await control.dispatch('change');
  const start=panel.querySelector('button');const pending=start.click();await settle();
  const request=env.requests.at(-1);assert.match(request.url,/\/projects\/project-one\/documents\/one\/reprocess$/);
  assert.equal(request.body.extraction_mode,'documents');assert.ok(request.body.idempotency_key);
  request.resolve({batch:{id:'batch-new'},item:{id:'item-new',document_generation:1}});await pending;
  assert.match(panel.textContent,/已创建.*处理任务/);
  const view=panel.querySelectorAll('button').find(button=>button.textContent==='查看处理任务');await view.click();
  assert.deepEqual(destinations.map(({projectId,batchId,itemId})=>[projectId,batchId,itemId]),[['project-one','batch-new','item-new']]);
});

test('legacy sources explain reupload and viewers do not get a reprocessing write control',async()=>{
  const legacy=documentRow('legacy');delete legacy.metadata.source_document_version_id;
  const env=setup({documents:[legacy]});await settle();await env.rows()[0].click();
  const panel=await openReprocessing(env);
  assert.match(panel.textContent,/重新上传/);assert.equal(panel.querySelector('button'),null);
  const viewer=setup({writer:false});await settle();await viewer.rows()[0].click();
  assert.equal(viewer.get('source-meta').querySelector('.source-reprocess'),null);
});

test('reprocessing duplicate clicks share a request and late results cannot repaint another document',async()=>{
  const env=setup();await settle();await env.rows()[0].click();
  const panel=await openReprocessing(env);
  const start=panel.querySelector('button'),pending=start.click();await settle();await start.click();
  assert.equal(env.requests.length,1);
  await env.rows()[1].click();const current=env.get('source-meta').textContent;
  env.requests[0].resolve({batch:{id:'old-batch'},item:{id:'old-item',document_generation:1}});await pending;
  assert.equal(env.get('source-meta').textContent,current);
});

test('bulk reprocessing keeps explicit selections across pages and submits one batch',async()=>{
  const a=documentRow('one'),b=documentRow('two'),legacy=documentRow('legacy');
  delete legacy.metadata.source_document_version_id;
  const processing=documentRow('active','processing');
  const env=setup({sourceRead:url=>Promise.resolve(new URL(url,'http://test').searchParams.has('cursor')
    ? {documents:[b,processing],total:4} : {documents:[a,legacy],total:4,next_cursor:'next'})});
  const destinations=[];env.context.LibraryWorkspace.openBatch=options=>destinations.push(options);
  await settle();
  assert.equal(env.list.querySelector('input'),null);
  await env.get('source-batch-select').click();
  assert.equal(env.list.querySelectorAll('input')[1].disabled,true);
  const all=env.get('source-batch-all');all.checked=true;await all.dispatch('change');
  await env.get('source-page-next').click();
  const second=env.list.querySelectorAll('input');
  assert.equal(second[1].disabled,true);
  second[0].checked=true;await second[0].dispatch('change');
  assert.match(env.get('source-batch-count').textContent,/已选 2 份/);
  await env.get('source-batch-review').click();
  assert.equal(env.get('source-batch-confirm').open,true);
  const pending=env.get('source-batch-submit').click();await settle();
  assert.equal(env.requests.length,1);
  const request=env.requests[0];
  assert.match(request.url,/\/projects\/project-one\/documents\/reprocess$/);
  assert.equal(JSON.stringify(request.body.document_ids),'["one","two"]');
  assert.equal(request.body.extraction_mode,'discovery');
  request.resolve({batch:{id:'new-batch'},accepted_count:2,skipped:[]});await pending;
  assert.equal(destinations[0].batchId,'new-batch');
});

test('the processing mode filter is sent with the server-side directory scope',async()=>{
  const env=setup();await settle();
  const selector=env.get('source-processing-mode');selector.value='documents';await selector.dispatch('change');
  assert.match(JSON.stringify(env.sourceRequests.at(-1).body),/"field":"metadata\.extraction_mode","op":"eq","value":"documents"/);
});

test('a submission retry keeps its key and reports records that became unavailable',async()=>{
  const env=setup(),destinations=[];env.context.LibraryWorkspace.openBatch=options=>destinations.push(options);
  await settle();await env.get('source-batch-select').click();
  const all=env.get('source-batch-all');all.checked=true;await all.dispatch('change');
  await env.get('source-batch-review').click();
  const submit=env.get('source-batch-submit');
  const first=submit.click();await settle();
  const key=env.requests[0].body.idempotency_key;
  env.requests[0].reject(Error('连接超时'));await first;
  assert.match(env.get('source-batch-confirm').textContent,/连接超时/);
  const retry=submit.click();await settle();
  assert.equal(env.requests[1].body.idempotency_key,key);
  env.requests[1].resolve({batch:{id:'partially-accepted'},accepted_count:1,
    skipped:[{document_id:'two',code:'document_reprocessing_active',message:'已有处理任务'}]});
  await retry;
  assert.match(env.get('source-batch-confirm').textContent,/已提交 1 份，未提交 1 份/);
  assert.match(env.get('source-batch-confirm').textContent,/资料 two · 已有处理任务/);
  await submit.click();
  assert.equal(destinations[0].batchId,'partially-accepted');
});

test('latest reprocessing status remains visible beside the saved document',async()=>{
  const queued=documentRow('searchable'),failed=documentRow('retry');
  queued.processing_task={status:'pending',batch_id:'new-batch',batch_item_id:'queued',extraction_mode:'discovery'};
  failed.processing_task={status:'failed',batch_id:'failed-batch',batch_item_id:'failed',extraction_mode:'discovery',
    public_error:'当前项目未配置语言模型'};
  for(const doc of [queued,failed])doc.metadata.extraction_mode='documents';
  const env=setup({documents:[queued,failed]}),destinations=[];
  env.context.LibraryWorkspace.openBatch=options=>destinations.push(options);
  await settle();
  assert.match(env.rows()[0].querySelector('.source-state').textContent,/重处理排队中/);
  assert.match(env.rows()[0].textContent,/已入库 · 仅文档检索/);
  assert.match(env.rows()[1].querySelector('.source-state').textContent,/重处理失败/);
  await env.get('source-batch-select').click();
  const checkboxes=env.list.querySelectorAll('input');
  assert.equal(checkboxes[0].disabled,true);
  assert.equal(checkboxes[1].disabled,false);
  assert.match(env.get('source-batch-toolbar').textContent,/本页 1 份可选/);
  await env.list.querySelectorAll('.source-item-progress')[1].click();
  assert.equal(destinations[0].batchId,'failed-batch');
});

test('source list omits a repeated filename and shows it when it adds information',async()=>{
  const same=documentRow('same'),different=documentRow('different');
  same.metadata.title=same.metadata.source_file;
  const env=setup({documents:[same,different]});await settle();
  assert.equal(env.rows()[0].querySelector('.source-item__name').querySelector('small'),null);
  assert.equal(env.rows()[1].querySelector('.source-item__name').querySelector('small').textContent,'different.txt');
});
