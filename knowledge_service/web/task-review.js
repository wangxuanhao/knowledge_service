// 待审核任务摘要按项目读取，接受或拒绝关系须走显式的审核动作。
/* Project-scoped task summaries and explicit ontology relation review. */
(() => {
  const states={queued:'排队中',running:'处理中',completed:'已完成',failed:'失败',interrupted:'已中断',cancelled:'已取消'};
  const kinds={ingest:'文档解析',ingest_upload:'文档解析',neo4j_sync:'Neo4j 同步',ontology_publish:'本体发布',semantic_index:'检索索引构建',community_build:'社区构建'};
  const displayLog=line=>window.DisplayTime.formatLogLine(line);
  const safeTerm=type=>typeof term==='function'?term(type):String(type||'').split(/[\/#]/).pop();
  const safeLabel=type=>typeof labelOf==='function'?labelOf(type):safeTerm(type);
  const ontoName=t=>t.label_zh||((t.label&&t.label!==t.name)?t.label:'')||t.description||t.name||'';
  const typeHint=type=>{const primary=safeLabel(type),local=safeTerm(type);return primary===local?esc(primary):`${esc(primary)} <span class="subtle">${esc(local)}</span>`;};
  const reviewViews={
    facts:['知识事实审核','核对待入库的实体、关系和属性事实。'],
    exceptions:['本体约束复核','核对知识记录违反本体约束的原因，决定是否接受例外。'],
    history:['知识审核记录','查看已处理的知识事实和本体约束异常。'],
    regulatory:['法规映射审核','并排核对法规条款和平台规则，确认对应关系或拒绝候选。'],
  };
  const panel=document.createElement('div');panel.className='panel';
  panel.innerHTML='<div class="row"><button id="refresh-reviews" class="secondary">刷新列表</button><button id="review-ontology" class="secondary">前往本体建模 ↗</button></div><nav class="review-view-tabs" aria-label="审核视图"><button id="review-view-facts" type="button" aria-pressed="true">待审核事实</button><button id="review-view-exceptions" type="button" class="secondary" aria-pressed="false">约束异常</button><button id="review-view-history" type="button" class="secondary" aria-pressed="false">知识审核记录</button><button id="review-view-regulatory" type="button" class="secondary" aria-pressed="false">法规映射</button></nav><label id="review-kind-wrap">事实类型<select id="review-kind"><option value="">全部事实</option><option value="entity">实体映射</option><option value="relation">关系事实</option><option value="attribute">属性事实</option></select></label><div id="relation-reviews"></div>';
  const reviewTitle=document.createElement('h2');reviewTitle.textContent=reviewViews.facts[0];
  const reviewDrawer=window.WorkspaceDrawers.create({id:'knowledge-review-drawer',title:reviewTitle,
    description:reviewViews.facts[1],content:panel,dismissOnBackdrop:false,
    onClose:()=>{generation++;}});
  $('review-view-regulatory').onclick=()=>setReviewView('regulatory');
  window.TaskReview={open({trigger,view,documentId=null}={}){
    regulatoryDocument=documentId;
    regulatoryViewState={};
    reviewDrawer.open({trigger});
    return setReviewView(view||'facts');
  }};
  // One knowledge-review surface owns multi-member conflict decisions. Graph
  // readers supply only the set identity; the server reloads exact CAS members.
  window.openAttributeConflictReview=async function(set,options={}) {
    const p=options.projectId||current,base='/api/projects/'+encodeURIComponent(p);
    if (!p || p!==current) throw new Error('项目已切换，请重新打开冲突审核。');
    const actorId=window.Auth?.user?.()?.id;
    const openedGeneration=generation,contextPage=window.WorkspaceContext?.page;
    const contextTicket=contextPage?window.WorkspaceContext?.ticket?.(p,contextPage):null;
    const scopeStamp=typeof scope==='function'?JSON.stringify(scope()):null;
    const reviewScope={include_unknown:true,...(options.scope?.known_at?{known_at:options.scope.known_at}:{})};
    const make=(tag,text)=>{const n=document.createElement(tag);if(text!==undefined)n.textContent=text;return n;};
    const dialog=make('dialog');dialog.className='entity-governance-dialog attribute-conflict-review';
    const title=make('h3','知识审核 · 属性冲突'),body=make('div'),feedback=make('p');feedback.setAttribute('role','status');
    const close=make('button','稍后处理');close.type='button';close.className='secondary';close.onclick=()=>{dialog.close();dialog.remove();};
    dialog.append(title,body,feedback,close);document.body.append(dialog);dialog.showModal();
    let exact;
    const active=()=>dialog.isConnected&&current===p&&generation===openedGeneration
      &&(!contextTicket||window.WorkspaceContext.accepts(contextTicket,p,contextPage))
      &&(scopeStamp===null||JSON.stringify(scope())===scopeStamp);
    const load=async()=>{
      body.textContent='正在读取冲突集合、版本和证据…';feedback.textContent='';
      try {
        // The sidebar filters are a navigation context. A decision must cover
        // the complete ledger membership, including other periods/platforms.
        await api(base+'/attribute-conflicts/'+encodeURIComponent(set.id)+'/read',options.scope||{});
        if(!active())return;
        exact=await api(base+'/attribute-conflicts/'+encodeURIComponent(set.id)+'/read',reviewScope);
        if(!active())return;
        body.replaceChildren(make('p',`属性 ${exact.predicate} · 集合修订 ${exact.version} · ${exact.state==='open'?'待审核':'已处理'}`),
          make('p','完整冲突集合，包含不同时间/平台范围'));
        const canReview=exact.state==='open'&&!options.scope?.known_at&&window.Auth?.isAdmin?.();
        if(exact.owner_available===false)body.append(make('p','实体来源已撤回，仅可拒绝冲突值'));
        const choices={},actions=make('div');actions.className='entity-governance-actions';
        const reason=make('textarea');reason.rows=3;reason.maxLength=2000;reason.placeholder='必填：逐值核对与生效区间的审核理由';
        for(const member of exact.members||[]) {
          const card=make('fieldset'),legend=make('legend',`${member.record_id} · 修订 ${member.version}`);
          const value=make('pre',typeof member.value_preview==='string'?member.value_preview:JSON.stringify(member.value_preview));
          card.append(legend,value,make('p',`${member.datatype||''} · ${window.DisplayTime.format(member.valid_from,"未知起点")} — ${window.DisplayTime.format(member.valid_until,"未知终点")}`));
          card.append(make('p','适用范围：'+['platforms','businesses','audiences'].map((key,index)=>{
            const dimension=member.applicability?.[key];return ['平台','业务','受众'][index]+' '+
              (dimension?.mode==='specific'?dimension.values.join('、'):dimension?.mode==='all'?'通用':'待确认');
          }).join('；')));
          const detail=make('button','查看完整值及原文来源');detail.type='button';detail.className='secondary';
          detail.onclick=async()=>{
            if(!active()||detail.disabled)return;
            detail.disabled=true;
            try {
              const memberBase=base+'/attribute-conflicts/'+encodeURIComponent(set.id)+'/members/'+encodeURIComponent(member.record_id);
              const request={...reviewScope,expected_version_id:member.version_id};
              const full=await api(memberBase+'/read',request);
              if(!active())return;value.textContent=typeof full.value==='string'?full.value:JSON.stringify(full.value);
              const evidence=make('div');evidence.className='attribute-conflict-evidence';let cursor=null;
              const more=make('button','读取来源');more.type='button';more.className='secondary';
              const sources=async()=>{
                if(!active()||more.disabled)return;
                more.disabled=true;feedback.textContent='';
                try {
                  const page=await api(memberBase+'/sources',{...request,cursor,limit:10});
                  if(!active())return;
                  for(const source of page.sources||[]) {
                    const frozen=make('article');frozen.append(make('b',source.document_title||source.document_id||'人工声明'),
                      make('small',`文档版本 ${source.document_version_id||'无'} · 断言 ${source.assertion_id} · 决策 ${source.decision_version}`),make('pre',source.quote||'未提供原文引文'));
                    if(source.quote_truncated)frozen.append(make('small','引文仅显示前2000字；可定位冻结原文查看完整证据。'));
                    if(source.document_version_id&&window.SourceReader){const open=make('button','定位冻结原文');open.type='button';open.className='secondary button-inline-action';open.onclick=()=>window.SourceReader.open({projectId:p,versionId:source.document_version_id,location:source,focusText:source.quote,assertionId:source.assertion_id});frozen.append(open);}
                    evidence.append(frozen);
                  }
                  cursor=page.next_cursor||null;more.hidden=!cursor;more.textContent='更多来源';
                } catch(error){feedback.textContent=error.message;more.textContent='重试来源';}
                finally{more.disabled=false;}
              };
              more.onclick=sources;
              card.append(evidence,more);await sources();detail.hidden=true;
            }catch(error){feedback.textContent=error.message;}finally{detail.disabled=false;}
          };card.append(detail);
          if(!canReview){body.append(card);continue;}
          for(const [decision,label] of [['accept','接受此值'],['reject','拒绝此值']]) {
            const field=make('label'),radio=make('input');radio.type='radio';radio.name='conflict-'+member.record_id;
            radio.disabled=exact.state!=='open'||decision==='accept'&&exact.owner_available===false;
            radio.onchange=()=>{choices[member.record_id]={...(choices[member.record_id]||{}),decision};};field.append(radio,make('span',label));card.append(field);
          }
          const ranges=make('details');ranges.append(make('summary','审核修正生效区间（可选）'));
          for(const key of ['valid_from','valid_until']) {const label=make('label',key==='valid_from'?'生效起点':'失效终点'),input=make('input');input.type='datetime-local';
            input.onchange=()=>{choices[member.record_id]={...(choices[member.record_id]||{}),[key]:input.value?new Date(input.value).toISOString():null};};label.append(input);ranges.append(label);}
          card.append(ranges);body.append(card);
        }
        if(canReview){
          const submit=make('button','提交集合审核');submit.type='button';submit.onclick=async()=>{
            try {
              if(!active())throw new Error('项目已切换，请重新打开冲突审核。');
              if(!window.Auth?.isAdmin?.()||window.Auth?.user?.()?.id!==actorId)throw new Error('审核身份已变化，请重新打开冲突审核。');
              const payload=window.EntityGovernance.conflictDecisionPayload(exact,choices,reason.value);submit.disabled=true;
              const result=await api(base+'/attribute-conflicts/'+encodeURIComponent(exact.id)+'/resolve',payload);
              if(!active())return;feedback.textContent='冲突集合已处理；正式知识和索引更新已进入事务队列。';
              await window.KnowledgeChanges?.notify({projectId:p,records:result.records||[],kind:'attribute-conflict'});
              dialog.close();dialog.remove();
              if(typeof status==='function')status('属性冲突集合已处理；索引更新已进入持久队列。');
              try{await options.onResolved?.(result);}catch(error){if(typeof status==='function')status('审核已提交；详情刷新失败，请刷新视图：'+error.message,true);}
            }catch(error){feedback.textContent=error.message+'；如版本变化，请关闭后重新打开并核对。';}finally{submit.disabled=false;}
          };actions.append(submit);body.append(reason,actions);
        }
      }catch(error){if(active()){body.replaceChildren(make('p','冲突集合读取失败：'+error.message));const retry=make('button','重试');retry.type='button';retry.onclick=load;body.append(retry);}}
    };
    await load();return dialog;
  };
  $('review-ontology').onclick=()=>showTab('ontology-model');
  $('review-kind').onchange=()=>reviews();
  let reviewView='facts',regulatoryDocument=null,regulatoryViewState={};
  let generation=0,projectGeneration=0;
  async function reviews(){
    const p=current,serial=++generation,host=$('relation-reviews');
    if(!p){host.textContent='请先选择项目';return;}
    $('review-kind-wrap').hidden=reviewView!=='facts';
    if(reviewView==='regulatory'&&window.RegulatoryComparison)
      return window.RegulatoryComparison.renderReviews(host,p,()=>p===current&&serial===generation,regulatoryDocument,regulatoryViewState);
    host.textContent='正在读取审核清单…';
    try{
      const [data,ontology,health,conflictPage]=await Promise.all([api('/api/projects/'+encodeURIComponent(p)+'/reviews',undefined,'GET'),api('/api/projects/'+encodeURIComponent(p)+'/ontology',undefined,'GET').catch(()=>null),api('/api/health',undefined,'GET'),
        api('/api/projects/'+encodeURIComponent(p)+'/attribute-conflicts',{limit:20}).catch(error=>({error:error.message}))]);
      if(p!==current||serial!==generation)return;
      if(!health.capabilities?.includes('typed_reviews')){host.textContent='当前仍是旧版后端。请先重启 8100 服务，再刷新本页，启用实体、关系和属性审核。';return;}
      const filter=$('review-kind').value,all=data.reviews||[];
      const isPending=row=>['pending','contradicting'].includes(row.status);
      const factQueue=all.filter(row=>isPending(row)&&row.kind!=='validation');
      const exceptionQueue=all.filter(row=>isPending(row)&&row.kind==='validation');
      const done=all.filter(row=>!isPending(row));
      const items=(reviewView==='facts'?factQueue:reviewView==='exceptions'?exceptionQueue:done)
        .filter(row=>reviewView!=='facts'||!filter||(row.kind||'relation')===filter);
      const pending=reviewView==='history'?[]:items;
      const labels={validation:'本体异常',entity:'实体映射',relation:'关系事实',attribute:'属性事实'};
      $('review-view-facts').textContent=`待审核事实 ${factQueue.length}`;$('review-view-exceptions').textContent=`约束异常 ${exceptionQueue.length}`;$('review-view-history').textContent=`知识审核记录 ${done.length}`;$('review-kind-wrap').hidden=reviewView!=='facts';
      if(!ontology){host.innerHTML='<p class="subtle">本项目尚未发布本体。可继续开放发现并累计候选。到「本体建模层」核对候选，将所需定义加入草案后审核发布。符合条件的关联候选可随发布入图。</p><button id="reviews-goto-discovery">前往本体建模层 ↗</button>';host.querySelector('#reviews-goto-discovery').onclick=()=>showTab('ontology-model');return;}
      if(reviewView==='history'){
        host.innerHTML=`<p>已处理 ${done.length} 条 · 当前本体 ${esc(ontology.id)}</p>`+(done.length?done.map(r=>`<p>${esc(labels[r.kind||'relation'])} · ${esc(r.document_title)} · ${esc(r.path_label||safeLabel(r.proposed_type)||safeLabel(r.predicate)||'')} · ${r.kind==='validation'?(r.resolution==='accepted_exception'?'已确认例外':'需整改'):(r.status==='approved'?'已批准':'已拒绝')} · ${esc(r.target_type||'')} · ${esc(r.note)} · ${esc(window.DisplayTime.format(r.reviewed_at))}</p>`).join(''):'<p class="subtle">暂无已处理记录。</p>');return;
      }
      host.innerHTML=`<p>${reviewView==='facts'?'待审核事实':'待处理约束异常'} ${pending.length} 条 · 当前本体 ${esc(ontology.id)}</p>`+pending.map((r,i)=>{
        const kind=r.kind||'relation',terms=ontology.summary[{entity:'classes',relation:'relations',attribute:'attributes'}[kind]]||[];
        const heading=kind==='validation'?`${esc(r.text||r.record_id||'图谱记录')} · ${esc(r.path_label||safeLabel(r.path)||'图级约束')}`:kind==='entity'?`${esc(r.text)} · ${typeHint(r.proposed_type)}`:kind==='attribute'?`${esc(r.subject)} · ${typeHint(r.proposed_type)} = ${esc(JSON.stringify(r.value))}`:`${esc(r.subject)} → ${typeHint(r.predicate)} → ${esc(r.object)}`;
        const issues=(r.constraint_issues||[]).map(x=>`${x.endpoint==='subject_id'?'主语':'宾语'}：实际 ${safeLabel(x.actual_type)}，期望 ${x.expected_types.map(safeLabel).join(' / ')}`).join('；');
        const proposed=r.proposed_type||r.predicate||'';
        const changeKind={entity:'class',relation:'relation',attribute:'attribute'}[kind],domainType=r.entity_type||r.subject_type||'',rangeType=r.object_type||'';
        const optionsFor=selected=>(ontology.summary.classes||[]).map(x=>`<option value="${esc(x.id)}" ${x.id===selected?'selected':''}>${esc(x.label)}</option>`).join('');
        const classOptions=optionsFor('');
        const changeState=r.ontology_change?`<p class="ontology-revalidation">本体草案已批准 · ${esc(r.ontology_change.status)} · ${esc(r.ontology_change.issues?.join('；')||'可继续映射审核')}</p>`:'';
        const validationDetails=kind==='validation'?`<div class="constraint-exception"><b>限制：${esc(r.constraint||'SHACLConstraint')}</b><span>字段 / 关系：${esc(r.path_label||r.path||'图级约束')}</span><span>级别：${esc(r.severity||'Violation')}</span><span>实际值：${esc(r.actual_value??'缺失')}</span><p>${esc(r.message)}</p></div>`:'';
        const mapping=kind==='validation'?'':r.status==='contradicting'?`<p class="subtle">冲突属性已锁定：${esc(safeLabel(r.conflict_predicate||r.target_type))}</p>`:`<label>映射到当前本体${labels[kind]}<select class="review-target"><option value="">请选择，不自动匹配</option>${terms.map(t=>`<option value="${esc(t.id)}" ${t.id===r.target_type||t.id===r.proposed_type||t.id===r.ontology_change?.target_type?'selected':''}>${esc(ontoName(t))} · ${esc(t.name)}</option>`).join('')}</select></label>`;
        const actions=kind==='validation'?'<button data-action="approve">确认例外</button><button data-action="reject" class="secondary">标记需整改</button>':r.status==='contradicting'&&r.conflict?.code==='attribute_max_count_one'?'<button data-action="reject" class="secondary">保留旧值/拒绝候选</button><button data-action="approve_replace">接受新值</button>':`<button data-action="approve" ${r.blocked?'disabled':''}>批准并写入</button><button data-action="reject" class="secondary">拒绝</button><button data-action="propose" class="secondary">申请本体变更</button>`;
        const existingOptions=terms.map(t=>`<option value="${esc(t.id)}" ${t.id===r.proposed_type||t.id===r.ontology_change?.target_type?'selected':''}>${esc(ontoName(t))} · ${esc(t.name)}</option>`).join('');
        const changeEditor=kind==='validation'?'':`<details class="ontology-change-editor"><summary>本体变更草案</summary><div class="change-fields"><label>操作<select class="change-operation"><option value="add">新增定义</option><option value="update">调整现有定义</option></select></label><label class="change-existing-label" hidden>要调整的现有术语<select class="change-existing"><option value="">请选择现有术语</option>${existingOptions}</select></label><label>技术标识 IRI<input class="change-uri-preview" value="保存时由后端根据名称生成" readonly></label><label>显示名称<input class="change-label" value="${esc(proposed)}"></label><label>中文名称<input class="change-label-zh" maxlength="200"></label><label>定义说明<input class="change-description" placeholder="该术语表达什么"></label>${kind==='entity'?`<label>父类<select class="change-parent"><option value="">不指定</option>${classOptions}</select></label>`:`<label>定义域<select class="change-domain"><option value="">不指定</option>${optionsFor(domainType)}</select></label><label>值域<select class="change-range"><option value="">不指定</option>${kind==='attribute'?'<option value="http://www.w3.org/2001/XMLSchema#string">字符串</option><option value="http://www.w3.org/2001/XMLSchema#integer">整数</option><option value="http://www.w3.org/2001/XMLSchema#decimal">小数</option><option value="http://www.w3.org/2001/XMLSchema#boolean">布尔值</option>':optionsFor(rangeType)}</select></label>`}<label class="change-rationale">变更理由<input maxlength="2000" placeholder="为什么现有本体无法表达这条知识"></label><button data-submit-proposal>提交草案</button></div></details>`;
        return `<article class="review-item ${kind==='validation'?'validation-review':''}" data-review="${i}"><small>${labels[kind]}</small><h3>${heading}</h3><p>${esc(r.document_title)} · ${esc(r.reason)}</p>${validationDetails}${issues?`<p class="constraint-conflict">${esc(issues)}</p>`:''}${r.conflict?.code==='attribute_max_count_one'?`<p class="constraint-conflict">该属性为单值字段，候选值与当前正式属性冲突。${r.status==='contradicting'?'请选择保留旧值或接受新值。':'普通批准只会登记冲突，不会覆盖或写入候选值。'}</p>`:''}${changeState}<small>抽取本体 ${esc(r.ontology_id)} · 原文字符 ${r.start_char}–${r.end_char}</small>${r.blocked?'<p class="error">关联实体尚未入图或已删除，请先审核实体；拒绝实体不会自动拒绝这些依赖候选。</p>':''}<details><summary>查看原文证据</summary><pre>${esc(r.attribute_evidence||r.evidence)}</pre></details>${kind==='attribute'?`<details><summary>当前正式属性值</summary><pre>${esc(JSON.stringify(r.current_values||[],null,2))}</pre></details>`:''}${mapping}<label>审核理由（必填）<input class="review-note" maxlength="2000" placeholder="填写确认例外、整改或知识审核理由"></label><div class="review-actions">${actions}</div>${changeEditor}</article>`;
      }).join('');
      const showConflicts=reviewView==='facts'&&(!filter||filter==='attribute')&&
        (conflictPage.error||conflictPage.conflict_sets?.length||conflictPage.next_cursor);
      if(!pending.length&&!showConflicts)host.insertAdjacentHTML('beforeend','<p class="subtle">当前视图没有待处理事项。</p>');
      if(showConflicts){
        const make=(tag,text)=>{const node=document.createElement(tag);if(text!==undefined)node.textContent=text;return node;};
        const section=make('section'),list=make('ul'),feedback=make('p');
        section.className='review-conflicts';list.className='review-conflict-list';
        feedback.className='error review-conflict-feedback';feedback.setAttribute('role','status');
        let cursor=conflictPage.next_cursor||null;
        const appendSets=page=>{
          for(const set of page.conflict_sets||[]){
            const row=make('li'),info=make('div');
            const title=make('strong',safeLabel(set.predicate)||set.predicate);
            const meta=make('small',`${set.entity_id} · ${set.members.length} 个冲突值 · 集合修订 ${set.version}`);
            const open=make('button',window.Auth?.isAdmin?.()?'处理属性冲突集合':'查看属性冲突证据');open.type='button';open.className='secondary';
            open.onclick=()=>{if(p!==current||serial!==generation)return;return window.openAttributeConflictReview(set,{projectId:p,onResolved:reviews});};
            info.append(title,meta);row.append(info,open);list.append(row);
          }
        };
        appendSets(conflictPage);
        if(conflictPage.error)feedback.textContent='冲突集合读取失败：'+conflictPage.error+'。请刷新审核重试。';
        const more=make('button','更多属性冲突集合');more.type='button';more.className='secondary';more.hidden=!cursor;
        more.onclick=async()=>{
          more.disabled=true;feedback.textContent='';
          try{
            const page=await api('/api/projects/'+encodeURIComponent(p)+'/attribute-conflicts',{limit:20,cursor});
            if(p!==current||serial!==generation)return;
            appendSets(page);cursor=page.next_cursor||null;more.hidden=!cursor;
          }catch(error){feedback.textContent='读取失败：'+error.message+'。可再次点击更多重试。';}
          finally{more.disabled=false;}
        };
        section.append(make('h3','属性冲突集合'),list,feedback,more);host.append(section);
      }
      host.querySelectorAll('[data-review]').forEach(article=>{
        const r=pending[Number(article.dataset.review)];
        const operation=article.querySelector('.change-operation'),existingLabel=article.querySelector('.change-existing-label');
        if(operation&&existingLabel){
          const existing=article.querySelector('.change-existing'),preview=article.querySelector('.change-uri-preview');
          const syncChangeTarget=()=>{const updating=operation.value==='update';existingLabel.hidden=!updating;preview.value=updating?(existing.value||'请选择现有术语'):'保存时由后端根据名称生成';};
          operation.onchange=syncChangeTarget;existing.onchange=syncChangeTarget;syncChangeTarget();
        }
        if(r.source_changed){
          article.querySelector('h3').insertAdjacentHTML('afterend','<p class="error">原文已变更。下方保留抽取时片段，不能直接批准，请重新提取。</p>');
          const approve=article.querySelector('[data-action="approve"], [data-action="approve_replace"]');if(approve)approve.disabled=true;
        }
      });
      host.querySelectorAll('[data-action]').forEach(button=>button.onclick=async()=>{
        const article=button.closest('[data-review]'),r=pending[Number(article.dataset.review)];
        if(button.dataset.action==='propose'){
          const editor=article.querySelector('.ontology-change-editor');editor.open=true;editor.scrollIntoView?.({behavior:'smooth',block:'nearest'});return;
        }
        const note=article.querySelector('.review-note').value.trim(),target=article.querySelector('.review-target')?.value||(r.status==='contradicting'?(r.conflict_predicate||r.target_type):'');
        if(!note){status('请填写审核理由',true);return;}
        if(['approve','approve_replace'].includes(button.dataset.action)&&r.kind!=='validation'&&!target){status('请选择要映射的本体定义',true);return;}
        if(p!==current)return;
        article.querySelectorAll('button').forEach(b=>b.disabled=true);
        try{
          await api('/api/projects/'+encodeURIComponent(p)+'/reviews/'+encodeURIComponent(r.document_id)+'/'+encodeURIComponent(r.id),{action:button.dataset.action,target_type:target,note,expected_version:r.document_version,expected_ontology_id:ontology.id,expected_entity_version:r.entity_version||null,expected_attribute_versions:Object.fromEntries((r.conflict?.current_values||[]).map(value=>[value.record_id,value.version]))});
          if(p===current){status(r.kind==='validation'?(button.dataset.action==='approve'?'已确认本体例外；知识保持不变。':'已标记需整改；知识保持不变。'):(button.dataset.action==='approve_replace'?'已接受新值并取代旧属性。':button.dataset.action==='approve'?'知识已写入；重新检索可查看，Neo4j 需重新同步。':'已拒绝，原图未改动。'));await reviews();}
        }catch(error){status(error.message,true);article.querySelectorAll('button').forEach(b=>b.disabled=['approve','approve_replace'].includes(b.dataset.action)&&(r.blocked||r.source_changed));}
      });
      host.querySelectorAll('[data-submit-proposal]').forEach(button=>button.onclick=async()=>{
        const article=button.closest('[data-review]'),r=pending[Number(article.dataset.review)],editor=button.closest('.ontology-change-editor');
        const kind={entity:'class',relation:'relation',attribute:'attribute'}[r.kind||'relation'];
        const operation=editor.querySelector('.change-operation').value;
        const body={document_id:r.document_id,candidate_id:r.id,operation,
          kind,uri:operation==='update'?editor.querySelector('.change-existing').value:'',label:editor.querySelector('.change-label').value.trim(),label_zh:editor.querySelector('.change-label-zh').value.trim(),description:editor.querySelector('.change-description').value.trim(),
          rationale:editor.querySelector('.change-rationale input').value.trim(),expected_ontology_id:ontology.id,
          expected_document_version:r.document_version,parent:editor.querySelector('.change-parent')?.value||'',
          domain:editor.querySelector('.change-domain')?.value||'',range:editor.querySelector('.change-range')?.value||''};
        if((operation==='update'&&!body.uri)||!body.label||!body.rationale){status(operation==='update'?'请选择要调整的现有术语，并填写显示名称和变更理由':'请填写显示名称和变更理由',true);return;}
        button.disabled=true;
        try{await api('/api/projects/'+encodeURIComponent(p)+'/ontology-change-proposals',body);status('本体变更申请已提交；请到本体建模层审批并生成新版本。');await reviews();}
        catch(error){status(error.message,true);button.disabled=false;}
      });
    }catch(error){if(p===current&&serial===generation)host.textContent='审核清单读取失败：'+error.message;}
  }
  $('refresh-reviews').onclick=reviews;
  function setReviewView(view){
    reviewView=view;
    reviewTitle.textContent=reviewViews[view][0];
    $('knowledge-review-drawer-description').textContent=reviewViews[view][1];
    $('review-ontology').hidden=view==='regulatory'||view==='history';
    for(const type of Object.keys(reviewViews)){
      const control=$('review-view-'+type),selected=type===view;
      control.setAttribute('aria-pressed',String(selected));
      control.className=selected?'':'secondary';
    }
    return reviews();
  }
  $('review-view-facts').onclick=()=>setReviewView('facts');
  $('review-view-exceptions').onclick=()=>setReviewView('exceptions');
  $('review-view-history').onclick=()=>setReviewView('history');
  async function refresh(){await jobList();}
  // 后台任务并入「项目与运行」的「后台任务」分区：进入该分区才刷新一次任务列表。
  window.RuntimeView?.on('jobs',()=>refresh().catch(e=>status(e.message,true)));
  const previousProjectChange=$('project').onchange;
  $('project').onchange=function(...args){previousProjectChange?.apply(this,args);generation++;projectGeneration++;if(!$('tab-jobs').classList.contains('hidden'))refresh().catch(e=>status(e.message,true));};
  let jobsGeneration=0;
  const taskActor=()=>window.Auth?.user?.()||null;
  const canReviewDiscovery=()=>Boolean(window.Auth?.isAdmin?.());
  function discoveryFollowup(job){
    const result=job.result,doc=result?.document,metadata=doc?.metadata||{};
    if(job.status!=='completed'||!(result?.discovery_candidates>0||metadata.discovery_candidates?.length>0))return null;
    const identity=value=>typeof value==='string'&&value.trim()?value:null;
    const runId=identity(result.run_id)||(metadata.extraction_mode==='discovery'?identity(metadata.run_id):null);
    const matchesRun=!metadata.run_id||metadata.run_id===runId;
    const discoveryDocument=metadata.extraction_mode==='discovery'
      ||metadata.readiness?.candidate_ready===true&&metadata.readiness?.graph_ready===false;
    const documentId=identity(doc?.id)&&(runId?matchesRun:discoveryDocument)?doc.id:null;
    return {runId,documentId,documentTitle:metadata.title||metadata.source_file||'',
      label:runId?'核对本次处理的候选':documentId?'核对这份资料当前发现候选':'核对项目当前发现候选'};
  }
  jobList=async()=>{
    const serial=++jobsGeneration,p=current,projectStamp=projectGeneration,actor=taskActor();
    const accepts=()=>serial===jobsGeneration&&projectStamp===projectGeneration&&p===current&&actor===taskActor();
    const watching=typeof wb!=='undefined'&&wb.jobs.size>0;
    const visible=!$('tab-jobs').classList.contains('hidden')&&!$('tab-runtime').classList.contains('hidden');
    const [result,scoped]=await Promise.all([
      watching?api('/api/jobs',undefined,'GET'):Promise.resolve({jobs:[]}),
      visible&&p?api('/api/projects/'+encodeURIComponent(p)+'/jobs',undefined,'GET').catch(error=>({error})):Promise.resolve({jobs:[]}),
    ]);
    if(!accepts())return result.jobs;
    if(!visible||$('tab-jobs').classList.contains('hidden')||$('tab-runtime').classList.contains('hidden'))return result.jobs;
    if(scoped.error){
      $('tasks').innerHTML=`<p class="runtime-task-message error" role="alert">任务列表读取失败：${esc(scoped.error.message)}</p>`;
      return result.jobs;
    }
    const open=new Set([...$('tasks').querySelectorAll('details[open]')].map(d=>d.dataset.key));
    // Preserve each open log panel's scroll position across the full re-render; follow the
    // newest line only when the reader was already at the bottom.
    const scrollState={};
    $('tasks').querySelectorAll('details[data-key]').forEach(d=>{const pre=d.querySelector('pre');if(pre)scrollState[d.dataset.key]={top:pre.scrollTop,atBottom:pre.scrollHeight-pre.scrollTop-pre.clientHeight<8};});
    const statusPriority={running:0,queued:1};
    const jobs=[...scoped.jobs].sort((a,b)=>(statusPriority[a.status]??2)-(statusPriority[b.status]??2));
    const followups=jobs.map(discoveryFollowup);
    $('tasks').innerHTML=jobs.map((j,index)=>{
      const logs=j.logs||[],last={};
      for(const line of logs){
        if(/仍在等待|处理失败/.test(line))continue;
        const group=/已复用解析切片/.test(line)?'切片复用':/实体抽取/.test(line)?'实体抽取':/关系抽取/.test(line)?'关系抽取':/待审核|等待审核/.test(line)?'关系审核':/LLM|抽取模块/.test(line)?'模型配置':/片段 \d/.test(line)?'切片处理':/融合|消歧/.test(line)?'消歧融合':/校验/.test(line)?'本体校验':/向量化/.test(line)?'向量化':/落库|提交/.test(line)?'保存':/切片/.test(line)?'切片准备':'任务';
        last[group]=line;
      }
      const kind=kinds[j.kind]||j.kind||'后台任务';
      const documentTask=['ingest','ingest_upload'].includes(j.kind);
      const title=(documentTask&&(j.result?.document?.metadata?.title||logs.find(l=>l.includes('文档开始 · '))?.split('文档开始 · ')[1]?.split(' · ')[0]))||kind;
      const metadata=[title!==kind?kind:'','任务 #'+j.id.slice(0,8),j.created_at?window.DisplayTime.format(j.created_at):''].filter(Boolean).join(' · ');
      const key=j.id+'-raw';
      const action=['queued','running'].includes(j.status)?'cancel':
        ['failed','interrupted'].includes(j.status)?'retry':j.status==='cancelled'?'resume':null;
      const jobControl=action&&Object.hasOwn(j,'payload')?
        `<div class="admin-only"><button type="button" class="secondary" data-job-action="${action}" data-job-id="${esc(j.id)}">${{cancel:'取消任务',retry:'重试任务',resume:'重新排队'}[action]}</button></div>`:'';
      const documentId=j.result?.document?.id||j.result?.document_id;
      const controls=jobControl+(documentId?`<button type="button" class="secondary" data-job-document="${esc(documentId)}">查看资料</button>`:'');
      const resultSummary=documentTask&&j.result?(window.IngestResultSummary?.text(j.result)||'结果摘要尚未就绪，请刷新页面。'):'';
      const followup=followups[index],discoveryAction=followup&&canReviewDiscovery()
        ?`<p class="admin-only"><button type="button" class="secondary" data-open-discovery="${index}">${esc(followup.label)}</button>${!followup.runId&&!followup.documentId?' <span class="subtle">显示当前项目全部发现候选，不按本次任务筛选</span>':''}</p>`:'';
      const stage=j.failed_stage||j.stage;
      const progress=Math.min(100,Math.max(0,Number(j.progress)||0));
      const diagnostics=[j.elapsed_seconds!=null?`已运行 ${j.elapsed_seconds} 秒`:'',
        j.heartbeat_at?`最近心跳 ${window.DisplayTime.format(j.heartbeat_at)}（北京时间）`:''].filter(Boolean).join(' · ');
      return `<article class="runtime-task task-summary" data-task-id="${esc(j.id)}">
        <header class="runtime-task-header">
          <div class="runtime-task-identity">
            <h4 class="runtime-task-title">${esc(title)}</h4>
            <p class="runtime-task-meta" title="${esc(j.id)}">${esc(metadata)}</p>
          </div>
          <span class="runtime-task-status" data-status="${esc(j.status)}">${esc(states[j.status]||j.status)}</span>
        </header>
        <div class="runtime-task-progress">
          <progress aria-label="阶段进度" max="100" value="${progress}"></progress>
          <span title="表示处理阶段的进度">阶段进度 ${progress}%</span>
        </div>
        ${stage?`<p class="runtime-task-context">${j.failed_stage?'失败阶段：':''}${esc(stage)}</p>`:''}
        ${j.error?`<p class="runtime-task-context error">错误：${esc(j.error)}</p>`:''}
        ${resultSummary?`<p class="task-result-summary">${esc(resultSummary)}</p>`:''}
        ${controls?`<div class="runtime-task-actions">${controls}</div>`:''}
        ${j.result?.pending_reviews?`<p class="runtime-task-context">本次产生 ${j.result.pending_reviews} 条知识候选。<button data-open-review class="secondary">前往知识审核 ↗</button></p>`:''}
        ${discoveryAction}
        ${Object.keys(last).length?`<details data-key="${esc(j.id)}-stages" ${open.has(j.id+'-stages')?'open':''}>
          <summary>阶段记录（${Object.keys(last).length} 组）</summary>
          <ul>${Object.entries(last).map(([group,line])=>`<li><b>${group}</b> · ${esc(displayLog(line))}</li>`).join('')}</ul>
        </details>`:''}
        ${logs.length||diagnostics||j.worker_stack||j.failure_stack?`<details data-key="${esc(key)}" ${open.has(key)?'open':''}>
          <summary>完整日志与执行位置（${logs.length} 条）</summary>
          ${diagnostics?`<p class="runtime-task-context">${esc(diagnostics)}</p>`:''}
          <pre>${esc(logs.map(displayLog).join('\n'))}${j.worker_stack?'\n\n线程位置\n'+esc(j.worker_stack.join('\n')):''}${j.failure_stack?'\n\n失败位置\n'+esc(j.failure_stack.join('\n')):''}</pre>
        </details>`:''}
      </article>`;
    }).join('')||`<p class="runtime-task-message">${p?'当前项目暂无任务。':'请先选择项目。'}</p>`;
    $('tasks').querySelectorAll('details[data-key]').forEach(d=>{const pre=d.querySelector('pre'),state=scrollState[d.dataset.key];if(pre&&state)pre.scrollTop=state.atBottom?pre.scrollHeight:state.top;});
    $('tasks').querySelectorAll('[data-open-review]').forEach(button=>button.onclick=()=>{
      if(accepts())return window.TaskReview.open({trigger:button});
    });
    $('tasks').querySelectorAll('[data-job-document]').forEach(button=>button.onclick=async()=>{
      if(!accepts())return;
      try{
        await window.KnowledgeNavigation.open('sources',{projectId:p});
        if(accepts()&&!$('tab-sources').classList.contains('hidden'))await window.selectSource(button.dataset.jobDocument);
      }catch(error){if(accepts())status(error.message,true);}
    });
    $('tasks').querySelectorAll('[data-open-discovery]').forEach(button=>button.onclick=async()=>{
      if(!accepts()||!canReviewDiscovery())return;
      const followup=followups[Number(button.dataset.openDiscovery)];if(!followup)return;
      try{
        if(!window.KnowledgeNavigation?.open||!window.OntologyIntake?.open)throw Error('候选核对模块尚未就绪，请刷新页面。');
        await window.KnowledgeNavigation.open('ontology-model',{projectId:p});
        if(!accepts()||!canReviewDiscovery())return;
        const args={projectId:p,trigger:button};
        if(followup.runId)args.runId=followup.runId;
        if(followup.documentId){args.documentId=followup.documentId;args.documentTitle=followup.documentTitle;}
        await window.OntologyIntake.open(args);
      }catch(error){if(accepts())status(error.message,true);}
    });
    $('tasks').querySelectorAll('[data-job-action]').forEach(button=>button.onclick=async()=>{
      button.disabled=true;
      try{
        const job=await api('/api/jobs/'+encodeURIComponent(button.dataset.jobId)+'/'+button.dataset.jobAction,{},'POST');
        if(['queued','running'].includes(job.status)&&typeof wb!=='undefined')wb.jobs.set(job.id,job);
        status(job.status==='cancelled'?'取消已受理，将在下一处理检查点停止；已提交知识保留。':'任务已重新排队。');
        await jobList();
      }catch(error){button.disabled=false;status(error.message,true);}
    });
    return result.jobs;
  };
  bind('load-jobs',refresh);
})();
