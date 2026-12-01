// 监管对照证据通过通用来源阅读器打开，定位仍沿用记录的固定资料版本。
/* Regulatory evidence uses the same versioned source reader as search. */
(() => {
  const el=(tag,text,css)=>{
    const node=document.createElement(tag);
    if(text!==undefined)node.textContent=text;
    if(css)node.className=css;
    return node;
  };
  const endpoint=(project,path)=>'/api/projects/'+encodeURIComponent(project)+'/regulatory-comparison'+path;
  const read=(project,path)=>api(endpoint(project,path),undefined,'GET');
  const write=(project,path,body)=>api(endpoint(project,path),body);
  const label=text=>el('p',text,'subtle');
  const statusLabels={pending:'待审核',confirmed:'已确认对应',rejected:'已拒绝',not_found:'已检索资料中未找到'};
  const typeLabels={law:'法律法规',policy:'政策与规范性文件',standard:'标准',other:'其他监管资料'};
  let recentMatch=null;

  function button(text,action,message,primary=false){
    const control=el('button',text,primary?'':'secondary');
    control.type='button';
    control.onclick=async()=>{
      control.disabled=true;
      try{await action();}
      catch(error){message.textContent=error.message;}
      finally{control.disabled=false;}
    };
    return control;
  }

  function field(text,input){
    const wrap=el('label',text);
    wrap.append(input);
    return wrap;
  }

  function evidencePanel(title,evidence,project,message){
    const section=el('section',undefined,'regulatory-evidence');
    section.append(el('h4',title));
    if(!evidence){section.append(label('在已检索的规定范围内未找到对应段落。'));return section;}
    section.append(el('strong',[evidence.document_title,evidence.article_number].filter(Boolean).join(' · ')));
    if(title==='平台规则原文'&&evidence.platforms){
      const platforms=evidence.platforms;
      const scope=platforms.mode==='specific'?platforms.values.join('、'):platforms.mode==='all'?'不限平台':'平台范围待核对';
      if(scope)section.append(label(scope));
    }
    if(evidence.valid_from||evidence.valid_until){
      const date=value=>window.DisplayTime?.format(value)||value;
      section.append(label('业务时间 '+(evidence.valid_from?date(evidence.valid_from):'起始未知')+' 至 '+(evidence.valid_until?date(evidence.valid_until):'结束未知')));
    }
    const excerpt=el('blockquote',evidence.text);
    section.append(excerpt);
    if(evidence.source_version_id&&window.SourceReader){
      section.append(button('在原文中定位',()=>{
        if(readingDrawer?.dialog.open)readingDrawer.close({restoreFocus:false});
        return window.SourceReader.open({
          projectId:project,versionId:evidence.source_version_id,chunkVersionId:evidence.chunk_version_id,
          focusText:evidence.text,
        });
      },message));
    }
    return section;
  }

  function comparisonCard(row,project,message,canDecide,after){
    const card=el('article',undefined,'regulatory-comparison');
    const header=el('header');
    const stale=row.regulation?.stale||row.rule?.stale;
    header.append(el('strong',statusLabels[row.status]||row.status),label(row.platform||'全部可检索平台'));
    if(stale)header.append(label('来源版本已更新'));
    card.append(header);
    if(row.requirement)card.append(el('p',row.requirement,'regulatory-requirement'));
    const pair=el('div',undefined,'regulatory-evidence-pair');
    pair.append(evidencePanel('法规原文',row.regulation,project,message),evidencePanel('平台规则原文',row.rule,project,message));
    card.append(pair);
    if(row.reason)card.append(el('p','审核说明　'+row.reason));
    if(row.reviewed_by)card.append(label('审核人 '+row.reviewed_by));
    if(canDecide&&row.status==='pending'){
      const reason=el('textarea');reason.rows=2;reason.maxLength=1000;
      reason.placeholder='写明对应依据、适用条件或拒绝理由';
      const actions=el('div',undefined,'regulatory-actions');
      for(const [decision,text] of [['confirmed','确认对应'],['rejected','拒绝候选']]){
        if(stale&&decision==='confirmed')continue;
        actions.append(button(text,async()=>{
          if(!reason.value.trim()){reason.focus();throw Error('请填写审核说明。');}
          const controls=[...actions.querySelectorAll('button')];
          controls.forEach(control=>{control.disabled=true;});
          try{
            await write(project,'/reviews/'+encodeURIComponent(row.id),{status:decision,reason:reason.value.trim()});
            await after();
          }finally{controls.forEach(control=>{control.disabled=false;});}
        },message,decision==='confirmed'));
      }
      card.append(field('审核说明',reason),actions);
    }
    return card;
  }

  async function renderList(host,{project,path,accepts,canDecide=false,empty,offset=0,fetchPage=url=>read(project,url)}){
    const message=el('p','正在读取…','subtle');message.setAttribute('role','status');
    host.replaceChildren(message);
    try{
      const load=(start)=>renderList(host,{project,path,accepts,canDecide,empty,offset:start});
      const result=await fetchPage(path+(path.includes('?')?'&':'?')+'offset='+offset);
      if(!accepts())return;
      message.textContent=result.items.length?'':empty;
      for(const row of result.items)host.append(comparisonCard(row,project,message,canDecide,()=>load(offset)));
      const paging=el('div',undefined,'regulatory-actions');
      if(offset)paging.append(button('上一页',()=>load(Math.max(0,offset-50)),message));
      if(result.next_offset!==null)paging.append(button('下一页',()=>load(result.next_offset),message));
      if(paging.childElementCount)host.append(paging);
    }catch(error){if(accepts())message.textContent='读取失败　'+error.message;}
  }

  async function matchForm(host,doc,project,accepts,refresh,loadInitial){
    const message=el('p','正在读取法规切片…','subtle');message.setAttribute('role','status');
    host.append(message);
    try{
      const {items}=await loadInitial('/articles/'+encodeURIComponent(doc.id));
      if(!accepts())return;
      if(!items.length){message.textContent='此资料暂无可匹配的正文切片。';return;}
      message.textContent='';
      const article=el('select'),preview=el('div'),platform=el('input'),requirement=el('textarea');
      const totals=new Map(),parts=new Map();
      for(const item of items)totals.set(item.article_number,(totals.get(item.article_number)||0)+1);
      for(const [index,item] of items.entries()){
        const name=item.article_number||'原文片段 '+(index+1);
        const part=(parts.get(name)||0)+1;parts.set(name,part);
        const option=el('option',name+(totals.get(item.article_number)>1&&item.article_number?'（片段 '+part+'）':'')+' · '+item.text.trim().slice(0,38));
        option.value=String(index);article.append(option);
      }
      platform.maxLength=200;platform.placeholder='例如 淘宝，留空查全部';
      platform.setAttribute('list','doc-platform-options');
      requirement.rows=2;requirement.maxLength=800;
      requirement.placeholder='例如 自动续费日期前五日提醒消费者。留空时按所选原文匹配';
      const selection=()=>items[Number(article.value)];
      const inputs=()=>({chunk_version_id:selection().chunk_version_id,platform:platform.value.trim(),requirement:requirement.value.trim()});
      let matched=null;
      const missing=el('details',undefined,'regulatory-no-match');missing.hidden=true;
      missing.append(el('summary','记录已检索资料中未找到'));
      const note=el('textarea');note.rows=2;note.maxLength=1000;note.placeholder='说明法规为什么适用，以及核查过的资料范围';
      const attestation=el('input');attestation.type='checkbox';
      const attestLabel=field('已确认该法规要求适用，并已核对本次检索范围和候选',attestation);
      attestLabel.className='regulatory-attestation';
      missing.append(field('核查说明',note),attestLabel);
      missing.append(button('保存核查结果',async()=>{
        if(!matched||matched.scope!==JSON.stringify(inputs()))throw Error('请先按当前条款、要求和平台完成匹配。');
        if(!attestation.checked||!note.value.trim())throw Error('请填写核查说明并确认适用范围。');
        await write(project,'/not-found',{...inputs(),match_id:matched.id,attested:true,reason:note.value.trim()});
        if(accepts()){recentMatch=null;message.textContent='已保存本次核查结果。';missing.hidden=true;await refresh();}
      },message));
      function changed(){
        matched=null;missing.hidden=true;missing.open=false;attestation.checked=false;message.textContent='';
      }
      const showExcerpt=()=>preview.replaceChildren(evidencePanel('选中条款',selection(),project,message));
      article.onchange=()=>{changed();showExcerpt();};
      platform.oninput=changed;requirement.oninput=changed;
      const firstArticle=items.findIndex(item=>item.article_number);
      if(firstArticle>=0)article.value=String(firstArticle);
      if(recentMatch?.project===project&&recentMatch.document===doc.id){
        const index=items.findIndex(item=>item.chunk_version_id===recentMatch.request.chunk_version_id);
        if(index>=0){
          article.value=String(index);platform.value=recentMatch.request.platform;requirement.value=recentMatch.request.requirement;
          matched=recentMatch.result;missing.hidden=!matched;
        }
      }
      showExcerpt();
      const actions=el('div',undefined,'regulatory-actions');
      actions.append(button('匹配平台规则',async()=>{
        const request=inputs(),stamp=JSON.stringify(request);
        changed();message.textContent='正在检索平台规则切片…';
        const result=await write(project,'/match',request);
        if(!accepts()||stamp!==JSON.stringify(inputs()))return;
        matched=request.platform&&result.complete&&result.match_id?{scope:stamp,id:result.match_id}:null;
        recentMatch={project,document:doc.id,request,result:matched};
        message.textContent=result.candidate_count?'本次找到 '+result.candidate_count+' 条候选。请到「法规对照审核」核对并确认。':'本次检索未返回候选。请核对范围和原文。';
        if(!result.complete)message.textContent+=' 部分范围尚未完成检索，请重试。';
        missing.hidden=!matched;
      },message,true));
      actions.append(button('法规对照审核',()=>window.TaskReview.open({view:'regulatory',documentId:doc.id}),message));
      host.append(field('选择法规条款',article),preview,field('匹配平台',platform),field('要核对的要求（可选）',requirement),actions,missing);
      actions.after(message);
    }catch(error){if(accepts())message.textContent='暂时无法匹配　'+error.message;}
  }

  async function renderDocument(host,{doc,project,accepts,readOnly=false,sourceVersion=null,initialReads=new Map()}){
    const isRegulation=doc.metadata?.material_category==='regulatory';
    const content=el('div',undefined,'regulatory-workspace');
    host.replaceChildren(content);
    if(isRegulation){
      const meta=doc.metadata||{},details=el('div',undefined,'regulatory-document-meta');
      for(const value of [typeLabels[meta.regulatory_type],meta.regulatory_issuer,meta.regulatory_number,meta.regulatory_edition])if(value)details.append(label(value));
      if(meta.regulatory_source_url){
        try{
          const url=new URL(meta.regulatory_source_url);
          if(['http:','https:'].includes(url.protocol)){
            const link=el('a','官方来源 ↗');link.href=url.href;link.target='_blank';link.rel='noopener noreferrer';
            details.append(link);
          }
        }catch{/* Invalid source URLs can be corrected in the saved metadata. */}
      }
      if(details.childElementCount)content.append(details);
    }
    const results=el('div');
    const resultOptions={project,accepts,path:'/documents/'+encodeURIComponent(doc.id)+(sourceVersion?'?source_version='+encodeURIComponent(sourceVersion):''),
      empty:'该资料暂无已确认的法规对照。'};
    const refresh=()=>renderList(results,resultOptions);
    const loadInitial=path=>{
      if(!initialReads.has(path))initialReads.set(path,read(project,path));
      return initialReads.get(path);
    };
    const loads=[];
    if(isRegulation&&!readOnly&&window.Auth?.isAdmin?.()){
      const setup=el('section',undefined,'regulatory-match-form');
      setup.append(el('h3','匹配平台规则'));
      content.append(setup);
      loads.push(matchForm(setup,doc,project,accepts,refresh,loadInitial));
    }
    content.append(el('h3',readOnly?'对照结果':isRegulation?'关联平台规则':'关联监管依据'),results);
    loads.push(renderList(results,{...resultOptions,fetchPage:loadInitial}));
    await Promise.all(loads);
  }

  function renderReviews(host,project,accepts,documentId=null){
    const pane=el('div',undefined,'regulatory-workspace');
    const filter=el('select'),list=el('div');
    for(const [value,text] of Object.entries(statusLabels)){
      const option=el('option',text);option.value=value;filter.append(option);
    }
    let revision=0;
    const load=()=>{
      const ticket=++revision;
      const path='/reviews?status='+filter.value+(documentId?'&document_id='+encodeURIComponent(documentId):'');
      return renderList(list,{project,accepts:()=>accepts()&&ticket===revision,path,
        canDecide:true,empty:'此状态下暂无对照记录。'});
    };
    filter.onchange=load;
    pane.append(field('对照状态',filter));
    if(documentId){
      const tools=el('div',undefined,'regulatory-actions'),message=label('按当前法规资料筛选');
      tools.append(message,button('显示项目全部对照',async()=>{
        documentId=null;tools.remove();await load();
      },message));pane.append(tools);
    }
    pane.append(list);
    host.replaceChildren(pane);
    return load();
  }

  let readingDrawer,readingHost;
  function openFromReader(project,documentId,sourceVersion){
    if(!readingDrawer){
      readingHost=el('div',undefined,'regulatory-reading-panel');
      readingDrawer=window.WorkspaceDrawers.create({id:'regulatory-reading-drawer',title:'法规对照',content:readingHost});
    }
    readingDrawer.open({trigger:document.activeElement});
    return renderDocument(readingHost,{doc:{id:documentId},project,readOnly:true,sourceVersion,
      accepts:()=>readingDrawer.dialog.open&&project===current});
  }
  window.RegulatoryComparison={renderDocument,renderReviews,openFromReader};
})();
