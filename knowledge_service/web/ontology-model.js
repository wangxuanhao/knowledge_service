/* ============================================================================
 * 本体建模层（ontology-model.js）—— 单画布页的【主控 / 地基】
 *
 * P1（2026-10-04）：把结构层三页（本体编辑台 / 本体审核台 / 本体档案）合成一张画布。
 * 本文件只做三件事，其余都交给子模块：
 *   ① 持有状态 S、编译画布图（summary → graph）；
 *   ② 加载（当前本体 + 草案状态）与装配（顶栏 / 左清单 / 中画布 / 右详情 / 底栏）；
 *   ③ 暴露命名空间 window.OntologyModel（含事件总线与草案读写）。
 *
 * 分工（见 docs/2026-10-04-P1前端实现契约.md）：
 *   · 画布渲染与编辑 → ontology-model-canvas.js（window.OntologyCanvas）
 *   · 右栏详情 / 底栏动作 / 版本管理 → ontology-model-panel.js（window.OntologyPanel）
 *   三者只通过本文件的事件总线 on/emit 与 S 通信，互不直接依赖。
 *
 * 编辑走 ontology-drafts 命令通道；首次审核校验并提交，已提交草案直接继续批量审核。
 * 按定义审核走服务端 decisions/by-definition 原子命令；发布走 publish。
 * 依赖全局（app.js 已注入）：api(path,body,method)、endpoint(suffix)、current、$、esc、status。
 * ========================================================================== */
