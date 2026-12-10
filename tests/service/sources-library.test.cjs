const {test}=require('node:test');
const assert=require('node:assert/strict');
const {setup,documentRow,settle}=require('./fixtures/sources-ui.cjs');

test('source pagination replaces the visible rows and follows the saved cursor in both directions',async()=>{
  const firstPage=Array.from({length:20},(_,index)=>documentRow(String(index+1)));
  const last=documentRow('last','processing');
  Object.assign(last.metadata,{batch_id:'new-batch',batch_item_id:'item-last'});
  const opened=[];
  let fail=true;
  const env=setup({documents:[...firstPage,last],sourceRead:url=>{
    const cursor=new URL(url,'http://test').searchParams.get('cursor');
    if(cursor&&fail)return Promise.reject(Error('读取失败'));
    return Promise.resolve(cursor
      ?{documents:[last],total:21,counts:{all:21,ready:20,processing:1,failed:0}}
      :{documents:firstPage,total:21,next_cursor:'next'});
  }});
  env.context.LibraryWorkspace.openBatch=options=>opened.push(options);
  await settle();
  const next=env.get('source-page-next'),previous=env.get('source-page-prev'),status=env.get('source-page-status');
  assert.ok(next);
  assert.equal(previous.disabled,true);
  assert.equal(status.textContent,'第 1 / 2 页 · 每页 20 条');
  await next.click();
  assert.equal(env.rows().length,20);
  assert.equal(next.disabled,false);
  assert.match(env.document.querySelector('.source-summary').textContent,/读取失败/);
  fail=false;
  await next.click();
  assert.deepEqual(env.rows().map(row=>row.dataset.source),['last']);
  assert.equal(status.textContent,'第 2 / 2 页 · 每页 20 条 · 本页 1 条');
  assert.equal(next.disabled,true);
  assert.equal(previous.disabled,false);
  await env.list.querySelector('.source-item-progress').click();
  assert.equal(opened[0].batchId,'new-batch');
  assert.equal(opened[0].itemId,'item-last');
  const requests=env.sourceRequests.length;
  await previous.click();
  assert.equal(env.sourceRequests.length,requests,'returning within the same directory uses the page already read');
  assert.equal(env.rows().length,20);
  assert.equal(env.rows()[0].dataset.source,'1');
  assert.equal(previous.disabled,true);
});

test('the source pager shows its capacity for a single page or an empty result',async()=>{
  for(const [documents,label] of [
    [[documentRow('first')],'第 1 / 1 页 · 每页 20 条 · 本页 1 条'],
    [[], '共 0 页 · 每页 20 条'],
  ]){
    const env=setup({documents});
    await settle();
    assert.equal(env.document.querySelector('.source-pager').hidden,false);
    assert.equal(env.get('source-page-status').textContent,label);
    assert.equal(env.get('source-page-prev').disabled,true);
    assert.equal(env.get('source-page-next').disabled,true);
  }
});

test('the file type filter reloads the first page and combines with the current search and status',async()=>{
  const env=setup({sourceRead:url=>{
    const query=new URL(url,'http://test').searchParams;
    return Promise.resolve(query.get('file_type')==='pdf'
      ?{documents:[documentRow('pdf','failed')],total:1,counts:{all:1,ready:0,processing:0,failed:1}}
      :{documents:[documentRow('first','failed')],total:21,next_cursor:query.has('cursor')?null:'next'});
  }});
  await settle();
  env.get('source-search-input').value='退款';
  await env.get('source-search-form').dispatch('submit');
  await env.filter('failed').click();
  await env.get('source-page-next').click();
  assert.equal(new URL(env.sourceRequests.at(-1).url,'http://test').searchParams.get('cursor'),'next');

  const types=env.get('source-file-type');
  assert.equal(types.value,'');
  types.value='pdf';
  await types.dispatch('change');
  const query=new URL(env.sourceRequests.at(-1).url,'http://test').searchParams;
  assert.equal(query.get('file_type'),'pdf');
  assert.equal(query.get('query'),'退款');
  assert.equal(query.get('state'),'failed');
  assert.equal(query.has('cursor'),false);
  assert.deepEqual(env.rows().map(row=>row.dataset.source),['pdf']);
  assert.match(env.get('source-page-status').textContent,/第 1 \/ 1 页/);

  types.value='';
  await types.dispatch('change');
  assert.equal(new URL(env.sourceRequests.at(-1).url,'http://test').searchParams.has('file_type'),false);
  assert.deepEqual(env.rows().map(row=>row.dataset.source),['first']);
});

test('the source pager omits the total when the results are incomplete',async()=>{
  const env=setup({sourceRead:()=>Promise.resolve({documents:[documentRow('first')],total:1,complete:false})});
  await settle();
  assert.equal(env.get('source-page-status').textContent,'第 1 页 · 每页 20 条 · 本页 1 条');
});

