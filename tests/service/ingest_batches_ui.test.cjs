const {test}=require('node:test');
const assert=require('node:assert/strict');
const ui=require('../../knowledge_service/web/ingest-batches.js');

test('upload pool bounds concurrency and retains individual failures',async()=>{
  let active=0,peak=0;
  const result=await ui.pool([0,1,2,3,4,5,6],3,async i=>{
    peak=Math.max(peak,++active);
    await new Promise(resolve=>setTimeout(resolve,5));active--;
    if(i===3)throw Error('failed');return i;
  });
  assert.equal(peak,3);assert.equal(result.filter(x=>x.status==='fulfilled').length,6);
  assert.equal(result[3].status,'rejected');
});
test('retry labels distinguish whole document and slice resume',()=>{
  assert.equal(ui.retryLabels.resume_checkpoint,'从断点继续');
  assert.equal(ui.retryLabels.retry_failed_chunks,'只重试失败切片');
  assert.equal(ui.retryLabels.restart_document,'整份重新处理');
});
test('failure CSV quotes formulas, separators and newlines',()=>{
  const csv=ui.failureCsv([{original_name:'=SUM(1,2)',public_error:'a\nb',error_code:'llm_timeout'}]);
  assert.match(csv,/"'=SUM\(1,2\)"/);assert.match(csv,/"a\nb"/);
});
test('failure CSV distinguishes adaptive windows from retrieval slices',()=>{
  const csv=ui.failureCsv([{original_name:'adaptive.md',failed_chunk_ordinal:2048},
    {original_name:'sliced.md',failed_chunk_ordinal:3,extraction_context:'chunks'}],
    {extraction_mode:'discovery',extraction_context:'adaptive'});
  assert.match(csv,/"adaptive\.md","","抽取窗口失败"/);
  assert.match(csv,/"sliced\.md","","第 4 个切片"/);
  assert.doesNotMatch(csv,/2048|2049/);
});

test('partial upload sessions cannot silently retain a different ontology release',()=>{
  assert.throws(()=>ui.assertSessionSettings({extraction_mode:'ontology',ontology_id:'old'},
    {extraction_mode:'ontology',ontology_id:'new'}),/本体版本/);
  assert.doesNotThrow(()=>ui.assertSessionSettings({extraction_mode:'ontology',ontology_id:'old'},
    {extraction_mode:'ontology',ontology_id:'old'}));
  assert.doesNotThrow(()=>ui.assertSessionSettings({extraction_mode:'discovery',ontology_id:null},
    {extraction_mode:'discovery'}));
});
test('partial upload sessions retain their document time mode and treat legacy settings as manual',()=>{
  const settings={extraction_mode:'documents'};
  assert.throws(()=>ui.assertSessionSettings({...settings,document_time_mode:'auto'},
    {...settings,document_time_mode:'manual'}),/时间模式/);
  assert.throws(()=>ui.assertSessionSettings(settings,{...settings,document_time_mode:'auto'}),/时间模式/);
  assert.doesNotThrow(()=>ui.assertSessionSettings(settings,{...settings,document_time_mode:'manual'}));
  assert.doesNotThrow(()=>ui.assertSessionSettings({...settings,document_time_mode:'auto'},
    {...settings,document_time_mode:'auto'}));
});
test('late batch completions cannot overwrite a new queue generation or clear its session',()=>{
  const {queueLease}=require('../../knowledge_service/web/ingest-batches.js');
  assert.equal(typeof queueLease,'function');
  let project='a';const statuses=[],queue={generation:0,batchSession:null,setStatus(...args){statuses.push(args);}};
  const old=queueLease(queue,'a',()=>project),a={project:'a',batch:{id:'a'}};
  old.setSession(a);assert.equal(queue.batchSession,a);
  project='b';queue.generation++;const b={project:'b',batch:{id:'b'}};queue.batchSession=b;
  old.setSession(a);old.setStatus('file','queued');old.release(a);
  assert.equal(queue.batchSession,b);assert.deepEqual(statuses,[]);
  project='a';assert.equal(old.current(),false);
});
