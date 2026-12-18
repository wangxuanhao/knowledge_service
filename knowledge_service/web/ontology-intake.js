// 浏览和预览只读，显式确认之后才进入草案加入或已发布术语复用流程。
/* Explicit candidate intake. Reading and previewing never prepare a draft. */
(function(root,factory){
  const api=factory();
  if(typeof module==='object'&&module.exports)module.exports=api;
  else root.OntologyIntake=api.createUI(root);
})(typeof window==='object'?window:globalThis,()=>{
  const clone=value=>JSON.parse(JSON.stringify(value));
  const candidatePageSize=100,candidateBatchSize=1000;
  const same=(a,b)=>['project','draftId','revision','ontologyId','preview'].every(key=>(a[key]??null)===(b[key]??null));
  const termKind=item=>({entity:'class',relation:'relation',attribute:'attribute'})[item?.kind];
  const awaitingDraft=item=>!item?.materialized&&!!item?.linked_drafts?.some(link=>link.status==='draft_created');
  function draftDependencies(state){
    if(!state.target||['new','reuse'].includes(state.target))return [];
    const selected=new Set(state.selected),items=new Map(state.items.map(item=>[item.id,item])),dependencies=new Map();
    for(const id of selected){const fact=items.get(id);if(!fact)continue;
      const endpoints=fact.kind==='relation'?[fact.subject_id,fact.object_id]:fact.kind==='attribute'?[fact.entity_id]:[];
      for(const endpoint of endpoints){const entity=items.get(endpoint),links=entity?.linked_drafts?.filter(link=>link.status==='draft_created')||[];
        if(selected.has(endpoint)||entity?.kind!=='entity'||!awaitingDraft(entity)||!links.length||links.some(link=>link.draft_id!==state.target))continue;
        if(!fact.document_id||entity.document_id!==fact.document_id||!fact.document_version_id||entity.document_version_id!==fact.document_version_id)continue;
        dependencies.set(endpoint,entity);
      }
    }return [...dependencies.values()].sort((a,b)=>a.id.localeCompare(b.id));
  }
  const selectionIds=state=>[...new Set([...state.selected,...draftDependencies(state).map(item=>item.id)])].sort();
  function dependencyMappings(state){
    const mappings={};
    for(const item of draftDependencies(state)){
      const previous=(item.linked_drafts||[]).filter(link=>link.status==='draft_created'&&link.draft_id===state.target)
        .map(link=>link.confirmed_mapping).filter(mapping=>mapping?.target_kind==='class'&&mapping.target_iri);
      const iris=[...new Set(previous.map(mapping=>mapping.target_iri))];
      if(iris.length===1&&state.terms.some(term=>term.iri===iris[0]&&term.kind==='class'))mappings[item.id]=iris[0];
    }return mappings;
  }
  function previewSummary(preview){
    const facts=[...new Map((preview.associated_fact_scope||[]).map(item=>[item.id,item])).values()];
    const definitions=new Map((preview.suggestions||[]).filter(item=>item.action==='create_term').map(item=>[item.target_iri,item.after?.kind||item.kind]));
    const count=(rows,kind)=>rows.filter(item=>item===kind).length;
    return {selected:facts.length,entities:count(facts.map(item=>item.kind),'entity'),relations:count(facts.map(item=>item.kind),'relation'),attributes:count(facts.map(item=>item.kind),'attribute'),
      newClasses:count([...definitions.values()],'class'),newRelations:count([...definitions.values()],'relation'),newAttributes:count([...definitions.values()],'attribute'),
      definitions:definitions.size,operations:(preview.suggestions||[]).length};
  }
  function createController({getContext,request,uid,canWrite=()=>true,getActor=()=> 'system:auth-disabled',storage=null,requireDurable=false,onChange=()=>{},onSaved=async()=>{}}){
    const state={open:false,scope:{},items:[],terms:[],selected:[],mappings:{},separateTypeKeys:[],target:'',targetRevision:null,draftDestination:'',existingTarget:'',existingRevision:null,total:0,offset:0,
      ontologyId:null,preview:null,previewDirty:false,receipt:null,receiptSummary:null,pending:null,busy:false,activity:null,error:null,bulkMapped:null,filters:{status:'pending',document:'',kind:'',type:''},detailId:null,scopeNote:null,documents:[],documentsComplete:false,expandedDocuments:{},documentOffsets:{},documentErrors:{}};
    let generation=0,previewContext=null,sessionReady=false,activeSessionKey=null;
    const pendingByProject=new Map();
    const sessions=new Map(),excludedMappings=new Map();
    const sessionKey=scope=>JSON.stringify([getActor(),getContext().project,scope.documentId||'',scope.batchId||'',scope.runId||'',Boolean(scope.reviewDraft),...(scope.candidateIds||[]).slice().sort()]);
    const recoveryKey=(project,actor=getActor())=>'knowledge:ontology-intake:pending:v1:'+encodeURIComponent(actor)+':'+encodeURIComponent(project);
    function readPending(project){
      const key=recoveryKey(project);if(pendingByProject.has(key))return pendingByProject.get(key);
      const saved=storage?.getItem(key);if(!saved)return null;
      let record;try{record=JSON.parse(saved);}catch{throw Error('原请求恢复记录无法读取，请先核对原草案或知识结果，避免重复确认。');}
      if(record.version!==1||record.project!==project||record.actor!==getActor()||!['/add-selection','/confirm-reuse'].includes(record.path)
        ||!Array.isArray(record.body?.candidate_ids)||!record.body.candidate_ids.length||!record.body.idempotency_key||!record.body.preview_fingerprint||!record.body.source_fingerprint)
        throw Error('原请求恢复记录不完整，请核对原草案或知识结果后再处理。');
      pendingByProject.set(key,record);return record;
    }
    function remember(record){
      const key=recoveryKey(record.project,record.actor);
      if(requireDurable&&!storage)throw Error('无法保存请求恢复记录，请允许浏览器会话存储后重试。');
      try{storage?.setItem(key,JSON.stringify(record));}catch{throw Error('请求恢复记录保存失败，尚未发送确认；请检查浏览器会话存储后重试。');}
      pendingByProject.set(key,record);
    }
    function forget(record){const key=recoveryKey(record.project,record.actor);pendingByProject.delete(key);try{storage?.removeItem(key);}catch{/* A retained receipt can be safely replayed with the original identity. */}}
    const changed=()=>onChange(state);
    const editable=()=>{if(state.busy)throw Error('正在处理，请稍候。');if(state.pending)throw Error('上次请求结果尚未确认，请先重试原请求。');};
    function invalidate(keepPreview=false){
      state.previewDirty=keepPreview&&!!state.preview;
      if(!state.previewDirty){state.preview=null;excludedMappings.clear();}
      state.receipt=null;previewContext=null;state.error=null;state.bulkMapped=null;
    }
    function assertScope(snapshot){
      const now=getContext();
      if(now.preview)throw Error('历史版本只读，请回到当前工作区。');
      if(!same(snapshot,now))throw Error('项目、工作草案、修订或正式发布已变化，请重新读取并预览。');
    }
    function loadedDocuments(){
      const groups=new Map();
      for(const item of state.items){const id=item.document_id||'';
        if(!groups.has(id))groups.set(id,{document_id:id,document_title:item.document_title||'未命名资料',total:0,pending_count:0,draft_count:0,dependency_count:0});
        const group=groups.get(id);group.total++;group[awaitingDraft(item)?'draft_count':'pending_count']++;
        if(item.materialized)group.dependency_count++;
      }return [...groups.values()];
    }
    const loadedCount=id=>state.items.filter(item=>(item.document_id||'')===id).length;
    async function list(append=false,documentId=null,limit=candidatePageSize){
      const serial=generation,project=getContext().project,actor=getActor();
      const offset=documentId===null?state.offset:loadedCount(documentId);
      let path='/candidates?offset='+offset+'&limit='+limit;
      const scope={...state.scope,...(documentId===null?{}:{documentId})};
      for(const [key,param] of [['documentId','document_id'],['batchId','batch_id'],['runId','run_id']])if(scope[key])path+='&'+param+'='+encodeURIComponent(scope[key]);
      const data=await request(path,undefined,'GET');
      if(serial!==generation||getContext().project!==project||getActor()!==actor||!state.open)return;
      if((state.scope.batchId||state.scope.runId)&&(typeof data.scope_note!=='string'||!data.scope_note.trim()))throw Error('当前服务无法核对这个处理范围，暂未展示候选。请更新服务后重试。');
      const beforeSelection=JSON.stringify([selectionIds(state),dependencyMappings(state)]),beforeOntology=state.ontologyId;
      let rows=data.items||[];
      if(state.scope.candidateIds?.length)rows=rows.filter(item=>state.scope.candidateIds.includes(item.id)
        ||(item.kind==='entity'&&(item.required_by||[]).some(id=>state.scope.candidateIds.includes(id))));
      state.items=[...new Map([...(append?state.items:[]),...rows].map(item=>[item.id,item])).values()];
      if(documentId===null){state.total=data.total??rows.length;state.offset+=(data.items||[]).length;}
      else state.documentOffsets[documentId]=loadedCount(documentId);
      state.terms=data.published_terms||[];state.ontologyId=data.expected_ontology_id??null;state.scopeNote=data.scope_note||null;
      if(state.scope.candidateIds?.length){state.documents=loadedDocuments();state.documentsComplete=false;}
      else if(documentId===null){state.documentsComplete=Array.isArray(data.documents);state.documents=state.documentsComplete?data.documents:loadedDocuments();}
      else if(!state.documentsComplete)state.documents=loadedDocuments();
      // Defaults apply only to new groups, never overwrite an explicit collapse preference.
      for(const document of state.documents)if(!(document.document_id in state.expandedDocuments)&&state.documents.length===1)state.expandedDocuments[document.document_id]=true;
      const pinned=state.scope.reviewDraft?[]:state.scope.candidateIds||[];
      const selectable=new Set(state.items.filter(item=>!awaitingDraft(item)).map(item=>item.id));
      state.selected=[...new Set([...state.selected,...rows.filter(item=>pinned.includes(item.id)).map(item=>item.id)])].filter(id=>selectable.has(id));
      state.mappings=Object.fromEntries(Object.entries(state.mappings).filter(([id])=>state.selected.includes(id)));
      if(append&&(beforeSelection!==JSON.stringify([selectionIds(state),dependencyMappings(state)])||beforeOntology!==state.ontologyId))invalidate();
    }
    function body(){
      if(!state.selected.length)throw Error('请先选择要处理的候选。');
      if(state.items.some(item=>state.selected.includes(item.id)&&awaitingDraft(item)))throw Error('候选已加入草案，请查看关联草案继续审核，无需重复加入。');
      if(!state.target)throw Error('请明确选择目标草案、另建草案或仅确认复用。');
      if(state.target==='reuse'&&state.selected.some(id=>!state.mappings[id]))throw Error('请为每个选中候选明确确认正式术语映射。');
      const existing=!['new','reuse'].includes(state.target);
      const candidateIds=selectionIds(state);
      if(candidateIds.length>10000)throw Error('候选及关联实体合计超过 10000 条，请缩小本次选择范围。');
      return {candidate_ids:candidateIds,expected_ontology_id:state.ontologyId,
        target_draft_id:existing?state.target:null,expected_revision:existing?state.targetRevision:null,
        create_new_draft:state.target==='new',name:'本轮结构补充',confirmed_mappings:{...dependencyMappings(state),...state.mappings},infer_hierarchy:false};
    }
    async function work(action,activity='loading'){const serial=generation;state.busy=true;state.activity=activity;state.error=null;changed();try{return await action();}
      catch(error){if(serial===generation)state.error=error.message||String(error);throw error;}finally{if(serial===generation){state.busy=false;state.activity=null;changed();}}}
    const controller={state,
      hasPending:project=>!!readPending(project),
      async open(scope={}){
        const context=getContext();if(!context.project)throw Error('请先选择项目。');if(context.preview)throw Error('历史版本只读，请先回到最新。');
        if(scope.projectId&&scope.projectId!==context.project)throw Error('项目已变化，请在原项目重新打开。');
        sessionReady=false;activeSessionKey=sessionKey(scope);const pending=readPending(context.project);
        if(pending){state.pending=pending;state.scope={...pending.scope};state.open=true;state.error=null;state.ontologyId=pending.body.expected_ontology_id;changed();return state;}
        const saved=sessions.get(sessionKey(scope)),serial=++generation;
        Object.assign(state,{open:true,scope:{...scope},items:[],terms:[],selected:[],mappings:{},
          target:context.draftId||'',targetRevision:context.revision??null,draftDestination:context.draftId?'existing':'',existingTarget:context.draftId||'',existingRevision:context.revision??null,total:0,offset:0,documents:[],documentsComplete:false,documentOffsets:{},documentErrors:{},expandedDocuments:clone(saved?.expandedDocuments||{}),preview:null,receipt:null,receiptSummary:null,pending:null,error:null,bulkMapped:null});
        state.filters=saved?.filters||{status:scope.reviewDraft?'draft':'pending',document:'',kind:'',type:''};state.detailId=saved?.detailId||null;state.scopeNote=null;
        invalidate();await work(async()=>{
          await list(false,null,Math.min(candidateBatchSize,Math.max(candidatePageSize,saved?.offset||0)));
          while(saved&&serial===generation&&state.open&&state.offset<Math.min(saved.offset,state.total)&&state.offset<10000){
            const before=state.offset,end=Math.min(saved.offset,state.total,10000);
            await list(true,null,Math.min(candidateBatchSize,end-before));if(state.offset<=before)break;
          }
          if(saved&&serial===generation&&state.open){
            for(const [id,prefix] of Object.entries(saved.documentOffsets||{})){
              while(serial===generation&&state.open&&loadedCount(id)<prefix&&state.documents.some(document=>document.document_id===id)){
                const before=loadedCount(id);await list(true,id);if(loadedCount(id)<=before)break;
              }
            }
          }
          if(saved&&serial===generation&&state.open){
            const ids=new Set(state.items.filter(item=>!awaitingDraft(item)).map(item=>item.id));state.selected=saved.selected.filter(id=>ids.has(id));
            state.mappings=Object.fromEntries(Object.entries(saved.mappings).filter(([id,iri])=>state.selected.includes(id)&&state.terms.some(term=>term.iri===iri&&term.kind===termKind(state.items.find(item=>item.id===id)))));
            state.target=saved.target;state.targetRevision=saved.target===context.draftId?context.revision:saved.targetRevision;
            state.draftDestination=saved.draftDestination;state.existingTarget=saved.existingTarget;state.existingRevision=saved.existingTarget===context.draftId?context.revision:saved.existingRevision;
          }
        });if(serial===generation&&state.open)sessionReady=true;return state;
      },
      close(){if(sessionReady&&state.open&&!state.pending&&!state.receipt)sessions.set(activeSessionKey,clone({selected:state.selected,mappings:state.mappings,target:state.target,targetRevision:state.targetRevision,draftDestination:state.draftDestination,existingTarget:state.existingTarget,existingRevision:state.existingRevision,offset:state.offset,filters:state.filters,detailId:state.detailId,expandedDocuments:state.expandedDocuments,documentOffsets:state.documentOffsets}));sessionReady=false;state.open=false;state.busy=false;state.activity=null;state.separateTypeKeys=[];generation++;invalidate();changed();},
      back(){editable();invalidate();changed();},
      async more(){editable();await work(()=>list(true));},
      async loadAll(onProgress=()=>{}){
        editable();
        const serial=generation,project=getContext().project,actor=getActor();
        const active=()=>serial===generation&&state.open&&project===getContext().project&&actor===getActor();
        if(!active()||state.offset>=state.total)return;
        await work(async()=>{
          while(active()&&state.offset<state.total){
            const offset=state.offset;
            await list(true,null,Math.min(candidateBatchSize,state.total-offset));
            if(!active())return;
            if(state.offset<=offset&&state.offset<state.total)throw Error('候选列表未返回下一批，请重试加载。');
            onProgress();
          }
        },'load-all');
      },
      async loadDocument(id){editable();
        if((state.scope.documentId&&state.scope.documentId!==id)||!state.documents.some(document=>document.document_id===id))throw Error('资料不在当前已核对范围。');
        const serial=generation,project=getContext().project,actor=getActor();
        await work(async()=>{delete state.documentErrors[id];try{await list(true,id);}catch(error){if(serial===generation&&state.open&&project===getContext().project&&actor===getActor())state.documentErrors[id]=error.message;throw error;}},'document');
      },
      async toggleDocument(id){editable();state.expandedDocuments[id]=!state.expandedDocuments[id];changed();
        if(state.expandedDocuments[id]&&!loadedCount(id))await controller.loadDocument(id);
      },
      expandDocuments(on){editable();for(const document of state.documents)state.expandedDocuments[document.document_id]=on;changed();},
      select(id,on){return controller.selectMany([id],on);},
      selectMany(ids,on,{keepPreview=false}={}){editable();const loaded=new Set(state.items.map(item=>item.id));
        if(ids.some(id=>!loaded.has(id)))throw Error('候选不在当前已读范围。');
        if(on&&state.items.some(item=>ids.includes(item.id)&&awaitingDraft(item)))throw Error('候选已加入草案，请查看关联草案继续审核，无需重复加入。');
        const next=on?[...new Set([...state.selected,...ids])]:state.selected.filter(id=>!ids.includes(id));
        if(next.length>10000)throw Error('一次最多处理 10000 条候选，请缩小范围。');
        state.selected=next;
        for(const id of ids){
          if(on&&keepPreview&&excludedMappings.has(id)){
            state.mappings[id]=excludedMappings.get(id);excludedMappings.delete(id);
          }else if(!on){
            if(keepPreview&&state.mappings[id])excludedMappings.set(id,state.mappings[id]);
            delete state.mappings[id];
          }
        }
        invalidate(keepPreview);changed();},
      useSuggestedMappings(ids=state.selected){editable();let count=0;
        for(const item of state.items){if(!ids.includes(item.id)||!state.selected.includes(item.id)||state.mappings[item.id])continue;
          const iri=item.suggested_mapping?.target_iri;
          if(iri&&state.terms.filter(term=>term.iri===iri&&term.kind===termKind(item)).length===1){state.mappings[item.id]=iri;count++;}
        }invalidate();state.bulkMapped=count;changed();},
      mapping(id,iri,{keepPreview=false}={}){editable();if(iri&&!state.terms.some(term=>term.iri===iri))throw Error('只能明确映射到当前正式发布的术语。');
        if(iri&&!state.terms.some(term=>term.iri===iri&&term.kind===termKind(state.items.find(item=>item.id===id))))throw Error('候选与正式术语的种类不匹配，请选择对应类型。');
        if(iri)state.mappings[id]=iri;else delete state.mappings[id];invalidate(keepPreview);changed();},
      target(id,revision,destination){editable();if(state.target!==(id||''))state.separateTypeKeys=[];state.target=id||'';state.targetRevision=revision??(getContext().draftId===id?getContext().revision:null);
        if(id==='new')state.draftDestination='new';
        else if(id&&id!=='reuse'){state.draftDestination='existing';state.existingTarget=id;state.existingRevision=state.targetRevision;}
        else if(destination)state.draftDestination=destination;
        invalidate();changed();},
      separateTypes(keys){editable();state.separateTypeKeys=keys?[...new Set([...state.separateTypeKeys,...keys])]:[];invalidate(true);changed();return controller.preview();},
      async preview(){editable();const snapshot=getContext();if(snapshot.preview)throw Error('历史版本只读。');
        if(snapshot.ontologyId!==state.ontologyId)throw Error('正式发布已变化，请重新读取候选。');const payload=body(),serial=generation;
        if(state.separateTypeKeys.length)payload.separate_type_keys=state.separateTypeKeys;
        return work(async()=>{const result=await request('/selection-preview',payload,'POST');assertScope(snapshot);
          if(serial!==generation||!state.open)throw Error('抽屉已关闭，请重新预览。');
          state.preview=result;state.previewDirty=false;excludedMappings.clear();previewContext=snapshot;return result;},'preview');},
      async apply(kind){
        if(!state.open)throw Error('核对工作区已关闭，请重新打开并预览。');
        if(state.busy)throw Error('正在处理，请稍候。');
        if(!canWrite())throw Error('当前账号没有确认写入权限，请联系管理员。');
        if(!state.pending&&readPending(getContext().project)){state.pending=readPending(getContext().project);changed();throw Error('上次请求结果尚未确认，请重试原请求核对。');}
        const path=kind==='reuse'?'/confirm-reuse':'/add-selection';
        const replaying=!!state.pending;
        if(state.pending){if(state.pending.project!==getContext().project||state.pending.actor!==getActor()||getContext().preview)throw Error('项目、登录身份已变化或正在历史只读预览。');
          if(state.pending.path!==path)throw Error('请重试原来的确认动作。');}
        else{
          if(!state.preview||!previewContext)throw Error('请先预览选中的候选。');assertScope(previewContext);
          if(kind==='reuse'?!state.preview.can_confirm_reuse:!state.preview.can_add)throw Error('预览仍有阻断项，请先解决。');
          const payload={...body(),preview_fingerprint:state.preview.preview_fingerprint,source_fingerprint:state.preview.source_fingerprint,
            idempotency_key:uid(),selected_suggestion_fingerprints:null};
          const scope=Object.fromEntries(['projectId','documentId','documentTitle','batchId','runId','candidateIds'].filter(key=>state.scope[key]!==undefined).map(key=>[key,state.scope[key]]));
          const pending={version:1,project:getContext().project,actor:getActor(),path,body:clone(payload),scope,workspace:{...getContext()},summary:previewSummary(state.preview)};
          remember(pending);state.pending=pending;
        }
        const pending=state.pending;
        return work(async()=>{
          try{
            const result=await request(pending.path,clone(pending.body),'POST');
            if(getContext().project!==pending.project||getActor()!==pending.actor)throw Error('项目或登录身份已变化；请返回原项目和账号，用同一请求核对结果。');
            forget(pending);sessions.delete(sessionKey(pending.scope));
            if(state.pending!==pending)return result;
            state.pending=null;state.receipt=result.receipt||null;state.receiptSummary=pending.summary||null;state.preview=null;previewContext=null;const savedGeneration=generation;
            state.activity='refresh';changed();
            try{await onSaved(result,pending);}catch(error){if(savedGeneration===generation&&getContext().project===pending.project&&getActor()===pending.actor)state.error='操作已保存，但页面刷新失败：'+(error.message||error)+'。请重新读取，避免重复确认。';}
            return result;
          }catch(error){
            // Definite rejections are safe to revise. Network/timeout outcomes keep the exact request for replay.
            if(error.status>=400&&error.status<500&&!(replaying&&[401,403,429].includes(error.status))){forget(pending);if(state.pending===pending){state.pending=null;state.preview=null;previewContext=null;}}
            throw error;
          }
        },'apply');
      },
    };return controller;
  }
  function receiptText(receipt){
    if(!receipt)return '尚未返回回执。';
    const facts=receipt.facts||{},n=value=>value===undefined?'待核对':String(value);
    const index=receipt.index||{},status={not_requested:'未请求索引',queued:'索引排队中',pending:'索引待处理',running:'索引同步中',completed:'索引同步完成',succeeded:'索引同步完成',failed:'索引同步失败'};
    if(receipt.structure)return `已加入工作草案 · 修订 ${receipt.revision}；关联候选知识 ${n(facts.selected)} 条，待审核发布，尚未正式入库。`;
    return `知识新增 ${n(facts.added)} / 复用 ${n(facts.reused)} / 跳过 ${n(facts.skipped)}；${status[index.status]||index.status||'索引状态待核对'}。`;
  }
  function describeCandidate(item){
    if(!item)return '未知候选';
    if(item.kind==='relation')return `${item.subject||'起点实体'} → ${item.proposed_type||'关系'} → ${item.object||'终点实体'}`;
    if(item.kind==='attribute')return `${item.subject||'所属实体'} · ${item.proposed_type||'属性'} = ${JSON.stringify(item.value)??'未提供值'}`;
    return `${item.text||'未命名实体'} · ${item.proposed_type||'类型待核对'}`;
  }
  function diagnosticText(message,items){
    if(typeof message==='string')return message;
    const byId=new Map(items.map(item=>[item.id,item]));
    const label=id=>byId.has(id)?describeCandidate(byId.get(id)):'未在当前已读范围';
    return [message.message||message.reason||'需核对',message.candidate_id?'候选：'+label(message.candidate_id):'',message.required_by?'被以下事实依赖：'+label(message.required_by):''].filter(Boolean).join(' · ');
  }
  const kindLabels={entity:'实体',class:'实体类',relation:'关系',attribute:'属性'};
  const definitionKindLabels={class:'实体类型',relation:'关系类型',attribute:'属性定义'};
  const valueLabels={'http://www.w3.org/2000/01/rdf-schema#label':'名称','http://www.w3.org/2000/01/rdf-schema#comment':'说明',
    'http://www.w3.org/2001/XMLSchema#string':'文本','http://www.w3.org/2001/XMLSchema#integer':'整数',
    'http://www.w3.org/2001/XMLSchema#decimal':'小数','http://www.w3.org/2001/XMLSchema#double':'浮点数',
    'http://www.w3.org/2001/XMLSchema#boolean':'布尔值','http://www.w3.org/2001/XMLSchema#date':'日期','http://www.w3.org/2001/XMLSchema#dateTime':'日期时间'};
  function changeValue(value,names){
    if(value===undefined)return '未提供';if(value===null)return '空值（null）';
    if(Array.isArray(value))return value.length?value.map(item=>changeValue(item,names)).join('、'):'空列表（[]）';
    if(typeof value==='object'){const fields={kind:'定义种类',predicate:'说明项',value:'值',language:'语言',datatype:'数据类型',type:'值种类'};
      return Object.entries(value).map(([key,item])=>(fields[key]||key)+'：'+(key==='kind'?(kindLabels[item]||changeValue(item,names)):changeValue(item,names))).join('\n')||'空对象（{}）';}
    return names.get(value)||valueLabels[value]||String(value);
  }
  function changeTitle(suggestion,names){
    const labels={create_term:'新增定义',add_annotation:'名称说明',remove_annotation:'移除名称说明',add_domain:'所属类',remove_domain:'移除所属类',
      add_range:'关系目标类',remove_range:'移除关系目标类',set_datatype:'数据类型',add_parent:'新增上级类',remove_parent:'移除上级类',retire_term:'停用定义',restore_term:'恢复定义'};
    const comment=(suggestion.after||suggestion.before)?.predicate==='http://www.w3.org/2000/01/rdf-schema#comment';
    const action=comment&&suggestion.action==='add_annotation'?'定义说明':labels[suggestion.action]||'结构变更（详见技术详情）';
    return action+' · '+(names.get(suggestion.target_iri)||suggestion.target_iri||'未提供目标');
  }
  function createUI(root){
    const doc=root.document,node=(tag,css,text)=>{const e=doc.createElement(tag);if(css)e.className=css;if(text!==undefined)e.textContent=String(text);return e;};
    const button=(text,fn)=>{const b=node('button','om-btn',text);b.type='button';b.onclick=()=>run(fn);return b;};
    let drawer=null,host=null,drafts=[],controller,openSerial=0,preparing=false,renderedStage=null;
    let renderedPreview=null,previewSelection=new Set(),openIssueDetail=null,moreIssuesOpen=false;
    function revealInDrawer(target){
      const body=drawer?.body;if(!body||!target)return;
      // scrollIntoView also scrolls overflow:hidden ancestors and can hide the drawer header.
      const top=Math.max(0,body.scrollTop+target.getBoundingClientRect().top-body.getBoundingClientRect().top);
      body.scrollTo({top,behavior:root.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches?'auto':'smooth'});
    }
    function revealProcessingGoal(){
      const body=drawer?.body,goal=doc.getElementById('oi-processing-goal');if(!body||!goal)return;
      const bounds=body.getBoundingClientRect(),footer=host.querySelector?.('.oi-actions')?.getBoundingClientRect();
      const top=bounds.top+8,bottom=Math.min(bounds.bottom,footer?.top??bounds.bottom)-8;
      if(!(bottom>top))return;
      const section=goal.getBoundingClientRect();
      // Expanded destinations must fit above the sticky action bar. Keep the
      // whole section in view when possible, otherwise reveal the native field.
      if(section.height<=bottom-top){
        if(section.top<top||section.bottom>bottom)body.scrollTop+=section.top-top;
      }else{
        const control=doc.getElementById('oi-existing-draft')||doc.activeElement;
        if(!control)return;const box=control.getBoundingClientRect();
        if(box.top<top)body.scrollTop+=box.top-top;
        else if(box.bottom>bottom)body.scrollTop+=box.bottom-bottom;
      }
    }
    const context=()=>{const state=root.OntologyModel?.S||{};return {project:typeof current==='undefined'?null:current,draftId:state.draft?.status==='pending'?state.draft.id:null,
      revision:state.draft?.status==='pending'?state.draft.revision:null,ontologyId:state.ontologyId??null,preview:!!state.preview};};
    async function bounded(promise,message,timeout=25000){let timer;
      try{return await Promise.race([promise,new Promise((_,reject)=>{timer=setTimeout(()=>reject(Error(message)),timeout);})]);}
      finally{clearTimeout(timer);}
    }
    async function request(path,body,method){
      const project=context().project;if(!project)throw Error('请先选择项目。');
      const route=path==='/add-selection'?path+'?view=receipt':path;
      return bounded(api('/api/projects/'+encodeURIComponent(project)+'/ontology-discovery'+route,body,method),
        method==='GET'||path==='/selection-preview'?'读取或预览超时，请重试；尚未确认保存。':'请求超时；确认动作可能已完成，请用原请求重试核对。',
        path==='/selection-preview'?90000:path.startsWith('/term-groups?')||path.startsWith('/candidates?')?180000:25000);
    }
    const run=action=>{const serial=openSerial;return Promise.resolve().then(action).catch(error=>{if(serial!==openSerial||!controller.state.open)return;if(!controller.state.error)controller.state.error=error.message;render();});};
    let storage;try{storage=root.sessionStorage;}catch{storage=null;}
    controller=createController({getContext:context,request,storage,requireDurable:true,getActor:()=>root.Auth?.user?.()?.id||root.Auth?.user?.()?.username||'system:auth-disabled',canWrite:()=>Boolean(root.Auth?.isAdmin?.()),uid:()=>root.OntologyModel.uid(),onChange:()=>render(),onSaved:async(result,pending)=>{
      const M=root.OntologyModel;if(result.draft&&same(pending.workspace,context()))M.S.draft=result.draft;
      await bounded(M.refresh(),'保存已完成，但页面更新超时。请重新读取草案核对，避免重复确认。');doc.dispatchEvent(new CustomEvent('ontology-intake:saved',{detail:{projectId:pending.project,receipt:result.receipt}}));
    }});
    function ensure(){if(drawer)return;
      host=node('div','ontology-intake');drawer=root.WorkspaceDrawers.create({id:'ontology-intake-drawer',title:'按资料核对候选',dismissOnBackdrop:false,
        description:'选择来源范围，批量核对类型和证据，再预览确认。',content:host,onClose:()=>{preparing=false;++openSerial;controller.close();}});
      drawer.dialog.classList.add('ontology-intake-drawer');
    }
    let termDrawer, termSerial=0;
    function openTermGroups(trigger){
      const project=context().project;if(!project||context().preview)return;
      const content=node('div','ontology-intake oi-term-browser');
      const listView=node('section'),detailView=node('section'),sourceHeader=node('div','oi-term-detail');
      const groups=node('div','oi-term-results'),sources=node('div','oi-term-results');
      const filters=node('div','oi-term-filters'),form=node('form','oi-term-search');
      const search=node('input'),submit=node('button','om-btn primary','搜索');
      search.type='search';search.maxLength=200;search.placeholder='输入平台、商品类目等名称';search.setAttribute('aria-label','搜索术语名称或别名');
      submit.type='submit';form.append(search,submit);
      const noPublished=node('p','oi-term-meta','当前项目尚未发布本体，下方是模型提出的术语，待核对后纳入工作草案。');
      noPublished.hidden=true;
      const rules=node('details','oi-term-rules');
      rules.append(node('summary',null,'分组规则'),
        node('p',null,'先区分实体类型、关系类型和属性。用候选名称核对正式名称和别名，也核对术语标识（IRI）。只有一个同类匹配时，归入该正式术语组。'),
        node('p',null,'核对过的历史映射随固定版本原文保留。其余候选按规范化名称同名分组。比较时统一全角半角、空白和英文大小写。'));
      filters.setAttribute('role','group');filters.setAttribute('aria-label','按匹配结果筛选');
      listView.append(form,filters,noPublished,rules,groups);detailView.append(sourceHeader,sources);detailView.hidden=true;
      content.append(listView,detailView);
      termDrawer?.close({restoreFocus:false});
      termDrawer=root.WorkspaceDrawers.create({id:'ontology-term-groups-drawer',title:'按术语查重',content,
        description:'每行是一个术语组。点开查看具体实体、关系或属性和原文，再判断该用哪个定义。',onClose:()=>{
          ++termSerial;termDrawer.dialog.remove();termDrawer=null;
        }});
      termDrawer.dialog.classList.add('ontology-intake-drawer','oi-term-drawer');
      termDrawer.open({trigger});
      const action=(label,callback)=>{const item=node('button','om-btn',label);item.type='button';item.onclick=callback;return item;};
      const kind={class:'实体类别',relation:'关系类型',attribute:'属性'};
      const candidateKind={entity:'候选实体',relation:'候选关系',attribute:'候选属性'};
      const groupKind={class:'实体候选',relation:'关系候选',attribute:'属性候选'};
      const labels={published:'已匹配正式术语',review:'待确认对应术语'};
      const format=value=>value.toLocaleString('zh-CN');
      let state='',query='',listScroll=0,lastGroupButton=null;
      const tabs=[['','全部术语组','total'],['published',labels.published,'published'],['review',labels.review,'review']].map(([value,label,key])=>{
        const tab=action(label,()=>{state=value;query=search.value.trim();renderFilters();return load(groups);});
        const count=node('span','oi-term-filter-count');tab.append(count);filters.append(tab);
        return {value,key,tab,count};
      });
      let counts=root.OntologyModel?.S?.discovery?.term_group_counts;
      function renderFilters(){
        for(const {value,key,tab,count} of tabs){
          tab.setAttribute('aria-pressed',String(value===state));
          count.textContent=Number.isInteger(counts?.[key])?format(counts[key]):'';
        }
      }
      function returnToList(){
        ++termSerial;detailView.hidden=true;listView.hidden=false;
        termDrawer.body.scrollTop=listScroll;lastGroupButton?.focus({preventScroll:true});
      }
      function openGroup(group,entry){
        lastGroupButton=entry;listScroll=termDrawer.body.scrollTop;
        listView.hidden=true;detailView.hidden=false;
        const title=node('h3',null,group.label||'未命名术语');title.tabIndex=-1;
        sourceHeader.replaceChildren(action('返回术语列表',returnToList),title,
          node('p','oi-term-meta',`${kind[group.kind]} · ${labels[group.state]} · ${format(group.document_count)} 份资料`),
          node('p',null,group.state==='published'?'这组候选有对应的正式定义，可到「按资料处理」核对并采用。':'请核对这组候选是否该用同一个定义。分错的候选可以到「按资料处理」调整。'));
        title.focus({preventScroll:true});
        return load(sources,0,group);
      }
      function termRow(group){
        const entry=action(undefined,()=>openGroup(group,entry));
        entry.classList.add('oi-term-row');
        const label=node('strong',null,group.label||'未命名术语');
        const detail=node('span','oi-term-meta',`${group.state==='review'?'模型建议的':''}${kind[group.kind]} · ${labels[group.state]}`);
        const aliases=group.labels.filter(name=>name&&name!==group.label);
        entry.append(label,node('span','oi-term-volume',`${format(group.candidate_count)} 条${groupKind[group.kind]||'候选'}`),detail,
          node('span','oi-term-meta oi-term-volume',`${format(group.document_count)} 份资料`));
        if(aliases.length)entry.append(node('span','oi-term-aliases',`原始术语名称 ${aliases.join('、')}`));
        return entry;
      }
      function sourceRow(item){
        const row=node('article','oi-term-source');
        if(item.candidate_label&&candidateKind[item.candidate_kind]){
          row.append(node('strong',null,`${candidateKind[item.candidate_kind]} · ${item.candidate_label}`),
            node('p','oi-term-meta',`来源资料 · ${sourceName(item)}`));
        }else{
          row.append(node('strong',null,sourceName(item)));
        }
        if(item.evidence_preview)row.append(node('blockquote',null,item.evidence_preview));
        const actions=node('div','oi-term-source-actions');
        if(item.document_version_id&&item.assertion_id&&root.SourceReader?.open)actions.append(action('查看固定版本原文',()=>root.SourceReader.open({
          projectId:project,versionId:item.document_version_id,assertionId:item.assertion_id,
          fallbackEvidence:{documentTitle:sourceName(item),documentVersionId:item.document_version_id,
            quote:item.evidence_preview,quoteTruncated:item.evidence_preview_truncated}})));
        if(item.document_id)actions.append(action('处理这份资料',()=>{
          if(context().project!==project)return;
          termDrawer.close({restoreFocus:false});
          return root.OntologyIntake.open({projectId:project,documentId:item.document_id,documentTitle:item.document_title,trigger});
        }));
        row.append(actions);
        return row;
      }
      async function load(results,offset=0,group=null){
        const serial=++termSerial;
        if(group||offset)termDrawer.body.scrollTop=0;
        const status=node('p','oi-term-status',group?'正在读取这组候选的原文…':'正在汇总项目中的待核对候选…');
        status.setAttribute('role','status');results.replaceChildren(status);
        const params=new URLSearchParams({offset,limit:30});
        if(group)params.set('group_id',group.id);
        else{
          if(state)params.set('state',state);
          if(query)params.set('q',query);
        }
        try{
          const data=await request('/term-groups?'+params,undefined,'GET');
          if(serial!==termSerial||context().project!==project)return;
          if(!group){counts=data.counts;noPublished.hidden=data.ontology_id!==null;renderFilters();}
          const unit=group?'条原文候选':'个术语组';
          status.textContent=data.items.length?`第 ${format(offset+1)}–${format(offset+data.items.length)} 项，共 ${format(data.total)} ${unit}`:'当前没有匹配结果。';
          results.append(...data.items.map(group?sourceRow:termRow));
          const pagination=node('div','oi-term-pagination');
          if(offset>0)pagination.append(action('上一页',()=>load(results,Math.max(0,offset-data.limit),group)));
          if(offset+data.limit<data.total)pagination.append(action('下一页',()=>load(results,offset+data.limit,group)));
          results.append(pagination);
        }catch(error){if(serial===termSerial&&context().project===project)results.replaceChildren(
          node('p','oi-error',error.message),action('重试',()=>load(results,offset,group)));}
      }
      form.onsubmit=event=>{event.preventDefault();query=search.value.trim();void load(groups);};
      renderFilters();void load(groups);
    }
    const sourceName=item=>item.document_title&&item.document_title!==item.document_id?item.document_title:'未命名资料';
    const visibleItems=s=>s.items.filter(item=>((s.filters.status||'pending')==='all'||awaitingDraft(item)===((s.filters.status||'pending')==='draft'))&&(!s.filters.document||item.document_id===s.filters.document)&&(!s.filters.kind||item.kind===s.filters.kind)&&(!s.filters.type||item.proposed_type===s.filters.type)&&
      (!s.filters.mapping||s.selected.includes(item.id)&&(s.filters.mapping==='confirmed')===Boolean(s.mappings[item.id])));
    const compatible=(s,item)=>s.terms.filter(term=>term.iri===item.suggested_mapping?.target_iri&&term.kind===termKind(item)).length===1;
    function renderGoals(s,locked){
      const target=node('section','oi-target');target.append(node('h3',null,'02 选择处理方式'));
      target.id='oi-processing-goal';target.tabIndex=-1;
      const choices=node('div','oi-goals');choices.setAttribute('role','group');choices.setAttribute('aria-label','候选处理方式');
      for(const [value,title,description] of [
        ['reuse','已有类型可用，直接确认知识','使用已经发布的类型和字段。核对映射并预览后，直接写入所选知识，不修改本体。'],
        ['structure','需要补充定义，先加入草案','新增或完善类型、关系和字段。确认后先进入草案，审核发布后才处理关联知识。']]){
        const label=node('label','oi-goal'+((value==='reuse')===(s.target==='reuse')?' is-active':'')),radio=node('input');radio.type='radio';radio.name='oi-goal';radio.value=value;radio.id='oi-goal-'+value;
        radio.checked=(value==='reuse')===(s.target==='reuse');radio.disabled=locked||(value==='reuse'&&!s.ontologyId);
        radio.onchange=()=>run(()=>{
          const existing=drafts.find(d=>d.id===(s.existingTarget||context().draftId));
          controller.target(value==='reuse'?'reuse':s.draftDestination==='existing'?existing?.id||'':s.draftDestination==='new'?'new':context().draftId||'new',existing?.revision);
          revealProcessingGoal();
        });
        const text=node('span');text.append(node('strong',null,title),node('small',null,description));label.append(radio,text);choices.append(label);
      }target.append(choices);
      if(!s.ontologyId)target.append(node('p','subtle','当前尚未发布本体，请先把需要的定义加入草案；发布后才能确认正式知识。'));
      if(s.target!=='reuse'){
        const destination=node('fieldset','oi-draft-destination'),cards=node('div','oi-destination-cards');destination.append(node('legend',null,'草案去向'));
        for(const [value,title,description] of [
          ['new','新建一份草案','单独整理本轮候选。确认加入时才创建，读取与预览不会创建草案。'],
          ['existing','加入已有草案','追加到指定工作草案，保留其中已有修改；确认后继续审核发布。']]){
          const selected=s.draftDestination===value,label=node('label','oi-destination-card'+(selected?' is-active':'')),radio=node('input');
          radio.type='radio';radio.name='oi-draft-destination';radio.value=value;radio.id='oi-draft-destination-'+value;radio.checked=selected;radio.disabled=locked;radio.setAttribute('aria-label',title);
          radio.onchange=()=>run(()=>{const existing=drafts.find(d=>d.id===s.existingTarget)||drafts.find(d=>d.id===context().draftId);controller.target(value==='new'?'new':existing?.id||'',existing?.revision,value);revealProcessingGoal();});
          const text=node('span');text.append(node('strong',null,title),node('small',null,description));label.append(radio,text);cards.append(label);
        }destination.append(cards);target.append(destination);
        if(s.draftDestination==='existing'){
          const label=node('label','oi-draft-choice','选择已有草案'),select=node('select');select.id='oi-existing-draft';select.setAttribute('aria-label','选择已有草案');
          for(const [value,text] of [['','请选择一份工作草案'],...drafts.map(d=>[d.id,`${d.title||'工作草案'} · 修订 ${d.revision}`])]){const o=node('option',null,text);o.value=value;select.append(o);}
          select.value=s.target;select.disabled=locked||!drafts.length;select.onchange=()=>run(()=>{controller.target(select.value,drafts.find(d=>d.id===select.value)?.revision,'existing');revealProcessingGoal();});label.append(select);target.append(label);
          if(!drafts.length)target.append(node('p','oi-destination-note','当前没有可加入的工作草案，可选择「新建一份草案」。'));
          else if(!s.target)target.append(node('p','oi-destination-note','请选择一份工作草案后再预览；不会自动选择其他草案。'));
        }
      }else target.append(node('p','subtle','每条候选都要对应准确的已发布类型。可以批量采用已有建议，未匹配的候选仍需核对。'));
      host.append(target);
    }
    function renderFilters(s,locked){
      const filters=node('div','oi-filters');
      const documents=s.documents.map(item=>[item.document_id,sourceName(item)]).filter(([id])=>id);
      const types=[...new Set(s.items.filter(item=>!s.filters.kind||item.kind===s.filters.kind).map(item=>item.proposed_type).filter(Boolean))];
      for(const [key,title,options] of [['status','处理状态',[['pending','待核对'],['draft','已加入草案 · 待发布'],['all','全部处理状态']]],['document','来源资料',documents],['kind','候选种类',[['entity','实体'],['relation','关系'],['attribute','属性']]],['type','建议类型',types.map(type=>[type,type])]]){
        const label=node('label',null,title),select=node('select');select.id='oi-filter-'+key;select.setAttribute('aria-label',title+'筛选');
        for(const [value,text] of key==='status'?options:[['','全部'+title],...options]){const option=node('option',null,text);option.value=value;select.append(option);}
        select.value=s.filters[key];select.disabled=locked;select.onchange=()=>{s.filters[key]=select.value;if(key==='kind')s.filters.type='';render();doc.getElementById(select.id)?.focus();};label.append(select);filters.append(label);
      }host.append(filters,node('p','oi-filter-note','种类、建议类型筛选和批量选择仅作用于已读取候选；来源资料目录覆盖当前范围。'));
    }
    const evidenceText=item=>typeof item.evidence==='string'?item.evidence:JSON.stringify(item.evidence,null,2);
    function renderMapping(item,s,locked,terms,keepPreview=false){
      const label=node('label','oi-mapping-label',keepPreview?'改用同类已发布术语':'确认已有类型（可选；直接入库时必填）'),mapping=node('select');
      mapping.setAttribute('aria-label','确认正式术语映射：'+(item.text||describeCandidate(item)));
      const blank=node('option',null,keepPreview?'沿用候选建议名称':'选择对应的已发布类型');blank.value='';mapping.append(blank);
      for(const term of terms){const option=node('option',null,term.label||term.iri);option.value=term.iri;mapping.append(option);}
      mapping.value=s.mappings[item.id]||'';mapping.disabled=locked;
      mapping.onchange=()=>run(()=>controller.mapping(item.id,mapping.value,{keepPreview}));label.append(mapping);return label;
    }
    function renderDetail(item,s,locked){
      const detail=node('section','oi-detail');detail.id='oi-detail-inspector';detail.tabIndex=-1;detail.setAttribute('aria-label','候选详情');detail.append(node('h4',null,'候选详情'));
      if(!item){detail.append(node('p','subtle','选择列表中的候选查看证据与类型映射。'));return detail;}
      detail.append(node('strong','oi-detail-name',describeCandidate(item)),node('p','oi-source','来源：'+sourceName(item)));
      const start=Date.parse(item.valid_from),end=Date.parse(item.valid_until),now=Date.now();
      const hasStart=Number.isFinite(start),hasEnd=Number.isFinite(end);
      let status='生效时间待核对';
      if(hasStart&&hasEnd&&start>=end)status='有效期冲突待核对';
      else if(hasEnd&&end<=now)status='已失效 · 历史参考';
      else if(hasStart)status=start>now?'尚未生效':'已到登记的生效时间';
      const date=value=>root.DisplayTime?.format(value,value)||value;
      const dates=[hasStart?'生效 '+date(item.valid_from):'',hasEnd?'失效 '+date(item.valid_until):''].filter(Boolean);
      detail.append(node('p','subtle',['来源有效期',status,...dates].join(' · ')));
      if(item.materialized)detail.append(node('p','oi-dependency-note','已写入正式知识 · 本次可明确选择为依赖并复用，仍需确认准确正式术语映射。'));
      if(item.dependency_candidate){const labels=(item.required_by||[]).map(id=>s.items.find(row=>row.id===id)).filter(Boolean).map(describeCandidate);
        detail.append(node('p','subtle',`关联依赖：${labels.slice(0,3).join('；')||'所选关系或属性'}${labels.length>3?' 等 '+labels.length+' 条':''}。选择此实体后才会进入本次确认范围。`));}
      const links=item.linked_drafts||[];detail.append(node('p','subtle',links.length?'已关联 '+links.length+' 份草案；加入草案不等于已写入知识。':'待核对，尚未加入草案。'));
      if(awaitingDraft(item))detail.append(node('p','oi-dependency-note','已加入草案，发布前不能重复加入。请查看关联草案继续审核。'));
      for(const link of links.filter(link=>link.status==='draft_created')){
        if(link.confirmed_mapping?.target_iri){
          const mapping=link.confirmed_mapping;
          detail.append(node('p','oi-mapping-confirmed',(link.draft_id===context().draftId?'本草案复用':'关联草案复用')+' · '+termName(s,mapping.target_iri,mapping.label,mapping.target_kind)));
        }
        detail.append(button('查看关联草案',async()=>{const project=context().project;await root.OntologyModel.selectDraft(link.draft_id);if(context().project===project)drawer.close();}));
      }
      if(item.evidence){const evidence=node('details','oi-evidence');evidence.open=true;evidence.append(node('summary',null,'来源证据'),node('pre',null,evidenceText(item)));detail.append(evidence);}
      if(s.selected.includes(item.id)){
        detail.append(renderMapping(item,s,locked,s.terms.filter(term=>term.kind===termKind(item))));
        if(s.mappings[item.id])detail.append(node('p','oi-mapping-confirmed','已确认复用 '+termName(s,s.mappings[item.id])));
        else if(item.suggested_mapping)detail.append(node('p','subtle','建议复用 '+termName(s,item.suggested_mapping.target_iri,item.suggested_mapping.label)+'。采用建议或手动选择后计入确认。'));
      }
      if(item.document_id)detail.append(button('返回来源文档',async()=>{const project=context().project;drawer.close();await root.KnowledgeNavigation.open('sources',{projectId:project});if(context().project===project)await root.selectSource(item.document_id);}));
      const technical=node('details','oi-technical');technical.append(node('summary',null,'技术信息'),node('code','oi-candidate-id','候选：'+item.id),node('code','oi-candidate-id','来源修订：'+(item.document_version_id||'未记录')));
      if(links.length)technical.append(node('pre',null,JSON.stringify(links,null,2)));detail.append(technical);return detail;
    }
    function termName(s,iri,label,kind){
      const term=s.terms.find(item=>item.iri===iri);
      const name=term?.label||label||valueLabels[iri];
      const readable=name&&!/^(?:urn:|https?:\/\/)/i.test(name)?name:'未命名术语';
      const type=kindLabels[term?.kind||kind];
      return type?`${readable}（${type}）`:readable;
    }
    function renderIssueDetail(s,item,issue,id,locked,previousIds){
      const panel=node('section','oi-issue-detail');panel.id=id;
      panel.append(node('strong',null,describeCandidate(item)),node('p','subtle',sourceName(item)));
      const evidence=node('div','oi-evidence');evidence.append(node('strong',null,'来源证据'));
      evidence.append(item.evidence?node('pre',null,evidenceText(item)):node('p','subtle','这条候选没有记录证据片段。'));
      panel.append(evidence);
      const selected=s.selected.includes(item.id);
      if(selected){
        const terms=s.terms.filter(term=>term.kind===termKind(item));
        if(terms.length){
          const mapping=renderMapping(item,s,locked,terms,true);mapping.children[0].id=id+'-mapping';panel.append(mapping);
          const suggested=issue.code==='mapping_confirmation_required'&&item.id===issue.candidate_id&&terms.find(term=>term.iri===issue.suggested_iri);
          if(suggested&&s.mappings[item.id]!==suggested.iri){
            const adopt=button('采用建议：'+(suggested.label||suggested.iri),()=>controller.mapping(item.id,suggested.iri,{keepPreview:true}));
            adopt.disabled=locked;panel.append(adopt);
          }
        }else if(issue.code==='term_kind_conflict'){
          panel.append(node('p','subtle','暂无同类已发布术语可供映射。'));
        }
      }
      const isMissingDependency=issue.code==='dependency_missing'&&item.id===issue.candidate_id&&item.kind==='entity';
      if(issue.code!=='term_kind_conflict'&&!awaitingDraft(item)&&(selected||previousIds.has(item.id)||isMissingDependency)){
        const toggle=button(selected?'暂缓此候选':previousIds.has(item.id)?'恢复此候选':'补选关联实体',()=>controller.selectMany([item.id],!selected,{keepPreview:true}));
        toggle.id=id+'-selection';toggle.disabled=locked;panel.append(toggle);
        if(!selected&&previousIds.has(item.id))panel.append(node('p','subtle','已从本次选择移除，仍可在候选列表中核对。'));
      }
      return panel;
    }
    function issueTechnical(issue){
      const technical=node('details','oi-technical');
      technical.append(node('summary',null,'技术信息'),node('pre',null,JSON.stringify(issue,null,2)));
      return technical;
    }
    function renderTermConflict(s,issue,index,locked,candidate,other){
      const name=issue.target_label||candidate?.proposed_type||other?.proposed_type||'未命名定义';
      const inBatch=issue.definition_source==='selection';
      const origin=({selection:'本批候选',published:'正式本体中的定义',draft:'目标草案中的定义'})[issue.definition_source]||'已有定义';
      const sides=[{item:candidate,kinds:[termKind(candidate)],origin:'本批候选',editable:true},
        {item:other,kinds:issue.existing_kinds?.length?issue.existing_kinds:[termKind(other)],origin,editable:inBatch}];
      for(const side of sides){
        side.label=kindLabels[side.item?.kind]||'候选';
        side.editable=side.editable&&!!side.item&&previewSelection.has(side.item.id)&&!awaitingDraft(side.item);
        side.selected=side.editable&&s.selected.includes(side.item.id);
      }
      const card=node('article','oi-issue');
      const deferred=sides.some(side=>side.editable&&!side.selected);
      card.append(node('h4',null,'同名定义的种类冲突'),node('p',null,
        `「${name}」对应了两种定义。${deferred?'下方显示本批调整。':inBatch?'在下方选本批要保留的一边。':'可在候选证据中核对映射，或暂缓这条候选。'}`));
      const comparison=node('div','oi-term-conflict-sides');
      let panel=null;
      for(const [position,side] of sides.entries()){
        const {item}=side,opposite=sides[1-position],id=`oi-term-conflict-${index}-${position}`;
        const column=node('section','oi-term-conflict-side');
        const kinds=side.kinds.filter(Boolean).map(kind=>definitionKindLabels[kind]||'其他定义').join('、')||'定义';
        column.append(node('small','oi-term-conflict-origin',side.origin),node('h5',null,`${kinds}「${name}」`));
        if(item){
          column.append(node('p','oi-term-conflict-fact',describeCandidate(item)));
          if(item.document_title&&item.document_title!==item.document_id)column.append(node('small','subtle',sourceName(item)));
        }
        if(side.editable){
          const state=node('span','oi-term-conflict-state'+(side.selected?'':' is-deferred'),side.selected?'本批已选':'已暂缓 · 可恢复');
          state.setAttribute('role','status');column.append(state);
        }
        const actions=node('div','oi-issue-actions');
        if(item){
          const expanded=openIssueDetail===id;
          const view=button(`查看${side.label}证据`,()=>{openIssueDetail=expanded?null:id;render();doc.getElementById(view.id)?.focus({preventScroll:true});});
          view.id=id+'-toggle';view.setAttribute('aria-expanded',String(expanded));view.setAttribute('aria-controls',id);actions.append(view);
          if(expanded)panel=renderIssueDetail(s,item,issue,id,locked,new Set());
        }
        if(side.editable){
          const choose=side.selected&&opposite.selected;
          const label=choose?`保留此${side.label}，暂缓${opposite.label}候选`:side.selected?`暂缓此${side.label}候选`:`恢复此${side.label}候选`;
          const action=button(label,()=>controller.selectMany([choose?opposite.item.id:item.id],!side.selected,{keepPreview:true}));
          action.id=id+'-selection';action.disabled=locked;actions.append(action);
        }
        if(actions.children.length)column.append(actions);
        comparison.append(column);
      }
      card.append(comparison);
      if(panel)card.append(panel);
      card.append(issueTechnical(issue));
      return card;
    }
    function renderIssue(s,issue,items,bindings,index,locked,previousIds){
      if(typeof issue==='string')issue={message:issue};
      const candidate=items.get(issue.required_by||issue.candidate_id);
      const targetIri=issue.target_iri||bindings.get(candidate?.id)||s.mappings[candidate?.id];
      let other=items.get(issue.required_by?issue.candidate_id:issue.other_candidate_id)||issue.related_candidate;
      if(issue.code==='term_kind_conflict')return renderTermConflict(s,issue,index,locked,candidate,other);
      if(!other&&candidate&&issue.code==='mapping_conflict'){
        other=s.items.find(item=>item.id!==candidate.id&&item.kind===candidate.kind&&item.proposed_type===candidate.proposed_type&&
          bindings.has(item.id)&&bindings.get(item.id)!==targetIri);
      }
      const card=node('article','oi-issue');
      let title='候选需要核对',explanation=issue.message;
      let left=candidate&&describeCandidate(candidate),right=null;
      const target=termName(s,targetIri,issue.target_label||candidate?.proposed_type);
      switch(issue.code){
        case 'mapping_confirmation_required':
          title='待确认复用';explanation='核对这条候选是否应复用对应的已发布术语。';
          right='已发布术语 · '+termName(s,issue.suggested_iri,issue.suggested_label);break;
        case 'mapping_conflict':
          title='同名候选映射不一致';explanation='核对同名候选应统一映射，还是需要按不同含义分批处理。';
          if(left&&targetIri)left+=' → '+target;
          if(issue.other_target_iri||other)right=(other?describeCandidate(other)+' → ':'另一条候选 → ')+termName(s,issue.other_target_iri||bindings.get(other?.id),issue.other_target_label||other?.proposed_type);
          break;
        case 'invalid_published_mapping':
          title='已选映射不可用';right='所选术语 · '+target;break;
        case 'draft_term_retired':
          title='定义已停用';right='目标定义 · '+target;break;
        case 'datatype_conflict':
          title='属性值类型不一致';
          if(left&&valueLabels[issue.datatype])left+='（'+valueLabels[issue.datatype]+'）';
          right=(other?describeCandidate(other):'定义要求')+(issue.expected_datatypes?.length?' · '+issue.expected_datatypes.map(value=>valueLabels[value]||'其他数据类型').join('、'):'');break;
        case 'materialized_mapping_changed':
          title='与已入库事实的类型不一致';
          if(left&&targetIri)left+=' → '+target;
          if(issue.other_target_iri)right='已入库事实 · '+(issue.existing_fact_label?issue.existing_fact_label+' → ':'')+termName(s,issue.other_target_iri,issue.other_target_label);break;
        case 'candidate_bound_to_other_draft':
        case 'candidate_already_bound': {
          title='候选已关联草案';
          const draft=drafts.find(item=>item.id===issue.draft_id);
          right=draft?.title?'关联草案 · '+draft.title:null;break;
        }
        case 'ontology_validation_failed': title='与本体约束冲突';break;
        default:
          if(issue.required_by){
            title=issue.code==='dependency_source_mismatch'?'关联实体来源不一致':'需要核对关联实体';
            const role=({subject:'起点实体',object:'终点实体',entity:'所属实体'})[issue.endpoint_role]||'关联实体';
            right=role+' · '+(other?describeCandidate(other):'未选中或未加载');
          }
      }
      card.append(node('h4',null,title));
      for(const [description,record] of [[left,candidate],[right,other]]){
        if(!description)continue;
        const line=node('div','oi-issue-side');line.append(node('strong',null,description));
        if(record?.document_title&&record.document_title!==record.document_id)line.append(node('small',null,sourceName(record)));
        card.append(line);
      }
      if(explanation)card.append(node('p',null,explanation));
      const relatedIds=new Set([candidate?.id,other?.id]);
      const validations=issue.validation_details||issue.report?.errors?.map(row=>({constraint:row.constraint,field_label:row.path_label}))||[];
      for(const failure of validations){
        const check=node('div','oi-issue-check');
        const labels={MaxCountConstraintComponent:'数量超过上限',MinCountConstraintComponent:'缺少必填值',DatatypeConstraintComponent:'数据类型不符',ClassConstraintComponent:'关联实体类型不符'};
        const constraint=labels[failure.constraint]||(failure.constraint?'约束校验未通过':failure.message||'规则校验未通过');
        check.append(node('strong',null,[failure.focus?.label,failure.field_label,constraint].filter(Boolean).join(' · ')));
        for(const fact of failure.related||[])check.append(node('p',null,`${fact.existing?'已入库':'本次候选'} · ${fact.label}`));
        for(const fact of [failure.focus,...failure.related||[]])for(const id of fact?.candidate_ids||[])relatedIds.add(id);
        card.append(check);
      }
      const actions=node('div','oi-issue-actions');let panel;
      for(const id of relatedIds){
        const item=items.get(id);if(!item)continue;
        const panelId=`oi-issue-${index}-${encodeURIComponent(id)}`,expanded=openIssueDetail===panelId;
        const action=id===candidate?.id?'查看候选详情':id===other?.id?'查看另一条候选':'查看 · '+describeCandidate(item);
        const view=button(action,()=>{openIssueDetail=expanded?null:panelId;render();doc.getElementById(view.id)?.focus({preventScroll:true});});
        view.id=panelId+'-toggle';view.setAttribute('aria-expanded',String(expanded));view.setAttribute('aria-controls',panelId);actions.append(view);
        if(expanded)panel=renderIssueDetail(s,item,issue,panelId,locked,previousIds);
      }
      if(actions.children.length)card.append(actions);
      if(panel)card.append(panel);
      card.append(issueTechnical(issue));
      return card;
    }
    function renderPreview(s,locked){const p=s.preview,stats=previewSummary(p),box=node('section','oi-preview');box.id='oi-selection-preview';box.append(node('h3',null,'03 核对预览并确认'),node('p',null,`${s.target==='reuse'?'确认后写入所选知识':s.target==='new'?'确认后新建草案，等待审核发布':'确认后加入所选草案，等待审核发布'} · 关联知识 ${(p.associated_fact_scope||[]).length} 条`),node('p','oi-preview-definition-summary',`新增定义：实体类型 ${stats.newClasses} 个 · 关系类型 ${stats.newRelations} 个 · 属性 ${stats.newAttributes} 个`),node('p','oi-preview-fact-summary',`候选知识 ${stats.selected} 条：实体 ${stats.entities} 条 · 关系 ${stats.relations} 条 · 属性 ${stats.attributes} 条`),node('p','subtle','定义是类型与字段的规则；候选知识是从原文抽出的实体、关系或属性陈述，均不是段落数。'));
        const reusedDependencies=draftDependencies(s).length;
        if(reusedDependencies)box.append(node('p','oi-dependency-note',`本次选择 ${s.selected.length} 条候选，复用原草案关联实体 ${reusedDependencies} 条，合计核对 ${selectionIds(s).length} 条。`));
        const names=new Map(s.terms.map(term=>[term.iri,term.label||term.iri]));
        for(const binding of [...p.new||[],...p.reused||[]]){const item=s.items.find(row=>row.id===binding.candidate_id);if(item?.proposed_type&&!names.has(binding.target_iri))names.set(binding.target_iri,item.proposed_type);}
        if(p.normalized_types?.length){
          const groups=node('details','oi-preview-details');
          groups.append(node('summary',null,`核对类型归并（${p.normalized_types.length} 组）`));
          const list=node('ul');
          for(const group of p.normalized_types){
            names.set(group.target_iri,group.label);
            const row=node('li',null,`${group.aliases.join('、')} → ${group.label} `);
            if(group.separable_keys?.length){const keep=button('保留原类型',()=>controller.separateTypes(group.separable_keys));keep.disabled=locked;row.append(keep);}
            list.append(row);
          }
          groups.append(list);box.append(groups);
        }
        if(s.separateTypeKeys.length){const restore=button('重新建议已拆分的类型',()=>controller.separateTypes(null));restore.disabled=locked;box.append(restore);}
        const detail=node('details','oi-preview-details');detail.open=false;detail.append(node('summary',null,`查看定义修改明细（${new Set((p.suggestions||[]).map(item=>item.target_iri)).size} 个定义）`),node('p','subtle',`${stats.operations} 项底层操作：创建、名称、说明和约束分别计数；不是新增知识条数。`));
        for(const suggestion of p.suggestions||[]){const d=node('details','oi-diff'),technical=node('details','oi-technical');
          technical.append(node('summary',null,'技术详情（原始操作与 RDF 值）'),node('pre',null,JSON.stringify(suggestion,null,2)));
          d.append(node('summary',null,changeTitle(suggestion,names)),node('pre','oi-change-values','修改前\n'+changeValue(suggestion.before,names)+'\n修改后\n'+changeValue(suggestion.after,names)),technical);detail.append(d);}box.append(detail);
        const facts=p.associated_fact_scope||[],items=[...s.items,...facts];
        const outcomes=new Map((p.fact_outcomes||[]).map(item=>[item.candidate_id,item]));
        const outcomeLabels={add:'预计新增',reuse:'预计复用',skip:'预计跳过',pending:'等待结构获批',blocked:'暂不能处理'};
        const counts={};for(const outcome of outcomes.values())counts[outcome.outcome]=(counts[outcome.outcome]||0)+1;
        if(p.reused?.length)box.append(node('p','oi-mapping-confirmed',`复用已发布术语的候选 ${p.reused.length} 条`));
        const blocking=[...p.conflicts||[],...p.missing_dependencies||[]];
        if(blocking.length){
          const byId=new Map(items.map(item=>[item.id,item])),section=node('section','oi-issues'),previousIds=new Set(facts.map(item=>item.id));
          section.id='oi-preview-issues';section.tabIndex=-1;
          const bindings=new Map([...p.new||[],...p.reused||[]].map(item=>[item.candidate_id,item.target_iri]));
          section.append(node('h4',null,`待处理问题（${blocking.length} 项）`),node('p','subtle','展开相关候选核对证据和本次处理方式。调整后可一起重新预览。'));
          if(blocking.some(issue=>issue.code==='term_kind_conflict'))section.append(node('p','subtle','暂缓的候选可稍后核对。若两种含义都要保留，请在本体建模中用不同的名称区分定义。'));
          for(const [index,issue] of blocking.slice(0,5).entries())section.append(renderIssue(s,issue,byId,bindings,index,locked,previousIds));
          if(blocking.length>5){
            const more=node('details','oi-more-issues');more.id='oi-more-issues';more.open=moreIssuesOpen;
            more.append(node('summary',null,`查看其余 ${blocking.length-5} 项`));
            for(const [index,issue] of blocking.slice(5).entries())more.append(renderIssue(s,issue,byId,bindings,index+5,locked,previousIds));
            section.append(more);
          }
          box.append(section);
        }else box.append(node('p','oi-outcome-summary',Object.entries(counts).map(([key,count])=>(outcomeLabels[key]||'待核对')+' '+count+' 条').join(' · ')));
        const factSection=node('details','oi-fact-preview');factSection.open=facts.length<=10;factSection.append(node('summary',null,'逐条关联知识预期结果'));
        if(blocking.length)factSection.open=false;
        for(const fact of facts){
          const outcome=outcomes.get(fact.id),row=node('article','oi-fact-row');
          row.append(node('strong',null,describeCandidate(fact)),
            node('p',outcome?.outcome==='skip'||outcome?.outcome==='blocked'?'oi-error':'oi-fact-outcome',
              outcome?`${outcomeLabels[outcome.outcome]||'未判定'} · ${outcome.message||'未提供判定原因'}`:'服务尚未提供此事实的预期结果，请重新预览。'));
          factSection.append(row);
        }box.append(factSection);
        const expectedIds=selectionIds(s),completeFacts=facts.length===expectedIds.length&&expectedIds.every(id=>facts.some(item=>item.id===id)&&outcomeLabels[outcomes.get(id)?.outcome]);
        if(!s.previewDirty&&!completeFacts)box.append(node('p','oi-error','逐条事实范围或预期结果不完整，暂不能确认。请重新读取并预览。'));
        for(const message of p.warnings||[])box.append(node('p','oi-warning',diagnosticText(message,items)));
        const reuse=s.target==='reuse',needsPreview=s.previewDirty||blocking.length>0||!completeFacts;
        const apply=button(reuse?'确认写入所选知识':'确认加入草案，等待发布',()=>controller.apply(reuse?'reuse':'add'));
        apply.disabled=locked||needsPreview||!(reuse?p.can_confirm_reuse:p.can_add);
        const footer=node('div','oi-confirmbar'),back=button('返回调整选择',()=>controller.back());back.disabled=locked;
        const missingMapping=reuse&&s.selected.some(id=>!s.mappings[id]);
        const selected=new Set(s.selected),deferred=[...previewSelection].filter(id=>!selected.has(id)).length;
        const adjustment=deferred?`本批已选 ${selected.size} 条，已暂缓 ${deferred} 条。重新预览后更新结果。`:`当前已选 ${selected.size} 条。上次结果待更新，请重新预览。`;
        const status=node('span',null,!selected.size?'请恢复或选择至少一条候选。':missingMapping?'直接入库需要为每条候选确认映射。':s.previewDirty?adjustment:blocking.length?'处理冲突后，重新预览即可继续。':reuse?'确认后写入所选知识':'本次只加入草案，知识仍待审核发布');
        status.setAttribute('role','status');footer.append(back,status);
        if(needsPreview){
          const refresh=button('重新预览本批候选',async()=>{
            await controller.preview();
            const target=doc.getElementById('oi-preview-issues')||doc.getElementById('oi-selection-preview');
            target?.focus({preventScroll:true});revealInDrawer(target);
          });
          refresh.classList.add('primary');refresh.disabled=locked||!s.selected.length||missingMapping;footer.append(refresh);
        }else apply.classList.add('primary');
        footer.append(apply);box.tabIndex=-1;box.append(footer);host.append(box);
      }
    function progressCard(title,description){
      const box=node('section','oi-progress');box.setAttribute('role','status');box.setAttribute('aria-live','polite');
      const spinner=node('span','oi-spinner');spinner.setAttribute('aria-hidden','true');box.append(spinner,node('h3',null,title),node('p',null,description));return box;
    }
    function render(){if(!host||preparing)return;const s=controller.state;
      const oldScroll=host.querySelector?.('.oi-list-pane')?.scrollTop||0,focused=doc.activeElement?.id;
      const stage=s.busy&&['preview','apply','refresh'].includes(s.activity)?'progress':s.pending?'pending':s.receipt?'receipt':s.preview?'preview':'selection';
      const sameStage=stage===renderedStage;
      const bodyScroll=sameStage?drawer.body.scrollTop:0;
      if(s.preview!==renderedPreview){
        renderedPreview=s.preview;previewSelection=new Set(s.preview?s.selected:[]);openIssueDetail=null;moreIssuesOpen=false;
      }else if(renderedStage==='preview')moreIssuesOpen=doc.getElementById('oi-more-issues')?.open||false;
      renderedStage=stage;
      // Replacing all children can clamp the scroll owner to zero. Keep the
      // selection viewport stable; new progress/preview/result stages start fresh.
      if(!sameStage)drawer.body.scrollTop=0;
      host.replaceChildren();
      const current=context(),locked=s.busy||!!s.pending,scope=s.scope;
      const resultMode=!!s.receipt||s.busy&&['apply','refresh'].includes(s.activity);host.setAttribute('aria-busy',String(s.busy));
      host.append(node('p','oi-context',`${scope.runId?'本次处理':scope.batchId?'本批次':scope.documentId?'本文档':scope.candidateIds?.length?'所选候选':'当前项目'}${scope.documentTitle?' · '+scope.documentTitle:''} · ${s.ontologyId?'已有正式本体':'本体尚未发布'}`));
      if(!resultMode)host.append(node('p','oi-scope',scope.runId?'仅核对此次处理对应的当前候选；旧结果已被重跑替换时不会混入新结果。':scope.documentId?'显示这份资料当前的候选；资料处理完成后，仍需核对候选才能成为正式知识。':scope.batchId?'只显示本批次成功处理且来源身份可核对的候选。':'当前项目的候选池。可按来源、种类或建议类型筛选后批量核对。'));
      if(s.scopeNote)host.append(node('p','oi-warning',s.scopeNote));
      if(s.error){const e=node('p','oi-error',s.error);e.setAttribute('role','alert');host.append(e);}
      if(s.busy&&['preview','apply','refresh'].includes(s.activity)){
        const reuse=s.target==='reuse'||s.pending?.path==='/confirm-reuse';
        host.append(progressCard(s.activity==='preview'?'正在核对所选候选':s.activity==='refresh'?'已保存，正在同步页面':reuse?'正在确认知识入库':'正在加入工作草案',
          s.activity==='preview'?`已选 ${s.selected.length} 条候选，正在校对类型、来源和处理结果。`:s.activity==='refresh'?'服务已返回保存结果，正在更新草案与数量。':`正在提交 ${s.pending?.body.candidate_ids.length??s.selected.length} 条候选，请稍候，重复提交已停用。`));return;
      }
      if(s.pending){host.append(node('p','oi-warning',`上次确认结果未知。原请求选中 ${s.pending.body.candidate_ids.length} 条候选，目标 ${s.pending.body.target_draft_id||(s.pending.path==='/confirm-reuse'?'仅复用正式术语':'确认时新建草案')}，正式基线 ${s.pending.body.expected_ontology_id||'空基线'}。已恢复原请求身份；只有点击下方按钮才重试核对。`));
        const retry=button('重试原请求并核对回执',()=>controller.apply(s.pending.path==='/confirm-reuse'?'reuse':'add'));retry.disabled=s.busy;host.append(retry);return;}
      if(s.receipt){const receipt=node('section','oi-receipt');receipt.setAttribute('role','status');
        const heading=node('h3'),icon=node('span','oi-result-icon','✓');icon.setAttribute('aria-hidden','true');heading.append(icon,node('span',null,s.receipt.structure?'已加入草案，等待审核发布':'知识确认已完成'));receipt.append(heading,node('p',null,receiptText(s.receipt)));
        const stats=s.receiptSummary;
        if(stats&&stats.selected===s.receipt.facts?.selected)receipt.append(node('p','oi-receipt-counts',`实体 ${stats.entities} 条 · 关系 ${stats.relations} 条 · 属性 ${stats.attributes} 条`));
        if(s.receipt.structure)receipt.append(node('p','oi-next-step','下一步：查看草案 → 校验并审核 → 填写发布说明 → 发布。'));
        for(const [index,row] of (s.receipt.facts?.per_batch||[]).entries())receipt.append(node('p','subtle',`来源处理 ${index+1} · 新增 ${row.added??'待核对'} / 复用 ${row.reused??'待核对'} / 跳过 ${row.skipped??'待核对'}`));
        const technical=node('details','oi-technical');technical.append(node('summary',null,'查看技术回执'));technical.ontoggle=()=>{if(technical.open&&technical.children.length===1)technical.append(node('pre',null,JSON.stringify(s.receipt,null,2)));};receipt.append(technical);
        if(s.receipt.draft_id){const view=button('查看这份工作草案',async()=>{await root.OntologyModel.selectDraft(s.receipt.draft_id);drawer.close();});view.classList.add('primary');receipt.append(view);}
        receipt.append(button('重新读取待处理候选',()=>controller.open(scope)));host.append(receipt);return;}
      if(s.preview){renderPreview(s,locked);if(focused)doc.getElementById(focused)?.focus({preventScroll:true});drawer.body.scrollTop=bodyScroll;return;}
      const pendingCount=s.documents.reduce((sum,item)=>sum+(item.pending_count||0),0);
      const scopedCount=s.scope.reviewDraft?s.items.filter(item=>s.scope.candidateIds?.includes(item.id)).length:0;
      const documentSummary=s.scope.reviewDraft?`已读取 ${scopedCount} / ${s.scope.candidateIds?.length||0} 条关联候选`
        :s.documentsComplete?`来自 ${s.documents.filter(item=>item.pending_count>0).length} 份资料，共 ${pendingCount} 条候选内容待核对`
        :`已读取 ${s.documents.length} 份资料，${pendingCount} 条候选内容待核对 · 资料总数待核对`;
      host.append(node('p','oi-document-summary',documentSummary));
      if(s.documents.some(item=>item.dependency_count))host.append(node('p','oi-filter-note','待核对清单包含可复用的已入库关联实体；侧栏只统计新待核对候选。'));
      const visible=visibleItems(s),title=node('div','oi-section-heading');title.append(node('h3',null,'01 按资料选择候选'),node('span',null,`当前列表 ${visible.length} 条 · 全部已选 ${s.selected.length} 条 · 已加载 ${s.items.length} / ${s.scope.candidateIds?.length?s.items.length:s.total}`));host.append(title);renderFilters(s,locked);
      const selectable=visible.filter(item=>!awaitingDraft(item));
      const tools=node('div','oi-bulk-tools'),selectAll=button(`选择当前列表（${selectable.length} 条）`,()=>controller.selectMany(selectable.map(item=>item.id),true)),clear=button('清空全部选择',()=>controller.selectMany([...s.selected],false));
      selectAll.disabled=locked||!selectable.length;clear.disabled=locked||!s.selected.length;tools.append(selectAll,clear);
      const suggestions=s.items.filter(item=>s.selected.includes(item.id)&&!s.mappings[item.id]&&compatible(s,item));
      const suggested=button(`批量采用已有类型建议（${suggestions.length} 条）`,()=>controller.useSuggestedMappings());suggested.disabled=locked||!suggestions.length;tools.append(suggested);
      const dependencies=s.items.filter(item=>item.kind==='entity'&&!awaitingDraft(item)&&!s.selected.includes(item.id)&&(item.required_by||[]).some(id=>s.selected.includes(id)));
      if(dependencies.length){const supplement=button(`补选关联实体（${dependencies.length} 条）`,()=>controller.selectMany(dependencies.map(item=>item.id),true));supplement.disabled=locked;tools.append(supplement);}
      if(!s.scope.reviewDraft)host.append(tools);
      const confirmed=s.selected.filter(id=>s.mappings[id]).length,missing=s.selected.length-confirmed;
      const mappingSummary=node('div','oi-mapping-summary');
      const feedback=node('p','oi-mapping-confirmed',s.bulkMapped===null?'':`本次确认 ${s.bulkMapped} 条复用映射`);
      feedback.setAttribute('role','status');mappingSummary.append(feedback);
      if(s.selected.length||s.filters.mapping){
        const views=node('div','oi-mapping-views');views.setAttribute('role','group');views.setAttribute('aria-label','查看所选候选的复用状态');
        for(const [key,label] of [['','全部候选'],['confirmed',`已确认复用 ${confirmed} 条`],['unconfirmed',`待核对 ${missing} 条`]]){
          const view=button(label,()=>{
            s.filters={status:s.filters.status==='draft'?'all':s.filters.status,document:'',kind:'',type:'',mapping:key};
            if(key)for(const item of visibleItems(s))s.expandedDocuments[item.document_id||'']=true;
            render();doc.getElementById(view.id)?.focus({preventScroll:true});
          });
          view.id='oi-mapping-view-'+(key||'all');view.setAttribute('aria-pressed',String((s.filters.mapping||'')===key));view.disabled=locked;views.append(view);
        }
        mappingSummary.append(views);
      }
      host.append(mappingSummary);
      const layout=node('div','oi-work-layout'),list=node('div','oi-list-pane');list.setAttribute('aria-label','候选列表');
      const directoryTools=node('div','oi-directory-tools');
      for(const [label,on] of [['全部展开',true],['全部收起',false]]){const action=button(label,()=>controller.expandDocuments(on));action.disabled=locked;directoryTools.append(action);}host.append(directoryTools);
      const active=visible.find(item=>item.id===s.detailId)||visible[0];if(active)s.detailId=active.id;
      for(const document of s.documents.filter(item=>!s.filters.document||item.document_id===s.filters.document)){
        const id=document.document_id,group=visible.filter(item=>(item.document_id||'')===id),allLoaded=s.items.filter(item=>(item.document_id||'')===id);
        if(s.filters.mapping&&!group.length)continue;
        const expanded=!!s.expandedDocuments[id],container=node('section','oi-document-group'),heading=node('div','oi-source-heading');
        const toggle=button('',()=>controller.toggleDocument(id));toggle.className='oi-document-toggle';toggle.id='oi-document-toggle-'+encodeURIComponent(id);toggle.setAttribute('aria-expanded',String(expanded));toggle.setAttribute('aria-controls','oi-document-body-'+encodeURIComponent(id));
        const chevron=node('span','oi-document-chevron');chevron.setAttribute('aria-hidden','true');
        toggle.append(chevron,node('strong',null,sourceName(document)));
        const filtered=s.filters.kind||s.filters.type||s.filters.mapping;
        const status=s.filters.status||'pending',count=filtered?group.length:status==='draft'?document.draft_count:status==='all'?document.total:document.pending_count;
        const selected=allLoaded.filter(item=>s.selected.includes(item.id));
        const mapped=selected.filter(item=>s.mappings[item.id]).length;
        heading.append(toggle,node('small',null,`${filtered?'已加载匹配':status==='draft'?'已加入草案':status==='all'?'候选':'待核对'} ${count} 条 · 已选 ${selected.length} 条${mapped?' · 已确认复用 '+mapped+' 条':''}`));container.append(heading);
        const content=node('div','oi-document-body');content.id='oi-document-body-'+encodeURIComponent(id);content.hidden=!expanded;content.setAttribute('role','region');content.setAttribute('aria-labelledby',toggle.id);container.append(content);list.append(container);
        if(!expanded)continue;
        const candidates=group.filter(item=>!awaitingDraft(item)),allSelected=candidates.length>0&&candidates.every(item=>s.selected.includes(item.id)),pick=button(allSelected?`取消本资料已加载候选（${candidates.length} 条）`:`选择本资料已加载候选（${candidates.length} 条）`,()=>controller.selectMany(candidates.map(item=>item.id),!allSelected));pick.disabled=locked||!candidates.length;
        if(!s.scope.reviewDraft)content.append(pick);
        content.append(node('small','oi-document-loaded',`已加载 ${allLoaded.length} / ${document.total} 条`));

        for(const item of group){const row=node('article','oi-candidate'+(s.selected.includes(item.id)?' is-selected':'')),label=node('label','oi-candidate-select'),input=node('input');input.type='checkbox';input.checked=s.selected.includes(item.id);input.disabled=locked||!!s.scope.reviewDraft||awaitingDraft(item);input.id='oi-pick-'+s.items.indexOf(item);input.setAttribute('aria-label','选择候选：'+describeCandidate(item));
          input.onchange=()=>run(()=>controller.select(item.id,input.checked));label.append(input,node('span','sr-only','选择候选'));row.append(label);
          const open=button(describeCandidate(item),()=>{s.detailId=item.id;render();});open.className='oi-open-detail';open.id='oi-detail-'+s.items.indexOf(item);open.setAttribute('aria-pressed',String(s.detailId===item.id));row.append(open,node('small','oi-kind',kindLabels[item.kind]||'候选'));
          row.append(node('small','oi-row-status'+(s.mappings[item.id]?' oi-row-mapped':''),s.mappings[item.id]?'复用 · '+termName(s,s.mappings[item.id]):item.materialized?'已入库 · 依赖复用':awaitingDraft(item)?'已加入草案 · 待发布':'待核对'));content.append(row);
        }
        if(s.documentErrors[id])content.append(node('p','oi-error',s.documentErrors[id]));
        // 只有一个资料时，列表底部的「加载下一页候选」已覆盖同一动作，
        // 资料内不再重复出现第二个读取按钮；仅保留读取失败后的重试入口。
        if((s.documents.length>1&&allLoaded.length<document.total)||s.documentErrors[id]){const more=button(s.documentErrors[id]?'重试读取本资料':allLoaded.length?'继续读取本资料':'读取本资料候选',()=>controller.loadDocument(id));more.disabled=locked;content.append(more);}
        if(!group.length)content.append(node('p','subtle',allLoaded.length?'本资料已加载内容没有匹配当前筛选的候选。':'展开资料后按需读取候选，选择只作用于已加载内容。'));
      }
      if(!visible.length&&s.items.length)list.append(node('p','subtle',(s.filters.status||'pending')==='pending'?'当前筛选没有待核对候选。已加入草案的内容可切换到「已加入草案 · 待发布」查看。':'当前筛选没有匹配候选，可调整上方筛选。'));
      if(s.offset<s.total){
        const pagination=node('div','oi-pagination');
        const progressText=()=>`正在加载候选（${s.offset} / ${s.total}）`;
        const progress=node('p','oi-page-progress',s.activity==='load-all'?progressText():'');
        progress.id='oi-load-all-progress';progress.setAttribute('role','status');
        const all=button('加载全部候选',()=>controller.loadAll(()=>{
          const activeProgress=doc.getElementById('oi-load-all-progress');
          if(activeProgress)activeProgress.textContent=progressText();
        }));all.classList.add('primary');all.disabled=locked;
        const more=button(`加载下一页候选（已加载 ${s.items.length} / ${s.total}）`,()=>controller.more());more.classList.add('oi-load-more');more.disabled=locked;
        pagination.append(all,more,progress);list.append(pagination);
      }
      else if(s.items.length)list.append(node('p','oi-list-complete','已加载全部候选'));
      layout.append(list,renderDetail(active,s,locked));host.append(layout);list.scrollTop=oldScroll;
      if(s.scope.reviewDraft){
        if(focused)doc.getElementById(focused)?.focus({preventScroll:true});
        drawer.body.scrollTop=bodyScroll;
        return;
      }
      if(!s.items.length){host.append(node('p','subtle',s.busy?'正在读取候选…':'当前范围没有可处理的发现候选。结构待定统计还可能包含旧知识，请核对其类型或手动补充定义。'));
        if(!s.busy)host.append(button('回到建模页新增定义',()=>{drawer.close();const menu=doc.getElementById('om-definition-menu');if(menu){menu.open=true;menu.querySelector('summary')?.focus();}}));}
      renderGoals(s,locked);
      const reusedDependencies=draftDependencies(s).length;
      if(reusedDependencies)host.append(node('p','oi-dependency-note',`将复用所选草案中已有的 ${reusedDependencies} 条关联实体，与本次选择一起核对；不会重复创建实体。`));
      const actions=node('div','oi-actions');actions.append(node('strong',null,`已选 ${s.selected.length} 条 · 已确认复用 ${confirmed} 条 · 待核对 ${missing} 条`));
      actions.append(node('span',null,!s.target?'选择处理方式后预览。':s.target==='reuse'&&missing?'直接确认知识前，每条所选候选都需要映射。':''));
      const preview=button(s.busy?'正在处理…':!s.target?'下一步：选择处理方式':'预览选中内容（只读）',async()=>{
        if(!s.target){const goal=doc.getElementById('oi-processing-goal');revealInDrawer(goal);goal?.focus({preventScroll:true});return;}
        await controller.preview();revealInDrawer(doc.getElementById('oi-selection-preview'));
      });preview.classList.add('primary');preview.disabled=locked||!s.selected.length;actions.append(preview);host.append(actions);

      if(focused)doc.getElementById(focused)?.focus({preventScroll:true});
      drawer.body.scrollTop=bodyScroll;
    }
    return {createController,receiptText,state:controller.state,openTermGroups,
      async open(scope={}){ensure();drawer.open({trigger:scope.trigger});const serial=++openSerial,openedProject=context().project;preparing=true;
        renderedStage=null;drawer.body.scrollTop=0;
        host.replaceChildren(progressCard('正在读取候选核对工作区','正在读取当前本体、工作草案和候选知识。'));
        try{if(scope.projectId&&scope.projectId!==context().project)throw Error('项目已变化，请重新打开。');
          if(controller.hasPending(openedProject)){await controller.open(scope);return;}
          await bounded(root.OntologyModel.refresh(),'当前本体读取超时，请重试；没有保存任何结构修改。');
          if(serial!==openSerial||openedProject!==context().project)return;
          const project=context().project;const result=await bounded(api('/api/projects/'+encodeURIComponent(project)+'/ontology-drafts',undefined,'GET'),'草案列表读取超时，请重试。');
          if(serial!==openSerial||project!==context().project)return;drafts=(result.items||[]).filter(d=>d.status==='pending');await controller.open(scope);
          if(serial===openSerial&&!['','new','reuse'].includes(controller.state.target)){
            const target=drafts.find(d=>d.id===controller.state.target);controller.target(target?.id||'',target?.revision);
          }
        }catch(error){if(serial===openSerial&&openedProject===context().project){host.replaceChildren(node('p','oi-error',error.message),button('重新读取',()=>this.open(scope)));}}
        finally{if(serial===openSerial){preparing=false;if(controller.state.open&&!controller.state.error)render();}}},
      close:()=>drawer?.close(),projectChanged(){termDrawer?.close({restoreFocus:false});drawer?.close({restoreFocus:false});controller.close();},
    };
  }
  return {createController,createUI,receiptText,describeCandidate,diagnosticText,previewSummary};
});