(() => {
  const root = () => document.getElementById('tab-ontology-model');
  // 术语取名：优先中文名，回落到本地名，最后取 IRI 末段
  const label = it => it.label_zh || it.label || it.name ||
    String(it.id || '').split(/[\/#]/).pop() || '(未命名)';
  const shortIri = iri => {
    const s = String(iri || '');
    return s.length > 20 ? s.slice(0, 11) + '…' + s.slice(-6) : s;
  };
  // 属性（DatatypeProperty）的 range 是字面量数据类型（如 xsd:string），取短名给人看
  const dtypeOf = a => {
    const r = (a.range || [])[0] || '';
    return String(r).split(/[#\/]/).pop().replace(/^xsd:/, '') || '';
  };
  const escHtml = s => String(s == null ? '' : s).replace(/[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  // ---- 共享状态（子模块只读；改动一律走本文件的函数 + emit） ------------------
  const S = {
    summary: null,            // GET /ontology → { summary:{classes,relations,attributes} }
    ontologyId: null,         // 当前最新本体 id（发布/决策的 expected_ontology_id）
    ontologyVersion: null,    // 当前生效本体的权威展示版本（由 API 返回，不按数组位置推算）
    graph: null,              // 编译好的画布图 { nodes, edges }
    selected: null,           // 选中的术语 IRI
    draft: null,              // 当前草案（id / revision / status / ontology）
    draftChoices: [],         // 多份草案必须由工作区明确选择
    draftLoadError: null,
    showingDraft: false,      // true = 画布画的是**草案**（未发布）；false = 已发布本体
    preview: null,            // 只读预览的历史版本 { id, version }；null = 不看历史
    view: 'types',            // 连接的类型卡片 / 层级布局 / 完整术语卡片清单
    nodeDisplay: 'cards',     // 卡片 / 紧凑节点，与布局独立
    stageAvailability: null,  // GET /stage-availability（阶段门禁，服务端唯一出处）
    readiness: null,          // GET /publish-readiness（发布清单）
    gatesLoading: false,
    gateLoadError: null,
    reviewGateLoading: false,
    reviewPlan: null,
    reviewPlanLoading: false,
    reviewLoadError: null,
    publication: null,
    candidates: [],           // 待收下候选（画布上的虚线节点）
    discovery: null,          // GET /ontology-discovery：开放发现候选（published、待纳入候选数等）
    discoveryLoading: false,
    error: null,
    loading: false,
  };

  // ---- 事件总线（主控 ↔ 子模块的唯一通道） ----------------------------------
  const listeners = new Map();
  function on(event, handler) {
    if (!listeners.has(event)) listeners.set(event, new Set());
    listeners.get(event).add(handler);
    return () => listeners.get(event).delete(handler);
  }
  function emit(event, payload) {
    for (const handler of (listeners.get(event) || [])) {
      try { handler(payload); } catch (e) { console.error('[ontology-model] handler failed', event, e); }
    }
  }

  // ---- 画布图编译：把本体 summary 编译成画布能直接渲染的 { nodes, edges } ------
  // 节点 = 类（画布的主角）；边 = 继承（实线）+ 关系类型（domain→range，紫色虚线）。
  // 属性不单独成节点（它挂在类上），由右栏详情在被选中的类下面展开。
  function compileGraph() {
    const nodes = [], edges = [];
    const classes = (S.summary && S.summary.classes || []).filter(c => c.active !== false);
    const classIds = new Set(classes.map(c => c.id));
    for (const c of classes) {
      const card=window.OntologyCatalog?.typeCard(c,S.summary);
      nodes.push({ id: c.id, iri: c.id, label: label(c), kind: 'class', dtype: '',
        parents:[...(c.parents||[])],attributes:card?.attributes||[],inheritedAttributes:card?.inheritedAttributes||[],
        state: S.selected === c.id ? 'selected' : S.showingDraft ? 'draft' : 'published' });
    }
    // 待收下候选（机器抽出的新概念）→ 虚线节点，来源标记 pending
    for (const cand of S.candidates) {
      const id = cand.iri || cand.id;
      if (!id || classIds.has(id)) continue;
      nodes.push({ id, iri: id, label: cand.label || label(cand), kind: cand.kind || 'class',
        dtype: cand.dtype || '', state: 'pending' });
    }
    // 继承边：父 → 子（父子都在集合里才画）
    const known = new Set(nodes.map(n => n.id));
    for (const c of classes) {
      for (const p of (c.parents || [])) {
        if (known.has(p)) edges.push({ id: 'inh:' + p + '>' + c.id, source: p, target: c.id, kind: 'inherit' });
      }
    }
    // 关系边：domain → range 两端都在集合里才画
    for (const r of (S.summary && S.summary.relations || []).filter(x => x.active !== false)) {
      const doms = (r.domain || []).filter(d => known.has(d));
      const rngs = (r.range || []).filter(g => known.has(g));
      for (const d of doms) for (const g of rngs) {
        edges.push({ id: 'rel:' + r.id + ':' + d + '>' + g, source: d, target: g,
          kind: 'relation', label: label(r), termIri:r.id });
      }
    }
    S.graph = { nodes, edges };
    return S.graph;
  }

  const EMPTY_SUMMARY = { classes: [], relations: [], attributes: [] };
  // 只有待处理的草案能继续改（终态：accepted 已收下 / rejected 已驳回）
  const OPEN_STATES = ['pending'];

  // ---- 加载：当前本体 + 草案状态 --------------------------------------------
  // 「点进来就能改、改了立刻看得见」是用户的核心诉求，所以刷新分三步：
  //   ① 读**当前最新已发布本体** —— 它既是「没有草案时」的展示内容，也是
  //      expected_ontology_id（服务端 _check_current 拿它与 draft.base_ontology_id 比对比对不过即 StaleBase）；
  //   ② 挑一份草案：优先复用选中的，其次项目里**待处理**的那份（用户上次没改完的）；
  //   ③ **有草案就画草案**（GET /ontology-drafts/{id} 的 `ontology` 就是草案自己的结构）。
  // 改动③之前这里只读已发布本体，后果是"编辑写进草案、画布却按已发布版本画" ——
  // 改了半天屏幕上一个字没变，用户以为没改成功。顶栏会标明现在画的是草案还是已发布版本。
  let refreshEpoch = 0;
  let gateEpoch = 0;
  let projectEpoch = 0;
  const draftWrites = new Map();
  const draftWriteLabels = {
    edit: '正在保存本体草案', parents: '正在发现父类',
    publish: '正在发布本体', review: '正在处理本体审核',
  };
  const draftApi=(...args)=>window.OntologyDraftData?window.OntologyDraftData.request(...args):api(...args);

  function draftWriteBlock(allowUnconfirmed = false) {
    const active = draftWrites.get(current);
    if (active) return draftWriteLabels[active.kind] + '，请等待完成后再操作。';
    if (!allowUnconfirmed && window.OntologyPanel?.hasUnconfirmedPublication?.())
      return '发布结果尚未确认，请先核对发布结果。';
    return '';
  }

  function syncDraftWriteState() {
    const parentButton = document.getElementById('om-discover-parents');
    if (parentButton) {
      const blocked = draftWriteBlock();
      parentButton.disabled = !!(blocked || S.loading || S.preview || S.discoveringParents)
        || (S.summary?.classes || []).filter(c => c.active !== false).length < 2;
      parentButton.textContent = S.discoveringParents ? '正在发现父类…' : '发现父类';
      parentButton.title = blocked || '根据当前草案或本体发现父类，只补充建议，审核发布后生效';
    }
  }

  // 草案写入与项目、草案和修订状态绑定，写入期间避免重入或用过期回包覆盖当前视图。
  // 忙状态按项目保存，使画布编辑、父类发现和发布等写入可以共用一套互斥控制。发布回执待核对时，通常先确认发布结果再继续编辑。
  // 写入完成用任务对象身份释放控制，避免切换项目或新写入后，旧任务改变当前页面的按钮状态。
  function beginDraftWrite(kind, allowUnconfirmed = false) {
    if (draftWriteBlock(allowUnconfirmed)) return null;
    const task = {project: current, kind};
    draftWrites.set(current, task);
    syncDraftWriteState();
    emit('draft-write:changed');
    return task;
  }

  function finishDraftWrite(task) {
    if (!task || draftWrites.get(task.project) !== task) return;
    draftWrites.delete(task.project);
    if (current === task.project) {
      syncDraftWriteState();
      emit('draft-write:changed');
    }
  }

  async function runDraftWrite(kind, operation) {
    const task = beginDraftWrite(kind);
    if (!task) throw new Error(draftWriteBlock());
    try { return await operation(); }
    finally { finishDraftWrite(task); }
  }
  // 发布接口提交成功后先接纳正式版本回执。项目、草案 ID、修订号和预览状态仍一致时，才能把工作区切到这个发布结果。
  // 立即显示正式版本、知识变更和索引进度，分开呈现发布成功与页面后续同步的进度。
  function acceptPublication(version,expected){
    if(current!==expected.projectId||S.draft?.id!==expected.draftId||S.draft.revision!==expected.revision||S.preview)return null;
    if(!version?.id)throw Error('发布回执缺少版本身份，请先核对发布结果。');
    ++refreshEpoch;++gateEpoch;
    const publication=version.metadata?.publication||{},receipt=publication.receipt||{};
    S.publication={projectId:current,versionId:version.id,version:version.version??version.metadata?.version,
      createdAt:version.created_at||null,note:publication.note||version.note||'',facts:receipt.facts||{},index:receipt.index?{...receipt.index}:null,refreshState:'pending',refreshError:'',promise:null};
    S.draft=null;S.draftChoices=S.draftChoices.filter(item=>item.id!==expected.draftId);S.showingDraft=false;S.discovery=null;
    S.ontologyId=version.id;S.ontologyVersion=S.publication.version??null;S.summary=version.summary||null;S.selected=null;
    S.stageAvailability=null;S.readiness=null;S.reviewPlan=null;S.gatesLoading=false;S.reviewGateLoading=false;S.reviewPlanLoading=false;
    S.gateLoadError=null;S.reviewLoadError=null;S.loading=false;S.error=null;inspectorOpen=false;
    window.OntologyWorkspace?.close({focus:false});compileGraph();render();return S.publication;
  }
  // 按发布回执切换正式版本，再加载该版本的术语和画布数据。
  // 用发布后读操作同步正式本体、草案目录和发现概览。同一回执复用一个 Promise，重试的是同步页面数据。
  // 只有当前仍显示发布后视图时才更新画布。用户随后打开的新草案或历史版本预览继续由自己的读取控制。
  async function refreshPublished(receipt,publishedRequest=null){
    if(!receipt||S.publication!==receipt||current!==receipt.projectId)return;
    if(receipt.promise)return receipt.promise;
    receipt.refreshState='loading';receipt.refreshError='';renderPublicationFeedback();
    const base=endpoint(''),isCurrent=()=>S.publication===receipt&&current===receipt.projectId;
    receipt.promise=(async()=>{
      try{
        const [published,directory,discovery]=await Promise.all([
          publishedRequest??api(base+'/ontology',undefined,'GET'),
          api(base+'/ontology-drafts?status=pending',undefined,'GET'),
          api(base+'/ontology-discovery?compact=true',undefined,'GET'),
        ]);
        if(!isCurrent())return;
        if(!published?.id||!published.summary||!Array.isArray(directory.items))throw Error('页面同步响应不完整');
        receipt.refreshState='complete';
        // A new draft or history preview belongs to the user, not this read completion.
        if(!S.draft&&!S.preview&&S.ontologyId===receipt.versionId){
          S.draftChoices=directory.items.filter(d=>OPEN_STATES.includes(d.status));S.discovery=discovery;
          const changed=S.ontologyId!==published.id||JSON.stringify(S.summary)!==JSON.stringify(published.summary);
          S.ontologyId=published.id;S.ontologyVersion=published.version??published.metadata?.version??S.ontologyVersion;
          S.summary=published.summary;compileGraph();
          if(changed){window.OntologyCanvas?.render(S);window.OntologyCatalog?.render(S);renderVersionContext();}
          renderSidebar();emit('stage:changed',{});
        }
      }catch(error){if(isCurrent()){receipt.refreshState='error';receipt.refreshError=error.message||String(error);}}
      finally{receipt.promise=null;if(isCurrent())renderPublicationFeedback();}
    })();return receipt.promise;
  }
  // 页面首次打开、切项目或切换预览时读取正式本体、开放发现及草案目录，用读代数拒绝旧回包。
  // 预览优先展示用户选中的历史版本，工作视图则按可用的正式本体与草案状态渲染。读取草案列表失败会显式提示。
  async function refresh() {
    const epoch = ++refreshEpoch;
    ++gateEpoch;
    const project = typeof current === 'undefined' ? null : current;
    const stillCurrent = () => epoch === refreshEpoch && current === project;
    if (typeof current === 'undefined' || !current) {
      S.summary = null; S.ontologyId = null; S.ontologyVersion = null;
      S.error = null; S.showingDraft = false; compileGraph(); render();
      return S;
    }
    S.loading = true;
    S.gatesLoading = true;
    S.stageAvailability = null; S.readiness = null;
    render();
    // ① 已发布本体（失败也不致命：有草案时照样能画）
    S.discovery = null;
    S.discoveryLoading = true;
    const overview = loadDiscovery().then(discovery => {
      if (!stillCurrent()) return;
      S.discovery = discovery;
      S.discoveryLoading = false;
      if (!S.loading) renderCandidateTasks();
    });
    let [published, directory] = await Promise.all([
      api(endpoint('/ontology'), undefined, 'GET').catch(() => null),
      api(endpoint('/ontology-drafts?status=pending'), undefined, 'GET')
        .then(list => ({items:list.items || []})).catch(() => ({error:true})),
    ]);
    if (!published && !S.draft && !directory.items?.length) await overview;
    if (!stillCurrent()) return S;
    if (directory.error) S.draftLoadError='工作草案列表读取失败，请重试后再保存。';
    else { S.draftChoices=directory.items.filter(d=>OPEN_STATES.includes(d.status)); S.draftLoadError=null; }
    S.ontologyId = published ? (published.id || null) : S.ontologyId;
    S.ontologyVersion = published ? (published.version ?? null) : null;

    // ①' 只读预览历史版本：优先于草案展示（用户刚点了「查看这一版」），
    //     但**不销毁**草稿状态 —— 横幅会说明"改动没丢，点这里回去"。
    if (S.preview && S.preview.id) {
      try {
        const item = await api(endpoint(`/ontology?ontology_id=${encodeURIComponent(S.preview.id)}`), undefined, 'GET');
        if (!stillCurrent()) return S;
        S.summary = item.summary || EMPTY_SUMMARY;
        S.showingDraft = false;
        S.error = null;
        compileGraph();
        emit('graph:changed', { graph: S.graph });
        S.loading = false;
        render();
        refreshGatesInBackground();
        return S;
      } catch (e) {
        if (!stillCurrent()) return S;
        // 读不到那一版就退出预览：不能把用户困在一张点不动的画布上
        S.preview = null;
      }
    }

    // ② 选草案（不新建 —— 新建只在真正要写的时候发生，否则一进页面就堆草案）
    let draft = (S.draft && S.draft.id && OPEN_STATES.includes(S.draft.status)) ? S.draft : null;
    if (!draft && !directory.error) draft = S.draftChoices.length===1 ? S.draftChoices[0] : null;

    // ③ 有草案就画草案；读不到草案详情才回落到已发布本体（绝不画空白）
    let detail = null,terminalDraft=false;
    if (draft && draft.id) {
      try { detail = await api(endpoint(`/ontology-drafts/${draft.id}?view=canvas`), undefined, 'GET'); }
      catch (e) { detail = null; }
    }
    if (!stillCurrent()) return S;
    if(detail&&!OPEN_STATES.includes(detail.status)){
      terminalDraft=true;S.draftChoices=S.draftChoices.filter(item=>item.id!==detail.id);
      draft=null;detail=null;
      // A concurrent publication may have happened after the first formal read.
      published=await api(endpoint('/ontology'),undefined,'GET').catch(()=>null);
      if(!stillCurrent())return S;
      S.ontologyId=published?.id||null;S.ontologyVersion=published?.version??null;
    }
    if (detail) {
      S.draft = detail;
      S.summary = detail.ontology || EMPTY_SUMMARY;
      S.showingDraft = true;
      S.error = null;
    } else {
      S.draft = draft;
      S.showingDraft = false;
      if (published) { S.summary = published.summary || EMPTY_SUMMARY; S.error = null; }
      else if (terminalDraft){S.summary=null;S.error='这份草案已结束，读取最新正式本体失败；请重试。';}
      else if (S.discovery && S.discovery.published === false) {
        // 没发布本体：这不是\"读取失败\"，而是\"这个项目还没生成本体\"（开放发现的正常中间态）。
        // 画布该画的是引导态（有多少候选、怎么归纳生成本体），由 renderSidebar 依 S.discovery 渲染。
        S.summary = null; S.error = null;
      }
      else { S.summary = null; S.error = '读取当前本体失败'; }
    }
    compileGraph();
    emit('graph:changed', { graph: S.graph });
    S.loading = false;
    render();
    refreshGatesInBackground();
    return S;
  }

  // 读开放发现概览（GET /ontology-discovery）：是否已发布本体、待纳入候选数、各状态计数。
  // 读不到就置空——发现信息是增强，缺它不该挡住正常本体展示；但\"没发布本体\"时它是
  // 画布上该画什么的唯一依据（见 renderEmptyState），所以读不到时也必须诚实区分，
  // 不能把\"接口失败\"和\"空项目\"混成一句。
  async function loadDiscovery() {
    try {
      return await api(endpoint('/ontology-discovery?compact=true'), undefined, 'GET',
        {timeoutMs:180000,message:'候选统计读取超时'});
    } catch (e) {
      return null;
    }
  }

  // 读阶段门禁（服务端唯一出处）+ 发布清单。拿不到就置空 —— 子模块据此显示"读不到"，
  // 而不是自己推规则（skill：门禁只有一处出处，前端不自己算）。
  function readGate(route) {
    return api(endpoint(route),undefined,'GET',{timeoutMs:15000,message:'等待超过 15 秒'});
  }

  function refreshGatesInBackground() {
    const project=current,draftId=S.draft?.id;
    void refreshDraftState().catch(()=>{
      if(current!==project||S.draft?.id!==draftId)return;
      S.gatesLoading=false;S.gateLoadError='未能读取审核条件，可以重试；草案内容已保留。';
      emit('stage:changed', { stageAvailability: S.stageAvailability, readiness: S.readiness });
    });
  }

  // 草案有独立的阶段、就绪和审核计划读取，用来显示服务端判定的审核条件和操作入口。
  // 每次请求固定项目、草案 ID 和修订号。此前读回的条件只适用于当时版本，不能启用一个新版本的审核操作。
  async function refreshDraftState() {
    const epoch = ++gateEpoch;
    if (!S.draft || !S.draft.id) { S.stageAvailability = null; S.readiness = null; S.gatesLoading = false; S.gateLoadError=null; S.reviewGateLoading=false; S.reviewPlan=null; S.reviewPlanLoading=false; S.reviewLoadError=null; return; }
    S.gatesLoading = true;
    S.reviewGateLoading=true; S.reviewPlan=null; S.reviewLoadError=null;
    S.reviewPlanLoading=!!S.draft.submitted_at;
    S.gateLoadError=null;
    emit('stage:changed', { stageAvailability: S.stageAvailability, readiness: S.readiness });
    const project = current, draftId = S.draft.id, revision = S.draft.revision;
    const base = `/ontology-drafts/${S.draft.id}`;
    // stage-availability 是**项目级**路由，草案用 draft_id 查询参数指定；
    // 写成 /{draft_id}/stage-availability 会 404，还会被 catch 吞掉 —— 门禁永远为空、按钮永远禁用。
    const isCurrent=()=>epoch===gateEpoch&&current===project&&S.draft?.id===draftId&&S.draft?.revision===revision;
    const problems=new Map();
    const failed=(part,error)=>{
      const message=error?.message||'服务未返回结果';
      problems.set(part,`${part}读取失败：${error?.status?'HTTP '+error.status+' · ':''}${message}`);
      return null;
    };
    const stageTask=readGate(`/ontology-drafts/stage-availability?draft_id=${encodeURIComponent(draftId)}`).catch(e=>failed('阶段条件',e)).then(stage=>{
      if(!isCurrent())return;
      S.stageAvailability=stage;S.reviewGateLoading=false;
      if(!stage)S.reviewLoadError=problems.get('阶段条件')||'阶段条件读取失败，请重试。';
      emit('stage:changed',{stageAvailability:stage,readiness:S.readiness});
    });
    const planTask=S.draft.submitted_at?readGate(base+'/review-plan').catch(e=>failed('审核计划',e)).then(plan=>{
      if(!isCurrent())return;
      S.reviewPlan=plan?.revision===revision?plan:null;S.reviewPlanLoading=false;
      if(!S.reviewPlan){S.reviewLoadError=problems.get('审核计划')||'审核计划修订已变化，请重新读取。';problems.set('审核计划',S.reviewLoadError);}
      emit('stage:changed',{stageAvailability:S.stageAvailability,readiness:S.readiness});
    }):Promise.resolve();
    const [, , editingReadiness] = await Promise.all([
      stageTask,planTask,
      readGate(base + '/publish-readiness?view=editing').catch(e=>failed('编辑阶段发布清单',e)),
    ]);
    if(!isCurrent())return;
    let readiness=editingReadiness;
    // Only the server decides when a fresh full validation can unlock publish.
    // Editing projections never count as a completed publication validation.
    if(editingReadiness?.requires_full_validation===true){
      readiness=await readGate(base+'/publish-readiness').catch(e=>failed('完整发布清单',e));
      if(!isCurrent())return;
    }
    S.readiness = readiness;
    S.gatesLoading = false;
    S.gateLoadError=S.stageAvailability&&readiness&&!S.reviewLoadError?null:
      `${[...problems.values()].join('；')||'审核条件返回不完整'}。可重试读取；草案内容已保留。`;
    emit('stage:changed', { stageAvailability: S.stageAvailability, readiness: S.readiness });
  }

  // ---- 草案读写：编辑前先有草案，命令逐条发送 -------------------------------
  // 迁移 0005 后「请求」只有三态：pending（待处理）→ accepted（已收下）/ rejected（已驳回）；
  // 旧词 editing/submitted/reviewed/stale_* 已并入 pending，别再用旧词筛（会永远筛不到、每次编辑都新建草案）。
  // 画布编辑前先确认目标工作草案。接受或驳回的草案进入终态。多份待处理草案需要用户明确选择，避免误写到其他人的工作。
  // 当前确无草案时，用接口刚返回的正式发布版本作为新草案基线。只有服务明确表示未发布时才使用空基线。
  async function ensureDraft() {
    if (S.preview) throw new Error('历史版本只读：请先回到最新，或从版本管理创建新草案。');
    const project = current, projectBase = endpoint('');
    const assertProject = () => {
      if (current !== project) throw new Error('项目已切换，已停止准备原项目草案。');
      if (S.preview) throw new Error('历史版本只读：已停止准备草案。');
    };
    // 只有**待处理**的草案能继续改。发布过（accepted）或已驳回（rejected）的草案是终态：
    // 服务端对它们发 commands 一律 422「已经收下」。以前这里只看 `S.draft && S.draft.id`，
    // 于是发布完当场再编辑，命令还打给那份终态草案 —— 用户看到的就是"发布了就不能再改了"，
    // 刷新一下才好（刷新后 S.draft 归零才重开）。这里改成按状态判断 + 直接换新草案。
    if (S.draft && S.draft.id && OPEN_STATES.includes(S.draft.status)) return S.draft;
    S.draft = null;
    // 列表失败不能冒充“没有草案”；多份草案不替用户挑第一份。
    {
      const list = await api(projectBase + '/ontology-drafts', undefined, 'GET');
      assertProject();
      const pending=(list.items||[]).filter(d=>OPEN_STATES.includes(d.status));
      S.draftChoices=pending;
      if(pending.length>1){
        openWorkspace('definitions');
        const management=document.getElementById('om-work-changes');if(management)management.open=true;
        throw new Error('项目有多份工作草案，请先在「草案变更 → 草案管理」选择目标；当前表单已保留。');
      }
      const open = pending[0];
      if (open) {
        // 列表项是轻量记录：补一次详读，才能拿到最新 revision（乐观锁）与草案结构
        const detail = await api(projectBase + `/ontology-drafts/${open.id}?view=canvas`, undefined, 'GET');
        assertProject();
        if(!OPEN_STATES.includes(detail.status))throw new Error('这份草案已结束，请重新选择目标。');
        S.draft = detail;
        refreshGatesInBackground();
        assertProject();
        emit('draft:changed', { draft: detail });
        return detail;
      }
    }
    // 没有就新建：基线必须是**项目当前最新本体**，否则服务端会 409 stale_base
    let baseOntologyId;
    try {
      const ont = await api(projectBase + '/ontology', undefined, 'GET');
      if (!ont || typeof ont.id !== 'string' || !ont.id) throw new Error('当前本体响应缺少发布身份，请刷新后重试。');
      baseOntologyId = ont.id;
    } catch (error) {
      if (error.status !== 404 || error.code !== 'ontology_not_published') throw error;
      baseOntologyId = null;
    }
    assertProject();
    const draft = await draftApi(projectBase + '/ontology-drafts', {
      base_ontology_id: baseOntologyId, source_kind: 'manual',
      title: '画布编辑', summary: '在本体建模层画布上编辑',
    }, 'POST');
    assertProject();
    S.draft = draft;
    refreshGatesInBackground();
    assertProject();
    emit('draft:changed', { draft });
    return draft;
  }

  function applyDraftPreview(draft) {
    S.draft = draft;
    S.summary = draft.ontology;
    S.showingDraft = true;
    S.error = null;
    compileGraph();
    emit('graph:changed', { graph: S.graph });
    emit('draft:changed', { draft });
  }

  // Save with the observed revision, then render the returned preview.
  async function sendCommand(command, source) {
    if (S.preview) throw new Error('历史版本只读：请先回到最新，或从版本管理创建新草案。');
    return runDraftWrite('edit', () => commitDraftCommand(command, source));
  }

  // 普通画布命令从目标草案带 expected_revision 保存，以便服务器发现并发更新。源码编辑拿的是完整 Turtle 快照，保存前还核对打开源码时的项目、基线和草案。
  // 无草案绑定的源码编辑以原发布版本创建草案。回包若属于已离开的草案，会提示用户原草案已保存，避免覆盖新视图或重复提交。
  async function commitDraftCommand(command, source) {
    const project = current;
    if (source) {
      const visibleDraft = S.showingDraft ? S.draft : null;
      if (source.project !== project || (source.ontologyId ?? null) !== (S.ontologyId ?? null) ||
          (source.draftId ?? null) !== (visibleDraft?.id ?? null) ||
          (source.draftId && (visibleDraft.revision !== source.revision || !OPEN_STATES.includes(visibleDraft.status)))) {
        throw new Error('项目、草案或修订已变化，请关闭后重新读取源码。');
      }
    }
    const newSourceDraft = !!source && !source.draftId;
    const draft = source ? S.draft : await ensureDraft();
    if (current !== project) throw new Error('项目已切换，已停止原项目编辑。');
    if (S.preview) throw new Error('历史版本只读：已停止编辑。');
    // The source is a complete Turtle snapshot tied to its original base.
    // An unbound editor must not adopt a newly discovered pending draft.
    const updated = newSourceDraft
      ? await draftApi(endpoint('/ontology-drafts'), {
          base_ontology_id: source.ontologyId ?? null,
          title: command.action === 'import_turtle' ? 'Turtle 文件导入' : 'Turtle 源码编辑', initial_command: command,
        }, 'POST')
      : await draftApi(endpoint(`/ontology-drafts/${draft.id}/commands`), {
          expected_revision: draft.revision, command,
        }, 'POST');
    if (current !== project) throw new Error('项目已切换，请重新读取当前项目。');
    const draftChanged = newSourceDraft
      ? S.draft !== draft || (source.ontologyId ?? null) !== (S.ontologyId ?? null)
      : S.draft?.id !== draft.id || S.draft?.revision !== draft.revision;
    if(S.preview||draftChanged)
      throw new Error(`修改已保存到原草案 ${updated?.id || draft?.id}，当前查看目标已变化；请返回原草案核对，避免重复提交。`);
    if (updated?.ontology && updated.base_ontology_id === (S.ontologyId ?? null)) {
      ++refreshEpoch;
      S.loading = false;
      S.gatesLoading = true;
      S.stageAvailability = null;
      S.readiness = null;
      applyDraftPreview(updated);
      render();
      refreshGatesInBackground();
    } else {
      S.draft = updated;
      emit('draft:changed', { draft: updated });
      await refresh();
    }
    return updated;
  }

  async function selectDraft(id) {
    if (S.preview) throw new Error('历史版本只读，请先回到最新。');
    const project=current,base=endpoint('');
    const draft=await draftApi(base+'/ontology-drafts/'+encodeURIComponent(id),undefined,'GET');
    if(current!==project)throw new Error('项目已切换，已停止选择草案。');
    if(!OPEN_STATES.includes(draft.status))throw new Error('这份草案已结束，请选择待处理草案。');
    S.draft=draft;S.selected=null;await refresh();return S.draft;
  }

  async function createTerm(spec) {
    if (S.preview) throw new Error('历史版本只读：请先回到最新。');
    const kind = spec.kind, labelZh = String(spec.label_zh || '').trim();
    const label = String(spec.label || labelZh).trim();
    if (!['class', 'relation', 'attribute'].includes(kind) || !label)
      throw new Error('请选择术语类型并填写名称。');
    // Match ontology.generated_term_iri, retaining readable Unicode names.
    const segment = Array.from((labelZh || label).normalize('NFC'), character => {
      if (/[\p{L}\p{N}\p{M}._~-]/u.test(character)) return character;
      if (/\s/u.test(character)) return '-';
      return encodeURIComponent(character).replace(/[!'()*]/g, value => '%' + value.charCodeAt(0).toString(16).toUpperCase());
    }).join('').replace(/-+/g, '-').replace(/^-|-$/g, '');
    if (!segment) throw new Error('术语名必须包含可用 IRI 字符。');
    const iri = spec.uri || `urn:knowledge:ontology:${current}:${segment}`;
    const commands = [{action: 'create_term', target_iri: iri, kind},
      {action: 'add_annotation', target_iri: iri, predicate: 'http://www.w3.org/2000/01/rdf-schema#label', value: label}];
    if (labelZh) commands.push({action: 'add_annotation', target_iri: iri,
      predicate: 'http://www.w3.org/2000/01/rdf-schema#label', value: labelZh, language: 'zh'});
    if(String(spec.description||'').trim())commands.push({action:'add_annotation',target_iri:iri,
      predicate:'http://www.w3.org/2000/01/rdf-schema#comment',value:String(spec.description).trim()});
    if (kind === 'class' && spec.parent)
      commands.push({action: 'add_parent', target_iri: iri, value: spec.parent});
    if (kind !== 'class') {
      for (const value of new Set(spec.domains?.length ? spec.domains : (spec.domain ? [spec.domain] : [])))
        commands.push({action: 'add_domain', target_iri: iri, value});
      if (kind === 'relation') for (const value of new Set(spec.ranges || (spec.range ? [spec.range] : [])))
        commands.push({action: 'add_range', target_iri: iri, value});
      if (kind === 'attribute' && spec.datatype)
        commands.push({action: 'set_datatype', target_iri: iri, datatype: spec.datatype});
    }
    return sendCommand({action: 'batch', commands, reason: `新增本体术语：${labelZh || label}`});
  }
  async function createDraft() {
    if(S.preview)throw new Error('历史版本只读，请从版本管理创建历史新草案。');
    const project=current,base=endpoint('');
    const published=await api(base+'/ontology',undefined,'GET').catch(error=>{if(error.status===404&&error.code==='ontology_not_published')return null;throw error;});
    if(current!==project)throw new Error('项目已切换，已停止新建草案。');
    const draft=await draftApi(base+'/ontology-drafts',{base_ontology_id:published?.id||null,
      source_kind:'manual',title:'手工建模草案',summary:'在本体目录中显式创建'},'POST');
    if(current!==project)throw new Error('项目已切换，请回原项目查看新草案。');
    S.draft=draft;S.selected=null;await refresh();return S.draft;
  }
  async function closeDraft() {
    if(S.preview)throw new Error('历史版本只读，请先回到最新。');
    const draft=S.draft,project=current,base=endpoint('');
    if(!draft||!OPEN_STATES.includes(draft.status))throw new Error('没有可关闭的待处理草案。');
    const reason=window.prompt('关闭当前草案的原因（变更和审计保留）');
    if(reason===null)return;
    if(!reason.trim())throw new Error('关闭草案必须填写原因。');
    await draftApi(base+'/ontology-drafts/'+encodeURIComponent(draft.id)+'/close',{
      expected_revision:draft.revision,reason:reason.trim()},'POST');
    if(current!==project)return;
    if(S.draft?.id!==draft.id){status(`原草案 ${draft.id} 已关闭；当前工作草案选择保留。`);return;}
    S.draft=null;S.selected=null;await refresh();status('草案已关闭，变更审计保留。');
  }
  function openCreate(preset={}) {
    if(S.preview){status('历史版本只读，请先回到最新。',true);return;}
    setInspector(true);
    if(window.OntologyPanel?.openCreate)window.OntologyPanel.openCreate(preset);
  }
  function openIntake(scope={}) {
    if(S.preview){status('历史版本只读，请先回到最新。',true);return;}
    if(window.OntologyIntake)void window.OntologyIntake.open({projectId:current,...scope});
    else status('候选处理模块尚未加载，请刷新页面重试。',true);
  }

  // 幂等键：一次发布动作生成一次、重试间复用（服务端要求 idempotency_key 必填）
  const uid = () => (typeof crypto !== 'undefined' && crypto.randomUUID)
    ? crypto.randomUUID()
    : 'uid-' + Date.now() + '-' + Math.random().toString(36).slice(2, 10);

  // ---- 选中：唯一入口，三条路径（左清单 / 画布 / 详情跳转）都走这里 ----------
  function select(iri) {
    S.selected = iri || null;
    if(iri)setInspector(true);
    compileGraph();
    emit('select', { iri: S.selected });
    render();
    if (iri && S.view !== 'cards') window.OntologyCanvas?.focus?.(iri);
  }

  function guardDirectoryGestures(directory) {
    if (!directory) return;
    let press = null;
    directory.addEventListener('pointerdown', event => {
      if (!event.isPrimary || event.button !== 0) return;
      press = {id:event.pointerId, x:event.clientX, y:event.clientY, dragged:false};
    });
    directory.addEventListener('pointermove', event => {
      if (press?.id === event.pointerId && Math.hypot(event.clientX - press.x, event.clientY - press.y) > 6) {
        press.dragged = true;
      }
    });
    for (const eventName of ['pointercancel', 'pointerleave']) {
      directory.addEventListener(eventName, event => {
        if (press?.id === event.pointerId) press.dragged = true;
      });
    }
    directory.addEventListener('click', event => {
      const dragged = press?.dragged;
      press = null;
      if (!dragged || event.detail === 0 ||
          !event.target.closest('.om-hierarchy-directory > summary, #om-hierarchy-results > summary, [data-tree-toggle], [data-sel], .om-catalog-item')) return;
      event.preventDefault();
      event.stopPropagation();
    }, true);
  }

  // ---- 渲染：骨架构建一次，其余只更新可变部分 --------------------------------
  let built = false;
  const collapsedBranches=new Set();
  let inspectorOpen=false;
  function setInspector(open,focus=false) {
    if(open)window.OntologyWorkspace?.close({focus:false});
    inspectorOpen=!!open;root()?.classList?.toggle('om-inspector-open',inspectorOpen);
    const toggle=document.getElementById('om-inspector-toggle');
    toggle?.setAttribute('aria-expanded',String(inspectorOpen));
    if(focus){const target=inspectorOpen?document.getElementById('om-inspector-close'):toggle;target?.focus?.();}
  }
  function render() {
    const el = root(); if (!el) return;
    const viewChanged = !built || el.getAttribute?.('data-ontology-view') !== S.view;
    if (!built) { buildSkeleton(el); built = true; }
    el.setAttribute?.('data-ontology-view',S.view);
    if(viewChanged&&S.view==='hierarchy'){
      const directory=el.querySelector?.('.om-hierarchy-directory');if(directory)directory.open=true;
    }
    el.querySelectorAll('[data-om-view]').forEach(button=>{
      const chosen=button.dataset.omView===S.view;
      button.classList.toggle('on',chosen);button.setAttribute?.('aria-pressed',String(chosen));
    });
    const display=document.getElementById('om-node-display');
    el.querySelectorAll('[data-om-create]').forEach(button=>button.disabled=!!S.preview);
    const pendingButton=document.getElementById('om-pending-intake');if(pendingButton)pendingButton.disabled=!!S.preview;
    if(display){
      display.value=S.nodeDisplay;display.disabled=S.view==='cards';
      const field=display.closest?.('.om-display-control');if(field)field.hidden=display.disabled;
    }
    setInspector(inspectorOpen);
    syncDraftWriteState();
    renderSidebar();
    renderVersionContext();
    renderPublicationFeedback();
    const canvas=document.getElementById('om-canvas-host'),cards=document.getElementById('om-cards-host');
    if(canvas)canvas.hidden=S.view==='cards';if(cards)cards.hidden=S.view!=='cards';
    // 子模块可能尚未加载（脚本顺序 / 测试 mock shell）——用可选链，缺谁都不崩
    if (window.OntologyCanvas) {
      // Let loading and term-list views paint without creating an unused renderer.
      if(S.view!=='cards'&&!S.loading)window.OntologyCanvas.mount?.(canvas,window.OntologyModel);
      window.OntologyCanvas.render(S);
    }
    if (window.OntologyPanel) window.OntologyPanel.render(S);
    if(window.OntologyCatalog)window.OntologyCatalog.render(S);
    window.OntologyWorkspace?.render(S);
  }

  function openWorkspace(tab) {
    if(typeof current==='undefined'||!current){status('请先选择项目。',true);return;}
    if(!document.getElementById('om-workspace-shell'))render();
    window.OntologyWorkspace?.open(tab);
  }
  function renderPublicationFeedback(){
    const host=document.getElementById('om-publication-feedback');if(!host)return;
    const receipt=S.publication;host.replaceChildren();host.hidden=!receipt||receipt.dismissed||receipt.projectId!==current;if(host.hidden)return;
    host.setAttribute('role','status');host.setAttribute('aria-live','polite');
    const heading=document.createElement('strong');heading.textContent=`已发布${receipt.version!=null?'为 v'+receipt.version:''} · 正式版本已生效`;
    const text=document.createElement('p'),facts=receipt.facts;
    const time=window.DisplayTime.format(receipt.createdAt,"服务端未提供发布时间");
    text.textContent=`发布时间：${time}`;
    const knowledge=document.createElement('p');knowledge.textContent=['selected','added','reused','skipped'].some(key=>facts[key]!=null)
      ?`关联知识：本次新增 ${facts.added??'待核对'} / 复用 ${facts.reused??'待核对'} / 跳过 ${facts.skipped??'待核对'} 条知识`
      :'关联知识：本次回执未提供处理结果。';
    const index=document.createElement('p'),indexStatus=receipt.index?.status;
    const indexLabels={not_requested:'未请求构建',pending:'已排队',queued:'已排队',running:'构建中',completed:'已完成',failed:'构建失败'};
    index.textContent='索引（本次发布回执快照）：'+(Object.hasOwn(indexLabels,indexStatus)?indexLabels[indexStatus]:'未提供索引状态')+'。当前状态请查看构建任务。';
    const state=document.createElement('p');state.textContent=receipt.refreshState==='error'?'版本已发布，页面同步失败，可单独重试。':receipt.refreshState==='complete'?'页面已同步。':'页面正在同步，你可以继续操作。';
    host.append(heading,text,knowledge);
    if(window.ProjectVectorIndex?.mount)window.ProjectVectorIndex.mount(host,{compact:false});
    else host.append(index);
    host.append(state);
    function button(label,action){const item=document.createElement('button');item.className='om-btn';item.type='button';item.textContent=label;item.addEventListener('click',action);host.append(item);}
    if(receipt.refreshState==='error')button('重试页面同步',()=>{void refreshPublished(receipt);});
    button('查看发布记录',()=>{if(S.publication===receipt&&current===receipt.projectId)window.OntologyPanel?.openHistory(receipt.versionId);});
    if(!window.ProjectVectorIndex?.mount&&(receipt.index?.task_id||['pending','queued','running','completed','failed'].includes(indexStatus)))button('查看构建任务',async()=>{
      if(S.publication!==receipt||current!==receipt.projectId)return;
      try{
        if(!window.KnowledgeNavigation?.open)throw Error('构建任务导航尚未就绪，请刷新页面。');
        await window.KnowledgeNavigation.open('jobs',{projectId:receipt.projectId});
      }catch(error){if(S.publication===receipt&&current===receipt.projectId)status(error.message,true);}
    });
    button('收起',()=>{if(S.publication===receipt){receipt.dismissed=true;renderPublicationFeedback();}});
  }
  function openDraftHistory(id) {
    if(typeof current==='undefined'||!current){status('请先选择项目。',true);return;}
    render();window.OntologyWorkspace?.openDraft(id);
  }

  function renderVersionContext() {
    const host = document.getElementById('om-version-context');
    if (!host) return;
    const currentLabel = S.ontologyVersion == null
      ? '尚未发布正式本体' : `正式本体 v${S.ontologyVersion} · 已发布`;
    let viewedLabel;
    if (S.preview) viewedLabel = `正在查看：v${S.preview.version ?? '?'}（历史·只读）`;
    else if (S.showingDraft) {
      const base=S.draft.base_ontology_id;
      viewedLabel=`${!base?'初始草案':'工作草案'} · ${S.draft.title||'本轮建模变更'}${base?' · 基于 '+(base===S.ontologyId&&S.ontologyVersion!=null?'v'+S.ontologyVersion:'历史发布版本'):''} · 尚未发布`;
      if(base&&base!==S.ontologyId)viewedLabel+=' · 基线变化';
    } else viewedLabel=S.draftLoadError||(S.draftChoices.length>1?'在「草案变更」选择工作草案':'');
    host.replaceChildren();
    const currentPart = document.createElement('span');
    currentPart.className = 'om-version-context-current';
    currentPart.textContent = currentLabel;
    const divider = document.createElement('span');
    divider.className = 'om-version-context-divider';
    divider.textContent = '→';
    const viewedPart = document.createElement('span');
    viewedPart.className = 'om-version-context-viewed';
    viewedPart.textContent = viewedLabel;
    host.append(currentPart);
    if(viewedLabel)host.append(divider,viewedPart);
  }

  function buildSkeleton(el) {
    el.innerHTML = `
      <div class="om-page">
        <div class="om-topbar">
          <div class="om-version-context" id="om-version-context" aria-live="polite"></div>
          <span class="om-ctx" id="om-version" hidden>当前本体 v?</span>
          <button type="button" class="om-btn ghost" id="om-history" title="查看发布版本、来源草案与恢复记录">版本历史</button>
          <button type="button" class="om-btn om-workspace-toggle" id="om-workspace-toggle" aria-controls="om-workspace-shell" aria-expanded="false">草案变更</button>
          <span id="om-vector-index-state"></span>
          <details class="om-definition-menu admin-only" id="om-definition-menu"><summary class="om-btn primary">新增定义</summary><div role="group" aria-label="新增定义种类"><button type="button" data-om-create="class">实体类型</button><button type="button" data-om-create="relation">关系类型</button><button type="button" data-om-create="attribute">属性字段</button></div></details>
        </div>
        <div class="om-worktools">
          <div class="om-seg" role="group" aria-label="视图切换">
            <button type="button" data-om-view="types" class="on" title="连接的实体类卡片，显示直属属性、数据类型与继承摘要">类型卡片</button>
            <button type="button" data-om-view="hierarchy" title="按继承深度排列；左侧层级树可展开和折叠，多父类保留引用">继承层级</button>
            <button type="button" data-om-view="cards" title="完整的类、关系、属性定义清单，包括无端点与已停用术语">术语卡片</button>
          </div>
          <label class="om-display-control">节点 <select id="om-node-display" aria-label="节点显示方式"><option value="cards">属性卡片</option><option value="compact">紧凑节点</option></select></label>
          <button type="button" class="om-btn ghost om-inspector-toggle" id="om-inspector-toggle" aria-controls="om-inspector-shell" aria-expanded="false">定义详情</button>
          <button type="button" class="om-btn ghost admin-only" id="om-pending-intake">按资料核对候选</button>
          <button type="button" class="om-btn ghost" id="om-discover-parents" title="根据当前草案或本体发现父类，只补充建议，审核发布后生效">发现父类</button>
        </div>
        <div class="om-preview-banner" id="om-preview-banner" hidden>
          <span id="om-preview-text"></span>
          <button type="button" class="om-btn ghost" id="om-preview-exit">回到最新</button>
        </div>
        <div class="om-publication-feedback" id="om-publication-feedback" hidden></div>
        <div class="om-body">
          <!-- 用 div 不用 aside：全站 style.css 有一条给应用侧栏的全局规则
               aside{position:fixed;inset:0 auto 0 0;width:206px}，任何 aside 都会被固定到
               视口左上角、脱离三栏流（P1 实测踩到：三栏塌成空白）。 -->
          <div class="om-side" aria-label="本体术语目录">
            <button type="button" class="om-directory-toggle" aria-controls="om-directory-content" aria-expanded="false">术语目录</button>
            <div class="om-directory-content" id="om-directory-content">
            <section id="om-candidate-tasks" class="om-candidate-tasks" aria-label="候选与草案待办" aria-live="polite"></section>
            <div id="om-catalog-host"></div>
            <details class="om-hierarchy-directory"><summary>继承导航</summary><div id="om-side"></div></details>
            <details class="om-catalog-governance" id="om-hierarchy-results" hidden><summary>关系与属性</summary><div class="om-hierarchy-result-list"></div></details>
            </div>
          </div>
          <div class="om-stage"><div class="om-cards-host" id="om-cards-host"></div><div class="om-canvas-host" id="om-canvas-host" hidden></div></div>
          <button type="button" class="om-inspector-backdrop" id="om-inspector-backdrop" aria-label="关闭定义详情"></button>
          <div class="om-inspector-shell" id="om-inspector-shell" role="complementary" aria-label="定义详情"><div class="om-inspector-heading"><strong>定义详情</strong><button type="button" class="om-btn ghost" id="om-inspector-close" aria-label="关闭定义详情">×</button></div><div class="om-detail" id="om-detail-host" aria-label="节点详情"></div></div>
          <button type="button" class="om-workspace-backdrop" id="om-workspace-backdrop" aria-label="关闭草案变更" hidden></button>
          <section class="om-workspace-shell" id="om-workspace-shell" role="complementary" aria-label="草案变更工作区" hidden>
            <div class="om-workspace-heading"><strong id="om-workspace-heading">草案变更</strong><div><button type="button" class="om-btn ghost" id="om-workspace-expand" aria-pressed="false">展开完整审核</button><button type="button" class="om-btn ghost" id="om-workspace-close" aria-label="关闭草案变更">×</button></div></div>
            <div class="om-workspace-scroll">
              <div class="om-workspace-summary" id="om-workspace-summary"></div>
              <div class="om-workspace-tabs" role="group" aria-label="草案内容">
                <button type="button" id="om-workspace-tab-definitions" data-workspace-tab="definitions" aria-pressed="true">定义变更</button>
                <button type="button" id="om-workspace-tab-facts" data-workspace-tab="facts" aria-pressed="false">关联知识</button>
                <button type="button" data-workspace-tab="sources" aria-pressed="false">来源记录</button>
                <button type="button" data-workspace-tab="archive" aria-pressed="false">历史草案</button>
              </div>
              <section id="om-workspace-definitions"><details class="om-work-changes" id="om-work-changes" open><summary>草案管理与定义明细</summary><div id="om-work-changes-host"></div></details></section>
              <section id="om-workspace-facts" hidden></section>
              <section id="om-workspace-sources" hidden></section>
              <section id="om-workspace-archive" hidden></section>
              <div class="om-actionbar" id="om-actions-host" aria-label="校验与发布清单"></div>
            </div>
            <div class="om-workspace-footer" id="om-workspace-footer"><div id="om-workspace-controls"></div></div>
          </section>
        </div>
      </div>`;
    // 视图切换：只改 S.view 并发事件，布局由画布模块负责
    const parentButton = document.getElementById('om-discover-parents');
    el.querySelectorAll('[data-om-create]').forEach(button=>button.addEventListener('click',()=>{
      const menu=document.getElementById('om-definition-menu');if(menu)menu.open=false;openCreate({kind:button.dataset.omCreate});
    }));
    document.getElementById('om-pending-intake')?.addEventListener('click',()=>openIntake());
    if (parentButton) parentButton.addEventListener('click', () => { void discoverParents(); });
    const display=document.getElementById('om-node-display');
    guardDirectoryGestures(document.getElementById('om-directory-content'));
    const directoryToggle=el.querySelector?.('.om-directory-toggle');
    directoryToggle?.addEventListener('click',()=>{
      const open=directoryToggle.getAttribute('aria-expanded')!=='true';
      directoryToggle.setAttribute('aria-expanded',String(open));
      el.classList.toggle('om-directory-open',open);
      window.OntologyCanvas?.resize?.();
    });
    display?.addEventListener('change',()=>{S.nodeDisplay=display.value;window.OntologyCanvas?.setDisplay(S.nodeDisplay);});
    document.getElementById('om-inspector-toggle')?.addEventListener('click',()=>setInspector(!inspectorOpen,true));
    for(const id of ['om-inspector-close','om-inspector-backdrop'])document.getElementById(id)?.addEventListener('click',()=>setInspector(false,true));
    el.addEventListener?.('keydown',event=>{if(event.key==='Escape'&&inspectorOpen)setInspector(false,true);});
    el.querySelectorAll('[data-om-view]').forEach(btn => btn.addEventListener('click', () => {
      S.view = btn.dataset.omView;
      emit('view:changed', { view: S.view });
      if(display)display.disabled=S.view==='cards';
      render();
    }));
    const history = document.getElementById('om-history');
    if (history) history.addEventListener('click', () => window.OntologyPanel && window.OntologyPanel.openHistory());
    // 「回到最新」：退出历史版本预览。只改查看状态，不写任何数据 ——
    // 预览是只读的，退出预览只是把画布切回草案/最新已发布版本。
    const exitPreview = document.getElementById('om-preview-exit');
    if (exitPreview) exitPreview.addEventListener('click', () => {
      clearPreview();
      if (typeof status === 'function') status('已回到最新本体。');
    });
    // 装配子模块（各挂自己那一块 DOM）
    const ctx = window.OntologyModel;
    if(window.OntologyCatalog)window.OntologyCatalog.mount(document.getElementById('om-catalog-host'),document.getElementById('om-cards-host'),ctx,()=>renderDirectory(true));
    if (window.OntologyPanel) window.OntologyPanel.mount(
      document.getElementById('om-detail-host'), document.getElementById('om-actions-host'), ctx);
    window.OntologyWorkspace?.mount(ctx);
    window.ProjectVectorIndex?.mount(document.getElementById('om-vector-index-state'));
  }

  function renderDirectory(reveal=false) {
    const host = document.getElementById('om-side'); if (!host) return;
    const hierarchy = S.view === 'hierarchy';
    const options = hierarchy ? window.OntologyCatalog?.filters?.() : null;
    const query = options?.query.trim() || '';
    const activeOnly = options?.activeOnly ?? true;
    const directory = host.parentElement;
    if(directory){
      directory.hidden=options?.kind==='relation'||options?.kind==='attribute';
      if(reveal&&!directory.hidden)directory.open=true;
      if(directory.hidden){host.innerHTML='';return;}
    }
    if (!S.summary) { host.innerHTML = renderEmptyState(); return; }
    const classes = (S.summary.classes || []).filter(c => !activeOnly || c.active !== false);
    const row = (it, chip) => `<li class="${it.id === S.selected ? 'sel' : ''}" data-sel="${escHtml(it.id)}">
        <span class="om-chip ${chip}"></span>${escHtml(label(it))}</li>`;
    // 导航树保留多父类引用；展开状态是纯视图状态，不写回本体。
    const classTree = () => {
      if(window.OntologyCatalog?.hierarchyRows){
        return window.OntologyCatalog.hierarchyRows(S.summary,{collapsed:collapsedBranches,query,activeOnly}).map(c=>{
          const selected=c.id===S.selected;
          const canToggle=!query&&c.childCount&&!c.reference;
          return `<li role="treeitem" aria-level="${c.depth+1}"${c.childCount&&!c.reference?` aria-expanded="${c.expanded}"`:''} class="om-tree-row ${selected?'sel':''}" style="--tree-depth:${c.depth}">
          <div class="om-tree-line">${canToggle?`<button type="button" class="om-tree-toggle" data-tree-toggle="${escHtml(c.id)}" aria-label="${c.expanded?'折叠':'展开'}${escHtml(label(c))}" aria-expanded="${c.expanded}"></button>`:'<span class="om-tree-spacer"></span>'}
          <button type="button" class="om-tree-select" data-sel="${escHtml(c.id)}" title="${escHtml(c.id)}" aria-pressed="${selected}"><span class="om-chip cls"></span>${escHtml(label(c))}${c.active===false?'<small>已停用</small>':''}${c.reference?`<small>${c.cycle?'循环引用':'多父类引用'}</small>`:''}${canToggle?`<small class="om-tree-count" title="${c.childCount} 个直属子类 · ${c.descendantCount} 个后代">${c.childCount}</small>`:''}</button></div>${c.externalParents.length?`<small class="om-tree-external">${c.externalParents.length} 个外部父类</small>`:''}</li>`;
        }).join('');
      }
      return classes.map(c=>row(c,'cls')).join('');
    };
    let definitions = '';
    if(!hierarchy){
      const rels = (S.summary.relations || []).filter(r => r.active !== false);
      const attrs = (S.summary.attributes || []).filter(a => a.active !== false);
      definitions = `
        <h4 class="rel"><i class="om-dot"></i>关系类型 · ${rels.length}</h4>
        <ul>${rels.map(r => row(r, 'rel')).join('') || '<li class="om-none">（还没有关系）</li>'}</ul>
        <h4 class="attr"><i class="om-dot"></i>属性类型 · ${attrs.length}</h4>
        <ul>${attrs.map(a => `<li class="${a.id === S.selected ? 'sel' : ''}" data-sel="${escHtml(a.id)}">
          <span class="om-chip attr"></span>${escHtml(label(a))}
          <span class="om-dtype">${escHtml(dtypeOf(a) || '?')}</span></li>`).join('') || '<li class="om-none">（还没有属性）</li>'}</ul>`;
    }
    host.innerHTML = `
      <h4><i class="om-dot"></i>${hierarchy?'实体类型':'本体类型'} · ${classes.length}</h4>
      <ul class="om-tree" role="tree" aria-label="实体类继承导航">${classTree() || `<li class="om-none">${query?'未找到匹配的实体类型':'（还没有类）'}</li>`}</ul>
      ${definitions}`;
    host.querySelectorAll('[data-tree-toggle]').forEach(button=>button.addEventListener('click',event=>{
      event.stopPropagation();
      const id=button.dataset.treeToggle;
      const hadFocus=document.activeElement===button;
      if(collapsedBranches.has(id))collapsedBranches.delete(id);else collapsedBranches.add(id);
      renderDirectory();
      if(hadFocus){
        const replacement=Array.from(host.querySelectorAll('[data-tree-toggle]')).find(node=>node.dataset.treeToggle===id);
        replacement?.focus({preventScroll:true});
      }
    }));
    host.querySelectorAll('[data-sel]').forEach(li => li.addEventListener('click', (e) => {
      e.stopPropagation();
      select(li.dataset.sel);
    }));
  }

  function renderSidebar() {
    renderCandidateTasks();
    renderDirectory();
    const ver = document.getElementById('om-version');
    if(!S.summary){
      if(ver){
        ver.textContent = S.loading ? '正在加载本体与草案…' : S.discovery && S.discovery.published === false
          ? '尚未发布本体' : (S.error || '等待读取本体状态');
        ver.classList.toggle('is-draft', false);
        ver.classList.toggle('is-preview', false);
      }
      return;
    }
    if (ver) {
      // 必须一眼看出"现在画的是什么、算不算数"：用户改完看不见变化时，
      // 第一件事就是分不清屏幕上的东西算不算数（这是 P1 前的真实困惑来源）。
      if (S.preview) {
        ver.textContent = `v${S.preview.version || '?'}（历史版本 · 只读） · ${S.summary.triples || 0} 三元组`;
      } else {
        ver.textContent = `${S.showingDraft ? '草案 · 未发布' : '已发布本体'} · ${S.summary.triples || 0} 三元组`;
      }
      ver.classList.toggle('is-draft', !S.preview && !!S.showingDraft);
      ver.classList.toggle('is-preview', !!S.preview);
      ver.title = S.preview
        ? '这是历史版本的只读预览：不能在这里编辑。要在这一版的基础上改，用「版本管理」里的「回到这一版」开一份新草案。'
        : (S.showingDraft
          ? '画布上就是这份草案的内容：改动写进草案，底栏「校验并审核」后发布才生效'
          : '画布上是已发布的本体版本：任何改动都会自动开一份新草案，不会改到这一版');
    }
    renderPreviewBanner();
  }

  // 待办只用服务端生命周期计数，不能用全部候选数猜测待核对数量。
  function pendingCandidateSummary(d) {
    const pending=d?.candidate_status_counts?.pending;
    const sources=Number.isInteger(d?.pending_document_count)?`来自 ${d.pending_document_count} 份资料`:'资料数量待核对';
    return Number.isInteger(pending)?`${sources}，共 ${pending} 条候选内容待核对`:`${sources}，待核对候选数量尚未读取`;
  }

  function renderCandidateTasks() {
    const host=document.getElementById('om-candidate-tasks');if(!host)return;
    const heading='<h4>候选与草案待办</h4>';
    if(typeof current==='undefined'||!current){host.innerHTML=heading+'<p>请先选择项目。</p>';return;}
    if(S.loading){host.innerHTML=heading+'<p role="status">正在加载候选与草案待办…</p>';return;}
    const d=S.discovery,counts=d?.candidate_status_counts;
    const pending=Number.isInteger(counts?.pending)&&counts.pending>=0?counts.pending:null;
    const included=Number.isInteger(counts?.included_in_draft)&&counts.included_in_draft>=0?counts.included_in_draft:null;
    const candidateId=S.summary?'om-generate-draft-inline':'om-generate-draft';
    const candidateControl=S.summary?'id="om-generate-draft-inline"':'id="om-generate-draft"';
    let candidates;
    if(!d){
      const disabled=S.preview?'disabled':'';
      candidates=(S.discoveryLoading?'<p role="status">正在统计候选数量…</p>':'<p class="om-task-error">候选待办读取失败，数量暂不可用。</p><button type="button" id="om-retry-candidate-tasks" class="om-btn">重新读取待办</button>')
        + `<button type="button" id="om-candidate-term-groups" class="om-btn" ${disabled}>按术语查重</button><button type="button" ${candidateControl} class="om-btn" ${disabled}>按资料处理</button>`;
    }
    else if(pending===0)candidates=`<p>暂无待核对候选${d.published===false?' · 尚未发布本体':''}</p>`;
    else {
      const groups=d.term_group_counts;
      const grouped=Number.isInteger(groups?.total)&&groups.total>0;
      candidates=grouped?`<p>${groups.candidate_count} 条候选 · ${groups.total} 个术语组</p><button type="button" id="om-candidate-term-groups" class="om-btn primary" title="查找重复术语和可复用的定义，查看原文" ${S.preview?'disabled':''}>按术语查重</button>`:`<p title="从资料候选补充本体">${pendingCandidateSummary(d)}</p>`;
      candidates+=`<button type="button" ${candidateControl} class="om-btn${grouped?'':' primary'}" title="按资料选择候选，确认入库或加入草案" ${S.preview?'disabled':''}>${grouped?'按资料处理':'按资料核对候选'}</button>`;
    }
    const hasDraft=!!S.draft?.id&&OPEN_STATES.includes(S.draft.status);
    const chooseDraft=!hasDraft&&S.draftChoices.length>0;
    let drafts='';
    if(included>0)drafts+=`<p class="om-task-draft-count">${included} 个候选已纳入草案，待审核发布</p>`;
    else if(included===null&&d)drafts+='<p class="om-task-note">草案关联候选数量尚未读取</p>';
    if(S.draftLoadError)drafts+=`<p class="om-task-error">${escHtml(S.draftLoadError)}</p><button type="button" id="om-retry-draft-tasks" class="om-btn">重新读取草案</button>`;
    else if(hasDraft||chooseDraft||included>0){
      if(hasDraft&&!(included>0))drafts+='<p>工作草案尚未发布</p>';
      drafts+=`<button type="button" id="om-view-draft-work" class="om-btn" title="查看草案定义、关联知识和审核发布清单">${hasDraft?'查看草案与关联知识':chooseDraft?'选择草案继续审核':'查找关联草案'}</button>`;
    }else if(included===0)drafts+='<p class="om-task-note">暂无草案关联候选待发布</p>';
    host.innerHTML=heading+candidates+(drafts?`<div class="om-task-draft">${drafts}</div>`:'');
    document.getElementById('om-candidate-term-groups')?.addEventListener('click',event=>window.OntologyIntake?.openTermGroups(event.currentTarget));
    document.getElementById(candidateId)?.addEventListener('click',()=>openIntake());
    document.getElementById('om-view-draft-work')?.addEventListener('click',()=>openWorkspace(hasDraft?'facts':'definitions'));
    for(const id of ['om-retry-candidate-tasks','om-retry-draft-tasks'])document.getElementById(id)?.addEventListener('click',()=>{void refresh();});
  }

  function renderEmptyState() {
    const text=S.loading?'正在加载本体结构…':S.discovery?.published===false?'尚未发布本体，暂无可浏览的继承结构。':S.error||'读取本体结构失败，请重试。';
    return `<div class="om-side-empty">${escHtml(text)}</div>`;
  }

  // 发现父类会让模型根据当前草案的类结构补充建议，接口沿用草案的预期修订号。建议仍需审核发布。
  // 草案已被其他窗口更新、结束或基线变化时，刷新画布并提示先核对现有结构，然后再决定是否重试。
  async function discoverParents() {
    if (S.discoveringParents || S.loading || S.preview) return;
    if ((S.summary && S.summary.classes || []).filter(c => c.active !== false).length < 2) return;
    const task = beginDraftWrite('parents');
    if (!task) {
      if (typeof status === 'function') status(draftWriteBlock());
      return;
    }
    const project = current, epoch = projectEpoch;
    const isCurrent = () => current === project && projectEpoch === epoch;
    S.discoveringParents = true; render();
    if (typeof status === 'function') status('正在根据当前结构发现父类（调用模型），已有父类关系会保留…');
    try {
      const draft = await ensureDraft();
      if (!isCurrent() || S.preview) return;
      const result = await draftApi(endpoint(`/ontology-drafts/${encodeURIComponent(draft.id)}/discover-parents`),
        { expected_revision: draft.revision }, 'POST');
      if (!isCurrent() || S.preview || S.draft?.id !== draft.id) return;
      if (S.draft.revision !== draft.revision && S.draft.revision !== result.draft.revision) return;
      if (result.added_count) {
        if (S.loading || !result.draft.ontology) await refresh();
        else {
          applyDraftPreview(result.draft);
          refreshGatesInBackground();
        }
      }
      if (!isCurrent()) return;
      if (typeof status === 'function') status(result.added_count
        ? `已补充 ${result.added_count} 条父类建议到草案，请校验并审核、发布后生效。`
        : '没有发现新增的父类关系；已存在的关系不会重复添加，可稍后再次发现。');
    } catch (error) {
      if (isCurrent() && typeof status === 'function') {
        if (['revision_conflict', 'draft_immutable', 'stale_base'].includes(error.code)) {
          status('本体草案或正式版本已变化。请核对最新内容后，再发现父类。', true);
          void refresh().catch(() => {});
        } else {
          status('发现父类失败：' + (error.message || error), true);
        }
      }
    } finally {
      if (isCurrent()) S.discoveringParents = false;
      finishDraftWrite(task);
      if (isCurrent()) render();
    }
  }

  // ---- 挂载：点「本体建模层」页签 / 切项目时加载 ------------------------------
  function wire() {
    const tab = document.querySelector('[data-tab="ontology-model"]');
    if (tab) tab.addEventListener('click', () => { void refresh(); });
    const proj = document.getElementById('project');
    if (proj) proj.addEventListener('change', () => {
      ++refreshEpoch; ++gateEpoch; ++projectEpoch;
      S.discoveringParents = false;
      S.discovery = null; S.discoveryLoading = false; S.loading = false; S.gatesLoading = false;
      S.publication=null;
      S.summary = null; S.ontologyId = null; S.ontologyVersion = null;
      S.graph = null; S.selected = null; S.draft = null;
      S.draftChoices=[];S.draftLoadError=null;window.OntologyIntake?.projectChanged();
      window.OntologyWorkspace?.reset();
      S.showingDraft = false; S.preview = null;
      S.stageAvailability = null; S.readiness = null; S.candidates = [];
      collapsedBranches.clear();inspectorOpen=false;
      built = false;
      if (root() && !root().classList.contains('hidden')) render();
    });
  }

  document.addEventListener('DOMContentLoaded', wire);
  /* ==========================================================================
   * 版本管理（只读预览 / 回到某一版）
   * --------------------------------------------------------------------------
   * 三条不可动摇的语义（用户提出的"版本回退 + 切换"必须落在这三条上，否则会变成
   * "点一下就把生产切回去了"这种没人敢用的开关）：
   *   ① **查看 ≠ 生效**：查看历史版本是只读的，只切画布，不碰草案、不碰当前版本。
   *   ② **回退 = 再发一版**：历史版本是不可变的，"回到 v1"不是删掉 v2/v3，
   *      而是以 v1 为基础开一份新草案 → 审核 → 发布成 v4。审核链因此永远完整。
   *   ③ **有草案时不许回退**：手上还有没发布/没驳回的改动时先处理完，
   *      否则两份草案各自基于不同基线，谁也说不清最后发布的是什么。
   * ======================================================================== */
  function renderPreviewBanner() {
    const banner = document.getElementById('om-preview-banner');
    const text = document.getElementById('om-preview-text');
    if (!banner || !text) return;
    if (!S.preview) { banner.hidden = true; text.textContent = ''; return; }
    const openDraft = !!(S.draft && S.draft.id && OPEN_STATES.includes(S.draft.status));
    text.textContent = `正在查看 v${S.preview.version || '?'}（历史版本 · 只读，不能编辑）`
      + (openDraft
        ? '。你那份还没发布的草案没有丢，点右边就能回去接着改。'
        : '。要在这一版的基础上改，请用「版本管理」里的「回到这一版」。');
    banner.hidden = false;
  }

  // 只读预览某一历史版本（不动任何数据）
  function previewVersion(ontologyId, version) {
    S.preview = { id: ontologyId, version: version || null };
    S.selected = null;
    wb.setVersionContext({
      ontologyScope: 'ids', ontologyIds: [ontologyId],
      ontologyVersion: version || null, source: 'ontology-history',
    });
    emit('preview:changed', { preview: S.preview });
    return refresh();
  }

  // 退出预览，回到"草案优先、否则最新已发布版本"的正常视图
  function clearPreview() {
    wb.clearVersionContext();
    if (!S.preview) return Promise.resolve(S);
    S.preview = null;
    emit('preview:changed', { preview: null });
    return refresh();
  }

  // 回到某一版 = 以它为基线开一份**新草案**（历史不改写，仍要审核 → 发布）
  async function forkFrom(ontologyId) {
    const openedProject=current,openedEpoch=projectEpoch,projectBase=endpoint('');
    const assertRestoreContext=()=>{if(current!==openedProject||projectEpoch!==openedEpoch)throw new Error('项目已切换；恢复草案保留在原项目，请返回原项目查看。');};
    const open = (S.draft && S.draft.id && OPEN_STATES.includes(S.draft.status)) ? S.draft : null;
    if (open) {
      throw new Error('还有一份待处理的草案（没发布、也没驳回）。先把那份处理掉，再回到历史版本 —— '
        + '否则两份草案各自基于不同基线，没人说得清最后发布的是什么。');
    }
    const draft = await draftApi(projectBase+'/ontology-drafts', {
      // source_kind='revert' 是**显式意图**：服务端只对它放行"基线不是最新版"，
      // 并且发布时会要求勾选那条回退警告。普通草案仍必须基于当前版本 ——
      // 那条保护防的是"在旧基线上做普通编辑会静默丢掉别人的改动"，是另一件事。
      base_ontology_id: ontologyId, source_kind: 'revert',
      title: '回到历史版本',
      summary: '以某一已发布版本为基础开的新草案（回退不改写历史，发布后成为新版本）',
      source_context: { revert_from: ontologyId },
    }, 'POST');
    assertRestoreContext();
    S.preview = null;
    wb.clearVersionContext();
    S.draft = draft;
    emit('preview:changed', { preview: null });
    emit('draft:changed', { draft });
    await refresh();
    assertRestoreContext();
    return draft;
  }

  window.OntologyModel = {
    S, on, emit, render, refresh, refreshDraftState, ensureDraft, sendCommand, createTerm, select, compileGraph,acceptPublication,refreshPublished,
    beginDraftWrite, finishDraftWrite, draftWriteBlock, syncDraftWriteState, runDraftWrite,
    selectDraft, createDraft, closeDraft, openCreate,openIntake,openWorkspace,openDraftHistory,
    uid, previewVersion, clearPreview, forkFrom, discoverParents,setInspector,
    status: (m, e) => (typeof status === 'function' ? status(m, e) : console.log(m)),
    helpers: { label, shortIri, dtypeOf, esc: escHtml },
  };
})();
