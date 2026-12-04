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

test('system model page and project settings are wired through versioned assets',()=>{
 const web=path.resolve(__dirname,'../../knowledge_service/web');const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
 assert.match(html,/<button data-tab="llm-models"[^>]*hidden[^>]*>模型管理<\/button>/);
 assert.match(html,/id="tab-llm-models"/);
 for(const file of ['llm-models.js','llm-models.css','menu-hierarchy.js']){
  assert.match(html,new RegExp('/assets/'+file.replace('.', '\\.')+'\\?v=project-model-profiles-20261202-1'));
 }
 assert.match(html,/\/assets\/projects-view\.js\?v=project-first-paint-20261204-1/);
 assert.match(fs.readFileSync(path.join(web,'menu-hierarchy.js'),'utf8'),/title\.textContent='系统管理'/);
});
