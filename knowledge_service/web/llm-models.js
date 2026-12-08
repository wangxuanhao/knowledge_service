/* System model catalog and per-project bindings share the same model summaries. */
(function(){
'use strict';

const destination='llm-models';
const catalogPath='/api/model-profiles';
const labels={llm:'大语言模型',ocr:'图片 OCR',embedding:'向量化',asr:'语音转写'};
const protocols={
 ocr:[['blocks','OCR 文字块接口'],['deepseek-chat','DeepSeek-OCR 对话接口']],
 asr:[['openai-transcriptions','OpenAI 兼容转写接口']]
};
const capacityFields=[
 ['context_window','总上下文',1024],
 ['max_input_tokens','最大输入',512],
 ['max_output_tokens','最大输出',128],
];
const formatCapacity=new Intl.NumberFormat('en-US');
const gate=Promise.resolve(window.__authReady).then(()=>{ready=true;syncNavigation();});
let ready=false,catalog=null,activeDialog=null,dialogSerial=0;

function canAccess(){return ready&&Boolean(window.Auth&&(window.Auth.isSuperAdmin()||(!window.Auth.user()&&window.Auth.isAdmin())));}
function syncNavigation(){
 const entry=document.querySelector('[data-tab="llm-models"]');
 if(entry)entry.hidden=!canAccess();
}
function node(tag,className='',content){
 const element=document.createElement(tag);
 element.className=className;
 if(content!==undefined)element.textContent=content;
 return element;
}
function button(text,action,className='secondary'){
 const element=node('button',className,text);
 element.type='button';
 element.onclick=action;
 return element;
}
function announce(host,text,tone=''){
 host.className='llm-flash'+(tone?' is-'+tone:'');
 host.setAttribute('role',tone==='error'?'alert':'status');
 host.textContent=text;
}
function openDialog(title,{className='',returnFocus=document.activeElement,onClose}={}){
 activeDialog?.close();
 const dialog=node('dialog','llm-dialog'+(className?' '+className:''));
 const heading=node('h2','',title);
 heading.id='model-config-title-'+(++dialogSerial);
 dialog.setAttribute('aria-labelledby',heading.id);
 dialog.append(heading);
 dialog.addEventListener('close',()=>{
  onClose?.();
  dialog.remove();
  if(activeDialog===dialog){activeDialog=null;returnFocus?.focus();}
 });
 activeDialog=dialog;
 document.body.append(dialog);
 return dialog;
}
function setBusy(page,busy){
 page.busy=busy;
 page.root.setAttribute('aria-busy',String(busy));
 page.root.querySelectorAll('button').forEach(control=>{
  control.disabled=busy||control.dataset.locked==='true';
 });
}
function displayModel(item){
 return [item.name,item.model&&item.model!==item.name?item.model:'',item.dimension?item.dimension+' 维':'',
  item.kind==='llm'&&item.revision?'版本 '+item.revision:''].filter(Boolean).join(' · ');
}
function capacitySummary(item,extractionSupported,serviceLimit,modelDefault){
 const limits=capacityFields.filter(([key])=>Number.isInteger(item?.[key]))
  .map(([key,label])=>label+' '+formatCapacity.format(item[key]));
 const context=limits.length?limits.join(' · ')+' tokens':'上下文额度未配置';
 const extraction=Number.isSafeInteger(item?.extraction_concurrency)
  ?'抽取并发上限 '+item.extraction_concurrency+' 路':'抽取并发沿用服务上限';
 if(!extractionSupported)return context;
 if(serviceLimit===null&&Number.isSafeInteger(modelDefault)){
  return context+' · 本模型当前最多 '+(item.extraction_concurrency??modelDefault)+' 路';
 }
 const shared=Number.isSafeInteger(serviceLimit)
  ?' · 服务共享上限 '+serviceLimit+' 路 · 本模型当前最多 '+Math.min(item.extraction_concurrency??serviceLimit,serviceLimit)+' 路':'';
 return context+' · '+extraction+shared;
}

async function open(){
 await gate;
 if(!canAccess())return;
 activeDialog?.close();
 window.KnowledgeTabs?.open(destination,{trigger:false});
 window.WorkspaceContext?.enter(destination);
 const host=document.getElementById('tab-'+destination);
 if(!host)return;
 const root=node('section','llm-page'),header=node('div','llm-head');
 const description=node('p','llm-sub','模型配置可供各项目选择。项目的当前模型在「项目设置」里切换。');
 const actions=node('div','llm-actions'),flash=node('p','llm-flash'),list=node('div','llm-catalog');
 const concurrency=node('div','llm-extraction-settings');
 const page={root,list,flash,concurrency,busy:false};
 actions.append(button('刷新',()=>loadCatalog(page)),button('新增模型',()=>editModel(page),''));
 header.append(description,actions);
 root.append(header,flash,concurrency,list);
 host.replaceChildren(root);
 catalog=page;
 await loadCatalog(page);
}

async function loadCatalog(page,{keepMessage=false}={}){
 if(catalog!==page||!canAccess())return;
 setBusy(page,true);
 if(!keepMessage)announce(page.flash,'正在读取模型配置…');
 try{
  const result=await api(catalogPath,undefined,'GET');
  if(catalog!==page)return;
  page.capacitySupported=result.capabilities?.llm_capacity===true;
  page.extractionConcurrencySupported=result.capabilities?.llm_extraction_concurrency===true;
  page.applyToProjectsSupported=result.capabilities?.llm_apply_to_projects===true;
  page.autoApplyConfiguration=result.capabilities?.llm_auto_apply_configuration===true;
  page.extractionServiceLimit=result.capabilities?.llm_service_concurrency;
  page.extractionConcurrencySettings=result.capabilities?.llm_concurrency_settings;
  renderExtractionConcurrency(page);
  const items=result.items||[];
  page.list.replaceChildren(...Object.entries(labels).map(([kind,label])=>renderGroup(page,label,items.filter(item=>item.kind===kind))));
  if(!keepMessage)announce(page.flash,'');
 }catch(error){
  if(catalog===page)announce(page.flash,error.message,'error');
 }finally{
  setBusy(page,false);
 }
}
function renderExtractionConcurrency(page){
 const settings=page.extractionConcurrencySettings;
 const section=page.concurrency;
 section.hidden=!settings;
 section.replaceChildren();
 if(!settings)return;
 const title=node('div','');
 const summary=settings.shared_limit===null?'仅按模型上限':'服务共享上限 '+settings.shared_limit+' 路';
 title.append(node('h2','','文档抽取并发'),
  node('p','llm-sub',summary+(settings.source==='legacy_environment'?' · 沿用启动配置':'')));
 section.append(title,button('设置抽取并发',()=>editExtractionConcurrency(page)));
}

function editExtractionConcurrency(page){
 if(page.busy||catalog!==page||!canAccess())return;
 const settings=page.extractionConcurrencySettings;
 const dialog=openDialog('设置抽取并发');
 const form=node('form','llm-form'),feedback=node('p','llm-flash');
 const mode=node('select');
 mode.name='extraction_capacity_mode';
 mode.append(option('model','仅按模型上限'),option('shared','设置服务共享上限'));
 mode.value=settings.shared_limit===null?'model':'shared';
 const limit=input('shared_limit','number',0,settings.shared_limit);
 limit.min='1';limit.step='1';limit.inputMode='numeric';
 const limitField=field('共享上限（路）',limit);
 const hint=node('p','llm-sub','');
 function sync(){
  limitField.hidden=limit.disabled=mode.value==='model';
  hint.textContent=limit.disabled
   ?'各模型按自己的额度运行。留空的模型使用默认 '+settings.unconfigured_model_limit+' 路。'
   :'所有模型的抽取共享这个额度，每个模型还受自身上限约束。';
 }
 mode.onchange=sync;sync();
 const save=button('保存设置',null,'');save.type='submit';
 const actions=node('div','llm-dialog-actions');
 actions.append(button('取消',()=>dialog.close()),save);
 form.append(field('调度方式',mode),limitField,hint,
  node('p','llm-sub','保存后影响后续等待的抽取，进行中的抽取会继续。'),actions);
 dialog.append(feedback,form);
 form.onsubmit=async event=>{
  event.preventDefault();
  if(save.disabled||catalog!==page||!canAccess())return;
  const value=mode.value==='model'?null:Number(limit.value);
  if(value!==null&&(!Number.isSafeInteger(value)||value<1)){
   announce(feedback,'请输入正整数。','error');limit.focus();return;
  }
  save.disabled=true;
  try{
   await api(catalogPath+'/extraction-concurrency',{shared_limit:value},'PATCH');
   if(dialog.open)dialog.close();
   if(catalog===page)announce(page.flash,'抽取并发设置已生效。','success');
   await loadCatalog(page,{keepMessage:true});
  }catch(error){
   if(dialog.open)announce(feedback,error.message,'error');
  }finally{
   save.disabled=false;
  }
 };
 dialog.showModal();mode.focus();
}
function renderGroup(page,label,items){
 const section=node('section','llm-group'),heading=node('div','llm-list-head'),list=node('div','llm-list');
 heading.append(node('h2','',label),node('span','llm-sub',items.length+' 个配置'));
 for(const item of items)list.append(renderProfile(page,item));
 if(!items.length)list.append(node('p','llm-empty','暂无模型配置'));
 section.append(heading,list);
 return section;
}
function renderProfile(page,item){
 const row=node('article','llm-profile'),identity=node('div','llm-identity');
 const title=node('div','llm-profile-title');
 title.append(node('h3','',item.name),node('span','llm-badge',item.builtin?'本地内置':(item.backend==='local'?'本地':'API')));
 if(!item.enabled)title.append(node('span','llm-badge is-muted','已停用'));
 identity.append(title);
 const metadata=[item.model&&item.model!==item.name?item.model:'',item.dimension?item.dimension+' 维':''];
 if(item.kind==='llm'&&item.revision&&!page.autoApplyConfiguration)metadata.push('版本 '+item.revision);
 if(!item.builtin&&item.backend==='api')metadata.push(item.has_api_key?'API Key 已设置':'API Key 未设置');
 if(metadata.some(Boolean))identity.append(node('p','llm-model-name',metadata.filter(Boolean).join(' · ')));
 if(item.kind==='llm'&&(page.capacitySupported||page.extractionConcurrencySupported))
  identity.append(node('p','llm-sub llm-capacity-readout',capacitySummary(item,page.extractionConcurrencySupported,
   page.extractionServiceLimit,page.extractionConcurrencySettings?.unconfigured_model_limit)));
 if(item.base_url)identity.append(node('p','llm-url',item.base_url));
 const projects=item.projects||[];
 if(projects.length){
  const refs=node('details','llm-references'),names=node('ul');
  for(const project of projects)names.append(node('li','',project.name||project.id));
  refs.append(node('summary','',projects.length+' 个项目使用'),names);
  identity.append(refs);
 }
 const actions=node('div','llm-actions');
 actions.append(button('测试连接',()=>testModel(page,item)));
 if(!item.builtin){
  const remove=button('删除配置',()=>deleteModel(page,item),'secondary llm-delete');
  remove.dataset.locked=String(Boolean(projects.length));
  if(projects.length){
   remove.disabled=true;
   remove.title='项目切换或解除绑定后可删除';
  }
  actions.append(button('编辑',()=>editModel(page,item)),button(item.enabled?'停用':'启用',()=>toggleModel(page,item)),remove);
 }
 row.append(identity,actions);
 return row;
}

async function testModel(page,item){
 if(page.busy||catalog!==page||!canAccess())return;
 setBusy(page,true);
 announce(page.flash,'正在测试「'+item.name+'」…');
 try{
  const result=await api(catalogPath+'/'+encodeURIComponent(item.id)+'/test',undefined,'POST');
  if(catalog===page)announce(page.flash,item.name+' · '+(result.detail||(result.ok?'连接成功':'连接失败')),result.ok?'success':'error');
 }catch(error){
  if(catalog===page)announce(page.flash,error.message,'error');
 }finally{
  setBusy(page,false);
 }
}
async function toggleModel(page,item){
 if(page.busy||catalog!==page||!canAccess())return;
 setBusy(page,true);
 try{
  await api(catalogPath+'/'+encodeURIComponent(item.id),{enabled:!item.enabled},'PATCH');
  if(catalog===page)announce(page.flash,item.enabled?'模型已停用':'模型已启用','success');
  await loadCatalog(page,{keepMessage:true});
 }catch(error){
  if(catalog===page)announce(page.flash,error.message,'error');
 }finally{
  setBusy(page,false);
 }
}

function option(value,label){
 const item=node('option','',label);
 item.value=value;
 return item;
}
function field(label,input){
 const wrapper=node('label','llm-field',label);
 wrapper.append(input);
 return wrapper;
}
function input(name,type,maxLength,value,placeholder=''){
 const element=node('input');
 element.name=name;
 element.type=type;
 if(maxLength)element.maxLength=maxLength;
 element.value=value??'';
 element.placeholder=placeholder;
 element.autocomplete=type==='password'?'new-password':'off';
 return element;
}
function editModel(page,item=null){
 if(page.busy||catalog!==page||!canAccess())return;
 const key=input('api_key','password',8192,'',item?.has_api_key?'留空保留已保存的密钥':'');
 const dialog=openDialog(item?'编辑模型':'新增模型',{onClose:()=>{key.value='';}});
 const form=node('form','llm-form'),feedback=node('p','llm-flash');
 const kind=node('select'),protocol=node('select');
 kind.name='kind';protocol.name='protocol';
 kind.append(...Object.entries(labels).map(([id,label])=>option(id,label)));
 kind.value=item?.kind||'llm';kind.disabled=Boolean(item);
 const name=input('name','text',128,item?.name,'例如：生产模型');
 const url=input('base_url','url',2048,item?.base_url);
 const model=input('model','text',256,item?.model);
 const dimension=input('dimension','number',0,item?.dimension,'例如：1024');
 dimension.min='1';dimension.max='65536';dimension.step='1';
 const dimensionField=field('向量维度',dimension),protocolField=field('接口协议',protocol);
 const capacity=node('fieldset','llm-capacity'),capacityGrid=node('div','llm-capacity-grid');
 const capacityNote=node('p','llm-sub',page.capacitySupported
  ?'单位为 tokens。填写供应商确认的额度，留空沿用服务默认设置。'
  :'当前服务版本未开放上下文额度配置。');
 const capacityInputs=page.capacitySupported?capacityFields.map(([key,label,minimum])=>{
  const control=input(key,'number',0,item?.[key],'未设置');
  control.min=String(minimum);control.max='10000000';control.step='1';control.inputMode='numeric';
  capacityGrid.append(field(label,control));return {key,label,minimum,maximum:10000000,control};
 }):[];
 capacity.append(node('legend','','上下文与抽取容量'),capacityGrid,capacityNote);
 if(page.extractionConcurrencySupported){
  const key='extraction_concurrency',label='抽取并发上限';
  const serviceLimit=page.extractionServiceLimit;
  const modelDefault=serviceLimit??page.extractionConcurrencySettings?.unconfigured_model_limit;
  const fallback=serviceLimit===null?'使用默认 '+modelDefault+' 路':'沿用服务上限';
  const control=input(key,'number',0,item?.[key],fallback);
  const shared=Number.isSafeInteger(serviceLimit)?'当前服务共享上限 '+serviceLimit+' 路。':'';
  const help=node('p','llm-sub',shared+'同一接口地址和模型名共用抽取名额。留空沿用服务上限。');
  function showEffective(){
   const requested=Number(control.value);
   const selected=requested||modelDefault;
   const active=Number.isSafeInteger(selected)&&(!control.value||Number.isSafeInteger(requested)&&requested>0);
   const actual=Number.isSafeInteger(serviceLimit)?Math.min(selected,serviceLimit):selected;
   const effective=active?' 本模型最多 '+actual+' 路。':'';
   help.textContent=shared+'同一接口地址和模型名共用抽取名额。留空'+fallback+'。'+effective;
  }
  control.oninput=showEffective;showEffective();
  help.id='llm-extraction-concurrency-help';control.setAttribute('aria-describedby',help.id);
  control.min='1';control.step='1';control.inputMode='numeric';
  capacity.append(field(label,control),help);
  capacityInputs.push({key,label,minimum:1,maximum:Number.MAX_SAFE_INTEGER,control});
 }
 const urlLabel=node('span','');
 const urlField=node('label','llm-field');
 urlField.append(urlLabel,url);
 function syncFields(){
  const type=kind.value,hasDimension=type==='embedding',supported=protocols[type]||[];
  urlLabel.textContent=type==='ocr'?'识别接口地址':'Base URL';
  url.placeholder=type==='ocr'?'https://ocr.example.com/recognize':'https://api.example.com/v1';
  protocol.replaceChildren(...supported.map(([value,label])=>option(value,label)));
  protocol.value=item?.protocol||supported[0]?.[0]||'';
  protocolField.hidden=protocol.disabled=!supported.length;
  dimensionField.hidden=dimension.disabled=!hasDimension;
  dimension.required=hasDimension;
  capacity.hidden=type!=='llm';
  capacityInputs.forEach(({control})=>{control.disabled=capacity.hidden;});
  model.required=type!=='ocr';
  key.required=!item&&['llm','embedding'].includes(type);
 }
 name.required=true;url.required=true;
 kind.onchange=syncFields;
 syncFields();
 const actions=node('div','llm-dialog-actions');
 const save=button('保存配置',null,'');
 save.type='submit';
 actions.append(button('取消',()=>dialog.close()),save);
 const keyField=field('API Key',key);
 if(item?.has_api_key){
  const hint=node('small','llm-sub','留空保留已保存的密钥。');
  hint.id='model-api-key-hint';
  key.setAttribute('aria-describedby',hint.id);
  keyField.append(hint);
 }
 const applyToProjects=item?.kind==='llm'&&item.enabled&&item.projects?.length&&page.applyToProjectsSupported
  ?input('apply_to_projects','checkbox',0):null;
 const connectionChanged=()=>Boolean(item&&(key.value.trim()||model.value.trim()!==item.model||
  url.value.trim().replace(/\/+$/,'')!==item.base_url.replace(/\/+$/,'')));
 form.append(field('能力类型',kind),field('配置名称',name),urlField,field('模型名',model),dimensionField,protocolField,keyField,capacity);
 if(applyToProjects){
  const label=node('label','llm-apply-projects');
  label.append(applyToProjects,node('span','','应用到正在使用此模型的 '+item.projects.length+' 个项目'));
  const applyPanel=node('div','');
  applyPanel.append(label);
  const hint=node('p','llm-sub','');
  function syncProjectApplication(){
   const automatic=page.autoApplyConfiguration&&!connectionChanged();
   applyPanel.hidden=applyToProjects.disabled=automatic;
   if(automatic)applyToProjects.checked=false;
   hint.textContent=automatic
    ?'保存后，使用同一连接的项目会自动收到这些设置。已启动的批次继续使用原配置。'
    :'已启动的批次继续使用原配置。应用到项目后，新批次使用新的模型连接。';
  }
  for(const control of [url,model,key])control.addEventListener('input',syncProjectApplication);
  syncProjectApplication();
  form.append(applyPanel,hint);
 }
 form.append(actions);
 dialog.append(feedback,form);
 form.onsubmit=async event=>{
  event.preventDefault();
  if(save.disabled||catalog!==page||!canAccess())return;
  const body={name:name.value.trim(),base_url:url.value.trim(),model:model.value.trim()};
  const secret=key.value.trim();
  if(!body.name||!body.base_url||(model.required&&!body.model)||(key.required&&!secret)){
   announce(feedback,'请填写必填的模型配置。','error');return;
  }
  try{
   const parsed=new URL(body.base_url);
   if(!['http:','https:'].includes(parsed.protocol)||parsed.username||parsed.password||parsed.search||parsed.hash)throw Error();
  }catch{
   announce(feedback,'请输入 HTTP 或 HTTPS 地址，去掉账号、查询参数和片段。','error');return;
  }
  if(!item)body.kind=kind.value;
  if(!protocol.disabled)body.protocol=protocol.value;
  if(!dimension.disabled){
   body.dimension=Number(dimension.value);
   if(!Number.isInteger(body.dimension)||body.dimension<1||body.dimension>65536){
    announce(feedback,'请输入 1 到 65536 之间的整数维度。','error');return;
   }
  }
  if(!capacity.hidden){
   for(const {key:fieldName,label,minimum,maximum,control} of capacityInputs){
    const raw=String(control.value??'').trim();
    if(!raw&&!control.validity?.badInput){if(item?.[fieldName]!=null)body[fieldName]=null;continue;}
    const value=Number(raw);
    if(!Number.isSafeInteger(value)||value<minimum||value>maximum){
     const instruction=fieldName==='extraction_concurrency'?'请输入正整数。':`请输入 ${minimum} 到 ${maximum} 之间的整数。`;
     announce(feedback,label+instruction,'error');control.focus();return;
    }
    body[fieldName]=value;
   }
   if(body.context_window!=null&&body.max_output_tokens!=null&&body.max_output_tokens>=body.context_window){
    announce(feedback,'最大输出必须小于总上下文。','error');
    capacityInputs.find(({key:fieldName})=>fieldName==='max_output_tokens').control.focus();return;
   }
  }
  if(secret)body.api_key=secret;
  if(applyToProjects?.checked&&(!page.autoApplyConfiguration||connectionChanged()))body.apply_to_projects=true;
  save.disabled=true;
  announce(feedback,'正在保存…');
  const pending=api(catalogPath+(item?'/'+encodeURIComponent(item.id):''),body,item?'PATCH':'POST');
  key.value='';
  delete body.api_key;
  try{
   const saved=await pending;
   if(dialog.open)dialog.close();
   if(catalog===page)announce(page.flash,saved?.applied_projects>0
    ?'已保存配置并应用到 '+saved.applied_projects+' 个项目。'
    :saved?.applied_projects===undefined&&item?.projects?.length&&saved?.id&&saved.id!==item.id
     ?'已保存为新版本。到「项目设置 → 模型配置」选择新版本后生效。':'模型配置已保存','success');
   await loadCatalog(page,{keepMessage:true});
  }catch(error){
   if(dialog.open)announce(feedback,error.message,'error');
  }finally{
   save.disabled=false;
  }
 };
 dialog.showModal();
 name.focus();
}

function deleteModel(page,item){
 if(page.busy||catalog!==page||!canAccess()||item.builtin||item.projects?.length)return;
 const dialog=openDialog('删除模型配置');
 const feedback=node('p','llm-flash'),actions=node('div','llm-dialog-actions');
 const cancel=button('取消',()=>dialog.close()),remove=button('永久删除',async()=>{
  if(remove.disabled||catalog!==page||!canAccess())return;
  remove.disabled=true;
  announce(feedback,'正在删除…');
  try{
   await api(catalogPath+'/'+encodeURIComponent(item.id),undefined,'DELETE');
   if(dialog.open)dialog.close();
   if(catalog===page)announce(page.flash,'模型配置已永久删除','success');
   await loadCatalog(page,{keepMessage:true});
  }catch(error){
   if(dialog.open)announce(feedback,error.message,'error');
  }finally{
   remove.disabled=false;
  }
 },'llm-danger');
 actions.append(cancel,remove);
 dialog.append(node('p','llm-confirmation','将永久删除「'+item.name+'」及其保存的密钥。'),feedback,actions);
 dialog.showModal();
 cancel.focus();
}

async function openProject(id,name,returnFocus){
 await gate;
 if(!id||!window.Auth?.isAdmin())return;
 const path='/api/projects/'+encodeURIComponent(id)+'/model-config';
 const dialog=openDialog('项目模型配置',{className:'llm-project-dialog',returnFocus});
 const feedback=node('p','llm-flash'),fields=node('div','llm-project-bindings'),footer=node('div','llm-dialog-actions');
 const refresh=button('刷新状态',()=>load()),close=button('关闭',()=>dialog.close(),'');
 let busy=false;
 function setPending(pending){
  busy=pending;
  fields.setAttribute('aria-busy',String(pending));
  refresh.disabled=pending;
 }
 function render(config){
  fields.replaceChildren();
  for(const [kind,label] of Object.entries(labels)){
   const current=config.bindings?.[kind];
   const pending=kind==='embedding'?config.pending_embedding:null;
   const initial=pending?.id??current?.id??'';
   const row=node('section','llm-project-binding'),info=node('div','llm-binding-info'),controls=node('div','llm-binding-controls');
   row.dataset.kind=kind;
   const title=node('div','llm-profile-title');
   title.append(node('h3','',label));
   if(current)title.append(node('span','llm-badge',current.backend==='local'?'本地':'API'));
   info.append(title,node('p','llm-sub','当前使用 · '+(current?displayModel(current):'未配置')));
   if(pending)info.append(node('p','llm-pending','待切换 · '+displayModel(pending)+'。索引重建成功后生效。'));
   const select=node('select');
   select.name=kind;
   select.setAttribute('aria-label',label+'模型');
   if(kind==='llm')select.append(option('','未配置'));
   const options=[...(config.options?.[kind]||[])];
   const bound=pending||current;
   if(bound&&!options.some(item=>item.id===bound.id))options.unshift(bound);
   for(const item of options)select.append(option(item.id,displayModel(item)));
   if(!options.length&&kind!=='llm')select.append(option('','暂无可用配置'));
   select.value=initial;
   const extractionSupported=config.capabilities?.llm_extraction_concurrency===true;
   const limits=kind==='llm'&&(config.capabilities?.llm_capacity===true||extractionSupported)?node('p','llm-sub llm-capacity-readout'):null;
   if(limits)info.append(limits);
   const save=button('保存',()=>{
    if(!dialog.open||busy||save.disabled)return;
    return load({kind,model_id:select.value||null});
   });
   const syncSave=()=>{
    save.disabled=select.value===initial||(!select.value&&kind!=='llm');
    if(limits){
     const selected=options.find(item=>item.id===select.value);
     limits.textContent=selected?(select.value!==initial?'选择后 · ':'')+
      capacitySummary(selected,extractionSupported,config.capabilities?.llm_service_concurrency,
       config.capabilities?.llm_concurrency_settings?.unconfigured_model_limit):'';
    }
   };
   select.onchange=syncSave;
   syncSave();
   controls.append(select,save);
   row.append(info,controls);
   fields.append(row);
  }
 }
 async function load(change){
  if(busy||!dialog.open||!window.Auth?.isAdmin())return;
  setPending(true);
  announce(feedback,change?'正在保存模型配置…':'正在读取项目模型…');
  try{
   const config=await api(path,change,change?'PATCH':'GET');
   if(!dialog.open)return;
   announce(feedback,change?'项目模型配置已保存':'',change?'success':'');
   render(config);
  }catch(error){
   if(dialog.open)announce(feedback,error.message,'error');
  }finally{
   setPending(false);
  }
 }
 footer.append(refresh,close);
 dialog.append(node('p','llm-project-name',name||id),feedback,fields,footer);
 dialog.showModal();
 close.focus();
 await load();
}

document.addEventListener('workspace:page-changed',event=>{
 activeDialog?.close();
 if(event.detail?.page!==destination)catalog=null;
});
window.LLMModels={open,canAccess};
window.ProjectModelConfig={open:openProject};
})();
