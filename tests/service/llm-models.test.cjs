const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');

class Element {
 constructor(tag){this.tagName=tag;this.children=[];this.attributes={};this.value='';this.hidden=false;this.disabled=false;this.text='';this.listeners={};this.className='';this.dataset={};}
 set textContent(value){this.text=String(value);this.children=[];} get textContent(){return this.text+this.children.map(x=>x.textContent).join('');}
 append(...children){for(const child of children){child.parent=this;this.children.push(child);}}
 replaceChildren(...children){this.text='';this.children=[];this.append(...children);}
 setAttribute(name,value){this.attributes[name]=String(value);}
 addEventListener(name,fn){this.listeners[name]=fn;}
 remove(){if(this.parent)this.parent.children=this.parent.children.filter(x=>x!==this);}
 focus(){this.focused=true;}
 showModal(){this.open=true;}
 close(){this.open=false;this.listeners.close?.();}
 querySelectorAll(selector){return this.all().filter(x=>selector==='button'?x.tagName==='button':false);}
 all(){return this.children.flatMap(x=>[x,...x.all()]);}
}
function setup(role='superadmin',handler=()=>({items:[]})){
 const body=new Element('body'),host=new Element('section'),nav=new Element('button');host.id='tab-llm-models';nav.dataset={tab:'llm-models'};body.append(host,nav);
 const calls=[],opened=[],events={};
 const document={body,activeElement:nav,createElement:tag=>new Element(tag),getElementById:id=>body.all().find(x=>x.id===id),querySelector:()=>nav,addEventListener:(name,listener)=>{events[name]=listener;}};
 const window={Auth:{isSuperAdmin:()=>role==='superadmin',isAdmin:()=>['superadmin','admin','disabled'].includes(role),user:()=>role==='disabled'?null:{role}},__authReady:Promise.resolve(),KnowledgeTabs:{open:(...args)=>opened.push(args)},WorkspaceContext:{enter(){}}};
 const api=async(url,body,method)=>{const sent=body===undefined?undefined:JSON.parse(JSON.stringify(body));calls.push({url,body:sent,method});return handler(url,{body:sent,method});};
 const context={window,document,URL,api,console};vm.createContext(context);
 vm.runInContext(fs.readFileSync(path.resolve(__dirname,'../../knowledge_service/web/llm-models.js'),'utf8'),context);
 return {window,host,body,calls,opened,events,button:(text,region=body)=>region.all().find(x=>x.tagName==='button'&&x.textContent===text),field:(name,region=body)=>region.all().find(x=>x.name===name),dialog:()=>body.all().find(x=>x.tagName==='dialog')};
}
const profile={id:'one',kind:'llm',name:'生产模型',backend:'api',base_url:'https://model.example/v1',model:'chat-large',has_api_key:true,enabled:true,builtin:false,projects:[]};
const localEmbedding={id:'local-embedding',kind:'embedding',name:'本地向量',model:'bge-m3',backend:'local',builtin:true,enabled:true,dimension:1024,projects:[]};
const embedding={id:'emb',kind:'embedding',name:'外部向量',model:'embedding-small',backend:'api',dimension:1024,enabled:true};
const asr={id:'local-asr',kind:'asr',name:'本地语音转写',backend:'local'};
const ocr={id:'local-ocr',kind:'ocr',name:'本地识别',backend:'local'};
const projectConfig={bindings:{llm:null,ocr,embedding:localEmbedding,asr},options:{llm:[profile],ocr:[ocr],embedding:[localEmbedding,embedding],asr:[asr]},pending_embedding:null};

function submit(env){return env.dialog().all().find(x=>x.tagName==='form').onsubmit({preventDefault(){}});}

test('only superadmin and confirmed auth-disabled sessions can open system model management',async()=>{
 for(const role of ['admin','viewer']){
  const env=setup(role);await env.window.LLMModels.open();assert.equal(env.calls.length,0);assert.equal(env.opened.length,0);
 }
 for(const role of ['superadmin','disabled']){
  const env=setup(role);await env.window.LLMModels.open();assert.equal(env.calls[0].url,'/api/model-profiles');assert.equal(env.opened[0][0],'llm-models');
 }
});