test('the directory prefetches one page and shares the pending read with Next',async()=>{
  const nextRequest=new Promise(resolve=>{globalThis.setTimeout(resolve,1000);});
  let requestNext,finishNext;
  const started=new Promise(resolve=>{requestNext=resolve;});
  const env=setup({sourceRead:url=>{
    const cursor=new URL(url,'http://test').searchParams.get('cursor');
    if(cursor){
      requestNext();
      return new Promise(resolve=>{finishNext=resolve;});
    }
    return Promise.resolve({documents:[documentRow('first')],total:21,next_cursor:'next'});
  }});
  await settle();
  const prefetched=await Promise.race([started.then(()=>true),nextRequest.then(()=>false)]);
  assert.equal(prefetched,true,'the next page starts loading before the user clicks');
  const click=env.get('source-page-next').click();
  assert.equal(env.sourceRequests.length,2);
  finishNext({documents:[documentRow('second')],total:21});
  await click;
  assert.equal(env.rows()[0].dataset.source,'second');
});

test('a processing document can reopen the progress for its own batch file from the library',async()=>{
  const doc=documentRow('one','processing'),opened=[];
  Object.assign(doc.metadata,{batch_id:'batch-one',batch_item_id:'item-one',active_stage:'ocr'});
  const env=setup({documents:[doc],writer:false});
  env.context.LibraryWorkspace.openBatch=options=>opened.push(options);
  await settle();
  const progress=env.list.querySelector('.source-item-progress');
  assert.ok(progress,'the directory exposes a durable progress action');
  await progress.click();await progress.click();
  assert.deepEqual(opened.map(({projectId,batchId,itemId})=>[projectId,batchId,itemId]),[
    ['project-one','batch-one','item-one'],['project-one','batch-one','item-one']
  ]);
  assert.equal(env.drawers[0].dialog.open,false);
});

test('queued reprocessing opens the current batch even when the saved document still has the old batch',async()=>{
  const doc=documentRow('one'),opened=[];
  doc.metadata.batch_id='previous';
  doc.processing_task={batch_id:'current',batch_item_id:'queued',status:'pending'};
  const env=setup({documents:[doc]});env.context.LibraryWorkspace.openBatch=options=>opened.push(options);
  await settle();await env.list.querySelector('.source-item-progress').click();
  assert.match(env.rows()[0].textContent,/重处理排队中/);
  assert.equal(opened[0].batchId,'current');assert.equal(opened[0].itemId,'queued');
});

test('older documents reopen their exact durable job from the library',async()=>{
  const doc=documentRow('one','processing'),opened=[];
  Object.assign(doc.metadata,{durable_task_id:'older-job',extraction_mode:'documents'});
  const env=setup({documents:[doc]});env.context.IngestResults={watch:(...args)=>opened.push(args)};
  await settle();await env.list.querySelector('.source-item-progress').click();
  const [[job,title,options]]=opened;
  assert.equal(job,'older-job');assert.equal(title,'资料 one');assert.equal(options.focus,true);
  assert.equal(options.mode,'documents');assert.equal(options.projectId,'project-one');
});
test('a versioned document defaults to rich fixed content with an explicit saved-text toggle and download',async()=>{
  const env=setup({rendered:async()=>({ok:true,text:async()=>'<h2 data-block-id="heading">排版正文</h2><p>图片前</p><table><tbody><tr><td>金额</td></tr></tbody></table><p>图片后</p>'})});
  await settle();await env.rows()[0].click();
  assert.equal(env.body.querySelector('h2')?.dataset.blockId,'heading');assert.ok(env.body.querySelector('table'));
  assert.ok(env.body.classList.contains('source-rich-content'));
  assert.match(env.fetches[0].url,/project-one\/source-documents\/version-one\/rendered$/);
  assert.equal(env.fetches.length,1,'library rendering needs no extra version metadata or chunk read');
  const controls=env.get('source-meta').querySelector('.source-reading-controls');
  const plain=controls.querySelectorAll('button').find(button=>button.textContent==='纯文本');await plain.click();
  assert.equal(env.body.textContent,'原文 one');assert.equal(env.body.classList.contains('source-rich-content'),false);
  const rich=controls.querySelectorAll('button').find(button=>button.textContent==='图文');await rich.click();assert.ok(env.body.querySelector('h2'));
  assert.match(env.get('source-meta').querySelector('.source-reading-actions').querySelector('a').href,/version-one\/source$/);
});

test('the library shows the configured platform on the document row and in its details',async()=>{
  const doc=documentRow('one');
  doc.metadata.applicability={platforms:{mode:'specific',values:['美团','京东']}};
  const env=setup({documents:[doc]});
  await settle();
  assert.match(env.rows()[0].textContent,/适用平台 美团、京东/);
  await env.rows()[0].click();
  assert.match(env.get('source-meta').querySelector('.source-platform').textContent,/适用平台\s*美团、京东/);
});

test('the library gives original upload types distinct icons and labels',async()=>{
  const samples=[
    ['rules.ZIP','markdown','zip'],['rules.md','markdown','markdown'],
    ['rules.pdf','pdf','pdf'],['rules.docx','docx','word'],
    ['rules.txt','text','text'],['rules.htm','html','html'],
    ['picture.webp',undefined,'image'],['recording.mp4','mp4','video'],
    ['picture.jpg','jpeg','image'],['recording.webm','webm','video'],
    ['rules.zip','zip-md','zip'],[undefined,undefined,'doc'],
  ];
  const documents=samples.map(([source_file,source_format],index)=>{
    const doc=documentRow('type-'+index);
    Object.assign(doc.metadata,{source_file,source_format});
    return doc;
  });
  const env=setup({documents});
  await settle();
  const rows=env.rows(),paths=new Map();
  rows.forEach((row,index)=>{
    const [, ,type]=samples[index];
    const icon=row.querySelector('.source-item__icon');
    assert.ok(icon.classList.contains('source-item__icon--'+type),samples[index].join(' '));
    assert.equal(icon.getAttribute('aria-hidden'),'true');
    const path=icon.querySelector('path').getAttribute('d');
    if(paths.has(type))assert.equal(path,paths.get(type));
    paths.set(type,path);
  });
  assert.equal(new Set(paths.values()).size,paths.size);
  assert.match(rows[0].querySelector('.source-item__sub').textContent,/\bZIP\b/);
  assert.doesNotMatch(rows[0].querySelector('.source-item__sub').textContent,/Markdown/);
  assert.match(rows[1].querySelector('.source-item__sub').textContent,/Markdown/);
  assert.match(rows[6].textContent,/WEBP/);
  assert.match(rows[10].querySelector('.source-item__sub').textContent,/\bZIP\b/);
});

