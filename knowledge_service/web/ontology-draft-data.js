// 草案响应把共用的证据数组集中传输，浏览器再按引用还原给各条操作。
/* Lossless browser transport. Evidence arrays are shared in memory, never copied per operation on the wire. */
(function(root,factory){const value=factory();if(typeof module==='object'&&module.exports)module.exports=value;else root.OntologyDraftData=value;
})(typeof window==='undefined'?globalThis:window,function(){
  'use strict';
  function decode(payload){
    if(!payload||typeof payload!=='object')return payload;
    if(!payload.id&&payload.draft)return {...payload,draft:decode(payload.draft)};
    if(!payload.evidence_sets)return payload;
    const result={...payload};delete result.evidence_sets;
    result.operations=(payload.operations||[]).map(operation=>{
      if(!Object.prototype.hasOwnProperty.call(operation,'evidence_set_id'))return operation;
      const evidence=payload.evidence_sets[operation.evidence_set_id];
      if(!Array.isArray(evidence)||evidence.length!==operation.evidence_count)throw Error('草案证据响应不完整，请重新读取。');
      const item={...operation,evidence};delete item.evidence_set_id;delete item.evidence_count;return item;
    });return result;
  }
  function route(path){
    if(/[?&]view=/.test(path))return path;
    const view=path.split('?')[0].endsWith('/decisions/batch-approve')?'receipt':'review';
    return path+(path.includes('?')?'&':'?')+'view='+view;
  }
  function applyBatchApproval(draft,result){
    const receipt=result.approval;
    const decisions=receipt.decisions;
    const mismatch='批量审核结果与当前草案不一致，请重新读取。';
    if(receipt.draft_id!==draft.id||!Array.isArray(decisions)||decisions.length!==result.batch?.approved||
      receipt.revision!==draft.revision+(decisions.length?1:0))throw Error(mismatch);

    const operations=new Map((draft.operations||[]).map(op=>[op.id,op.fingerprint]));
    const seen=new Set();
    for(const row of decisions){
      const id=row.operation_id;
      if(!operations.has(id)||operations.get(id)!==row.operation_fingerprint||seen.has(id)||row.action!=='approve')
        throw Error(mismatch);
      seen.add(id);
    }
    const updated={revision:receipt.revision,updated_at:receipt.updated_at};
    return {...draft,...updated,...(draft.draft?{draft:{...draft.draft,...updated}}:{}),
      decisions:[...(draft.decisions||[]).filter(row=>!seen.has(row.operation_id)),...decisions]};
  }
  async function request(path,body,method){return decode(await api(route(path),body,method));}
  return {applyBatchApproval,decode,request,route};
});
