(() => {
  const dimensions = {platforms:'适用平台', businesses:'适用业务', audiences:'适用对象'};
  const fields = {valid_from:'业务生效日期', valid_until:'业务失效日期', material_category:'资料类别',
    regulatory_type:'法规类型', regulatory_issuer:'发布机关', regulatory_number:'文号',
    regulatory_edition:'版本说明', regulatory_source_url:'发布链接'};
  const impacts = {chunks:'随资料更新的切片', pinned_chunks:'有独立范围的切片',
    pending_assertions:'待核对结果', entities:'实体', relations:'关系', attributes:'属性',
    related_documents:'关联资料', regulatory_comparisons:'监管对照', evidence:'保留原文引用的证据'};
  const impactDescriptions = {
    chunks:'切片的适用范围或生效条件会随资料更正，可影响对应筛选下的检索结果。',
    pinned_chunks:'切片已有单独的范围设置，需单独核对。',
    evidence:'引用继续指向已记录的原文版本和片段。同一片段可能同时出现在两个列表中。',
  };

  function draft(doc) {
    const metadata = doc.metadata || {};
    const values = {};
    for (const key of Object.keys(dimensions)) {
      const scope = metadata.applicability?.[key];
      values[key+'Mode'] = scope?.mode || 'unknown';
      values[key+'Values'] = (scope?.values || []).join('\n');
    }
    for (const key of Object.keys(fields)) {
      values[key] = key.startsWith('valid_') ? String(doc[key] || '').slice(0,10) : String(metadata[key] || '');
    }
    return values;
  }

  function changes(before, after) {
    const payload = {};
    const applicability = {};
    let scopeChanged = false;
    for (const [key,label] of Object.entries(dimensions)) {
      const mode = after[key+'Mode'];
      const values = [...new Set(after[key+'Values'].split(/\r?\n/).map(value=>value.trim()).filter(Boolean))];
      applicability[key] = mode === 'specific' ? {mode, values} : {mode};
      if (mode === 'specific' && !values.length) throw Error(`请填写${label}的具体值。`);
      scopeChanged ||= mode !== before[key+'Mode'] || (mode === 'specific' && values.join('\n') !== before[key+'Values']);
    }
    if (scopeChanged) payload.applicability = applicability;
    for (const key of Object.keys(fields)) {
      const value = after[key].trim();
      if (key.startsWith('regulatory_') && after.material_category !== 'regulatory') continue;
      if (value !== before[key].trim()) payload[key] = value || null;
    }
    return payload;
  }

  function mount(host, {document:doc, request, endpoint, accepts, onSaved}) {
    const make = (tag,text) => {
      const node = host.ownerDocument.createElement(tag);
      if (text !== undefined) node.textContent = text;
      return node;
    };
    const section = make('details');
    section.className = 'source-technical source-scope-correction';
    section.append(make('summary','更正资料范围'));
    const form = make('form');
    form.className = 'source-technical__body';
    section.append(form);
    host.append(section);
    const before = draft(doc), inputs = {};
    const options = {unknown:'未填写',all:'通用',specific:'指定范围'};
    const categories = {...(!before.material_category?{'':'沿用原有类别'}:{}),platform_rule:'平台规则',regulatory:'监管依据'};
    const types = {'':'未填写',...(window.ScopeFields?.regulatoryTypes || {})};
    function add(label, key, type, choices) {
      const field = make('label',label), input = make(choices?'select':type==='textarea'?'textarea':'input');
      if (choices) {
        const shown = {...choices};
        if (before[key] && !(before[key] in shown)) shown[before[key]]=before[key];
        for (const [value,text] of Object.entries(shown)) {
          const option = make('option',text); option.value=value; input.append(option);
        }
      } else if (type !== 'textarea') input.type = type;
      input.value = before[key];
      inputs[key] = input;
      field.append(input); form.append(field);
      return field;
    }
    const values = {};
    for (const [key,label] of Object.entries(dimensions)) {
      add(label,key+'Mode',null,options);
      values[key]=add(`${label}（每行一个）`,key+'Values','textarea');
    }
    add(fields.valid_from,'valid_from','date');
    add(fields.valid_until,'valid_until','date');
    add(fields.material_category,'material_category',null,categories);
    const regulatory = [add(fields.regulatory_type,'regulatory_type',null,types)];
    for (const key of ['regulatory_issuer','regulatory_number','regulatory_edition','regulatory_source_url']) {
      regulatory.push(add(fields[key],key,'text'));
    }
    const reason = make('input');
    reason.required=true; reason.maxLength=1000;
    reason.placeholder='例如：按原文核对后修正适用平台';
    const reasonLabel = make('label','更正原因（必填）'); reasonLabel.append(reason);
    const preview = make('button','预览影响'); preview.type='submit'; preview.formNoValidate=true; preview.className='secondary';
    const apply = make('button','确认更正'); apply.type='button';
    const actions = make('div'); actions.className='row'; actions.append(preview,apply);
    const help = make('p'); help.setAttribute('role','status');
    const impact = make('section'); impact.hidden=true; impact.className='source-correction-impact';
    form.append(reasonLabel,actions,help,impact);
    let review=null, pending='', notice='', revision=0;
    const active = () => (accepts?.() ?? true) && section.isConnected;
    const snapshot = () => changes(before,Object.fromEntries(Object.entries(inputs).map(([k,node])=>[k,node.value])));
    function sync() {
      for (const key of Object.keys(dimensions)) values[key].hidden = inputs[key+'Mode'].value !== 'specific';
      for (const field of regulatory) field.hidden = inputs.material_category.value !== 'regulatory';
      const blocked=Boolean(review?.result.active_task);
      const needsReason=!reason.value.trim();
      preview.disabled=Boolean(pending);
      apply.disabled=Boolean(pending)||!review||blocked||needsReason;
      if (pending || notice) help.textContent=pending||notice;
      else if (!review) help.textContent='修改字段后，请点击「预览影响」。';
      else if (blocked) help.textContent='这份资料有正在处理的任务。任务结束后可重新预览。';
      else if (needsReason) help.textContent='预览已完成。核对下方影响后，填写更正原因即可确认。';
      else help.textContent='可以确认更正。系统会记录本次修改及更正原因。';
    }
    function invalidate(event) {
      if (event.target!==reason) {
        revision++;review=null;impact.hidden=true;notice='';
      }
      sync();
    }
    form.addEventListener('input',invalidate);
    form.addEventListener('change',invalidate);
    function formatValue(value) {
      if (value && typeof value==='object') return Object.entries(dimensions)
        .map(([key,label])=>`${label} ${value[key]?.values?.join('、') || options[value[key]?.mode] || '未填写'}`).join(' · ');
      return value || '未填写';
    }
    function showReview(result,payload) {
      const diff=make('dl');
      for (const key of Object.keys(payload)) diff.append(
        make('dt',fields[key]||'适用范围'),
        make('dd',`${formatValue(result.before?.[key])} → ${formatValue(result.after?.[key])}`));
      const affected=make('ul');
      for (const [key,label] of Object.entries(impacts)) {
        const group=result.impact?.[key];
        if (!group?.count) continue;
        const item=make('li');
        const items=(group.items||[]).map(value=>value.label||value.id).filter(Boolean);
        const heading=`${label} ${group.count} 项`;
        if (items.length) {
          const detail=make('details'), names=make('ul');
          for (const name of items) names.append(make('li',name));
          if (group.count>items.length) names.append(make('li',`另有 ${group.count-items.length} 项`));
          detail.append(make('summary',heading));
          if (impactDescriptions[key]) detail.append(make('p',impactDescriptions[key]));
          detail.append(names);
          item.append(detail);
        } else item.textContent=heading;
        affected.append(item);
      }
      impact.replaceChildren(diff,affected);impact.hidden=false;
    }
    form.onsubmit = async event => {
      event.preventDefault();
      if (!active() || pending) return;
      let payload;
      try { payload=snapshot(); }
      catch(error) { notice=error.message;sync();return; }
      if (!Object.keys(payload).length) { notice='请先修改要更正的字段。';sync();return; }
      const serial=++revision;
      pending='正在核对关联资料和知识…';notice='';review=null;impact.hidden=true;sync();
      try {
        const result=await request(endpoint+'/preview',{expected_version:doc.version,changes:payload});
        if (!active() || serial!==revision) return;
        showReview(result,payload);
        review={result,payload};
      } catch(error) {
        if (active() && serial===revision) notice='预览失败。'+error.message;
      } finally { pending='';if (active())sync(); }
    };
    apply.onclick = async () => {
      if (!active() || apply.disabled) return;
      const {result,payload}=review;
      pending='正在保存更正…';notice='';sync();
      try {
        const updated=await request(endpoint+'/apply',{expected_version:doc.version,changes:payload,
          preview_fingerprint:result.preview_fingerprint,reason:reason.value.trim()});
        if (active()) onSaved(updated);
      } catch(error) {
        if (active()) notice='更正失败。'+error.message;
      } finally { review=null;pending='';if (active())sync(); }
    };
    sync();
  }

  window.SourceScopeCorrection={draft,changes,mount};
})();