test('legacy ZIP uploads identify the archive and its Markdown body',async()=>{
  const doc=documentRow('legacy-zip');
  Object.assign(doc.metadata,{source_file:'行业规则.md',source_format:'md',original_zip_name:'原始资料.ZIP',package_single_document:true});
  const env=setup({documents:[doc]});
  await settle();
  const row=env.rows()[0];
  assert.ok(row.querySelector('.source-item__icon--zip'));
  assert.match(row.querySelector('.source-item__sub').textContent,/\bZIP\b/);
  assert.doesNotMatch(row.querySelector('.source-item__sub').textContent,/Markdown/);
  assert.equal(row.querySelector('small').textContent,'原始资料.ZIP');
  await row.click();
  const details=env.get('source-meta');
  assert.equal(details.querySelector('.source-format').textContent,'ZIP');
  assert.match(details.textContent,/原始压缩包 · 原始资料\.ZIP/);
  assert.match(details.textContent,/正文文件 · 行业规则\.md/);
});

test('document details group missing image paths in one collapsed notice',async()=>{
  const doc=documentRow('one');
  doc.metadata.warnings=['a.png','b.png','a.png'].map(path=>({code:'source_asset_missing',severity:'warning',path}));
  const env=setup({documents:[doc]});
  await settle();await env.rows()[0].click();
  const notice=env.get('source-meta').querySelector('.source-asset-warning');
  assert.equal(notice?.tagName,'DETAILS');
  assert.equal(notice.open,false);
  assert.equal(notice.querySelector('summary').textContent,'已跳过 2 张缺失图片');
  assert.deepEqual(notice.querySelectorAll('li').map(item=>item.textContent),['a.png','b.png']);
  assert.equal(env.body.textContent,'原文 one');
});

test('missing fixed rendering clearly falls back to saved text and legacy documents avoid the rich endpoint',async()=>{
  for(const response of [{ok:false,status:404},{ok:true,text:async()=>'   '}]){
    const env=setup({rendered:async()=>response});await settle();await env.rows()[0].click();
    assert.equal(env.body.textContent,'原文 one');assert.match(env.get('source-meta').textContent,/图文原文暂不可用.*已保存正文/);
  }
  const old=documentRow('legacy');delete old.metadata.source_document_version_id;
  const legacy=setup({documents:[old]});await settle();await legacy.rows()[0].click();assert.equal(legacy.body.textContent,'原文 legacy');assert.equal(legacy.fetches.length,0);
});

test('legacy saved text is explained even when original filename metadata is present',async()=>{
  const doc=documentRow('legacy');delete doc.metadata.source_document_version_id;
  const env=setup({documents:[doc]});await settle();await env.rows()[0].click();
  assert.equal(env.body.textContent,'原文 legacy');assert.match(env.get('source-meta').textContent,/旧资料仅保留已保存正文，未关联固定来源版本/);
  assert.match(env.get('source-meta').querySelector('.source-meta__file').textContent,/legacy.txt/);
  assert.equal(env.fetches.length,0);
});

test('scope correction confirms the save and keeps directory rows while refreshing',async()=>{
  const doc={...documentRow('one'),version:1,scope_correction_available:true};
  let correction,finishDirectory,busy=false;
  const list=documents=>({documents,total:documents.length});
  const env=setup({documents:[doc],sourceRead:()=>busy?
    new Promise(resolve=>{finishDirectory=resolve;}):Promise.resolve(list([doc]))});
  const notices=[];
  env.context.status=message=>notices.push(message);
  env.context.WorkspaceContext.invalidateLookups=()=>{};
  env.context.SourceScopeCorrection={mount:(host,editor)=>{correction=editor;}};
  await settle();
  await env.rows()[0].click();
  busy=true;
  correction.onSaved();
  assert.deepEqual(notices,['资料范围已更正。']);
  assert.equal(env.drawers[0].dialog.open,false);
  assert.equal(env.rows()[0].dataset.source,'one');
  assert.match(env.document.querySelector('.source-summary').textContent,/已更正.*刷新目录/);
  finishDirectory(list([documentRow('replacement')]));
  await settle();
  assert.equal(env.rows()[0].dataset.source,'replacement');
});