test('model management lists project references and tests the saved profile',async()=>{
 const used={...profile,projects:[{id:'A',name:'监管依据'}]};
 const env=setup('superadmin',url=>url.endsWith('/test')?{ok:false,detail:'模型接口不可用'}:{items:[used,localEmbedding]});
 await env.window.LLMModels.open();
 assert.match(env.host.textContent,/生产模型/);
 assert.match(env.host.textContent,/已设置/);
 assert.match(env.host.textContent,/监管依据/);
 assert.match(env.host.textContent,/本地向量/);
 const row=env.host.all().find(x=>x.tagName==='article'&&x.textContent.includes('生产模型'));
 assert.ok(env.button('删除配置',row).disabled);
 await env.button('测试连接',row).onclick();
 assert.match(env.host.textContent,/模型接口不可用/);
 assert.equal(env.calls[1].url,'/api/model-profiles/one/test');
});

test('create posts the chosen ASR protocol and clears the masked key',async()=>{
 const env=setup();await env.window.LLMModels.open();env.button('新增模型').onclick();
 assert.equal(env.field('api_key').type,'password');
 await submit(env);
 assert.equal(env.calls.length,1);
 env.field('kind').value='asr';env.field('kind').onchange();
 assert.equal(env.field('protocol').value,'openai-transcriptions');
 for(const [name,value] of Object.entries({name:'外部转写',base_url:'https://other.example/v1',model:'speech-1',api_key:'private-key-never-render'}))env.field(name).value=value;
 const key=env.field('api_key');await submit(env);
 assert.deepEqual(env.calls[1],{url:'/api/model-profiles',method:'POST',body:{kind:'asr',name:'外部转写',base_url:'https://other.example/v1',model:'speech-1',protocol:'openai-transcriptions',api_key:'private-key-never-render'}});
 assert.equal(key.value,'');assert.equal(env.dialog(),undefined);assert.doesNotMatch(env.body.textContent,/private-key-never-render/);
});

test('edit keeps a blank key and reports failure without rendering the submitted secret',async()=>{
 let reject=false;
 const env=setup('superadmin',(_url,options)=>{
  if(options.method==='PATCH'&&reject)throw Error('模型地址不可用');
  return {items:[profile]};
 });
 await env.window.LLMModels.open();
 env.button('编辑').onclick();assert.equal(env.field('api_key').value,'');assert.match(env.dialog().textContent,/留空保留/);
 await submit(env);assert.equal(env.calls[1].method,'PATCH');assert.equal(env.calls[1].body.api_key,undefined);
 env.button('编辑').onclick();reject=true;env.field('api_key').value='private-key-never-render';
 await submit(env);assert.match(env.dialog().textContent,/模型地址不可用/);assert.equal(env.field('api_key').value,'');
 const key=env.field('api_key');key.value='another-secret';env.button('取消').onclick();assert.equal(key.value,'');assert.equal(env.dialog(),undefined);
});

test('physical removal explicitly confirms the selected profile and refreshes the catalog',async()=>{
 let deleted=false;
 const env=setup('superadmin',(_url,{method})=>{if(method==='DELETE')deleted=true;return {items:deleted?[]:[profile]};});
 await env.window.LLMModels.open();env.button('删除配置').onclick();
 assert.match(env.dialog().textContent,/生产模型/);assert.match(env.dialog().textContent,/永久删除/);
 assert.equal(env.calls.length,1);
 await env.button('永久删除').onclick();
 assert.deepEqual(env.calls[1],{url:'/api/model-profiles/one',method:'DELETE',body:undefined});
 assert.doesNotMatch(env.host.textContent,/生产模型/);
});

