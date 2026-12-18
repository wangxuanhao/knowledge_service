// 全量视图负责安装渲染器和控件，分页会话由全量图模块维护。
(function(){
  'use strict';
  function install(){
    const stage=document.getElementById('graph-stage');if(!stage||!window.FullGraph)return;
    const modes=document.createElement('div');modes.className='full-graph-mode';modes.innerHTML='<div class="full-graph-controls" role="group" aria-label="图谱工作方式"><button type="button" data-fg-mode="local" aria-pressed="true">局部探索</button><button type="button" data-fg-mode="full" aria-pressed="false">全量大图</button></div>';
    (stage.querySelector('.graph-stage-heading')||stage).append(modes);
    const section=document.createElement('section');section.hidden=true;section.className='full-graph-section';
    section.innerHTML=`<div class="full-graph-controls full-graph-toolbar">
      <div class="full-graph-view-tools" role="group" aria-label="图谱视图"><button type="button" data-fg="zoom-out" aria-label="缩小图谱" title="缩小图谱">−</button><button type="button" data-fg="zoom-in" aria-label="放大图谱" title="放大图谱">＋</button><button type="button" data-fg="reset">适应画布</button></div>
      <div class="full-graph-locate"><input type="search" data-fg="query" aria-label="在已加载图中定位实体、关系或类型分区" placeholder="实体、关系或类型"><button type="button" data-fg="locate">定位</button></div>
      <span class="fg-navigation-hint" data-fg="hint" hidden>点类型查看实体，点实体看直连，拖动画布平移</span>
      <details class="full-graph-options">
        <summary class="graph-tool-button">图谱设置</summary>
        <div class="full-graph-settings-panel">
          <strong>画面显示</strong>
          <label class="full-graph-tone">画布主题<select data-fg="tone"><option value="light">浅色</option><option value="dark">深色</option></select></label>
          <label class="full-graph-tone">画布布局<select data-fg="layout"><option value="regions">按类型分区</option><option value="original">原始布局</option></select></label>
          <label class="check"><input type="checkbox" data-fg="edges" checked>显示关系线</label>
          <label class="check"><input type="checkbox" data-fg="smart" checked>大图按分区合并连线，选中后显示直连</label>
          <label class="check"><input type="checkbox" data-fg="labels" checked>显示实体名称</label>
          <div class="full-graph-controls"><button type="button" data-fg="reflow" disabled>重新分区</button></div>
        </div>
      </details>
    </div>`+'<p class="full-graph-progress" aria-live="polite">尚未加载。先显示一批关系和实体，再按需继续；自动继续可补齐全部关系与孤立实体。</p><div class="full-graph-host"></div><div class="full-graph-types" aria-label="全量图实体类型"><div class="full-graph-type-heading"><strong>实体类型</strong><span class="full-graph-type-summary" aria-live="polite"></span></div><p class="full-graph-type-empty"></p><div class="full-graph-type-row"><button type="button" data-fg="all-types" data-fg-types-all aria-pressed="true" disabled>全部类型 · 0</button><div class="full-graph-type-controls" role="group" aria-label="筛选已加载实体类型"></div></div><div class="full-graph-type-pagination"><button type="button" data-fg="type-prev" aria-label="上一页实体类型" disabled>上一页</button><span class="full-graph-type-page"></span><button type="button" data-fg="type-next" aria-label="下一页实体类型" disabled>下一页</button></div></div><div class="full-graph-footer"><div class="full-graph-controls full-graph-batches" role="group" aria-label="渐进加载"><button type="button" data-fg="load">加载首批关系</button><button type="button" data-fg="next" disabled>下一批</button><button type="button" data-fg="auto" disabled>自动继续</button><button type="button" data-fg="pause" disabled>暂停</button><button type="button" data-fg="cancel" disabled>取消加载</button><button type="button" data-fg="restart" disabled>重新开始</button></div></div><p class="fg-scope-note">按类型着色 · 名称随缩放显示 · 每批最多 500 条 · 暂停后仍可平移、缩放和查看详情 · 双击空白适应画布</p>';
    stage.append(section);
    const scopeBanner=document.getElementById('graph-version-scope');if(scopeBanner)modes.before(scopeBanner);
    const host=section.querySelector('.full-graph-host'),status=section.querySelector('.full-graph-progress');
    const targetNotice=document.createElement('div');targetNotice.className='full-graph-controls';targetNotice.hidden=true;section.querySelector('.full-graph-batches').append(targetNotice);
    const scopeNote=section.querySelector('.fg-scope-note');
    const scopeDescription=value=>{
      const parts=[window.TemporalScope?.describe(value||{})||''];
      if(value?.ontology_scope==='ids')parts.push('指定本体：'+(value.ontology_ids||[]).join('、'));
      if(value?.filters)parts.push(window.ScopeFields?.describeFilter(value.filters)||'已应用其他条件');
      if(value?.source_material){
        const material=value.source_material,fields=window.ScopeFields;
        parts.push('图谱来源：'+(fields?.materialCategories[material.category]||material.category));
        for(const filter of fields?.materialConditions(material)||[])parts.push(fields.describeFilter(filter));
      }
      for(const [key,label] of [['platforms','平台'],['businesses','业务'],['audiences','适用对象']]){const item=value?.applicability?.[key];if(item)parts.push(label+'：'+(item.values?.join('、')||item.mode));}
      return parts.filter(Boolean).join(' · ');
    };
    const showScope=()=>{scopeNote.textContent='图谱实际范围 · '+scopeDescription(fixed)+' · 每批200条；继续加载由用户选择。';scopeNote.title=scopeNote.textContent;};
    const emptyNotice=document.createElement('section');emptyNotice.className='full-graph-empty';emptyNotice.hidden=true;emptyNotice.setAttribute('aria-label','空图谱操作指引');emptyNotice.setAttribute('aria-live','polite');host.append(emptyNotice);
    const control=action=>section.querySelector('[data-fg="'+action+'"]');
    const toneSelect=control('tone'),layoutSelect=control('layout'),reflowButton=control('reflow');
    host.dataset.canvasTone=toneSelect.value;
    control('pause').textContent='本批后暂停';
    let renderer=null,loader=null,mode='local',fixed=null,loadedProject=null,run=0,lastProgress=null;
    toneSelect.addEventListener('change',()=>{
      if(renderer)renderer.setCanvasTone(toneSelect.value);
      else host.dataset.canvasTone=toneSelect.value;
    });
    const updateReflowControl=()=>{reflowButton.disabled=layoutSelect.value!=='regions'||!renderer?.dataset.nodeCount;};
    layoutSelect.addEventListener('change',()=>{
      renderer?.setLayoutMode(layoutSelect.value);
      showNavigation();
      updateReflowControl();
    });
    const typeList=section.querySelector('.full-graph-type-controls'),typeButtons=new Map(),typePageSize=40;
    let typePage=0;
    const typeLabel=type=>type?String((typeof labelOf==='function'?labelOf(type):null)||type.split(/[\/#]/).pop()||type):'未知类型';
    const directoryButton=document.createElement('button');
    directoryButton.type='button';directoryButton.textContent='类型目录';
    directoryButton.setAttribute('aria-haspopup','dialog');
    directoryButton.addEventListener('click',()=>openDirectory(false));
    let directory=null;
    function openDirectory(more){
      const layout=renderer?.activeRegions;
      if(!layout||directory||renderer.typeFilter!=null)return;
      const dialog=document.createElement('dialog');
      dialog.className='fg-directory';dialog.setAttribute('aria-label','类型目录');
      dialog.innerHTML=`<header><strong>类型目录</strong><button type="button" class="secondary" aria-label="关闭类型目录">×</button></header>
        <input type="search" autofocus aria-label="搜索类型名称或 ID" placeholder="搜索类型名称或 ID">
        <div class="fg-directory-options"><label><input type="checkbox"> 仅看总览中未单列的类型</label><span aria-live="polite"></span></div>
        <div class="fg-directory-items"></div>
        <footer><button type="button" class="secondary">上一页</button><span></span><button type="button" class="secondary">下一页</button></footer>`;
      const search=dialog.querySelector('input[type=search]'),other=dialog.querySelector('input[type=checkbox]');
      const list=dialog.querySelector('.fg-directory-items'),[prev,next]=dialog.querySelectorAll('footer button');
      other.checked=more;
      let page=0;
      function render(){
        const result=layout.directory({label:typeLabel,query:search.value,more:other.checked,page});
        page=result.page;prev.disabled=!page;next.disabled=page+1>=result.pages;
        dialog.querySelector('.fg-directory-options span').textContent=result.total.toLocaleString()+' 类';
        dialog.querySelector('footer span').textContent=(page+1)+' / '+result.pages;
        dialog.querySelector('footer').hidden=result.pages===1;
        list.replaceChildren();list.scrollTop=0;
        if(!result.total)list.textContent='未找到匹配类型，可更换关键词或查看全部类型。';
        for(const {type,name,count} of result.items){
          const button=document.createElement('button');button.type='button';button.className='secondary';button.title=type||name;
          const title=document.createElement('span'),amount=document.createElement('small');
          title.textContent=name;amount.textContent=count.toLocaleString()+' 个实体';
          button.style.setProperty('--fg-type-color',window.GraphAppearance?.colorFor({type})||'#0e7c7b');
          button.append(title,amount);list.append(button);
          button.addEventListener('click',()=>{
            if(renderer.activeRegions!==layout||!renderer.focusTypeRegion(type))return;
            dialog.close();bindExplorer(null);message('已定位类型分区 · '+name+' · 点击实体查看直连关系');
          });
        }
      }
      directory={dialog,layout,render};
      dialog.querySelector('header button').onclick=()=>dialog.close();
      dialog.addEventListener('close',()=>{dialog.remove();directory=null;},{once:true});
      search.oninput=other.onchange=()=>{page=0;render();};
      prev.onclick=()=>{page--;render();};next.onclick=()=>{page++;render();};
      document.body.append(dialog);render();dialog.showModal();
    }
    function showNavigation(){
      control('hint').hidden=!renderer?.smartScene;
      directoryButton.hidden=!renderer?.smartScene||renderer.typeFilter!=null;
    }
    function renderTypes(data=renderer?.dataset,selected=renderer?.typeFilter??null){
      const types=data?.types,total=types?.size||0,loaded=data?.records.length||0;
      typePage=Math.min(typePage,Math.max(0,Math.ceil(total/typePageSize)-1));
      const visible=[],offset=typePage*typePageSize;
      if(types){let index=0;for(const entry of types){if(index++<offset)continue;visible.push(entry);if(visible.length===typePageSize)break;}}
      const present=new Set(visible.map(([type])=>type));
      for(const [type,button] of typeButtons)if(!present.has(type)){button.remove();typeButtons.delete(type);}
      for(const [type,bucket] of visible){
        let button=typeButtons.get(type);
        if(!button){button=document.createElement('button');button.type='button';button.className='full-graph-type-button';button.dataset.fgType=type;button.setAttribute('title',type||'未知类型（缺少类型 ID）');typeList.append(button);typeButtons.set(type,button);}
        const count=bucket.nodes.length;
        button.textContent=typeLabel(type)+' · '+count.toLocaleString();button.dataset.typeCount=String(count);
        button.style.setProperty('--fg-type-color',window.GraphAppearance?.colorFor({type})||'#0e7c7b');
        button.setAttribute('aria-pressed',String(selected===type));
      }
      const all=control('all-types');all.textContent='全部类型 · '+loaded.toLocaleString();all.disabled=!loaded;all.setAttribute('aria-pressed',String(selected===null));
      section.querySelector('.full-graph-type-heading').hidden=!total;section.querySelector('.full-graph-type-row').hidden=!total;
      section.querySelector('.full-graph-type-summary').textContent=total?(lastProgress?.stage==='complete'?'完整清单':'当前已加载')+' · '+total.toLocaleString()+' 类 · '+loaded.toLocaleString()+' 个实体'+(selected===null?'':' · 筛选：'+typeLabel(selected)):'';
      const empty=section.querySelector('.full-graph-type-empty');empty.hidden=!!total;empty.textContent=lastProgress?.stage==='complete'?'当前范围没有实体。':'加载首批后显示实体类型，数量随批次更新。';
      section.querySelector('.full-graph-type-pagination').hidden=total<=typePageSize;
      section.querySelector('.full-graph-type-page').textContent=total?'第 '+(typePage+1)+' / '+Math.ceil(total/typePageSize)+' 页':'';
      control('type-prev').disabled=typePage===0;control('type-next').disabled=(typePage+1)*typePageSize>=total;
      window.GraphTypeMenu?.mount(section.querySelector('.full-graph-types'),{
        row:section.querySelector('.full-graph-type-row'),list:typeList,
        description:section.querySelector('.full-graph-type-heading'),pagination:section.querySelector('.full-graph-type-pagination'),
        total,selectedLabel:selected===null?'':typeLabel(selected)
      });
      if(!directoryButton.parentElement)section.querySelector('.full-graph-type-row').append(directoryButton);
      showNavigation();
      if(directory){
        if(!data||directory.layout!==renderer?.activeRegions)directory.dialog.close();
        else if(lastProgress?.stage!=='loading')directory.render();
      }
    }
    typeList.addEventListener('click',event=>{
      const button=event.target.closest('[data-fg-type]');if(!button||!renderer)return;
      if(fixed?.entity_type&&button.dataset.fgType!==fixed.entity_type){message('当前已应用实体类型筛选不包含此类型；请先调整筛选。',true);return;}
      renderer.setTypeFilter(button.dataset.fgType);refreshProjection();
    });
    const project=()=>document.getElementById('project')?.value||'';
    const scope=()=>window.GraphWorkspaceContext?.read().scope||({...((window.WorkspaceContext?.read(project(),'search'))||(typeof window.scope==='function'?window.scope():{})),...(window.wb?.ontologyScope?.()||{})});
    const loadedCount=(loaded,total)=>loaded.toLocaleString()+(total==null?'':' / '+total.toLocaleString());
    const counts=value=>' · 实体 '+loadedCount(value.entities,value.manifest.entity_count)+' · 关系 '+loadedCount(value.relations,value.manifest.relation_count);
    const message=(text,error=false,appendCounts=true)=>{
      if(appendCounts&&lastProgress&&!text.includes(' · 实体 '))text+=(lastProgress.stage==='complete'?' · 已核对完整清单':' · 当前为局部图')+counts(lastProgress);
      status.textContent=text;status.title=text;status.classList.toggle('error',error);
    };
    const select=record=>{
      if(loadedProject!==project())return null;
      if(renderer?.smartScene)bindExplorer(record);
      if(window.NeighborhoodSearch?.pickFromGraph(record,fixed))return null;
      if(!renderer?.smartScene)bindExplorer(record);
      return Promise.resolve(window.inspectKnowledgeRecord?.(record,{scope:fixed,qualify:record.kind==='entity'?'entity':'record'})).catch(error=>{if(error.name!=='AbortError')message(error.message,true);});
    };
    function bindExplorer(selected){
      if(mode!=='full'||!window.GraphExplorer)return;
      const data=renderer?.displayDataset;
      const empty=()=>({nodeIds:new Set(),edgeIds:new Set(),edgeRecords:[],truncated:false});
      GraphExplorer.setContext({mode:'full',key:JSON.stringify([loadedProject||project(),fixed||scope()]),
        revision:JSON.stringify([data?.nodeCount||0,data?.edgeCount||0,renderer?.typeFilter]),
        selected:selected===undefined?(data?.records[renderer?.selected]||null):selected,
        adapter:{neighbors:async(id,options)=>data?(await data.getNeighborIndexAsync()).page(id,options):{items:[],count:0,nextCursor:null},
          focus:async(id,options)=>data?(await data.getNeighborIndexAsync()).focus(id,options):empty(),
          setFocus:value=>renderer?.setExplorationFocus(value),select:row=>renderer?.locate(row.id),canCollapse:()=>false,
          expand:async id=>{
            const row=data?.records[data.nodeIndex.get(id)];if(!row)throw Error('当前显示图中没有该实体，请重新选择。');
            const result=await window.openKnowledgeRecord({...row,view:'local',scope:{...fixed,entity_type:renderer.typeFilter??fixed?.entity_type,predicate:renderer.predicateFilter??fixed?.predicate}});
            if(result)GraphExplorer.open();
          }
        }});
    }
    function controls(){
      const state=loader?.state||'idle',active=['loading','paused'].includes(state),busy=state==='loading'||!!loader?.automatic;
      section.dataset.loadState=state;
      control('load').disabled=active||state==='complete';
      control('next').disabled=!active||busy;control('auto').disabled=!active||busy;
      control('pause').disabled=!busy||!!loader?.pauseRequested;control('cancel').disabled=!active;
      control('restart').disabled=!loader?.manifest;
      updateReflowControl();
    }
    const stop=()=>{run++;loader?.cancel();controls();};
    const interrupt=()=>{if(loader?.state==='loading'||loader?.automatic)stop();};
    function switchMode(next){
      if(next==='full')window.suspendLocalGraphExplorer?.();
      mode=next;stage.dataset.graphMode=mode;section.hidden=mode!=='full';
      window.syncGraphCreateAccess?.();
      if(mode==='full'&&window.WorkspaceDrawers?.active?.dialog?.id==='graph-settings-drawer')window.WorkspaceDrawers.close({restoreFocus:false});
      for(const element of stage.querySelectorAll('[data-graph-local],.graph-toolbar,.graph-display-switch,#graph-settings,#graph-local-type-controls,#graph-pan-hint,#graph-summary,#graph-canvas,#graph-type-buttons,#graph-timeline'))element.hidden=mode==='full';
      const pathTools=document.getElementById('graph-path-tools');
      if(pathTools){pathTools.hidden=mode==='full';document.querySelector('.search-graph-workspace .inspector-rail')?.classList.toggle('is-path-open',mode==='local'&&pathTools.open);}
      for(const button of modes.querySelectorAll('[data-fg-mode]'))button.setAttribute('aria-pressed',String(button.dataset.fgMode===mode));
      if(mode==='local'){
        directory?.dialog.close();
        if(loader&&loader.state!=='complete'){stop();message('加载已取消，当前图不完整；可重新开始。');}
        if(window.GraphWorkbench?.reveal)window.GraphWorkbench.reveal();else window.wb?.chart?.resize();window.refreshLocalGraphExplorer?.();
        window.GraphWorkspaceLayout?.setState('partial',{message:'局部图谱 · '+(document.getElementById('graph-summary')?.textContent||'选择实体后展开邻域。')});
      }else{
        renderer?.resize();bindExplorer();
        if(lastProgress){const complete=lastProgress.stage==='complete',time=window.TemporalScope?.describe(fixed||{})||'';
          window.GraphWorkspaceLayout?.setState(complete?'complete':'partial',{message:(complete?'当前范围图谱已完整加载':'当前范围为局部概览')+counts(lastProgress)+(time?' · '+time:'')});}
      }
    }
    modes.addEventListener('click',event=>{const button=event.target.closest('[data-fg-mode]');if(button){switchMode(button.dataset.fgMode);window.onGraphMaintenanceModeChange?.();}});
    function progress(value,epoch){
      if(epoch!==run)return;renderer?.setSessionManifest(value.manifest);controls();lastProgress=value;renderTypes();
      const label=value.stage==='complete'?'全量加载完成':value.stage==='cancelled'?'已取消，当前图不完整':value.stage==='error'?'加载中断，当前图不完整':value.pause_requested?'当前批完成后暂停':value.stage==='paused'&&!value.automatic?'已暂停，当前为局部图':value.phase==='entities'?'正在补齐实体（含孤立实体）':'正在加载关系与实体';
      const visible=renderer?.displayDataset;
      message(label+counts(value)+(visible?` · 当前可见 ${visible.nodeCount} 实体 / ${visible.edgeCount} 关系`:'')+(value.stage==='paused'&&!value.automatic?' · 可点下一批或自动继续。':''));
      const explorer=window.GraphExplorer?.snapshot();if(explorer?.open||explorer?.focused)bindExplorer();
    }
    function refreshProjection(){if(lastProgress)progress(lastProgress,run);else renderTypes();bindExplorer();}
    function validateStagedTarget(data,target,{complete=false,scope={}}={}){
      if(!target)return;
      const observed=data.records[data.nodeIndex.get(target.id)]||data.edges.find(row=>row.id===target.id);
      if(!observed){if(complete)throw Error('当前完整范围内已没有该记录，记录资格可能已变化；请刷新后重试。');return;}
      if(observed&&(observed.kind!==target.kind||(target.version_id?observed.version_id!==target.version_id:target.version!=null&&observed.version!==target.version)))throw Error('知识版本已变化，请刷新后重新打开；原有图谱已保留。');
      const visibleEntity=row=>row?.kind==='entity'&&(scope.entity_type==null||String(row.type||'')===String(scope.entity_type));
      if(observed.kind==='entity'&&!visibleEntity(observed))throw Error('当前实体类型筛选排除了该记录；请调整筛选后重试。');
      if(observed.kind==='relation'&&((scope.predicate&&observed.type!==scope.predicate)||![observed.subject_id,observed.object_id].every(id=>visibleEntity(data.records[data.nodeIndex.get(id)]))))throw Error('当前范围或类型筛选不包含关系及两个合格端点；请调整筛选后重试。');
    }
    async function start(options={}){
      if(!options.projectId&&window.GraphOverview?.ensure)return window.GraphOverview.ensure({retry:true});
      const staged=Boolean(options.transactional),previous={loader,fixed,loadedProject,lastProgress,typePage};
      if(staged){run++;if(loader?.state==='loading'||loader?.automatic)loader.cancel();controls();}
      else{emptyNotice.hidden=true;targetNotice.hidden=true;stop();lastProgress=null;typePage=0;renderTypes(null,null);}
      const epoch=run,selected=options.projectId||project();if(!selected){message('请先选择项目。',true);return;}
      try{
        if(!renderer)renderer=new window.FullGraph.Renderer(host,{
          canvasTone:toneSelect.value,layoutMode:layoutSelect.value,regionTypeLabel:typeLabel,smartEdges:control('smart').checked,
          onSelect:select,onDirectory:openDirectory,onError:text=>message(text,true),
          onHover:row=>window.EntityAttributePanel?.hoverHtml(row,{projectId:loadedProject||project(),scope:fixed||scope()})
        });
        // Explicit global navigation stages its first validated batch while the
        // current local/full scene remains usable. Default entry keeps streaming.
        loader=new window.FullGraph.SessionLoader(staged?{setDataset(){},sync(){}}:renderer,{batchSize:options.batchSize||200});
        const ownedLoader=loader,nextScope=options.scope||scope();
        // begin() cancels the previous session synchronously before clearing its records.
        let acceptProgress=false,stagedProgress=null;loader.onProgress=value=>{stagedProgress=value;if(acceptProgress)progress(value,epoch);};
        renderer.showEdges=control('edges').checked!==false;
        renderer.showLabels=control('labels')?.checked!==false;
        if(!staged){fixed=nextScope;loadedProject=selected;showScope();switchMode('full');}
        message('正在读取当前范围的首批图谱…');
        const {entity_type,predicate,...authorityScope}=nextScope;
        const pending=ownedLoader.begin(selected,authorityScope);
        if(!staged){renderer.setTypeFilter(entity_type||null);renderer.setPredicateFilter(predicate||null);acceptProgress=true;}
        controls();if(!staged)bindExplorer();await pending;
        if(epoch!==run)return null;
        if(staged){
          if(options.accepts&&!options.accepts()){const error=Error('图谱导航已过期');error.name='AbortError';throw error;}
          validateStagedTarget(ownedLoader.dataset,options.target,{complete:ownedLoader.state==='complete',scope:nextScope});
          if(options.prepare)await options.prepare(ownedLoader);
          if(epoch!==run)return null;
          if(options.accepts&&!options.accepts()){const error=Error('图谱导航已过期');error.name='AbortError';throw error;}
          validateStagedTarget(ownedLoader.dataset,options.target,{complete:ownedLoader.state==='complete',scope:nextScope});
          const preserved=options.preserveView?{camera:renderer.camera,
            node:renderer.displayDataset.records[renderer.selected]?.id,edge:renderer.displayDataset.edges[renderer.selectedEdge]?.id,
            type:renderer.typeFilter,predicate:renderer.predicateFilter}:null;
          fixed=nextScope;loadedProject=selected;lastProgress=null;typePage=0;emptyNotice.hidden=true;targetNotice.hidden=true;
          ownedLoader.renderer=renderer;renderer.setDataset(ownedLoader.dataset,{preserveView:!!preserved});
          renderer.setTypeFilter(preserved?preserved.type:nextScope.entity_type||null);
          renderer.setPredicateFilter(preserved?preserved.predicate:nextScope.predicate||null);
          renderer.setSessionManifest(ownedLoader.manifest);
          if(preserved){renderer.camera=preserved.camera;renderer.selected=renderer.displayDataset.nodeIndex.get(preserved.node)??-1;
            renderer.selectedEdge=renderer.displayDataset.edges.findIndex(row=>row.id===preserved.edge);}
          renderer.sync();showScope();switchMode('full');
          acceptProgress=true;if(stagedProgress)progress(stagedProgress,epoch);
        }
        bindExplorer();window.onGraphDataFresh?.('full');return ownedLoader;
      }catch(error){
        if(staged&&epoch===run){
          loader?.cancel();({loader,fixed,loadedProject,lastProgress,typePage}=previous);
          const restored=loader,restoredEpoch=run;
          if(restored)restored.onProgress=value=>{if(loader===restored)progress(value,restoredEpoch);};
          controls();
        }
        if(error.name!=='AbortError'&&epoch===run)message(error.message+(staged?' 原有图谱已保留，请重试。':' 当前图不完整，请重新开始。'),true);throw error;
      }
      finally{if(epoch===run)controls();}
    }
    async function advance(automatic=false){
      if(!loader)return;const epoch=run;
      try{const pending=automatic?loader.resume():loader.next();controls();await pending;}
      catch(error){
        if(error.name==='AbortError'||epoch!==run)return;
        if(!window.FullGraph.projectChanged(error)){
          message(error.message+' 当前图不完整，请重新开始。',true);return;
        }
        if(loader.pauseRequested){
          message('项目数据已更新，加载已暂停。可稍后重新开始。');return;
        }
        // Renew once, keeping the last drawn graph and its camera until the
        // fresh first batch is ready. Do not resume the old automatic sweep.
        const renewal=refresh({firstBatchOnly:true}),refreshEpoch=run;
        try{
          if(await renewal&&refreshEpoch===run){
            message(loader.state==='complete'?'项目数据已更新，图谱已完整刷新。':'项目数据已更新，已刷新首批图谱。可加载下一批或自动继续。');
          }
        }catch(error){
          if(refreshEpoch===run&&window.FullGraph.projectChanged(error)){
            message('项目仍在更新，已保留当前画面。可稍后重新开始。',true);
          }
        }
      }
      finally{if(epoch===run)controls();}
    }
    function pause(){window.GraphOverview?.pause();loader?.pause();controls();}
    function cancel(){if(window.GraphOverview?.cancel)window.GraphOverview.cancel();else stop();message('加载已取消，当前图不完整；重新开始可核对新的完整清单。');}
    function findRegionType(query){
      const types=renderer.dataset.types,filter=renderer.typeFilter,fixedType=fixed?.entity_type;
      const visible=type=>(filter==null||type===filter)&&(!fixedType||type===fixedType);
      if(types.has(query))return visible(query)?query:null;
      let match=null;
      for(const type of types.keys()){
        if(!visible(type)||typeLabel(type)!==query)continue;
        if(match!==null)return null;
        match=type;
      }
      return match;
    }
    function locate(){
      if(!renderer){message('请先加载首批图谱。',true);return;}
      const query=control('query').value.trim();if(!query)return;const data=renderer.displayDataset;
      let record=data.records[data.nodeIndex.get(query)]||data.records.find(row=>row.text===query)||data.edges.find(row=>row.id===query);
      if(!record){
        const type=layoutSelect.value==='regions'?findRegionType(query):null;
        if(type!==null&&renderer.focusTypeRegion(type)){bindExplorer(null);message('已定位类型分区 · '+typeLabel(type));return;}
        record=data.records.find(row=>String(row.text).includes(query));
      }
      if(record&&renderer.focusRecord(record)){
        select(record);
        message(record.kind==='relation'?'已定位关系及两端实体，可在知识详情中维护。':'已定位实体；可在详情中查看编辑、来源和历史。');
        return;
      }
      message('当前显示图中没有可定位的匹配项；可切换全部类型、继续加载或使用全库检索。',true);
    }
    section.addEventListener('click',event=>{
      const action=event.target.closest('[data-fg]')?.dataset.fg;
      if(action==='load'||action==='restart'){
        if(window.hasPendingKnowledgeGraphChange?.())void window.refreshKnowledgeGraph();
        else start().catch(error=>message(error.message,true));
      }
      if(action==='next')advance();if(action==='auto')advance(true);
      if(action==='pause')pause();if(action==='cancel')cancel();if(action==='reset')renderer?.reset();if(action==='locate')locate();
      if(action==='zoom-in')renderer?.zoom(1.25);if(action==='zoom-out')renderer?.zoom(1/1.25);
      if(action==='reflow'&&!reflowButton.disabled&&renderer?.reflowRegions())message('已重新分区。');
      if(action==='all-types'){renderer?.setTypeFilter(fixed?.entity_type||null);refreshProjection();}
      if(action==='type-prev'&&typePage>0){typePage--;renderTypes();}if(action==='type-next'&&!control('type-next').disabled){typePage++;renderTypes();}
    });
    control('query').addEventListener('keydown',event=>{if(event.key==='Enter')locate();});
    control('edges').addEventListener('change',event=>{if(renderer){renderer.showEdges=event.target.checked;renderer.requestDraw();}});
    control('smart').addEventListener('change',event=>{
      renderer?.setSmartEdges(event.target.checked);showNavigation();
    });
    control('labels')?.addEventListener('change',event=>{if(renderer){renderer.showLabels=event.target.checked;renderer.requestDraw();}});
    const invalidate=()=>{
      emptyNotice.hidden=true;targetNotice.hidden=true;
      stop();if(renderer)renderer.setDataset(new window.FullGraph.GraphDataset());
      if(loader)loader.manifest=null;fixed=null;loadedProject=null;lastProgress=null;typePage=0;renderTypes(null,null);controls();message('项目或范围已改变，请重新开始加载图谱。');
      bindExplorer();
    };
    const projectControl=document.getElementById('project');
    if(projectControl){
      const priorChange=projectControl.onchange;
      projectControl.onchange=function(event){invalidate();const result=priorChange?.call(this,event);bindExplorer();return result;};
    }
    document.addEventListener('workspace:scope-changed',event=>{if(!event.detail?.page||event.detail.page==='search')invalidate();});
    document.addEventListener('version-context:changed',invalidate);
    window.addEventListener('beforeunload',()=>loader?.destroy(),{once:true});
    function hasRecord(record,context){
      const authority=value=>{const {entity_type,predicate,...body}=value||{};return JSON.stringify(Object.fromEntries(Object.entries(body).sort(([a],[b])=>a.localeCompare(b))));};
      if(!renderer||loadedProject!==context.projectId||authority(fixed)!==authority(context.scope))return false;
      const data=renderer.displayDataset,row=record.kind==='relation'?data.edges.find(edge=>edge.id===record.id):data.records[data.nodeIndex.get(record.id)];
      if(!row||(record.version_id&&row.version_id!==record.version_id)||(!record.version_id&&record.version!=null&&row.version!==record.version))return false;
      return true;
    }
    async function focusRecord(record,context,accepts=()=>true){
      if(!hasRecord(record,context))return false;
      targetNotice.hidden=true;
      switchMode('full');await window.GraphWorkspaceLayout?.settled();
      if(!accepts()||!hasRecord(record,context))return false;
      renderer.resize();return renderer.focusRecord(record);
    }
    function showUnloadedTarget(record,context){
      message('目标尚未载入当前概览；可继续加载，或展开该目标的局部邻域。');
      const button=document.createElement('button');button.type='button';button.dataset.fgTargetLocal='';button.textContent='展开局部邻域';
      button.onclick=async()=>{
        button.disabled=true;
        try{await window.openKnowledgeRecord({...record,projectId:context.projectId,scope:context.scope,view:'local'});}
        catch(error){if(error.name!=='AbortError')message(error.message,true);}
        finally{button.disabled=false;}
      };
      targetNotice.replaceChildren(button);targetNotice.hidden=false;
    }
    function showEmptyGuidance(){
      // Renderer construction replaces the host's canvas children once.
      // Reattach this page-owned notice after that initialization.
      if(emptyNotice.parentNode!==host)host.append(emptyNotice);
      const guidance=window.GraphOverview?.emptyGuidance(fixed||{})||{message:'当前范围没有正式实体或关系。',actions:[]};
      const card=document.createElement('div');card.className='full-graph-empty-card';
      const text=document.createElement('p');text.textContent=guidance.message;card.append(text);
      let candidateStatus;
      if(guidance.filtered===false){candidateStatus=document.createElement('p');candidateStatus.className='full-graph-empty-candidates';candidateStatus.textContent='候选状态尚未核验，可前往候选核对查看。候选不属于正式图谱。';card.append(candidateStatus);}
      const actions=document.createElement('div');actions.className='full-graph-controls full-graph-empty-actions';
      for(const action of guidance.actions){
        const button=document.createElement('button');button.type='button';button.dataset.graphEmptyAction=action.id;button.textContent=action.label;
        button.onclick=()=>{
          if(action.id==='adjust')document.getElementById('scope-toggle')?.click();
          if(action.id==='reset'){
            for(const id of ['type-scope','predicate-scope']){const input=document.getElementById(id);if(input)input.value='';}
            if(window.wb?.versionContext?.ontologyScope!=='all')window.wb?.clearVersionContext?.();
            document.getElementById('reset-scope')?.click();
          }
          if(action.id==='sources')window.KnowledgeTabs?.open('sources');
          if(action.id==='jobs'){window.RuntimeView?.show('jobs',{load:false});window.KnowledgeTabs?.open('runtime');}
          if(action.id==='candidates')window.KnowledgeTabs?.open('ontology-model');
        };
        actions.append(button);
      }
      card.append(actions);emptyNotice.replaceChildren(card);emptyNotice.hidden=false;
      if(candidateStatus&&typeof api==='function'){
        const epoch=run,selected=loadedProject,scopeKey=JSON.stringify(fixed);
        api('/api/projects/'+encodeURIComponent(selected)+'/ontology-discovery',undefined,'GET',{signal:loader?.abort?.signal}).then(value=>{
          if(epoch!==run||loadedProject!==selected||scopeKey!==JSON.stringify(fixed)||emptyNotice.hidden||mode!=='full'||document.getElementById('tab-search')?.classList.contains('hidden'))return;
          const count=value.unpublished_candidate_count;if(!Number.isInteger(count)||count<0)return;
          candidateStatus.textContent=count?'还有 '+count.toLocaleString()+' 条候选待审核或未通过校验；候选不属于正式图谱。':'当前没有未发布候选；候选通过核对并正式入图后才会显示。';
        }).catch(()=>{});
      }
    }
    function setOverviewState(kind,detail){
      if(kind==='empty')showEmptyGuidance();else emptyNotice.hidden=true;
      const visible=renderer?.displayDataset;
      const showCounts=detail.totalEntities!=null||detail.loadedEntities||detail.loadedRelations;
      message(detail.message+(showCounts?` · 已加载实体 ${loadedCount(detail.loadedEntities,detail.totalEntities)} · 关系 ${loadedCount(detail.loadedRelations,detail.totalRelations)}`:'')+
        (visible&&(renderer.typeFilter||renderer.predicateFilter)?` · 当前可见 ${visible.nodeCount} 实体 / ${visible.edgeCount} 关系`:''),kind==='error',false);
    }
    async function refresh({accepts=()=>true,firstBatchOnly=false}={}){
      const selectedProject=loadedProject||project();
      const nextScope={...(fixed||scope())};
      const next=await window.GraphOverview.open({projectId:selectedProject,scope:nextScope},{preserveView:true,firstBatchOnly,
        accepts:()=>accepts()&&mode==='full'});
      if(!next||next!==loader||selectedProject!==project())return false;
      renderer.requestDraw();
      return true;
    }
    window.FullGraphView={switchMode,load:start,restart:start,refresh,next:()=>advance(),resume:()=>advance(true),pause,cancel,stop,interrupt,hasRecord,focusRecord,showUnloadedTarget,setOverviewState,invalidate,
      get scope(){return fixed?JSON.parse(JSON.stringify(fixed)):null;},
      get filters(){return {entity_type:renderer?.typeFilter??fixed?.entity_type??null,predicate:renderer?.predicateFilter??fixed?.predicate??null};},
      get renderer(){return renderer;},get loader(){return loader;},get mode(){return mode;}};
    controls();renderTypes(null,null);
  }
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',install,{once:true});else install();
})();