test('opening a document marks its row selected while the original is loading',async()=>{
  let finish;
  const env=setup({rendered:()=>new Promise(resolve=>{finish=resolve;})});
  await settle();
  const [row]=env.rows();
  const loading=row.click();
  await settle();
  assert.equal(row.getAttribute('aria-current'),'true');
  env.drawers[0].close();
  assert.equal(row.getAttribute('aria-current'),'false');
  finish({ok:true,text:async()=>'<p>原文</p>'});
  await loading;
  assert.equal(row.getAttribute('aria-current'),'false');
});

test('closing, switching tabs and changing project abort rich reads and late responses never repaint',async()=>{
  for(const action of ['close','tab','project']){
    let finish;const env=setup({rendered:async()=>new Promise(resolve=>{finish=resolve;})});await settle();const open=env.rows()[0].click();await settle();
    assert.equal(env.fetches.length,1);const signal=env.fetches[0].signal;
    if(action==='close')env.drawers[0].close();
    if(action==='tab'){const load=env.tab('修订记录').click();env.requests.at(-1).resolve({versions:[]});await load;}
    if(action==='project'){env.context.current='other';await env.project.dispatch('change');await settle();}
    assert.equal(signal.aborted,true,action);const expected=env.body.textContent;
    finish({ok:true,text:async()=>'<p>过期资料</p>'});await open;assert.equal(env.body.textContent,expected,action);
  }
});
test('library loads a list without selecting a document and moves original details to one drawer',async()=>{
  const env=setup();await settle();
  assert.equal(env.rows().length,2);
  assert.equal(env.title.textContent,'','initial load must not open the first document');
  assert.equal(env.body.textContent,'');
  assert.equal(env.drawers.length,1);
  assert.equal(env.drawers[0].dialog.open,false);
  assert.equal(env.drawers[0].options.content,env.article,'preserve the existing article and handlers');
  assert.equal(env.drawers[0].options.title,env.title,'preserve source-title identity');
  assert.ok(!env.article.parentNode.parentNode?.classList.contains('source-layout'));
  assert.ok(env.rows().every(row=>row.getAttribute('aria-current')!=='true'));
});

test('missing file metadata is explained without presenting a record ID as a filename',async()=>{
  const id='66c306e60c224984866f0448ae5f6154',env=setup({documents:[{id,text:'已保存的正文',metadata:{title:'业务规则',status:'ready'}}]});
  await settle();await env.rows()[0].click();
  const head=env.document.querySelector('.source-meta__head');
  assert.doesNotMatch(head.textContent,/未知类型|未知大小|未知解析器/);
  assert.doesNotMatch(head.textContent,new RegExp(id));
  assert.equal(env.title.textContent,'业务规则');
  assert.match(env.get('source-meta').textContent,/未记录原始文件信息/);
});

test('processing records summarize execution and keep the exact raw payload lazy',async()=>{
  const env=setup();await settle();await env.rows()[0].click();
  const pending=env.tab('处理记录').click();
  const run={id:'run-2',attempt:2,status:'failed',active_stage:'extraction',created_at:'2026-10-22T03:00:00Z',
    counts:{chunks_total:10,chunks_failed:2,records_accepted:8,assertions_pending:3},
    readiness:{document_ready:true,keyword_ready:true,semantic_ready:false,graph_ready:false},
    failure:{code:'timeout',message:'服务连接超时',retryable:true},debug:{large:'RAW_PROCESSING_SENTINEL'.repeat(1000)}};
  env.requests.at(-1).resolve({runs:[run]});await pending;
  assert.match(env.body.textContent,/处理记录|执行记录/);assert.match(env.body.textContent,/服务连接超时/);
  assert.doesNotMatch(env.body.textContent,/切片总数|当次写入记录/);assert.match(env.body.textContent,/知识抽取/);
  assert.doesNotMatch(env.body.textContent,/RAW_PROCESSING_SENTINEL/);
  const raw=env.body.querySelector('.source-raw-data');assert.equal(raw.open,false);
  raw.open=true;await raw.dispatch('toggle');
  assert.deepEqual(JSON.parse(raw.querySelector('pre').textContent),run);
});

test('processing record candidate action keeps its exact ingest run and document context',async()=>{
  const env=setup(),opened=[];env.context.OntologyIntake={open:async args=>opened.push(args)};
  await settle();await env.rows()[0].click();const reading=env.tab('处理记录').click();
  env.requests.at(-1).resolve({runs:[{id:'specific-run',status:'completed',counts:{assertions_pending:0},readiness:{candidate_ready:true,graph_ready:false}}]});await reading;
  const action=env.body.querySelectorAll('button').find(button=>button.textContent==='核对本次处理的候选');
  assert.ok(action);await action.click();assert.equal(opened[0].runId,'specific-run');assert.equal(opened[0].documentId,'one');
});

test('formal pending source facts open the project review queue with its visible scope',async()=>{
  const env=setup(),opened=[],intake=[];
  env.context.KnowledgeNavigation={open:async(...args)=>opened.push(args)};
  env.context.OntologyIntake={open:async args=>intake.push(args)};
  await settle();await env.rows()[0].click();const reading=env.tab('处理记录').click();
  env.requests.at(-1).resolve({runs:[{id:'formal-run',status:'completed',counts:{assertions_pending:3},readiness:{candidate_ready:true,graph_ready:true}}]});await reading;
  const action=env.body.querySelectorAll('button').find(button=>button.textContent==='查看项目待审核事实');
  assert.ok(action);assert.match(env.body.textContent,/显示当前项目全部待审核事实，不按本次处理筛选/);
  const reads=env.requests.length;await action.click();
  assert.equal(opened[0][0],'reviews');assert.equal(opened[0][1].projectId,'project-one');
  assert.equal(intake.length,0);assert.equal(env.requests.length,reads,'navigation performs no write');
});