test('project settings show blank LLM and leave new vector settings pending',async()=>{
 const env=setup('admin',(_url,{method,body})=>method==='PATCH'&&body.kind==='embedding'?{...projectConfig,pending_embedding:embedding}:projectConfig);
 await env.window.ProjectModelConfig.open('project/A','监管依据');
 assert.equal(env.calls[0].url,'/api/projects/project%2FA/model-config');
 const dialog=env.dialog();
 assert.match(dialog.textContent,/监管依据/);assert.match(dialog.textContent,/未配置/);
 assert.equal(env.field('llm',dialog).value,'');
 assert.equal(env.field('embedding',dialog).value,'local-embedding');
 env.field('embedding',dialog).value='emb';env.field('embedding',dialog).onchange();
 const row=dialog.all().find(x=>x.dataset.kind==='embedding');
 await env.button('保存',row).onclick();
 assert.deepEqual(env.calls[1],{url:'/api/projects/project%2FA/model-config',method:'PATCH',body:{kind:'embedding',model_id:'emb'}});
 assert.equal(env.field('embedding',dialog).value,'emb');
 assert.match(dialog.textContent,/当前使用.*本地向量/);assert.match(dialog.textContent,/待切换.*外部向量/);
});

test('project administrator can explicitly clear the LLM binding, viewers cannot configure models',async()=>{
 const config={...projectConfig,bindings:{...projectConfig.bindings,llm:profile}};
 const env=setup('admin',(_url,{method})=>method==='PATCH'?projectConfig:config);
 await env.window.ProjectModelConfig.open('A','监管依据');
 const select=env.field('llm');select.value='';select.onchange();
 await env.button('保存',env.dialog().all().find(x=>x.dataset.kind==='llm')).onclick();
 assert.deepEqual(env.calls[1].body,{kind:'llm',model_id:null});
 const viewer=setup('viewer');await viewer.window.ProjectModelConfig.open('A','监管依据');
 assert.equal(viewer.calls.length,0);assert.equal(viewer.dialog(),undefined);
});

test('LLM limits validate, can be cleared, and saving a revision explains project activation',async()=>{
 const bound={...profile,revision:1,context_window:128000,max_input_tokens:110000,max_output_tokens:16000,
  projects:[{id:'A',name:'监管依据'}]};
 const env=setup('superadmin',(_url,{method})=>method==='PATCH'?{...bound,id:'new',revision:2}:
  {items:[bound],capabilities:{llm_capacity:true}});
 await env.window.LLMModels.open();env.button('编辑').onclick();
 assert.equal(String(env.field('context_window').value),'128000');
 env.field('max_output_tokens').value='130000';await submit(env);
 assert.equal(env.calls.length,1);assert.match(env.dialog().textContent,/最大输出.*小于总上下文/);
 env.field('max_output_tokens').value='24000';env.field('max_input_tokens').value='';await submit(env);
 assert.equal(env.calls[1].body.max_output_tokens,24000);
 assert.equal(env.calls[1].body.max_input_tokens,null);
 assert.match(env.host.textContent,/模型配置.*选择新版本/);
});

test('project model selector distinguishes context settings on the old and new LLM revisions',async()=>{
 const current={...profile,revision:1},latest={...profile,id:'new',revision:2,context_window:128000};
 const env=setup('admin',()=>({...projectConfig,capabilities:{llm_capacity:true},
  bindings:{...projectConfig.bindings,llm:current},options:{...projectConfig.options,llm:[latest]}}));
 await env.window.ProjectModelConfig.open('A','监管依据');
 assert.match(env.dialog().textContent,/版本 1/);assert.match(env.dialog().textContent,/版本 2/);
 const select=env.field('llm');select.value='new';select.onchange();
 assert.match(env.dialog().textContent,/128,000/);
});

test('model management displays and saves the extraction concurrency when supported',async()=>{
 const item={...profile,revision:1,extraction_concurrency:2};
 const env=setup('superadmin',(_url,{method})=>method==='PATCH'?{...item,id:'new',revision:2}:
  {items:[item],capabilities:{llm_capacity:true,llm_extraction_concurrency:true,llm_service_concurrency:2}});
 await env.window.LLMModels.open();
 assert.match(env.host.textContent,/抽取并发上限 2/);
 env.button('编辑').onclick();
 assert.equal(Number(env.field('extraction_concurrency').value),2);
 assert.match(env.dialog().textContent,/服务共享上限 2 路/);
 env.field('extraction_concurrency').value='0';await submit(env);
 assert.equal(env.calls.length,1);
 env.field('extraction_concurrency').value='3';await submit(env);
 assert.equal(env.calls[1].body.extraction_concurrency,3);
});

