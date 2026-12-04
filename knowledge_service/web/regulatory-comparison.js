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
  const materialField='metadata.material_category';
  let recentMatch=null;
  let activeAutomaticMatch=null;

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

  function compareSide(isRegulation){
    return isRegulation?{}:{side:'rule'};
  }

  function chunkPath(id,isRegulation){
    return (isRegulation?'/articles/':'/rule-chunks/')+encodeURIComponent(id);
  }

  function evidencePanel(title,evidence,project,message,articleOnly=false){
    const section=el('section',undefined,'regulatory-evidence');
    section.append(el('h4',articleOnly?(evidence?.article_number||title):title));
    if(!evidence){section.append(label('在已检索的规定范围内未找到对应段落。'));return section;}
    if(!articleOnly)section.append(el('strong',[evidence.document_title,evidence.article_number].filter(Boolean).join(' · ')));
    if(title==='平台规则原文'&&evidence.platforms){
      const platforms=evidence.platforms;
      const scope=platforms.mode==='specific'?platforms.values.join('、'):platforms.mode==='all'?'不限平台':'平台范围待核对';
      if(scope)section.append(label(scope));
    }
    if(!articleOnly&&(evidence.valid_from||evidence.valid_until)){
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

  function comparisonCard(row,project,message,canDecide,after,compact,accepts){
    const card=el('article',undefined,'regulatory-comparison');
    const header=el('header');
    const stale=row.regulation?.stale||row.rule?.stale;
    const scopeReview=row.scope_review;
    header.append(el('strong',statusLabels[row.status]||row.status),label(row.platform||'全部可检索平台'));
    if(stale)header.append(label('来源版本已更新'));
    if(scopeReview)header.append(label(scopeReview.status==='needs_review'?'范围待复核':'范围已复核'));
    card.append(header);
    if(row.requirement)card.append(el('p',row.requirement,'regulatory-requirement'));
    if(compact)card.append(compact==='rule'
      ?evidencePanel('法规原文',row.regulation,project,message)
      :evidencePanel('平台规则原文',row.rule,project,message));
    else{
      const pair=el('div',undefined,'regulatory-evidence-pair');
      pair.append(evidencePanel('法规原文',row.regulation,project,message),evidencePanel('平台规则原文',row.rule,project,message));
      card.append(pair);
    }
    if(row.reason)card.append(el('p','审核说明　'+row.reason));
    if(row.reviewed_by)card.append(label('审核人 '+row.reviewed_by));
    if(scopeReview?.review_reason)card.append(el('p','范围复核说明　'+scopeReview.review_reason));
    if(scopeReview?.status==='needs_review'){
      card.append(el('p','资料范围已更正。请用当前资料重新对照，并记录核对结果。'));
      if(canDecide){
        const reason=el('textarea');reason.rows=2;reason.maxLength=1000;
        const submit=button('记录复核结果',async()=>{
          if(!accepts())return;
          if(!reason.value.trim()){reason.focus();throw Error('请填写复核结果。');}
          await write(project,'/reviews/'+encodeURIComponent(row.id)+'/scope-review',{
            expected_document_version_id:scopeReview.document_version_id,reason:reason.value.trim(),
          });
          await after();
        },message);
        card.append(field('复核结果',reason),submit);
      }
    }else if(canDecide&&row.status==='pending'&&!scopeReview){
      const actions=el('div',undefined,'regulatory-actions');
      const rejection=el('div',undefined,'regulatory-rejection');rejection.hidden=true;
      const reason=el('textarea');reason.rows=2;reason.maxLength=1000;
      async function decide(payload){
        if(!accepts())return;
        const controls=[...actions.querySelectorAll('button'),...rejection.querySelectorAll('button')];
        controls.forEach(control=>{control.disabled=true;});
        try{
          await write(project,'/reviews/'+encodeURIComponent(row.id),payload);
          await after();
        }finally{controls.forEach(control=>{control.disabled=false;});}
      }
      if(!stale)actions.append(button('确认关联',()=>decide({status:'confirmed'}),message,true));
      const reject=button('拒绝候选',()=>{
        rejection.hidden=!rejection.hidden;
        reject.setAttribute('aria-expanded',String(!rejection.hidden));
        if(!rejection.hidden)reason.focus();
      },message);
      reject.setAttribute('aria-expanded','false');
      actions.append(reject);
      rejection.append(field('拒绝理由',reason),button('提交拒绝',()=>{
        if(!reason.value.trim()){reason.focus();throw Error('请填写拒绝理由。');}
        return decide({status:'rejected',reason:reason.value.trim()});
      },message));
      card.append(actions,rejection);
    }
    return card;
  }

  async function renderList(host,options){
    const {project,path,accepts,canDecide=false,empty,offset=0,fetchPage=url=>read(project,url),include=()=>true,compact=false,onDecision,foldRows=false}=options;
    const message=el('p','正在读取…','subtle');message.setAttribute('role','status');
    host.replaceChildren(message);
    try{
      const load=start=>renderList(host,{...options,offset:start,fetchPage:undefined});
      const result=await fetchPage(path+(path.includes('?')?'&':'?')+'offset='+offset);
      if(!accepts())return;
      const rows=result.items.filter(include);
      message.textContent=rows.length?'':empty;
      for(const row of rows){
        const card=comparisonCard(row,project,message,canDecide,async()=>{
          if(accepts())await Promise.all([load(offset),onDecision?.()]);
        },compact,accepts);
        if(!foldRows){host.append(card);continue;}
        const folded=el('details',undefined,'regulatory-result-row');
        folded.append(el('summary',[row.regulation?.article_number||'法规片段',row.rule?.document_title].filter(Boolean).join(' · ')),card);
        host.append(folded);
      }
      const paging=el('div',undefined,'regulatory-actions');
      if(offset)paging.append(button('上一页',()=>load(Math.max(0,offset-50)),message));
      if(result.next_offset!==null)paging.append(button('下一页',()=>load(result.next_offset),message));
      if(paging.childElementCount)host.append(paging);
    }catch(error){if(accepts())message.textContent='读取失败　'+error.message;}
  }

  function automaticMatchPanel(items,doc,project,accepts,refresh,isRegulation){
    const available=[...new Map(items.filter(item=>item.chunk_version_id&&item.text?.trim()).map(item=>[item.chunk_version_id,item])).values()];
    const numbered=isRegulation?available.filter(item=>item.article_number):[];
    const articles=numbered.length?numbered:available;
    const revision=articles.map(item=>item.chunk_version_id).join('|');
    const key='regulatory-auto:'+JSON.stringify([project,doc.id]);
    const panel=el('section',undefined,'regulatory-auto-panel');
    const header=el('header',undefined,'regulatory-auto-heading');
    header.append(el('h3',isRegulation?'自动匹配平台规则':'自动匹配监管依据'),el('span',articles.length+(numbered.length?' 个条款片段':' 个正文片段'),'regulatory-auto-count'));
    const platform=el('input',undefined,'regulatory-auto-platform');
    platform.placeholder='全部平台';platform.maxLength=200;platform.setAttribute('list','doc-platform-options');
    const status=el('p','','regulatory-auto-status');status.setAttribute('role','status');
    const meter=el('progress',undefined,'regulatory-auto-progress');meter.max=articles.length||1;meter.setAttribute('aria-label','自动匹配进度');
    const start=el('button','开始自动匹配','regulatory-auto-start');start.type='button';
    const stop=el('button','暂停','secondary');stop.type='button';stop.hidden=true;
    const results=el('section',undefined,'regulatory-auto-results');results.hidden=true;
    const resultList=el('div');results.append(el('h4','待核对候选'),resultList);
    let reviewRequest=0, run=null;
    if(activeAutomaticMatch?.key===key&&activeAutomaticMatch.revision===revision)run=activeAutomaticMatch;
    else try{
      const saved=JSON.parse(window.sessionStorage?.getItem(key)||'null');
      if(saved?.revision===revision&&typeof saved.platform==='string'&&Number.isInteger(saved.next)&&saved.next>=0&&saved.next<=articles.length)
        run={...saved,key,running:false};
    }catch{/* The matching requests still work if browser storage is unavailable. */}
    if(run)platform.value=run.platform;
    function paint(){
      if(!accepts())return;
      const ownsScope=run?.platform===platform.value.trim();
      const busy=ownsScope&&Boolean(run?.running);
      const done=ownsScope?run.next:0;
      const message=ownsScope?run.message:'';
      meter.value=done;
      platform.disabled=busy;
      start.disabled=busy||!articles.length;
      stop.hidden=!busy;stop.disabled=Boolean(run?.paused);
      start.textContent=busy?'匹配中…':done===articles.length&&articles.length?'重新匹配':ownsScope&&(done||run?.message)?'继续匹配':'开始自动匹配';
      const progress=done+' / '+articles.length+' 已完成';
      status.textContent=message?progress+' · '+message:busy?progress+' · 正在检索':done===articles.length&&done?progress+' · 可核对候选':progress;
    }
    function save(batch){
      const {next,platform,message}=batch;
      try{window.sessionStorage?.setItem(key,JSON.stringify({revision,next,platform,message}));}catch{/* Storage is optional. */}
      batch.paint?.();
    }
    start.onclick=async()=>{
      if(!accepts()||start.disabled)return;
      if(activeAutomaticMatch?.running){status.textContent='另一份法规正在匹配，请先完成或暂停那次匹配。';return;}
      const selectedPlatform=platform.value.trim();
      const next=run?.platform===selectedPlatform&&run.next<articles.length?run.next:0;
      const batch={key,revision,platform:selectedPlatform,next,running:true,paused:false,message:'',paint};
      activeAutomaticMatch=run=batch;
      save(batch);
      try{
        while(batch.next<articles.length&&!batch.paused){
          if(typeof current!=='undefined'&&current!==project){batch.paused=true;break;}
          const result=await write(project,'/match',{
            chunk_version_id:articles[batch.next].chunk_version_id,platform:selectedPlatform,requirement:'',...compareSide(isRegulation),
          });
          if(result.complete===false)throw Error('当前片段的检索尚未完成，可从这里继续。');
          batch.next++;
          save(batch);
        }
        if(batch.paused)batch.message='已暂停，可从当前进度继续';
      }catch(error){batch.message=error.message;}
      finally{batch.running=false;save(batch);}
    };
    stop.onclick=()=>{if(run?.running){run.paused=true;run.message='正在暂停，等当前片段返回';paint();}};
    platform.oninput=()=>{reviewRequest++;results.hidden=true;paint();};
    const review=button('查看待核对候选',()=>{
      const ticket=++reviewRequest;
      const params=new URLSearchParams({status:'pending',document_id:doc.id,platform:platform.value.trim()});
      results.hidden=false;
      return renderList(resultList,{project,path:'/reviews?'+params,canDecide:true,foldRows:true,onDecision:refresh,
        accepts:()=>accepts()&&ticket===reviewRequest,empty:'这个平台范围内暂无待核对候选。'});
    },status);
    review.classList.add('regulatory-auto-review');
    const actions=el('div',undefined,'regulatory-auto-controls');
    actions.append(field(isRegulation?'平台范围':'关联适用平台（可选）',platform),start,stop);
    const footer=el('div',undefined,'regulatory-auto-footer');footer.append(status,review);
    panel.append(header,el('p','系统逐段查找候选，核对并确认后保存关联。','regulatory-auto-intro'),actions,meter,footer,results);
    if(run?.running)run.paint=paint;
    paint();
    return panel;
  }

  function articleDirectory(items,selected,onSelect,isRegulation){
    const directory=el('section',undefined,'regulatory-article-directory');
    const search=el('input',undefined,'regulatory-article-search');search.type='search';
    search.placeholder=isRegulation?'搜索条号或正文':'搜索规则片段';
    const list=el('div',undefined,'regulatory-article-list');
    const paging=el('div',undefined,'regulatory-article-pages');
    const count=el('span');count.setAttribute('aria-live','polite');
    const previous=el('button','上一页','secondary'),next=el('button','下一页','secondary');
    previous.type=next.type='button';
    previous.onclick=()=>{if(page>0){page--;render();}};
    next.onclick=()=>{if(page+1<pageCount){page++;render();}};
    paging.append(previous,count,next);
    directory.append(field(isRegulation?'条款目录':'规则片段',search),list,paging);
    const totals=new Map(),parts=new Map(),pageSize=8;
    for(const item of items)if(item.article_number)totals.set(item.article_number,(totals.get(item.article_number)||0)+1);
    const entries=items.map((item,index)=>{
      const article=item.article_number||'原文片段 '+(index+1);
      const part=(parts.get(article)||0)+1;parts.set(article,part);
      const name=article+(totals.get(article)>1?' · 第 '+part+' 段':'');
      return {index,name,text:item.text||''};
    });
    let page=Math.floor(selected/pageSize),pageCount=1;
    function render(){
      const term=search.value.trim().toLowerCase();
      const matches=entries.filter(row=>!term||(row.name+' '+row.text).toLowerCase().includes(term));
      pageCount=Math.max(1,Math.ceil(matches.length/pageSize));
      page=Math.min(page,pageCount-1);
      list.replaceChildren();
      for(const row of matches.slice(page*pageSize,(page+1)*pageSize)){
        const option=el('button',undefined,'secondary regulatory-article-option');
        option.type='button';option.setAttribute('aria-pressed',String(row.index===selected));
        option.append(el('strong',row.name),el('span',row.text.trim().replace(/\s+/g,' ').slice(0,85)));
        option.onclick=()=>{
          if(row.index===selected)return;
          selected=row.index;
          list.querySelectorAll('button').forEach(control=>control.setAttribute('aria-pressed',String(control===option)));
          onSelect(selected);
        };
        list.append(option);
      }
      if(!matches.length)list.append(label('未找到匹配片段。'));
      count.textContent=(page+1)+' / '+pageCount;
      paging.hidden=pageCount<2;
      previous.disabled=page===0;next.disabled=page+1===pageCount;
    }
    search.oninput=()=>{page=0;render();};
    render();
    return directory;
  }

  function manualLinkPicker(project,isRegulation,selection,platform,accepts,refresh){
    const panel=el('section',undefined,'regulatory-manual-link');
    const targetName=isRegulation?'平台规则':'监管依据';
    const search=el('input');search.type='search';search.maxLength=200;
    const documents=el('div',undefined,'regulatory-document-options');
    const target=el('div',undefined,'regulatory-target');
    const message=el('p','','regulatory-message');message.setAttribute('role','status');
    const form=el('form',undefined,'regulatory-picker-search');
    const selectionTools=el('div',undefined,'regulatory-link-submit');selectionTools.hidden=true;
    let targetChunk=null,documentRequest=0,selectionRequest=0,cursor=null,saving=false;
    const confirm=el('button','确认手动关联');confirm.type='button';
    confirm.onclick=async()=>{
      if(!accepts()||!targetChunk||saving)return;
      const original=selection().chunk_version_id,linked=targetChunk.chunk_version_id;
      const request={
        regulation_chunk_version:isRegulation?original:linked,
        rule_chunk_version:isRegulation?linked:original,
        platform:platform.value.trim(),
      };
      const revision=selectionRequest;
      saving=true;updateConfirm();
      try{
        await write(project,'/manual',request);
        if(!accepts())return;
        if(revision===selectionRequest&&original===selection().chunk_version_id&&linked===targetChunk?.chunk_version_id&&
            request.platform===platform.value.trim()){
          message.textContent='已保存关联，可在「已关联结果」查看。';
        }
        await refresh();
      }catch(error){
        if(accepts()&&revision===selectionRequest)message.textContent=error.message;
      }finally{saving=false;updateConfirm();}
    };
    function updateConfirm(){confirm.disabled=saving||!targetChunk;}
    updateConfirm();
    selectionTools.append(confirm);
    const more=button('更多资料',()=>findDocuments(cursor),message);more.hidden=true;
    const regulationFilter={field:materialField,op:'eq',value:'regulatory'};
    const ruleFilter={or:[{field:materialField,op:'eq',value:'platform_rule'},{field:materialField,op:'exists',value:false}]};

    async function chooseDocument(doc,option){
      const request=++selectionRequest;
      targetChunk=null;target.replaceChildren();selectionTools.hidden=true;updateConfirm();
      documents.querySelectorAll('button').forEach(control=>control.setAttribute('aria-pressed',String(control===option)));
      message.textContent='正在读取片段…';
      const {items}=await read(project,chunkPath(doc.id,!isRegulation)).catch(error=>{
        if(accepts()&&request===selectionRequest)message.textContent=error.message;
        return {items:[]};
      });
      if(!accepts()||request!==selectionRequest)return;
      if(!items.length){
        if(message.textContent==='正在读取片段…')message.textContent='该资料暂无可关联的片段。';
        return;
      }
      message.textContent='';
      const excerpt=el('div',undefined,'regulatory-selected-excerpt');
      function select(index){
        targetChunk=items[index];
        message.textContent='';
        excerpt.replaceChildren(evidencePanel(isRegulation?'平台规则原文':'法规原文',targetChunk,project,message));
        selectionTools.hidden=false;updateConfirm();
      }
      const first=Math.max(0,items.findIndex(item=>item.article_number));
      target.append(articleDirectory(items,first,select,!isRegulation),excerpt);
      select(first);
    }

    async function findDocuments(next=null){
      if(!accepts())return;
      const request=++documentRequest,query=search.value.trim(),params=new URLSearchParams({state:'ready',summary_only:'true',limit:'12',query});
      if(next)params.set('cursor',next);
      else{
        selectionRequest++;targetChunk=null;documents.replaceChildren();target.replaceChildren();
        selectionTools.hidden=true;updateConfirm();
      }
      more.hidden=true;message.textContent='正在查找资料…';
      try{
        const result=await api('/api/projects/'+encodeURIComponent(project)+'/sources?'+params,{
          filters:isRegulation?ruleFilter:regulationFilter,
        });
        if(!accepts()||request!==documentRequest||query!==search.value.trim())return;
        cursor=result.next_cursor||null;
        for(const doc of result.documents){
          const option=button(doc.metadata?.title||doc.metadata?.source_file||doc.id,()=>chooseDocument(doc,option),message);
          option.setAttribute('aria-pressed','false');
          documents.append(option);
        }
        more.hidden=!cursor;
        message.textContent=result.documents.length?'':'没有找到可关联的资料。';
      }catch(error){
        if(accepts()&&request===documentRequest){
          more.hidden=!next;message.textContent=error.message;
        }
      }
    }
    const lookup=button('查找资料',()=>findDocuments(),message);
    form.onsubmit=event=>{event.preventDefault();return findDocuments();};
    form.append(field('资料名称或关键词',search),lookup);
    panel.append(el('h3','选择'+targetName),form,documents,more,target,selectionTools,message);
    return panel;
  }

  async function matchForm(host,manualPanel,autoPanel,doc,project,accepts,refresh,loadInitial,isRegulation,showManual){
    const loading=el('p',isRegulation?'正在读取法规条款…':'正在读取规则片段…','subtle');
    loading.setAttribute('role','status');host.append(loading);
    try{
      const {items}=await loadInitial(chunkPath(doc.id,isRegulation));
      if(!accepts())return;
      if(!items.length){loading.textContent='此资料暂无可关联的正文片段。';return;}
      loading.remove();
      const message=el('p','','regulatory-message');message.setAttribute('role','status');
      const preview=el('div',undefined,'regulatory-selected-excerpt');
      const platform=el('input',undefined,'regulatory-platform-input'),requirement=el('textarea');
      const candidates=el('div',undefined,'regulatory-candidates');candidates.hidden=true;
      const candidateList=el('div');candidates.append(el('h4','待确认关联'),candidateList);
      let selectionIndex=Math.max(0,items.findIndex(item=>item.article_number));
      platform.maxLength=200;platform.placeholder='全部平台';
      platform.setAttribute('list','doc-platform-options');
      requirement.rows=2;requirement.maxLength=800;
      requirement.placeholder='例如 自动续费前五日提醒消费者';
      const selection=()=>items[selectionIndex];
      const inputs=()=>({chunk_version_id:selection().chunk_version_id,platform:platform.value.trim(),requirement:requirement.value.trim()});
      let matched=null;
      const missing=el('details',undefined,'regulatory-no-match');missing.hidden=true;
      missing.append(el('summary','记录未找到对应规则'));
      const note=el('textarea');note.rows=2;note.maxLength=1000;note.placeholder='说明法规为什么适用，以及核查过的资料范围';
      const attestation=el('input');attestation.type='checkbox';
      const attestLabel=field('已确认该法规要求适用，并已核对本次检索范围和候选',attestation);
      attestLabel.className='regulatory-attestation';
      missing.append(field('核查说明',note),attestLabel);
      missing.append(button('保存核查结果',async()=>{
        if(!accepts())return;
        if(!matched||matched.scope!==JSON.stringify(inputs()))throw Error('请先按当前条款、要求和平台完成匹配。');
        if(!attestation.checked||!note.value.trim())throw Error('请填写核查说明并确认适用范围。');
        await write(project,'/not-found',{...inputs(),match_id:matched.id,attested:true,reason:note.value.trim()});
        if(accepts()){recentMatch=null;message.textContent='已保存本次核查结果。';missing.hidden=true;await refresh();}
      },message));
      let candidateRevision=0;
      function changed(){
        candidateRevision++;candidates.hidden=true;candidateList.replaceChildren();
        matched=null;missing.hidden=true;missing.open=false;attestation.checked=false;message.textContent='';
      }
      const showExcerpt=()=>preview.replaceChildren(evidencePanel(isRegulation?'条款原文':'规则原文',selection(),project,message,true));
      platform.oninput=changed;requirement.oninput=changed;
      let priorCount=0;
      if(recentMatch?.project===project&&recentMatch.document===doc.id){
        const index=items.findIndex(item=>item.chunk_version_id===recentMatch.request.chunk_version_id);
        if(index>=0){
          selectionIndex=index;platform.value=recentMatch.request.platform;requirement.value=recentMatch.request.requirement;
          matched=recentMatch.result;priorCount=recentMatch.candidateCount||0;missing.hidden=!matched;
        }
      }
      showExcerpt();
      const picker=el('div',undefined,'regulatory-article-picker');
      picker.append(articleDirectory(items,selectionIndex,index=>{selectionIndex=index;changed();showExcerpt();},isRegulation),preview);
      if(!autoPanel){manualPanel.append(picker,message);return;}
      const chunkParameter=isRegulation?'regulation_chunk_version':'rule_chunk_version';
      const opposite=isRegulation?'平台规则':'监管依据';
      function showCandidates(request){
        const revision=++candidateRevision;
        const params=new URLSearchParams({
          status:'pending',document_id:doc.id,[chunkParameter]:request.chunk_version_id,
          platform:request.platform,requirement:request.requirement,
        });
        candidates.hidden=false;
        return renderList(candidateList,{
          project,path:'/reviews?'+params,compact:isRegulation?'regulation':'rule',canDecide:true,
          accepts:()=>accepts()&&revision===candidateRevision,
          include:row=>(row[chunkParameter]||row[isRegulation?'regulation':'rule']?.chunk_version_id)===request.chunk_version_id&&
            (row.platform||'')===request.platform&&(row.requirement||'')===request.requirement,
          empty:'当前条件下暂无待确认候选，可查看已关联结果。',onDecision:refresh,
        });
      }
      const actions=el('div',undefined,'regulatory-actions');
      actions.append(button(isRegulation?'查找对应规则':'查找对应法规',async()=>{
        if(!accepts())return;
        const request=inputs(),stamp=JSON.stringify(request);
        changed();const revision=candidateRevision;message.textContent='正在查找'+opposite+'…';
        const result=await write(project,'/match',{...request,...compareSide(isRegulation)});
        if(!accepts()||revision!==candidateRevision||stamp!==JSON.stringify(inputs()))return;
        matched=isRegulation&&request.platform&&result.complete&&result.match_id?{scope:stamp,id:result.match_id}:null;
        recentMatch={project,document:doc.id,request,result:matched,candidateCount:result.candidate_count};
        message.textContent=result.candidate_count
          ?'找到 '+result.candidate_count+' 条候选，核对下方证据后确认关联。'
          :'未找到候选，可选择其他片段、补充匹配要求或直接手动关联。';
        if(!result.complete)message.textContent+=' 部分范围尚未完成检索，请重试。';
        missing.hidden=!matched;
        if(result.candidate_count)await showCandidates(request);
      },message,true));
      if(window.TaskReview)actions.append(button('查看审核记录',()=>window.TaskReview.open({view:'regulatory',documentId:doc.id}),message));
      const criteria=el('div',undefined,'regulatory-match-criteria');
      const advanced=el('details',undefined,'regulatory-match-options');advanced.append(el('summary','补充匹配要求（可选）'),field('匹配要求',requirement));
      criteria.append(advanced);
      if(requirement.value)advanced.open=true;
      const assisted=el('details',undefined,'regulatory-fold regulatory-assisted');
      const assistedBody=el('div',undefined,'regulatory-match-form');
      assisted.append(el('summary','查找当前片段的候选'),assistedBody);
      assisted.open=priorCount>0;
      assistedBody.append(criteria,actions,message,candidates,missing);
      const manual=manualLinkPicker(project,isRegulation,selection,platform,accepts,refresh);
      manualPanel.append(picker,field('平台（可选）',platform),manual,assisted);
      autoPanel.append(automaticMatchPanel(items,doc,project,accepts,refresh,isRegulation));
      if(priorCount)showManual();
      if(priorCount)await showCandidates(inputs());
    }catch(error){
      if(!accepts())return;
      if(!loading.isConnected)host.append(loading);
      loading.textContent=(isRegulation?'条款读取失败。':'片段读取失败。')+error.message;
      const retry=button(isRegulation?'重试加载条款':'重试加载片段',()=>{
        if(!accepts())return;
        loading.remove();retry.remove();
        return matchForm(host,manualPanel,autoPanel,doc,project,accepts,refresh,loadInitial,isRegulation,showManual);
      },loading);
      host.append(retry);
    }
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
    const loadInitial=path=>{
      if(!initialReads.has(path)){
        const pending=read(project,path);
        initialReads.set(path,pending);
        pending.catch(()=>{if(initialReads.get(path)===pending)initialReads.delete(path);});
      }
      return initialReads.get(path);
    };
    const editable=!readOnly&&Boolean(window.Auth?.isAdmin?.());
    if(!readOnly&&(isRegulation||editable)){
      const setup=el('section',undefined,'regulatory-document-workflow');
      const nav=el('nav',undefined,'regulatory-workflow-nav');nav.setAttribute('aria-label','资料关联方式');
      const auto=editable?el('div'):null;
      const manual=el('section',undefined,'regulatory-manual');
      const saved=el('section',undefined,'regulatory-saved');
      saved.append(results);
      const panels=new Map();
      let loaded=false;
      const refresh=()=>{
        if(!accepts())return;
        loaded=true;
        return renderList(results,resultOptions);
      };
      function show(panel){
        for(const [view,control] of panels){
          view.hidden=view!==panel;control.setAttribute('aria-pressed',String(view===panel));
        }
        if(panel===saved&&!loaded)return refresh();
      }
      setup.append(nav);
      for(const [panel,title] of [[auto,'自动匹配'],[manual,editable?'手动关联':'条款原文'],[saved,'已关联结果']]){
        if(!panel)continue;
        const control=el('button',title,'secondary');control.type='button';
        control.onclick=()=>show(panel);
        panels.set(panel,control);nav.append(control);setup.append(panel);
      }
      content.append(setup);
      show(auto||manual);
      await matchForm(setup,manual,auto,doc,project,accepts,refresh,loadInitial,isRegulation,()=>show(manual));
      return;
    }
    content.append(el('h3',readOnly?'对照结果':isRegulation?'关联平台规则':'关联监管依据'),results);
    await renderList(results,{...resultOptions,fetchPage:loadInitial});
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

  let readingDrawer,readingHost,readingTitle,readingRequest=0;
  function openReadingPanel(title,trigger){
    if(!readingDrawer){
      readingHost=el('div',undefined,'regulatory-reading-panel');
      readingTitle=el('h2','法规对照');
      readingDrawer=window.WorkspaceDrawers.create({id:'regulatory-reading-drawer',title:readingTitle,content:readingHost});
    }
    readingTitle.textContent=title;
    readingDrawer.open({trigger});
    readingDrawer.body.scrollTop=0;
    return ++readingRequest;
  }
  function openRegulation(project,doc,trigger){
    const request=openReadingPanel(doc.metadata?.title||doc.metadata?.source_file||'资料关联',trigger);
    return renderDocument(readingHost,{doc,project,
      accepts:()=>request===readingRequest&&readingDrawer.dialog.open&&project===current});
  }
  window.RegulatoryComparison={renderDocument,renderReviews,openRegulation};
})();