test('source processing shows the latest status and exposes only its successful results',async()=>{
  const doc=documentRow('one');doc.metadata={...doc.metadata,extraction_mode:'discovery',run_id:'current-run'};
  const env=setup({documents:[doc]});await settle();await env.rows()[0].click();const reading=env.tab('处理记录').click();
  env.requests.at(-1).resolve({runs:[
    {id:'failed-run',status:'failed',failure:{message:'旧的处理失败'}},
    {id:'formal-old-run',status:'completed',counts:{assertions_pending:2},readiness:{candidate_ready:true}},
    {id:'current-run',status:'completed',readiness:{candidate_ready:true}},
  ]});await reading;
  const cards=env.body.querySelectorAll('.source-processing-run');
  assert.deepEqual(cards.map(card=>card.dataset.runId),['current-run']);
  assert.equal(cards[0].querySelector('button').textContent,'核对本次处理的候选');
  assert.doesNotMatch(env.body.textContent,/旧的处理失败/);
});

test('source processing shows a current pre-extraction task over an older success',async()=>{
  const doc=documentRow('one');
  doc.processing_task={status:'running',stage:'ocr',batch_id:'new-batch',batch_item_id:'new-item'};
  const env=setup({documents:[doc]});await settle();await env.rows()[0].click();
  const reading=env.tab('处理记录').click();
  env.requests.at(-1).resolve({runs:[{id:'old-run',status:'completed',counts:{records_accepted:8}}]});
  await reading;
  assert.match(env.body.textContent,/处理中.*图片文字识别/);
  assert.doesNotMatch(env.body.textContent,/当次写入记录/);
  const failed=env.tab('处理记录').click();
  env.requests.at(-1).resolve({
    runs:[{id:'old-run',status:'completed',created_at:'2026-11-23T01:00:00Z'}],
    processing_task:{status:'failed',stage:'ocr',updated_at:'2026-11-23T02:00:00Z',public_error:'图片处理失败'},
  });
  await failed;
  assert.match(env.body.textContent,/处理失败.*图片处理失败/);
});

test('captured source review actions reject a changed project or read-only role',async()=>{
  for(const change of ['project','role']){
    const env=setup(),opened=[];env.context.KnowledgeNavigation={open:async(...args)=>opened.push(args)};
    await settle();await env.rows()[0].click();const reading=env.tab('处理记录').click();
    env.requests.at(-1).resolve({runs:[{id:'formal-run',status:'completed',counts:{assertions_pending:1}}]});await reading;
    const button=env.body.querySelectorAll('button').find(node=>node.textContent==='查看项目待审核事实');assert.ok(button);
    if(change==='project')env.context.current='other';else env.setWriter(false);
    await button.click();assert.equal(opened.length,0);
  }
});

test('later confirmed source facts do not leave a discovery run looking like the current graph is unavailable',async()=>{
  const env=setup({acceptedAssertions:[
    {document_id:'one',kind:'entity',status:'accepted',canonical_record_id:'entity-one'},
    {document_id:'one',kind:'entity',status:'accepted',canonical_record_id:'entity-one'},
    {document_id:'one',kind:'relation',status:'accepted',canonical_record_id:'relation-one'},
    {document_id:'one',kind:'attribute',status:'pending',canonical_record_id:'pending'},
    {document_id:'one',kind:'entity',status:'accepted',canonical_record_id:null},
    {document_id:'two',kind:'entity',status:'accepted',canonical_record_id:'other-document'},
  ]});
  await settle();await env.rows()[0].click();const reading=env.tab('处理记录').click();
  const run={id:'discovery-run',status:'completed',counts:{records_accepted:1,assertions_pending:0},
    readiness:{document_ready:true,candidate_ready:true,graph_ready:false}};
  env.requests.at(-1).resolve({runs:[run]});await reading;
  assert.match(env.body.textContent,/已确认入图事实：2 条/);
  assert.match(env.body.querySelector('.source-detail-intro').textContent,/当次|各次/);
  assert.match(env.body.querySelector('.source-processing-run').textContent,/当次入图：未直接入图/);
  assert.doesNotMatch(env.body.textContent,/正式图谱：尚未就绪/);
  assert.equal(run.readiness.graph_ready,false,'later confirmation must not rewrite the historical run');
  const raw=env.body.querySelector('.source-raw-data');raw.open=true;await raw.dispatch('toggle');
  assert.deepEqual(JSON.parse(raw.querySelector('pre').textContent),run);
});

test('an ontology publication alone cannot stand in for confirmed facts from this source',async()=>{
  const env=setup();await settle();await env.rows()[0].click();const reading=env.tab('处理记录').click();
  env.requests.at(-1).resolve({runs:[{id:'discovery-run',status:'completed',readiness:{graph_ready:false}}]});await reading;
  assert.match(env.body.querySelector('.source-graph-status').textContent,/尚无已确认入图事实/);
  assert.match(env.body.textContent,/本体版本发布.*事实入图/);
});