test('system model page and project settings are wired through versioned assets',()=>{
 const web=path.resolve(__dirname,'../../knowledge_service/web');const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
 assert.match(html,/<button data-tab="llm-models"[^>]*hidden[^>]*>模型管理<\/button>/);
 assert.match(html,/id="tab-llm-models"/);
 assert.match(html,/\/assets\/llm-models\.js\?v=model-config-sync-20261207-1/);
 assert.match(html,/\/assets\/llm-models\.css\?v=system-extraction-concurrency-20261207-1/);
 assert.match(html,/\/assets\/menu-hierarchy\.js\?v=project-model-profiles-20261202-1/);
 assert.match(html,/\/assets\/projects-view\.js\?v=project-first-paint-20261204-1/);
 assert.match(fs.readFileSync(path.join(web,'menu-hierarchy.js'),'utf8'),/title\.textContent='系统管理'/);
});

test('model editing can apply the latest revision and previews the effective concurrency',async()=>{
 const item={...profile,revision:2,extraction_concurrency:10,projects:[{id:'A',name:'规则'}]};
 const env=setup('superadmin',(_url,{method})=>method==='PATCH'?{...item,applied_projects:1}:
  {items:[item],capabilities:{llm_extraction_concurrency:true,llm_apply_to_projects:true,llm_service_concurrency:2}});
 await env.window.LLMModels.open();env.button('编辑').onclick();
 assert.match(env.dialog().textContent,/本模型最多 2 路/);
 const apply=env.field('apply_to_projects');
 assert.ok(apply);
 apply.checked=true;await submit(env);
 assert.equal(env.calls[1].body.apply_to_projects,true);
 assert.match(env.host.textContent,/应用到 1 个项目/);
});

test('model capacity edits automatically sync projects without asking to apply a revision',async()=>{
 const item={...profile,revision:2,extraction_concurrency:2,projects:[{id:'A',name:'规则'}]};
 const env=setup('superadmin',(_url,{method})=>method==='PATCH'?{...item,applied_projects:1}:
  {items:[item],capabilities:{llm_extraction_concurrency:true,llm_apply_to_projects:true,
   llm_auto_apply_configuration:true,llm_service_concurrency:10}});
 await env.window.LLMModels.open();env.button('编辑').onclick();
 assert.match(env.dialog().textContent,/保存后.*项目.*自动/);
 assert.equal(env.field('apply_to_projects').disabled,true);
 env.field('extraction_concurrency').value='10';await submit(env);
 assert.equal(env.calls[1].body.extraction_concurrency,10);
 assert.equal(env.calls[1].body.apply_to_projects,undefined);
 assert.match(env.host.textContent,/应用到 1 个项目/);
});

test('system model page can switch to model-only concurrency and refreshes actual limits',async()=>{
 const item={...profile,extraction_concurrency:10};
 let shared=2;
 const env=setup('superadmin',(_url,{method,body})=>{
  if(method==='PATCH'){shared=body.shared_limit;return {shared_limit:shared,unconfigured_model_limit:2,source:'system'};}
  return {items:[item],capabilities:{llm_extraction_concurrency:true,llm_service_concurrency:shared,
   llm_concurrency_settings:{shared_limit:shared,unconfigured_model_limit:shared??2,source:'legacy_environment'}}};
 });
 await env.window.LLMModels.open();
 assert.match(env.host.textContent,/服务共享上限 2 路/);
 env.button('设置抽取并发').onclick();
 const mode=env.field('extraction_capacity_mode');
 mode.value='model';mode.onchange();await submit(env);
 assert.deepEqual(env.calls[1],{url:'/api/model-profiles/extraction-concurrency',method:'PATCH',body:{shared_limit:null}});
 assert.match(env.host.textContent,/仅按模型上限/);
 assert.match(env.host.textContent,/本模型当前最多 10 路/);
});
