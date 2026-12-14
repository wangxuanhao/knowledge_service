// 审核单元以定义 IRI 标识。客户端展示分组，实际应裁决的操作成员以服务端返回为准。
/* A review unit is one exact definition IRI. The server owns operation membership. */
(function(root,factory){
  if(typeof module==='object'&&module.exports)module.exports=factory(require('./ontology-draft-data.js'));
  else root.OntologyReview=factory(root.OntologyDraftData);
})(typeof window==='undefined'?globalThis:window,function(draftData){
  'use strict';
  const actions={create_term:'新增定义',add_parent:'添加父类',remove_parent:'移除父类',add_domain:'添加所属类型',
    remove_domain:'移除所属类型',add_range:'添加目标类型',remove_range:'移除目标类型',set_datatype:'修改数据类型',
    retire_term:'停用定义',restore_term:'恢复定义',add_annotation:'添加名称或说明',remove_annotation:'移除名称或说明'};
  const localName=value=>String(value||'').split(/[#/:]/).pop()||String(value||'未命名');
  const finalDecision=item=>['approve','reject'].includes(item.decision?.action);
  const canBulkApprove=item=>!finalDecision(item)&&item.batch_approvable_without_reason===true;
  function terms(draft){
    const ontology=draft.ontology?.summary||draft.ontology||{};
    return ['classes','relations','attributes'].flatMap((key,i)=>(ontology[key]||[]).map(term=>({...term,reviewKind:['实体类型','关系类型','属性'][i]})));
  }
  function knowledgeRules(draft,el,onOpenKnowledge){
    const bindings=draft?.source_context?.intake_bindings||[];
    const effects=draft?.source_context?.publication_effects?.summary;
    const bound=bindings.length&&bindings.every(row=>Array.isArray(row.selected_candidate_ids))
      ?new Set(bindings.flatMap(row=>row.selected_candidate_ids)).size:null;
    const selected=draft?.associated_knowledge?.selected??effects?.candidate_count??bound;
    if(selected===0||(selected==null&&!bindings.length&&!effects))return null;
    const rules=el('details','om-knowledge-rules');
    rules.append(el('summary',null,selected==null?'关联知识如何处理':`${selected} 条关联候选 · 查看处理规则`));
    const content=el('div','om-knowledge-rules-content'),list=el('dl');
    for(const [label,description] of [
      ['同名实体','复用类型只确定归类。同名实体会按各类型的身份规则核对，发布时不会仅凭名称合并。'],
      ['相同事实','关系按类型和两端实体比对，属性还会核对值与数据类型。适用范围和有效期一致时，可复用事实并保留来源。'],
      ['范围或值不同','适用范围或期间不同的事实可分别保留。同一范围、期间重叠的单值属性出现不同值时，需要核对冲突。'],
      ['失效与未知日期','到达登记的失效时间后，知识保留为历史参考。日期不明或来源有疑问时，有效性待核对。'],
    ])list.append(el('dt',null,label),el('dd',null,description));
    content.append(list,el('p',null,'发布时按最终获批的定义校验关联知识。实际新增、复用和跳过数量以发布回执为准。'));
    const batches=draft?.associated_knowledge?.per_batch||[];
    if(batches.length){
      const scope=el('ul','om-knowledge-batches');
      for(const [index,batch] of batches.entries()){
        scope.append(el('li',null,Number.isInteger(batch.selected)
          ?`纳入批次 ${index+1} · 明确选中 ${batch.selected} 条`
          :`纳入批次 ${index+1} · 选中条数待核对`));
      }
      content.append(scope);
    }
    if(onOpenKnowledge){
      const open=el('button','om-btn','查看关联知识');
      open.type='button';open.addEventListener('click',onOpenKnowledge);content.append(open);
    }
    rules.append(content);return rules;
  }
  function groupDefinitions(draft,plan){
    const catalog=new Map(terms(draft).map(term=>[term.id,term])),groups=new Map();
    for(const item of plan.items||[]){
      const iri=item.target_iri;if(!iri)continue;
      if(!groups.has(iri)){
        const term=catalog.get(iri)||{},creation=(draft.operations||[]).find(op=>op.target_iri===iri&&op.action==='create_term');
        const kind=creation?.after?.kind;
        groups.set(iri,{iri,label:term.label_zh||term.label||term.name||creation?.after?.label||localName(iri),
          identity:term.identity_policy,
          kind:term.reviewKind||({class:'实体类型',object_property:'关系类型',datatype_property:'属性'}[kind])||'定义',items:[]});
      }
      groups.get(iri).items.push(item);
    }
    return [...groups.values()].map(group=>{
      const pending=group.items.filter(item=>!finalDecision(item));
      return {...group,pending,blocked:pending.some(item=>item.approvable!==true),
        requiresReason:pending.some(item=>item.requires_reason),
        exception:pending.some(item=>!item.auto_approvable),
        approved:group.items.filter(item=>item.decision?.action==='approve').length,
        rejected:group.items.filter(item=>item.decision?.action==='reject').length};
    });
  }
  function createController({getContext,request,onSaved=()=>{},onChange=()=>{}}){
    const state={draft:null,plan:null,stage:null,groups:[],activeIri:null,filter:'pending',busy:false,loading:false,uncertain:false,error:'',sentBack:false};
    let closed=false,epoch=0,stamp=null;
    const copyContext=()=>({...getContext()});
    const same=(a,b)=>!!a&&!!b&&a.projectId===b.projectId&&a.draftId===b.draftId&&a.revision===b.revision&&!b.preview;
    const valid=(context,token)=>!closed&&token===epoch&&same(context,getContext());
    const notify=()=>{if(!closed)onChange(state);};
    const sameOperations=(left,right)=>JSON.stringify([left.ontology,left.operations])===JSON.stringify([right.ontology,right.operations]);
    function terminal(draft){
      state.draft=draft;state.plan=null;state.groups=[];state.activeIri=null;state.stage=null;state.uncertain=false;
      state.error='草案已结束，审核决定已保存。请关闭后查看草案记录。';
    }
    const visible=()=>state.groups.filter(group=>state.filter==='all'||(state.filter==='completed'? !group.pending.length:
      state.filter==='exceptions'?group.pending.length&&group.exception:group.pending.length));
    function select(iri){if(state.busy||state.loading)return;state.activeIri=iri;state.error='';notify();}
    function setFilter(filter){if(state.busy||state.loading)return;state.filter=filter;if(!visible().some(g=>g.iri===state.activeIri))state.activeIri=visible()[0]?.iri||null;notify();}
    function navigate(offset){const list=visible(),index=list.findIndex(g=>g.iri===state.activeIri);if(list.length)select(list[Math.max(0,Math.min(list.length-1,index+offset))].iri);}
    async function load(){
      if(closed||state.busy||getContext().preview)return;
      const context=copyContext(),token=++epoch;
      state.loading=true;state.error='';notify();
      try{
        const draft=await request('',undefined,'GET');
        if(!valid(context,token))return;
        if(draft.id!==context.draftId)throw Error('草案身份不一致，请关闭后重新打开。');
        if(draft.status!=='pending'){
          onSaved(draft);if(!closed&&token===epoch){stamp=copyContext();terminal(draft);}return;
        }
        if(draft.revision!==context.revision&&(!state.uncertain||!state.draft||draft.revision<context.revision||!sameOperations(state.draft,draft)))
          throw Error('草案已在其他位置更新，请关闭审核并刷新草案，核对新修订后再处理。');
        const [plan,stage]=await Promise.all([request('/review-plan',undefined,'GET'),request('/stage-availability',undefined,'GET')]);
        if(!valid(context,token))return;
        if(draft.revision!==plan.revision)throw Error('草案与审核计划修订不一致，请重新读取。');
        if(!draft.submitted_at||!plan.validation_fingerprint)throw Error('草案尚未提交，请返回草案核对。');
        onSaved(draft);
        if(closed||token!==epoch||!same({...context,revision:draft.revision},getContext()))return;
        stamp=copyContext();state.draft=draft;state.plan=plan;state.stage=stage;
        state.groups=groupDefinitions(draft,plan);state.uncertain=false;
        if(!visible().some(group=>group.iri===state.activeIri))state.activeIri=visible()[0]?.iri||null;
      }catch(error){if(valid(context,token)){state.error=error.message||String(error);state.uncertain=true;}}
      finally{if(!closed&&token===epoch){state.loading=false;notify();}}
    }
    async function save(route,body,next){
      if(closed||state.busy||state.loading)return;
      if(state.uncertain)throw Error('上次结果尚未确认，请先重新读取审核结果。');
      if(!same(stamp,getContext()))throw Error('项目、草案或修订已变化，请关闭后重新打开审核。');
      if(state.stage?.stages?.review?.allowed!==true)throw Error('服务端当前不允许审核，请重新读取条件。');
      const context=copyContext(),token=epoch,oldList=visible(),oldIndex=oldList.findIndex(g=>g.iri===state.activeIri);
      state.busy=true;state.error='';notify();
      let saved=false;
      try{
        const result=await request(route,{expected_revision:state.draft.revision,expected_ontology_id:state.draft.base_ontology_id,
          validation_fingerprint:state.plan.validation_fingerprint,acknowledged_warning_codes:[],...body},'POST');
        if(!valid(context,token))return;
        const approval=result?.approval;
        const draft=approval?draftData.applyBatchApproval(state.draft,result):result?.draft;
        if(!draft||draft.id!==context.draftId)throw Error('审核结果不完整，请重新读取确认。');
        if(!approval&&draft.status==='pending'&&!sameOperations(state.draft,draft))
          throw Error('草案定义已在其他位置更新，请关闭审核并刷新草案后再处理。');
        onSaved(draft);saved=true;
        stamp=copyContext();state.draft=draft;
        if(draft.status!=='pending'){
          terminal(draft);return;
        }
        if(!draft.submitted_at){
          // 退回继续编辑：本轮校验与提交已作废，工作区转为只读提示，等待关闭。
          state.sentBack=true;state.plan=null;state.groups=[];state.stage=null;
          state.busy=false;notify();return;
        }
        if(approval){
          const decisions=new Map(approval.decisions.map(row=>[row.operation_id,row]));
          const items=state.plan.items.map(item=>{
            const row=decisions.get(item.operation_id);
            return row?{...item,decision:{action:row.action,reason:row.reason,actor:row.actor,created_at:row.created_at}}:item;
          });
          state.plan={...state.plan,revision:draft.revision,fingerprint:null,items};
          state.groups=groupDefinitions(draft,state.plan);
          if(!visible().some(group=>group.iri===state.activeIri))state.activeIri=visible()[0]?.iri||null;
        }else{
          state.busy=false;await load();
        }
        if(closed||!same(stamp,getContext())||state.uncertain)return;
        if(next){
          const remaining=visible();
          const following=oldList.slice(oldIndex+1).find(old=>remaining.some(g=>g.iri===old.iri));
          state.activeIri=following?.iri||remaining[0]?.iri||null;
        }
      }catch(error){
        if(!closed&&(valid(context,token)||saved&&same(stamp,getContext()))){state.uncertain=true;state.error='审核结果未确认：'+(error.message||error);}
        throw error;
      }finally{if(!closed){state.busy=false;notify();}}
    }
    async function decide(action,{reason='',acknowledged=[],next=false}={}){
      if(!['approve','reject','request_changes'].includes(action))throw Error('无效审核操作');
      if(state.uncertain)throw Error('请先重新读取审核结果。');
      const group=state.groups.find(g=>g.iri===state.activeIri);if(!group)return;
      if(action==='request_changes'){
        if(!reason.trim())throw Error('请填写退回原因。');
        await save('/decisions/by-definition',{target_iri:group.iri,action,reason:reason.trim(),acknowledged_warning_codes:[]},false);
        return;
      }
      if(!group.pending.length)return;
      if(action==='approve'&&group.blocked)throw Error('此定义有校验阻断，请先修正后再批准。');
      if(!reason.trim()&&(action==='reject'||group.requiresReason))throw Error('请填写处理理由。');
      const codes=[...new Set([...(state.plan.warnings||[]),...group.pending.flatMap(item=>item.warnings||[])].map(w=>w.code).filter(Boolean))];
      if(codes.some(code=>!acknowledged.includes(code)))throw Error('请逐项确认相关警告。');
      await save('/decisions/by-definition',{target_iri:group.iri,action,reason:reason.trim(),acknowledged_warning_codes:acknowledged},next);
    }
    async function bulkApprove(){
      if(!(state.plan?.items||[]).some(canBulkApprove))return;
      await save('/decisions/batch-approve',{include_high_risk:true},true);
    }
    return {state,load,select,setFilter,navigate,visible,decide,bulkApprove,close(){closed=true;++epoch;}};
  }

  function open({host,getContext,request,onSaved,onOpenKnowledge}){
    const doc=host.ownerDocument,el=(tag,cls,text)=>{const node=doc.createElement(tag);if(cls)node.className=cls;if(text!=null)node.textContent=text;return node;};
    const dialog=el('dialog','om-definition-review');dialog.setAttribute('aria-labelledby','om-definition-review-title');
    const header=el('header','odr-header'),titleBox=el('div'),title=el('h2',null,'按定义审核');title.id='om-definition-review-title';
    titleBox.append(title);
    const button=(text,handler,cls='om-btn')=>{const node=el('button',cls,text);node.type='button';node.addEventListener('click',handler);return node;};
    const close=button('关闭',()=>dialog.close());header.append(titleBox,close);
    const summary=el('div','odr-summary'),summaryText=el('span'),progress=el('progress');
    progress.setAttribute('aria-label','变更审核进度');summary.append(summaryText,progress);
    const knowledge=el('div','odr-knowledge'),toolbar=el('div','odr-toolbar'),filter=el('select');filter.setAttribute('aria-label','审核范围');
    for(const [value,text] of [['pending','待审核定义'],['exceptions','需重点核对'],['completed','已完成定义'],['all','全部定义']]){
      const option=el('option',null,text);option.value=value;filter.append(option);
    }
    const feedback=el('p','odr-feedback');feedback.setAttribute('role','status');feedback.setAttribute('aria-live','polite');
    const body=el('div','odr-body'),list=el('nav','odr-list'),detail=el('article','odr-detail'),footer=el('footer','odr-footer');
    list.setAttribute('aria-label','定义列表');detail.tabIndex=0;
    const previous=button('上一项',()=>controller.navigate(-1)),following=button('下一项',()=>controller.navigate(1));
    const retry=button('重新读取',()=>{void controller.load();}),bulk=button('批量批准',()=>{void execute(()=>controller.bulkApprove());});
    bulk.title='批准当前草案中无警告、无阻断的待审变更（含高风险），无需填写理由';
    toolbar.append(filter,bulk,retry);body.append(list,detail);dialog.append(header,summary,knowledge,toolbar,feedback,body,footer);
    let reasonValue='',acknowledged=new Set(),shownIri=null,shownRevision=null,rulesDraft;
    const reason=el('textarea');reason.rows=2;reason.placeholder='说明批准或不批准的原因';reason.setAttribute('aria-label','处理理由');
    reason.addEventListener('input',()=>{reasonValue=reason.value;});
    async function execute(task){try{await task();}catch(error){feedback.textContent=controller.state.uncertain
      ?controller.state.error+' 请先重新读取审核结果。':error.message||String(error);}}
    const approve=button('批准此定义',()=>{void execute(()=>controller.decide('approve',{reason:reasonValue,acknowledged:[...acknowledged]}));});
    const approveNext=button('批准并下一项',()=>{void execute(()=>controller.decide('approve',{reason:reasonValue,acknowledged:[...acknowledged],next:true}));},'om-btn primary');
    const reject=button('不批准此定义',()=>{void execute(()=>controller.decide('reject',{reason:reasonValue,acknowledged:[...acknowledged]}));});
    const rejectNext=button('不批准并下一项',()=>{void execute(()=>controller.decide('reject',{reason:reasonValue,acknowledged:[...acknowledged],next:true}));});
    // 退回继续编辑：不批准之外的第三条路——不改任何定义，只把整份草案退回
    // 可编辑状态并作废本轮校验，便于改完重新校验提交。理由必填。
    const sendBack=button('退回继续编辑',()=>{void execute(()=>controller.decide('request_changes',{reason:reasonValue}));});
    const position=el('span','odr-position'),navigation=el('div','odr-navigation'),decisions=el('div','odr-decisions');
    navigation.append(previous,position,following);decisions.append(reject,rejectNext,approve,approveNext,sendBack);footer.append(navigation,decisions);
    function display(value,draft){
      if(value==null)return '—';if(Array.isArray(value))return value.map(v=>display(v,draft)).join('、')||'—';
      if(typeof value==='object')return Object.entries(value).filter(([k])=>!['fingerprint','operation_fingerprint'].includes(k)).map(([k,v])=>`${fields[k]||k}：${display(v,draft)}`).join('；')||'—';
      const names={'http://www.w3.org/2000/01/rdf-schema#label':'名称','http://www.w3.org/2000/01/rdf-schema#comment':'说明',
        class:'实体类型',relation:'关系类型',attribute:'属性',object_property:'关系类型',datatype_property:'属性',zh:'中文'};
      const term=terms(draft).find(t=>t.id===value);return term?.label_zh||term?.label||names[value]||String(value);
    }
    const fields={kind:'定义类别',label:'名称',label_zh:'中文名称',iri:'标识',value:'内容',predicate:'字段',datatype:'数据类型',language:'语言',lang:'语言',parent:'父类',domain:'所属类型',range:'目标类型',active:'启用状态',
      affected_records:'受影响记录',affected_assertions:'受影响断言',dependencies:'依赖',dependency_count:'依赖数量',record_count:'记录数量',assertion_count:'断言数量',count:'数量',descendants:'子类',references:'引用',entity_count:'实体数量',relation_count:'关系数量',attribute_count:'属性数量'};
    function render(state){
      const locked=state.busy||state.loading||state.uncertain,groups=controller.visible(),active=state.groups.find(g=>g.iri===state.activeIri);
      const draft=state.draft?.status==='pending'&&!state.sentBack?state.draft:null;
      if(draft!==rulesDraft){
        rulesDraft=draft;
        const rules=knowledgeRules(draft,el,onOpenKnowledge?()=>{dialog.close();onOpenKnowledge();}:null);
        if(rules)rules.open=knowledge.firstElementChild?.open||false;
        knowledge.replaceChildren(...(rules?[rules]:[]));
      }
      if(state.sentBack){
        // 退回后本轮校验已作废，草案回到可编辑态：这里只给明确出口，不再渲染审核项。
        dialog.setAttribute('aria-busy','false');
        summary.textContent='已退回继续编辑：本轮校验与提交已作废，草案回到可编辑状态。';
        feedback.textContent='关闭本窗口回编辑台修改；改完重新「校验并审核」再发布。';
        feedback.classList.remove('is-error');
        list.replaceChildren();
        detail.replaceChildren(el('div','odr-empty','已退回继续编辑。请关闭本窗口，在编辑台修改后重新校验并审核。'));
        bulk.disabled=true;retry.disabled=true;filter.disabled=true;
        approve.disabled=approveNext.disabled=reject.disabled=rejectNext.disabled=sendBack.disabled=true;
        return;
      }
      const pending=state.groups.filter(g=>g.pending.length).length,total=state.plan?.items.length||0,done=state.plan?.items.filter(finalDecision).length||0;
      const eligible=state.plan?.items.filter(canBulkApprove).length||0;
      dialog.setAttribute('aria-busy',String(state.busy||state.loading));
      summaryText.textContent=state.draft?`${state.groups.length} 个定义 · ${pending} 个待审核 · ${total} 项变更，已处理 ${done} 项`:'';
      progress.max=total||1;progress.value=done;progress.hidden=!state.draft;
      const gateReason=state.stage?.stages?.review?.allowed===false?state.stage.stages.review.reason||'当前审核条件未满足，请返回草案处理后重新读取。':'';
      feedback.textContent=state.busy?'正在保存审核决定…':state.loading?'正在读取审核结果…':state.error||gateReason||'';
      feedback.classList.toggle('is-error',!!state.error);filter.value=state.filter;filter.disabled=state.busy||state.loading;
      bulk.textContent=`批量批准（${eligible} 项变更）`;bulk.disabled=locked||!eligible||state.stage?.stages?.review?.allowed!==true;
      retry.disabled=state.busy||state.loading;list.replaceChildren();
      for(const group of groups){
        const row=button('',()=>controller.select(group.iri),'odr-row');row.disabled=state.busy||state.loading;row.setAttribute('aria-current',String(group.iri===state.activeIri));
        row.append(el('small',null,group.kind),el('strong',null,group.label),el('span',null,group.pending.length?`${group.pending.length} 项待审核${group.blocked?' · 有阻断':group.exception?' · 需核对':''}`:`已完成 · 批准 ${group.approved} / 不批准 ${group.rejected}`));list.append(row);
      }
      previous.disabled=locked||groups.findIndex(g=>g.iri===state.activeIri)<=0;following.disabled=locked||groups.findIndex(g=>g.iri===state.activeIri)>=groups.length-1;
      position.textContent=groups.length?`${groups.findIndex(g=>g.iri===state.activeIri)+1} / ${groups.length}`:'0 / 0';
      approve.disabled=approveNext.disabled=locked||!active?.pending.length||active.blocked||state.stage?.stages?.review?.allowed!==true;
      reject.disabled=rejectNext.disabled=locked||!active?.pending.length||state.stage?.stages?.review?.allowed!==true;
      // 退回编辑不要求还有待审核操作：已批准/已拒绝的定义同样可以退回重做。
      sendBack.disabled=locked||!active||state.stage?.stages?.review?.allowed!==true;
      if(shownIri!==state.activeIri||shownRevision!==state.draft?.revision){reasonValue='';acknowledged=new Set();shownIri=state.activeIri;shownRevision=state.draft?.revision;}
      detail.replaceChildren();
      if(!active){detail.append(el('div','odr-empty',state.loading?'正在加载定义…':state.error?'读取失败，点击「重新读取」重试。':'当前范围没有待处理的定义，可切换范围查看已完成内容。'));return;}
      detail.append(el('small','odr-kicker',active.kind),el('h3',null,active.label),el('p','odr-description',`本次审核 · ${active.pending.length} / ${active.items.length} 项变更待处理`));
      if(active.identity?.mode){
        const identity=active.identity,mode=identity.mode==='reference'?'可跨业务期间核对同一实体':'按范围和有效期区分';
        const keys=identity.keys?.length?` · 身份键 ${identity.keys.join('、')}`:' · 未配置身份键';
        detail.append(el('p','odr-identity',`实体身份规则 · ${identity.declared?'已声明':'默认'}${mode}${keys}`));
      }
      const reasonLabels={medium_risk:'中风险变更：请核对定义与适用范围',high_risk:'高风险变更：请核对影响范围',
        irreversible_action:'涉及停用等影响较大的操作',rebase_conflict:'与当前基线冲突，请先处理冲突',blocking_error:'校验未通过，请先修正相关问题',
        operation_warning:'此操作有警告，请确认影响',draft_warning_requires_acknowledgement:'草案有警告，需要逐项确认并填写理由',requires_review:'需要人工核对'};
      const riskReasons=[...new Set(active.items.flatMap(i=>i.reason_codes||[]))].filter(code=>code!=='low_risk_no_warning');
      if(riskReasons.length)detail.append(el('p','odr-risk-reasons',riskReasons.map(code=>reasonLabels[code]||code).join('；')+'。'));
      // 校验明细：把服务端校验报告里与本定义相关的错误与警告原样列出，
      // 审核人不必只凭“有阻断/有警告”的标签猜测具体问题。
      const errorDetails=[...new Set(active.items.flatMap(item=>(item.errors||[]).map(error=>`${error.code?error.code+'：':''}${error.message||error.code||''}`)).filter(Boolean))];
      const warningDetails=[...new Set([...(state.plan.warnings||[]),...active.items.flatMap(item=>item.warnings||[])].map(warning=>`${warning.code?warning.code+'：':''}${warning.message||warning.code||''}`).filter(Boolean))];
      if(errorDetails.length||warningDetails.length){
        const checks=el('section','odr-checks');
        checks.append(el('h4',null,`校验结果：${errorDetails.length} 项错误 · ${warningDetails.length} 项警告`));
        for(const text of errorDetails)checks.append(el('p','odr-check is-error',text));
        for(const text of warningDetails)checks.append(el('p','odr-check is-warning',text));
        detail.append(checks);
      }
      const warnings=new Map();
      for(const warning of [...(state.plan.warnings||[]),...active.items.flatMap(i=>i.warnings||[])]){
        const key=warning.code||warning.message;
        if(!warnings.has(key))warnings.set(key,{code:warning.code,messages:new Set()});
        warnings.get(key).messages.add(warning.message||warning.code);
      }
      for(const warning of warnings.values()){
        const label=el('label','odr-warning');
        if(warning.code){const check=el('input');check.type='checkbox';check.checked=acknowledged.has(warning.code);check.disabled=locked||!active.pending.length;
          check.addEventListener('change',()=>{if(check.checked)acknowledged.add(warning.code);else acknowledged.delete(warning.code);});label.append(check);}
        label.append(el('span',null,[...warning.messages].join('；')));detail.append(label);
      }
      const changes=el('div','odr-changes');
      for(const item of active.items){
        const operation=(state.draft.operations||[]).find(op=>op.id===item.operation_id),change=el('section','odr-change');
        change.append(el('h4',null,actions[item.action]||item.action),el('span','odr-change-state',finalDecision(item)?item.decision.action==='approve'?'已批准':'已不批准':item.approvable?'待审核':'校验阻断'));
        for(const error of item.errors||[])change.append(el('p','odr-error',error.message||error.code));
        if(item.risk==='high')change.append(el('p','odr-error','高风险变更：请核对影响。单独批准时须填写理由。'));
        if(operation){
          const pair=el('dl','odr-values');
          for(const [key,label] of [['before','修改前'],['after','修改后']]){
            if(operation[key]==null)continue;
            const cell=el('div','odr-value-'+key);
            cell.append(el('dt',null,label),el('dd',null,display(operation[key],state.draft)));pair.append(cell);
          }
          change.append(pair);
        }
        const evidence=operation?.evidence;
        for(const reference of (Array.isArray(evidence)?evidence:evidence?[evidence]:[])){
          const text=typeof reference==='string'?'证据引用：'+reference:reference.quote||reference.text||reference.title||reference.document_id||reference.assertion_id;
          if(text)change.append(el('blockquote','odr-evidence',text));
        }
        const impact=item.impact||operation?.impact||{};
        if(Object.keys(impact).length)change.append(el('p','odr-impact','影响范围：'+display(impact,state.draft)));
        if(item.decision?.reason)change.append(el('p',null,'处理理由：'+item.decision.reason));
        changes.append(change);
      }
      detail.append(changes);
      if(active.pending.length){
        detail.append(el('label','odr-reason-label',active.requiresReason?'处理理由（单独批准或不批准时必填）':'处理理由（不批准时必填）'));
        reason.value=reasonValue;reason.disabled=locked;detail.append(reason);
      }
      const technical=el('details','odr-technical');technical.append(el('summary',null,'技术详情（标识与原始操作）'),el('p',null,active.iri),el('pre',null,JSON.stringify(active.items.map(item=>({review:item,operation:(state.draft.operations||[]).find(op=>op.id===item.operation_id)})),null,2)));detail.append(technical);
    }
    const controller=createController({getContext:()=>{
      const context=getContext();return {...context,preview:context.preview||!dialog.open||!dialog.isConnected};
    },request,onSaved,onChange:render});
    filter.addEventListener('change',()=>controller.setFilter(filter.value));
    dialog.addEventListener('keydown',event=>{
      const editing=/^(INPUT|TEXTAREA|SELECT)$/.test(event.target.tagName)||event.target.isContentEditable;
      if(event.altKey&&!editing&&['ArrowLeft','ArrowRight'].includes(event.key)){event.preventDefault();controller.navigate(event.key==='ArrowLeft'?-1:1);}
    });
    dialog.addEventListener('close',()=>{controller.close();dialog.remove();},{once:true});
    host.append(dialog);dialog.showModal();void controller.load();return {dialog,controller};
  }
  return {groupDefinitions,createController,knowledgeRules,open};
});