test('failed current fact reads leave historical processing results visible without reporting an empty graph',async()=>{
  const env=setup({acceptedReadError:Error('offline')});await settle();await env.rows()[0].click();
  const reading=env.tab('处理记录').click();env.requests.at(-1).resolve({runs:[{id:'history-run',status:'completed'}]});await reading;
  assert.equal(env.body.querySelector('.source-processing-run').dataset.runId,'history-run');
  assert.match(env.body.querySelector('.source-graph-status').textContent,/暂未核验/);
  assert.doesNotMatch(env.body.textContent,/尚无已确认入图事实/);
});

test('late fact confirmation cannot replace a newer tab and is reread on the next visit',async()=>{
  const env=setup(),original=env.context.api,confirmations=[];
  env.context.api=(url,...args)=>url.includes('status=accepted')?new Promise(resolve=>confirmations.push({url,resolve})):original(url,...args);
  await settle();await env.rows()[0].click();const first=env.tab('处理记录').click();
  env.requests.at(-1).resolve({runs:[{id:'run',status:'completed'}]});await settle();
  assert.match(confirmations[0].url,/document_id=one&status=accepted/);
  await env.tab('原文').click();confirmations[0].resolve({assertions:[]});await first;
  assert.equal(env.body.textContent,'原文 one');
  const second=env.tab('处理记录').click();env.requests.at(-1).resolve({runs:[]});
  confirmations[1].resolve({assertions:[{document_id:'one',kind:'entity',status:'accepted',canonical_record_id:'later-fact'}]});await second;
  assert.match(env.body.querySelector('.source-graph-status').textContent,/已确认入图事实：1 条/);
  assert.match(env.body.textContent,/暂无独立处理记录/);
});

test('record history shows saved content revisions without processing status updates',async()=>{
  const env=setup();await settle();await env.rows()[0].click();
  const fullText='FULL_TEXT_SENTINEL'.repeat(1000),pending=env.tab('修订记录').click();
  const versions=[
    {id:'one',version:1,version_id:'v1',recorded_at:'2026-10-22T03:00:00Z',text:fullText,metadata:{title:'业务规则',status:'processing'}},
    {id:'one',version:2,version_id:'v2',recorded_at:'2026-10-22T03:01:00Z',text:fullText,metadata:{title:'业务规则',status:'ready'}},
    {id:'one',version:3,version_id:'v3',recorded_at:'2026-10-22T03:02:00Z',text:fullText+'新规则',metadata:{title:'业务规则',status:'ready'}},
    {id:'one',version:4,version_id:'v4',recorded_at:'2026-10-22T03:03:00Z',text:fullText+'新规则',metadata:{title:'业务规则',status:'failed'}},
    {id:'one',version:5,version_id:'v5',recorded_at:'2026-10-22T03:04:00Z',text:fullText+'新规则',metadata:{title:'业务规则',status:'ready',run_id:'retry',extracted_at:'2026-10-22T03:04:00Z'}}];
  env.requests.at(-1).resolve({versions});await pending;
  const revisions=env.body.querySelectorAll('.source-revision');
  assert.equal(revisions.length,2);assert.equal(revisions[0].dataset.versionId,'v3');
  assert.match(revisions[0].textContent,/正文.*变化|正文.*更新/);
  assert.match(revisions[1].textContent,/首次保存/);assert.doesNotMatch(env.body.textContent,/FULL_TEXT_SENTINEL/);
  const raw=revisions[0].querySelector('.source-raw-data');raw.open=true;await raw.dispatch('toggle');
  assert.deepEqual(JSON.parse(raw.querySelector('pre').textContent),versions[2]);
});

test('the source drawer shows identical accepted evidence once across overlapping chunks',async()=>{
  const env=setup();await settle();await env.rows()[0].click();
  const reading=env.tab('抽取结果').click();
  const anchor={kind:'entity',status:'accepted',document_id:'one',document_version_id:'original',canonical_record_id:'entity',
    start_char:14,end_char:19,quote:'同一处证据'};
  env.requests.at(-1).resolve({assertions:[
    {...anchor,id:'a',chunk_id:'0',payload:{id:'a',text:'同一实体',confidence:0.8,created_at:'earlier',metadata:{chunk_id:'0'}}},
    {...anchor,id:'b',chunk_id:'1',payload:{id:'b',text:'同一实体',confidence:0.9,created_at:'later',metadata:{chunk_id:'1'}}},
    {...anchor,id:'c',chunk_id:'1',start_char:30,end_char:35,payload:{text:'同一实体'}},
    {...anchor,id:'pending',status:'pending',chunk_id:'0',payload:{text:'同一实体'}},
  ]});
  await reading;
  const rows=env.body.querySelectorAll('.source-record-row');
  assert.equal(rows.length,3);
  assert.match(rows[2].textContent,/待核对/);
});

test('only explicit row selection opens details; closing, refreshing and filtering never reopen them',async()=>{
  const env=setup();await settle();let row=env.rows()[1];await row.click();
  const drawer=env.drawers[0];assert.equal(drawer.dialog.open,true);assert.equal(env.title.textContent,'资料 two');assert.equal(env.body.textContent,'原文 two');
  assert.deepEqual(env.document.querySelector('.source-detail-tabs').querySelectorAll('button').map(button=>button.textContent),['原文','抽取结果','处理记录','修订记录']);
  drawer.close();assert.equal(env.document.activeElement,row);
  await env.refresh.click();assert.equal(drawer.dialog.open,false);assert.equal(env.title.textContent,'');
  row=env.rows()[0];await row.click();await env.filter('processing').click();
  assert.equal(drawer.dialog.open,false);assert.equal(env.rows().length,0);assert.equal(env.body.textContent,'');
  assert.match(env.document.querySelector('.source-empty').textContent,/当前筛选无结果/);
  await env.filter('all').click();assert.equal(env.rows().length,2);assert.equal(drawer.dialog.open,false);
});

