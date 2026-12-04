/* Project management view. No native browser prompt/confirm APIs. */
(function(){
  const root = $('projects-root');
  if(!root) return;
  let projectsCache = [];
  let projectStats = new Map();
  let renderEpoch = 0;
  let entryEpoch = 0;
  document.addEventListener('workspace:page-changed',()=>{entryEpoch++;});
  $('project').addEventListener('change',()=>{entryEpoch++;});

  /* ---- custom modal (overlay + panel), ESC and click-outside close ---- */
  function openModal({title, body, footer}){
    const overlay = document.createElement('div');
    overlay.className = 'projects-modal-overlay';
    overlay.innerHTML = `
      <div class="projects-modal management-drawer" role="dialog" aria-modal="true" aria-label="${esc(title)}">
        <div class="projects-modal-header">
          <h3 class="projects-modal-title">${esc(title)}</h3>
          <button type="button" class="projects-modal-close" aria-label="关闭">×</button>
        </div>
        <div class="projects-modal-body">${body}<p class="projects-modal-feedback" role="status" aria-live="polite" hidden></p></div>
        ${footer ? `<div class="projects-modal-footer">${footer}</div>` : ''}
      </div>`;
    document.body.appendChild(overlay);
    requestAnimationFrame(()=>overlay.classList.add('active'));
    const close = ()=>{
      overlay.classList.remove('active');
      setTimeout(()=>overlay.remove(), 200);
      document.removeEventListener('keydown', onKey);
    };
    const onKey = e=>{ if(e.key==='Escape') close(); };
    document.addEventListener('keydown', onKey);
    overlay.querySelector('.projects-modal-close').onclick = close;
    overlay.addEventListener('click', e=>{ if(e.target===overlay) close(); });
    const feedbackHost=overlay.querySelector('.projects-modal-feedback');
    let invalidField=null;
    const feedback=(message,{error=false,field=null}={})=>{
      invalidField?.removeAttribute('aria-invalid');invalidField=field;
      feedbackHost.textContent=message;
      feedbackHost.hidden=!message;
      feedbackHost.setAttribute('role',error?'alert':'status');
      feedbackHost.setAttribute('aria-live',error?'assertive':'polite');
      if(field){field.setAttribute('aria-invalid','true');field.focus();}
    };
    return {overlay, close, feedback};
  }

  /* ---- 复制项目 ID：排查链路时直接用（接口路径/日志/向量库分区都是这个 ID） ---- */
  async function copyProjectId(button){
    const id = button.dataset.copyId;
    try{
      if(!navigator.clipboard?.writeText) throw new Error('clipboard unavailable');
      await navigator.clipboard.writeText(id);
      const text = button.textContent;
      button.textContent = '已复制';
      setTimeout(()=>{ button.textContent = text; }, 1500);
    }catch{
      // 非安全上下文（http 下 clipboard 可能不可用）→ 退回选中文本，让用户 Ctrl+C
      const code = button.parentElement.querySelector('code');
      const range = document.createRange();
      range.selectNodeContents(code);
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
      status('已选中项目 ID，请按 Ctrl+C 复制');
    }
  }

  /* ---- project card ---- */
  function statsCounts(counts={},placeholder='待获取'){
    return [
      ['文档','documents','document'], ['实体','entities','entity'],
      ['关系','relations','relation'], ['片段','chunks','chunk'],
    ].map(([label,plural,singular])=>
      `<div class="project-count"><strong>${esc(counts[plural] ?? counts[singular] ?? placeholder)}</strong><span>${label}</span></div>`
    ).join('');
  }

  function publicationStatus(value,fallback){
    if(!Number.isInteger(value))return fallback;
    return value?'本体已发布 · '+value+' 个发布快照':'尚未发布本体';
  }

  function projectCard(p){
    const isCurrent = p.id === current;
    return `
      <article class="project-card ${isCurrent ? 'current' : ''}" data-project-id="${esc(p.id)}">
        <div class="project-card-head">
          <h3>${esc(p.name)}</h3>
          ${isCurrent ? '<span class="project-current-badge">当前项目</span>' : ''}
        </div>
        <p class="project-created">创建于 ${esc(window.DisplayTime.format(p.created_at))} · <span class="project-publication">正在读取统计…</span></p>
        <p class="project-id" title="项目 ID：接口路径、日志、向量库分区都用它定位">
          <span>项目 ID</span>
          <code>${esc(p.id)}</code>
          <button type="button" class="project-id-copy" data-copy-id="${esc(p.id)}" aria-label="复制项目 ID">复制</button>
        </p>
        <div class="project-counts">${statsCounts()}</div>
        <div class="project-actions">
          <button data-switch="${esc(p.id)}">进入项目</button>
          <button data-rename="${esc(p.id)}" class="secondary">设置</button>

        </div>
      </article>`;
  }

  /* ---- actions ---- */
  function selectProject(id){
    const select=$('project');
    select.value=id;
    select.dispatchEvent(new Event('change'));
  }

  async function switchProject(id){
    const entry=++entryEpoch;
    const ownsSession=window.Auth?.scopeCacheOwner?.();
    try{
      const counts=projectStats.get(id)?.counts;
      const documents=counts?.documents ?? counts?.document;
      const hasDocuments=Number.isInteger(documents)
        ? documents>0
        : (await api('/api/projects/'+encodeURIComponent(id)+'?include_has_documents=true',undefined,'GET')).has_documents;
      if(entry!==entryEpoch||ownsSession?.()===false)return;
      selectProject(id);
      window.KnowledgeTabs.open(hasDocuments?'qa':'sources');
    }catch(e){
      if(entry===entryEpoch&&ownsSession?.()!==false)status(e.message, true);
    }
  }

  function openRename(id){
    const project = projectsCache.find(p => p.id === id);
    if(!project) return;
    const previous = document.activeElement;
    const {overlay, close, feedback} = openModal({
      title: '项目设置',
      body: `
        <label>项目名称<input id="projects-rename-input" maxlength="200"></label>
        <p class="subtle">处理方式在每次上传时选择。</p>
        <div class="project-settings-links">
          <button id="project-model-config" class="secondary">模型配置</button>
          <button id="project-index-config" class="secondary">检索索引</button>
          <button id="project-overview" class="secondary">项目概览</button>
          <button id="project-backup" class="secondary">知识备份</button>
          <button id="project-remove" class="danger">删除项目…</button>
        </div>`,
      footer: `<button id="projects-rename-confirm">保存</button><button class="secondary" id="projects-rename-cancel">取消</button>`
    });
    const field = overlay.querySelector('#projects-rename-input');
    overlay.querySelector('#project-model-config').onclick=()=>{close();window.ProjectModelConfig.open(id,project.name,previous);};
    overlay.querySelector('#project-index-config').onclick=()=>{close();window.ProjectVectorIndex.open(id).catch(e=>status(e.message,true));};
    overlay.querySelector('#project-remove').onclick=()=>{close();openDelete(id);};
    for(const [button,view] of [['project-overview','overview'],['project-backup','snapshots']]){
      overlay.querySelector('#'+button).onclick=()=>{
        selectProject(id);
        close();
        window.RuntimeView.show(view,{load:false});
        window.KnowledgeTabs.open('runtime');
      };
    }
    field.value = project.name;
    field.focus();
    field.select();
    overlay.querySelector('#projects-rename-cancel').onclick = close;
    overlay.querySelector('#projects-rename-confirm').onclick = async ()=>{
      const name = field.value.trim();
      if(!name){ feedback('请输入项目名称',{error:true,field}); return; }
      const button = overlay.querySelector('#projects-rename-confirm');
      button.disabled = true;
      feedback('处理中…');
      try{
        await api('/api/projects/' + encodeURIComponent(id), {name}, 'PUT');
        await projects({refresh:true});
        status('项目已重命名：' + name);
        close();
        await renderProjects();
      }catch(e){
        feedback(e.message,{error:true});
        button.disabled = false;
      }
    };
  }

  function openDelete(id){
    const project = projectsCache.find(p => p.id === id);
    if(!project) return;
    const {overlay, close} = openModal({
      title: '删除项目',
      body: `
        <div class="projects-delete-warning">删除不可恢复，将同时删除该项目全部记录、本体与产物。请输入项目名称后删除。</div>
        <label>项目名称<input id="projects-delete-input" maxlength="200" placeholder="输入项目名称以确认"></label>
`,
      footer: `<button id="projects-delete-confirm-btn" class="danger" disabled>删除</button><button class="secondary" id="projects-delete-cancel">取消</button>`
    });
    const input = overlay.querySelector('#projects-delete-input');
    const confirmBtn = overlay.querySelector('#projects-delete-confirm-btn');
    const update = ()=>{
      const typed = input.value.trim() === project.name;
      confirmBtn.disabled = !typed;
    };
    input.addEventListener('input', update);
    overlay.querySelector('#projects-delete-cancel').onclick = close;
    confirmBtn.onclick = async ()=>{
      confirmBtn.disabled = true;
      status('处理中…');
      try{
        const r = await api('/api/projects/' + encodeURIComponent(id) + '?defer_cleanup=true', undefined, 'DELETE');
        await projects({refresh:true});
        if(current === id){
          window.WorkspaceContext?.store.removeProject(id);
          try{localStorage.removeItem('kg_qa_v1_'+id);sessionStorage.removeItem('knowledge-project');}catch{}
          $('project').value = [...$('project').options].find(option=>option.value)?.value||'';
          $('project').dispatchEvent(new Event('change'));
          $('dashboard').textContent = '';
        }
        const deleted = r.deleted || {};
        const cleaned=r.cleaned||r.cleared||{};const pending=['milvus','neo4j'].filter(target=>cleaned[target]!==true);
        const cleanupStatus = r.cleanup_queued ? '派生投影已排队清理'
          : pending.length ? '派生投影清理待核验：' + pending.join('、') : '派生投影清理已确认';
        status(`项目已删除：${project.name}（记录 ${deleted.records ?? 0} · 本体 ${deleted.ontologies ?? 0} · 产物 ${deleted.artifacts ?? 0}）；${cleanupStatus}`);
        close();
        await renderProjects();
      }catch(e){
        status(e.message, true);
        confirmBtn.disabled = false;
      }
    };
  }

  /* ---- create project (modal: 头部只有一个“创建项目”入口，弹窗内“创建”是提交动作，
     与重命名/删除弹窗交互保持一致，避免“入口按钮 + 展开表单里再一个创建按钮”的重复) ---- */
  function openCreate(){
    const {overlay, close, feedback} = openModal({
      title: '创建项目',
      body: `
        <label>项目名称<input id="create-name" maxlength="200" placeholder="新项目名称"></label>
        <p class="subtle">新项目默认使用本地 OCR、向量化和语音转写。大语言模型可在项目设置中配置。</p>`,
      footer: `<button id="create-project">创建</button><button class="secondary" id="cancel-project">取消</button>`
    });
    const nameField = overlay.querySelector('#create-name');
    nameField.focus();
    overlay.querySelector('#cancel-project').onclick = close;
    overlay.querySelector('#create-project').onclick = async ()=>{
      const button = overlay.querySelector('#create-project');
      const name = nameField.value.trim();
      if(!name){ feedback('请输入项目名称',{error:true,field:nameField}); return; }
      button.disabled = true;
      feedback('处理中…');
      try{
        const p = await api('/api/projects', window.WorkspaceContext.projectPayload(name));
        await projects({refresh:true});
        selectProject(p.id);
        status('项目已创建：' + name);
        close();
        window.KnowledgeTabs.open('sources');
      }catch(e){
        feedback(e.message,{error:true});
        button.disabled = false;
      }
    };
  }

  /* ---- render ---- */
  async function hydrateProjectStats(epoch,ownsSession){
    let result;
    let fallback='前往本体建模层查看发布状态';
    try{
      result=await api('/api/projects',undefined,'GET');
    }catch{
      fallback='统计读取失败，重新打开项目管理可重试';
    }
    if(epoch!==renderEpoch||ownsSession?.()===false)return;
    projectStats=new Map((result?.projects||[]).map(project=>[project.id,project]));
    for(const card of root.querySelectorAll('.project-card')){
      const stats=projectStats.get(card.dataset.projectId);
      card.querySelector('.project-publication').textContent=publicationStatus(stats?.ontology_publications,fallback);
      card.querySelector('.project-counts').innerHTML=statsCounts(stats?.counts || {},'—');
    }
  }

  async function renderProjects(){
    const epoch = ++renderEpoch;
    let ownsSession;
    try{
      await (window.Auth&&window.Auth.whenReady?window.Auth.whenReady():Promise.resolve());
      if(epoch !== renderEpoch) return;
      ownsSession=window.Auth?.scopeCacheOwner?.();
      const rows = await projects();
      if(epoch !== renderEpoch||ownsSession?.()===false) return;
      projectsCache = rows;
      projectStats = new Map();
      root.innerHTML = `
        <div class="projects-header">
          <h2>项目列表 <small id="projects-visible-count" aria-live="polite">${rows.length}</small></h2>
          <input id="projects-find" type="search" placeholder="查找项目名称" aria-label="查找项目">
          <button id="new-project">＋ 创建项目</button>
        </div>
        ${rows.length
          ? `<div class="projects-grid">${rows.map(projectCard).join('')}</div><p class="projects-empty" id="projects-no-matches" hidden>没有符合名称的项目</p>`
          : `<div class="projects-empty"><div class="projects-empty-icon">📂</div><div class="projects-empty-title">暂无项目</div><div class="projects-empty-text">点击“＋ 创建项目”创建第一个知识项目</div></div>`}
      `;
      $('new-project').onclick = openCreate;
      $('projects-find').oninput=()=>{
        const query=$('projects-find').value.trim().toLowerCase();
        let visible=0;
        for(const card of root.querySelectorAll('.project-card')){
          card.hidden=!card.querySelector('h3').textContent.toLowerCase().includes(query);
          if(!card.hidden)visible++;
        }
        $('projects-visible-count').textContent=query?visible+' / '+rows.length:String(rows.length);
        if(rows.length)$('projects-no-matches').hidden=visible>0;
      };
      root.querySelectorAll('[data-switch]').forEach(b=>b.onclick=()=>switchProject(b.dataset.switch));
      root.querySelectorAll('[data-rename]').forEach(b=>b.onclick=()=>openRename(b.dataset.rename));
      root.querySelectorAll('[data-delete]').forEach(b=>b.onclick=()=>openDelete(b.dataset.delete));
      root.querySelectorAll('[data-copy-id]').forEach(b=>b.onclick=()=>copyProjectId(b));
      if(rows.length)void hydrateProjectStats(epoch,ownsSession);
    }catch(e){
      if(epoch !== renderEpoch||ownsSession?.()===false) return;
      root.innerHTML = `<div class="panel"><p class="subtle">加载项目列表失败：${esc(e.message)}</p></div>`;
    }
  }

  // The picker and cards use the same directory. Statistics load on this page only.
  window.ProjectsView={refresh:renderProjects,create:openCreate};
})();