test('detail responses respect the latest document, tab and request even when reads finish out of order',async()=>{
  const env=setup();await settle();await env.rows()[0].click();
  const assertions=env.tab('抽取结果').click(),old=env.requests.at(-1),runs=env.tab('处理记录').click(),latest=env.requests.at(-1);
  latest.resolve({runs:[{id:'latest-run'}]});await runs;old.resolve({assertions:[{kind:'old-assertion',payload:{text:'obsolete'}}]});await assertions;
  assert.equal(env.body.querySelector('.source-processing-run').dataset.runId,'latest-run');assert.doesNotMatch(env.body.textContent,/obsolete/);
  const history=env.tab('修订记录').click(),pending=env.requests.at(-1);await env.tab('原文').click();pending.resolve({versions:[{id:'obsolete-history'}]});await history;
  assert.equal(env.body.textContent,'原文 one');
  const first=env.tab('处理记录').click(),firstRequest=env.requests.at(-1),second=env.tab('处理记录').click(),secondRequest=env.requests.at(-1);
  secondRequest.resolve({runs:[{id:'newest'}]});await second;firstRequest.resolve({runs:[{id:'older'}]});await first;assert.equal(env.body.querySelector('.source-processing-run').dataset.runId,'newest');
  const oldDocument=env.tab('修订记录').click(),oldDocumentRequest=env.requests.at(-1);await env.rows()[1].click();oldDocumentRequest.resolve({versions:[{id:'wrong-document'}]});await oldDocument;
  assert.equal(env.body.textContent,'原文 two');
});

test('closing details invalidates successes and failures, including after reopening the same document',async()=>{
  for(const reject of [false,true]){
    const env=setup();await settle();await env.rows()[0].click();const pending=env.tab('处理记录').click(),request=env.requests.at(-1);
    env.drawers[0].close();await env.rows()[0].click();const expected=env.body.textContent;
    if(reject)request.reject(Error('obsolete-error'));else request.resolve({runs:[{id:'obsolete-success'}]});await pending;
    assert.equal(env.body.textContent,expected);
  }
});

test('switching to original text suppresses a stale tab failure while current failures remain readable',async()=>{
  const env=setup();await settle();await env.rows()[0].click();
  const old=env.tab('处理记录').click(),oldRequest=env.requests.at(-1);await env.tab('原文').click();oldRequest.reject(Error('obsolete-failure'));await old;
  assert.equal(env.body.textContent,'原文 one');
  const current=env.tab('处理记录').click();env.requests.at(-1).reject(Error('current-failure'));await current;
  assert.equal(env.body.textContent,'读取失败：current-failure');
});

test('project and scope changes close the drawer and discard pending detail responses',async()=>{
  for(const change of ['project','scope']){
    const env=setup();await settle();await env.rows()[0].click();const pending=env.tab('抽取结果').click(),request=env.requests.at(-1);
    if(change==='scope')await env.changeScope();else {env.context.current='project-two';await env.project.dispatch('change');await settle();}
    assert.equal(env.drawers[0].dialog.open,false,change);const expected=env.body.textContent;request.reject(Error('stale-'+change));await pending;
    assert.equal(env.body.textContent,expected,change);assert.doesNotMatch(env.body.textContent,/stale-/);
  }
});

test('empty reload resets every status count and clears previous detail content',async()=>{
  const env=setup();await settle();await env.rows()[0].click();env.setDocuments([]);await env.refresh.click();
  for(const name of ['ready','processing','failed','all'])assert.equal(String(env.get(name+'-count').textContent),'0',name);
  assert.equal(env.drawers[0].dialog.open,false);assert.equal(env.body.textContent,'');assert.equal(env.rows().length,0);
});

test('viewer can read all tabs without upload or modeling write entry points',async()=>{
  const env=setup({writer:false});await settle();assert.equal(env.upload.classList.contains('admin-only'),true);await env.upload.click();assert.equal(env.navigation.length,0);
  await env.rows()[0].click();assert.equal(env.tab('完善本体结构'),undefined);
  const pending=env.tab('修订记录').click();env.requests.at(-1).resolve({versions:[{id:'revision'}]});await pending;assert.equal(env.body.querySelector('.source-revision').dataset.versionId,'revision');
});

test('structure intake receives the exact source and closes its old drawer first',async()=>{
  const env=setup(),opened=[];env.context.OntologyIntake={open:async args=>opened.push({args,drawerOpen:env.drawers[0].dialog.open})};
  await settle();await env.rows()[0].click();
  const getAction=async()=>{
    const loading=env.tab('抽取结果').click();
    env.requests.at(-1).resolve({assertions:[{kind:'entity',status:'pending',payload:{name:'候选'}}]});await loading;
    return env.body.querySelectorAll('button').find(button=>button.textContent==='完善本体结构');
  };
  const action=await getAction();assert.ok(action);
  await action.click();assert.equal(opened.length,1);assert.equal(opened[0].drawerOpen,false);
  assert.equal(opened[0].args.projectId,'project-one');assert.equal(opened[0].args.documentId,'one');
  assert.equal(env.navigation.at(-1),'ontology-model');
  await env.rows()[0].click();const old=await getAction();
  env.context.current='project-two';await env.project.dispatch('change');await settle();
  await old.click();assert.equal(opened.length,1,'an old source button cannot open intake in another project');
});

test('an admin role arriving after script startup can use the CSS-controlled upload entry',async()=>{
  const env=setup({writer:false});await settle();
  assert.equal(env.upload.classList.contains('admin-only'),true);
  env.setWriter(true);env.document.body.classList.add('is-admin');
  assert.equal(env.upload.hidden,false,'startup auth must not leave an inline hidden attribute after the admin role arrives');
  await env.upload.click();assert.equal(env.navigation.at(-1),'upload');
});

test('inline parsing keeps the source drawer open and formal record links still close it',async()=>{
  const env=setup(),parsing=[];
  env.context.SourceReader.renderParsed=async args=>{parsing.push(args);args.host.textContent='解析片段';};
  await settle();await env.rows()[0].click();
  const parse=env.get('source-meta').querySelector('.source-reading-controls').querySelectorAll('button').find(button=>button.textContent==='解析');
  assert.ok(parse,'parsing belongs beside the other reading modes');await parse.click();
  assert.equal(env.drawers[0].dialog.open,true);assert.equal(env.body.textContent,'解析片段');assert.equal(env.external.length,0);
  assert.equal(parsing[0].projectId,'project-one');assert.equal(parsing[0].versionId,'version-one');
  const pending=env.tab('抽取结果').click();env.requests.at(-1).resolve({assertions:[{kind:'entity',status:'accepted',payload:{name:'员工'},canonical_record_id:'record-one'}]});await pending;
  const open=env.body.querySelectorAll('button').find(button=>button.textContent==='查看正式知识');await open.click();
  assert.equal(env.external[0].drawerOpen,false);assert.equal(env.external[0].args.id,'record-one');assert.equal(env.external[0].args.projectId,'project-one');assert.equal(env.navigation.at(-1),'records');
});

test('an explicit source deep link opens its row even when the current status filter hides it',async()=>{
  const env=setup();await settle();await env.filter('failed').click();await env.context.selectSource('one');
  assert.equal(env.drawers[0].dialog.open,true);assert.equal(env.title.textContent,'资料 one');assert.equal(env.filter('all').classList.contains('active'),true);
  await assert.rejects(env.context.selectSource('missing'),/当前范围没有这条原文/);assert.equal(env.drawers[0].dialog.open,false);
});

test('a pending citation cannot open another project after a newer list has loaded',async()=>{
  const env=setup();await settle();const reads=[];
  env.context.api=url=>new Promise(resolve=>reads.push({url,resolve}));
  const oldRefresh=env.refresh.click();
  const citation=assert.rejects(env.context.selectSource('one'),/资料范围已更新/);
  env.context.current='project-two';await env.project.dispatch('change');
  reads[1].resolve({documents:[documentRow('new-project')]});await settle();reads[0].resolve({documents:[documentRow('one')]});await Promise.all([citation,oldRefresh]);
  assert.equal(env.drawers[0].dialog.open,false);assert.equal(env.rows().length,1);assert.match(env.rows()[0].textContent,/new-project/);
});

test('a failed refresh leaves a retry state with no previous detail or status counts',async()=>{
  const env=setup();await settle();await env.rows()[0].click();env.context.api=async()=>{throw Error('offline');};await env.refresh.click();
  assert.equal(env.drawers[0].dialog.open,false);assert.equal(env.body.textContent,'');assert.equal(env.rows().length,0);assert.equal(env.refresh.disabled,false);
  assert.match(env.document.querySelector('.source-empty').textContent,/暂时无法读取原文.*offline/);
  // 读取失败时计数保持“未知”占位，不残留旧值，也不伪装成 0 条结果。
  for(const name of ['ready','processing','failed','all'])assert.equal(String(env.get(name+'-count').textContent),'—');
  assert.equal(env.document.querySelector('.source-filter-bar').getAttribute('aria-busy'),'false');
});


test('source cards and details display business and audience tags separately from platform',async()=>{
  const doc=documentRow('applicability');
  doc.metadata.applicability={
    platforms:{mode:'specific',values:['京东']},
    businesses:{mode:'specific',values:['网络交易','长标签：网络交易平台治理与商户入驻资质管理']},
    audiences:{mode:'specific',values:['网络交易平台经营者','商户']},
  };
  const env=setup({documents:[doc]});
  await settle();
  const row=env.rows()[0];
  assert.match(row.textContent,/适用平台 京东/);
  const group=container=>Array.from(container.querySelectorAll('.source-scope-tag'),chip=>chip.textContent.trim());
  const expected=['网络交易','长标签：网络交易平台治理与商户入驻资质管理','网络交易平台经营者','商户'];
  assert.deepEqual(group(row),expected);
  assert.match(row.textContent,/适用业务/);
  assert.match(row.textContent,/适用对象/);
  await row.click();
  const detail=env.document.querySelector('.source-summary-box');
  assert.deepEqual(group(detail),expected);
  assert.match(detail.textContent,/适用平台\s*京东/);
});
