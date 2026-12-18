"""Real page, real SessionLoader, faithful PostgreSQL graph-session transport."""
import re
import threading
from contextlib import ExitStack
from http.server import ThreadingHTTPServer

import pytest

from test_workspace_redesign_ui import EDGE, Handler


@pytest.fixture
def overview_page(request):
    if not EDGE.exists():
        pytest.skip('system Edge is required')
    from playwright.sync_api import sync_playwright
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with ExitStack() as cleanup:
        cleanup.callback(server.server_close)
        cleanup.callback(server.shutdown)
        runtime = cleanup.enter_context(sync_playwright())
        browser = runtime.chromium.launch(headless=True, executable_path=str(EDGE), args=[
            '--disable-gpu', '--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'])
        cleanup.callback(browser.close)
        page = browser.new_page(viewport={'width': 1440, 'height': 900})
        errors, calls = [], []
        page.on('pageerror', lambda error: errors.append(str(error)))
        settings = getattr(request, 'param', {})
        node_types = settings.get('node_types', ['Thing'] * 4)
        nodes = [dict(id=f'n{i}', kind='entity', type=node_types[i], text=f'实体{i}', version=1, version_id=f'v{i}') for i in range(4)]
        edge = dict(id='edge-exact', kind='relation', type='knows', text='认识', subject_id='n0', object_id='n1', version=2, version_id='edge-v2')
        state = dict(nodes=nodes, edges=[edge], entity_count=4, relation_count=1, fail_page=False, manifests=0,
                     detail_records={}, record_details={}, hold_page=settings.get('hold_initial_page', False), held_pages=[])

        def compact(row):
            item = {key: row.get(key) for key in ['id', 'version', 'version_id', 'kind', 'type', 'subject_id', 'object_id']}
            item['text'] = str(row.get('text') or '')[:160]
            return item

        def respond(route):
            path = route.request.url.split('/api/', 1)[1].split('?', 1)[0]
            body = route.request.post_data_json if route.request.method == 'POST' else {}
            calls.append((path, body))
            value = {}
            if path == 'auth/policy':
                value = {'auth_enabled': False}
            elif path == 'ingest/capabilities':
                value = dict(concurrency_choices=['auto', 1, 2], max_file_bytes=10000000,
                             max_batch_bytes=20000000, max_batch_items=20, supported_extensions=['.txt', '.md', '.pdf', '.docx', '.zip'])
            elif path == 'projects':
                value = {'projects': [dict(id=p, name=p, counts={'documents': 0, 'entities': 4, 'relations': 1, 'chunks': 0}, metadata={'ontology_mode': 'discovery'}) for p in ['p', 'b']]}
            elif path.endswith('/graph-sessions'):
                state['manifests'] += 1
                project = path.split('/')[1]
                value = dict(id=f'session-{project}-{state["manifests"]}', entity_count=state['entity_count'], relation_count=state['relation_count'], watermark=1, layout_version='stable-id-v1')
            elif '/graph-sessions/' in path and path.endswith('/page'):
                if state['hold_page']:
                    state['held_pages'].append(route)
                    return
                if state['fail_page']:
                    route.fulfill(status=503, json={'detail': 'PostgreSQL graph page unavailable'})
                    return
                kind, offset, limit = body['kind'], int(body.get('cursor') or 0), body['limit']
                rows = state['edges'] if kind == 'connected' else state['nodes']
                records = [compact(row) for row in rows[offset:offset + limit]]
                endpoint_ids = {row.get(key) for row in records for key in ['subject_id', 'object_id']}
                value = dict(session_id=path.split('/')[-2], kind=kind, records=records,
                             entities=[compact(row) for row in state['nodes'] if row['id'] in endpoint_ids],
                             next_cursor=str(offset + limit) if offset + limit < len(rows) else None,
                             watermark=1, layout_version='stable-id-v1')
            elif path.endswith('/records/page'):
                ids = body.get('record_ids', [])
                records = [row for row in state['nodes'] + state['edges'] if row['id'] in ids] if ids else [row for row in state['nodes'] + state['edges'] if row['kind'] in body.get('kinds', ['entity', 'relation'])]
                records = [{**row, **state['record_details'].get(row['id'], {})} for row in records]
                value = dict(records=records, total=len(records), next_cursor=None)
            elif path.endswith('/graph-neighborhood'):
                seeds = set(body.get('seeds', []))
                records = [row for row in state['nodes'] if row['id'] in seeds]
                if body.get('hops', 0):
                    edges = [row for row in state['edges'] if row['subject_id'] in seeds or row['object_id'] in seeds]
                    endpoints = {row[key] for row in edges for key in ['subject_id', 'object_id']}
                    records = [row for row in state['nodes'] if row['id'] in seeds | endpoints] + edges
                records = [{**row, **state['detail_records'].get(row['id'], {})} for row in records]
                value = dict(records=records, truncated=False)
            elif path.endswith('/ontology'):
                route.fulfill(status=404, json={'detail': '尚未发布本体'})
                return
            elif path.endswith('/ontologies'):
                value = {'versions': []}
            elif path.endswith('/metadata/facets'):
                value = {'fields': [], 'records': 4}
            elif path.endswith('/ontology-discovery'):
                value = {'unpublished_candidate_count': 7}
            elif path.endswith('/applicability-values'):
                value = dict(platforms=['台账平台', '来源平台', '未命中平台'], businesses=[], audiences=[])
            elif path.endswith('/timeline'):
                value = dict(events=[], truncated=False)
            elif path.endswith('/evidence'):
                value = dict(documents=[], message='没有来源')
            elif path.endswith('/index/status'):
                value = dict(ready=False, status='not_built')
            for suffix, key in [('sources', 'documents'), ('jobs', 'jobs'), ('snapshots', 'snapshots'), ('ingest-batches', 'batches'), ('ontology-drafts', 'drafts')]:
                if path.endswith('/' + suffix):
                    value = {key: []}
            route.fulfill(json=value)

        page.route('**/api/**', respond)
        page.goto(f'http://127.0.0.1:{server.server_port}/', wait_until='domcontentloaded', timeout=60000)
        page.wait_for_function("() => typeof current === 'string' && current === 'p'")
        yield page, errors, calls, state


def _loaded(page):
    page.wait_for_function("() => FullGraphView.loader?.state === 'complete'")


def _restart(page):
    page.evaluate('() => FullGraphView.restart()')


def test_import_project_switch_reloads_the_visible_source_list(overview_page):
    page, errors, _, _ = overview_page
    _loaded(page)
    def sources(route):
        project = route.request.url.split('/api/projects/', 1)[1].split('/', 1)[0]
        route.fulfill(json={
            'documents': [{'id': f'{project}-doc', 'kind': 'document', 'text': '', 'text_length': 0,
                           'metadata': {'title': f'{project} fixture', 'source_file': f'{project}.txt'}}],
            'total': 1,
        })

    page.route(re.compile(r'/api/projects/[^/]+/sources(?:\?|$)'), sources)
    page.evaluate("() => KnowledgeTabs.open('sources')")
    page.locator('.source-item b').filter(has_text='p fixture').wait_for()
    page.route('**/api/jobs', lambda route: route.fulfill(json={'jobs': [
        {'id': 'import-complete', 'kind': 'import', 'status': 'completed',
         'result': {'project': {'id': 'b', 'name': 'b'}}},
    ]}))
    page.evaluate("() => wb.jobs.set('import-complete', {})")
    page.wait_for_function("() => current === 'b'")
    page.locator('.source-item b').filter(has_text='b fixture').wait_for(timeout=8000)
    assert not page.locator('.source-item b').filter(has_text='p fixture').count()
    assert errors == []


def test_reopening_scope_reuses_catalogue_reads_until_range_changes(overview_page):
    page, errors, calls, _ = overview_page
    _loaded(page)
    more_fields = page.locator('#scope-extra')

    def open_scope_fields():
        page.click('#scope-toggle')
        if more_fields.get_attribute('open') is None:
            page.locator('#scope-extra > summary').click()

    for _ in range(2):
        open_scope_fields()
        page.wait_for_function("() => document.querySelector('#query-platforms input') && !document.querySelector('#query-platforms small')")
        page.wait_for_function("() => document.querySelector('#metadata-facet-summary').textContent.includes('条记录')")
        page.click('#scope-close')
    assert sum(path.endswith('/applicability-values') for path, _ in calls) == 1
    assert sum(path.endswith('/metadata/facets') for path, _ in calls) == 1

    page.click('#scope-toggle')
    page.click('#query-platforms > summary')
    page.get_by_role('checkbox', name='台账平台', exact=True).check()
    page.click('#apply-scope')
    _loaded(page)
    with page.expect_response('**/metadata/facets'):
        open_scope_fields()
    assert sum(path.endswith('/applicability-values') for path, _ in calls) == 1
    assert sum(path.endswith('/metadata/facets') for path, _ in calls) == 2
    assert errors == []


def test_reload_restores_applied_scope_chips_and_graph_request(overview_page):
    page, errors, calls, _ = overview_page
    _loaded(page)
    page.click('#scope-toggle')
    page.click('#query-platforms > summary')
    page.get_by_role('checkbox', name='台账平台', exact=True).check()
    page.click('#apply-scope')
    _loaded(page)

    before = len(calls)
    page.reload(wait_until='domcontentloaded')
    _loaded(page)
    graph_requests = [body for path, body in calls[before:] if path.endswith('/graph-sessions')]
    assert graph_requests[-1]['applicability']['platforms'] == {'mode': 'specific', 'values': ['台账平台']}
    assert page.locator('#applied-scope-chips').inner_text() == '平台：台账平台 ×'

    before = len(calls)
    page.locator('#applied-scope-chips button').click()
    _loaded(page)
    graph_requests = [body for path, body in calls[before:] if path.endswith('/graph-sessions')]
    assert not (graph_requests[-1].get('applicability') or {}).get('platforms', {}).get('values')
    assert page.locator('#applied-scope-chips').inner_text() == ''
    assert errors == []


def test_apply_scope_starts_graph_while_entity_choices_are_pending(overview_page):
    page, errors, calls, _ = overview_page
    _loaded(page)
    page.click('[data-fg-mode="local"]')
    page.click('#graph-settings')
    page.locator('#graph-settings-drawer .workspace-drawer-close').click()
    page.click('#scope-toggle')
    page.click('#query-platforms > summary')
    page.get_by_role('checkbox', name='台账平台', exact=True).check()

    pending = []
    page.route('**/records/page', lambda route: pending.append(route))
    before = len(calls)
    page.evaluate('''() => {
      document.getElementById('graph-settings-drawer').showModal();
      WorkspaceContext.apply();
    }''')
    page.wait_for_function("() => FullGraphView.loader?.state === 'complete'", timeout=4000)
    graph_requests = [body for path, body in calls[before:] if path.endswith('/graph-sessions')]
    assert len(graph_requests) == 1
    assert graph_requests[0]['applicability']['platforms']['values'] == ['台账平台']
    assert pending, 'the candidate list must still be waiting while the graph finishes'
    pending[0].fulfill(json={'records': [], 'total': 0, 'next_cursor': None})
    assert errors == []


def test_default_entry_reads_real_bounded_overview_without_an_index(overview_page):
    page, errors, calls, _ = overview_page
    _loaded(page)
    assert page.evaluate('() => FullGraphView.mode') == 'full'
    assert page.evaluate('() => [FullGraphView.renderer.dataset.nodeCount, FullGraphView.renderer.dataset.edgeCount]') == [4, 1]
    pages = [body for path, body in calls if '/graph-sessions/' in path and path.endswith('/page')]
    assert 1 <= len(pages) <= 3
    assert all(body['limit'] == 200 for body in pages)
    assert not any('vector' in path or 'milvus' in path for path, _ in calls)
    assert '4' in page.locator('.full-graph-progress').inner_text()
    assert errors == []


def test_reentry_preserves_camera_and_loaded_dataset(overview_page):
    page, errors, calls, _ = overview_page
    _loaded(page)
    before = len([1 for path, _ in calls if path.endswith('/graph-sessions')])
    page.evaluate("() => {FullGraphView.renderer.camera.x=123;KnowledgeTabs.open('records');KnowledgeTabs.open('search');}")
    page.evaluate('() => GraphWorkspaceLayout.settled()')
    assert len([1 for path, _ in calls if path.endswith('/graph-sessions')]) == before
    assert page.evaluate('() => FullGraphView.renderer.camera.x') == 123
    assert errors == []


def test_explicit_loaded_relation_focuses_exact_edge_and_both_endpoints_without_reload(overview_page):
    page, errors, calls, _ = overview_page
    _loaded(page)
    before = len([1 for path, _ in calls if path.endswith('/graph-sessions')])
    page.evaluate("() => openKnowledgeRecord({id:'edge-exact',kind:'relation'})")
    page.evaluate('() => GraphWorkspaceLayout.settled()')
    assert page.evaluate('''() => {const r=FullGraphView.renderer,d=r.displayDataset;return {
      edge:d.edges[r.selectedEdge]?.id,endpoints:['n0','n1'].map(id=>d.nodeIndex.has(id))};}''') == {'edge': 'edge-exact', 'endpoints': [True, True]}
    assert len([1 for path, _ in calls if path.endswith('/graph-sessions')]) == before
    assert page.locator('#graph-detail').inner_text().find('认识') >= 0
    assert errors == []


def test_unloaded_record_navigation_draws_qualified_scope_and_focuses_it(overview_page):
    page, errors, calls, state = overview_page
    _loaded(page)
    state['nodes'].append(dict(id='unloaded', kind='entity', type='Thing', text='未加载实体', version=3, version_id='unloaded-v3'))
    frozen = dict(known_at='2025-06-01T00:00:00Z', ontology_scope='ids', ontology_ids=['historical'],
                  applicability={'platforms': {'mode': 'specific', 'values': ['限定平台']}})
    page.evaluate('(scope) => openKnowledgeRecord({id:"unloaded",kind:"entity",scope})', frozen)
    page.evaluate('() => GraphWorkspaceLayout.settled()')
    assert page.evaluate("() => wb.nodes.has('unloaded') || FullGraphView.renderer.displayDataset.nodeIndex.has('unloaded')")
    exact = [body for path, body in calls if path.endswith('/records/page') and body.get('record_ids') == ['unloaded']]
    canvas = [body for path, body in calls if path.endswith('/graph-neighborhood') and 'unloaded' in body.get('seeds', [])]
    assert len(exact) == 1
    assert canvas
    assert all(body.get('known_at') == frozen['known_at'] and body.get('ontology_ids') == ['historical'] for body in exact + canvas)
    assert all(body.get('applicability') == frozen['applicability'] for body in exact + canvas)
    assert page.locator('#graph-detail [data-action="edit"]').is_disabled()
    assert page.locator('#graph-detail .evidence-danger button').is_disabled()
    evidence = [body for path, body in calls if path.endswith('/records/unloaded/evidence')]
    assert evidence and evidence[-1]['known_at'] == frozen['known_at']
    assert evidence[-1]['ontology_ids'] == ['historical']
    assert evidence[-1]['applicability'] == frozen['applicability']
    page.evaluate("() => expandGraphBranch('unloaded', 1)")
    continuation = [body for path, body in calls if path.endswith('/graph-neighborhood') and body.get('hops') == 1 and 'unloaded' in body.get('seeds', [])]
    assert continuation and continuation[-1]['known_at'] == frozen['known_at']
    assert continuation[-1]['ontology_ids'] == ['historical']
    assert errors == []


def test_large_graph_stops_after_first_page_and_manual_cancel_survives_reentry(overview_page):
    page, errors, calls, state = overview_page
    _loaded(page)
    large_nodes = [dict(id=f'n{i}', kind='entity', type='Thing', text=f'实体{i}', version=1, version_id=f'v{i}') for i in range(1000)]
    large_edges = [dict(id=f'large-edge-{i}', kind='relation', type='knows', subject_id=f'n{i}', object_id=f'n{i + 1}', version=1, version_id=f'large-edge-v{i}') for i in range(800)]
    state.update(nodes=large_nodes, edges=large_edges, entity_count=1000, relation_count=800)
    before = len(calls)
    _restart(page)
    page.wait_for_function("() => FullGraphView.loader?.state === 'paused'")
    pages = [body for path, body in calls[before:] if '/graph-sessions/' in path and path.endswith('/page')]
    assert len(pages) == 1 and pages[0]['limit'] == 200
    page.evaluate("() => {FullGraphView.cancel();KnowledgeTabs.open('records');KnowledgeTabs.open('search');}")
    page.evaluate('() => GraphWorkspaceLayout.settled()')
    assert page.evaluate('() => FullGraphView.loader.state') == 'cancelled'
    assert '不完整' in page.locator('.full-graph-progress').inner_text()
    assert errors == []


def test_full_graph_theme_stays_light_across_batches_and_dark_after_manual_switch(overview_page):
    page, errors, calls, state = overview_page
    _loaded(page)
    host = page.locator('.full-graph-host')
    state.update(
        nodes=[dict(id=f'n{i}', kind='entity', type='Thing', text=f'实体{i}', version=1) for i in range(1000)],
        edges=[dict(id=f'edge-{i}', kind='relation', type='knows', subject_id=f'n{i}',
                    object_id=f'n{i + 1}', version=1) for i in range(900)],
        entity_count=1000, relation_count=900,
    )
    page.evaluate("""() => {
        const host = document.querySelector('.full-graph-host');
        window.previousCanvasThemes = [];
        new MutationObserver(records => {
            previousCanvasThemes.push(...records.map(record => record.oldValue));
        }).observe(host, {attributes: true, attributeFilter: ['data-canvas-tone'], attributeOldValue: true});
    }""")
    _restart(page)
    page.wait_for_function("() => FullGraphView.loader?.state === 'paused'")
    assert host.evaluate('(element) => getComputedStyle(element).backgroundColor') == 'rgb(255, 255, 255)'
    assert page.evaluate('() => FullGraphView.loader.dataset.nodeCount') < 800
    page.locator('[data-fg="next"]').click()
    page.wait_for_function("() => FullGraphView.loader.state === 'paused' && FullGraphView.loader.dataset.edgeCount === 400")
    assert host.get_attribute('data-canvas-tone') == 'light'
    page.locator('[data-fg="auto"]').click()
    _loaded(page)
    assert page.evaluate('() => FullGraphView.loader.dataset.nodeCount') == 1000
    assert host.get_attribute('data-canvas-tone') == 'light'
    assert page.evaluate('() => previousCanvasThemes') == []

    before = len(calls)
    page.locator('.full-graph-options > summary').click()
    page.get_by_label('画布主题').select_option('dark')
    assert host.get_attribute('data-canvas-tone') == 'dark'
    assert not any('/graph-sessions' in path for path, _ in calls[before:])
    page.locator('#full-graph-settings-drawer').get_by_role('button', name='关闭').click()
    _restart(page)
    page.wait_for_function("() => FullGraphView.loader.state === 'paused'")
    assert host.get_attribute('data-canvas-tone') == 'dark'
    assert errors == []


@pytest.mark.parametrize('overview_page', [{'node_types': ['TypeA', 'TypeB', 'TypeA', 'TypeB']}], indirect=True)
def test_full_graph_layout_controls_and_type_location_use_the_loaded_canvas(overview_page):
    page, errors, calls, _ = overview_page
    _loaded(page)
    page.evaluate("""() => {
        window.loadedGraphForLayoutTest = FullGraphView.renderer.dataset;
    }""")
    before = len(calls)

    page.locator('.full-graph-options > summary').click()
    drawer = page.locator('#full-graph-settings-drawer')
    layout = drawer.get_by_label('画布布局')
    reflow = drawer.get_by_role('button', name='重新分区')
    assert layout.input_value() == 'regions'
    assert reflow.is_enabled()
    layout.select_option('original')
    assert page.evaluate("() => FullGraphView.renderer.layoutMode === 'original'")
    assert reflow.is_disabled()
    layout.select_option('regions')
    reflow.click()
    drawer.get_by_role('button', name='关闭').click()

    page.evaluate("""() => {
        const r = FullGraphView.renderer;
        r.selected = r.dataset.nodeIndex.get('n0');
        r.setExplorationFocus({nodeIds:new Set(['n0'])});
    }""")
    page.get_by_role('searchbox', name='在已加载图中定位实体、关系或类型分区').fill('TypeB')
    page.get_by_role('button', name='定位', exact=True).click()
    assert '已定位类型分区' in page.locator('.full-graph-progress').inner_text()
    assert page.evaluate("""() => {
        const renderer = FullGraphView.renderer;
        const area = renderer.activeRegions.areaForType('TypeB');
        return FullGraphView.mode === 'full' && renderer.dataset === loadedGraphForLayoutTest
            && area.x === renderer.camera.x && area.y === renderer.camera.y
            && renderer.selected === -1 && !renderer.explorationFocus && renderer.canvas.style.opacity !== '0.18';
    }""")
    assert not any('/graph-sessions' in path or path.endswith('/records/page') for path, _ in calls[before:])
    assert errors == []


def test_full_graph_all_types_button_fits_large_counts(overview_page):
    page, errors, _, _ = overview_page
    _loaded(page)
    button = page.locator('[data-fg-types-all]')
    for width, count in [(1920, 32032), (1024, 1234567), (390, 1234567)]:
        page.set_viewport_size(dict(width=width, height=900))
        if width == 1024 and not page.locator('#graph-workspace-panel').is_visible():
            page.locator('#graph-results-toggle').click()
        if width == 390 and page.locator('#graph-workspace-panel').is_visible():
            page.locator('#graph-results-toggle').click()
        page.evaluate('() => GraphWorkspaceLayout.settled()')
        layout = button.evaluate("""(button, count) => {
            button.textContent = '全部类型 · ' + count.toLocaleString();
            const label = new Range();
            label.selectNodeContents(button);
            const text = label.getBoundingClientRect();
            const box = button.getBoundingClientRect();
            const filter = button.nextElementSibling;
            const toggle = filter.getBoundingClientRect();
            label.selectNodeContents(filter);
            const filterText = label.getBoundingClientRect();
            const strip = button.closest('.full-graph-types').getBoundingClientRect();
            return {space: box.right - text.right, gap: toggle.left - box.right,
                    filterRoom: strip.right - toggle.right, filterSpace: toggle.right - filterText.right,
                    pageFits: document.documentElement.scrollWidth <= innerWidth};
        }""", count)
        assert layout['space'] >= 4, (width, count, layout)
        assert layout['gap'] >= 4 and layout['filterRoom'] >= -1, (width, count, layout)
        assert layout['filterSpace'] >= 16, (width, count, layout)
        assert layout['pageFits'], (width, layout)
    assert errors == []


def test_type_directory_finds_late_types_without_filtering_cross_type_links(overview_page):
    page, errors, _, state = overview_page
    _loaded(page)
    state.update(
        nodes=[dict(id=f'n{i}', kind='entity', type=f'类别{i:03}', text=f'实体{i}', version=1)
               for i in range(401)],
        edges=[dict(id=f'edge-{i}', kind='relation', type='knows', subject_id=f'n{i}',
                    object_id=f'n{i + 1}', version=1) for i in range(400)],
        entity_count=401, relation_count=400,
    )
    _restart(page)
    page.wait_for_function("() => FullGraphView.loader?.state === 'paused'")
    page.locator('[data-fg="auto"]').click()
    _loaded(page)
    page.wait_for_function("() => FullGraphView.renderer.labelTargets?.length === 9")
    overview = page.locator('.fg-gl')
    main, more = page.evaluate("""() => {
        const targets=FullGraphView.renderer.labelTargets;
        return [targets[0],targets.find(t=>t.area.type===null)].map(t=>({x:(t.left+t.right)/2,y:(t.top+t.bottom)/2}));
    }""")
    overview.hover(position=main)
    page.wait_for_function("() => FullGraphView.renderer.hoverType !== undefined")
    overview.click(position=more)
    dialog = page.get_by_role('dialog', name='类型目录')
    dialog.wait_for()
    items = dialog.locator('.fg-directory-items button')
    assert items.count() == 12
    dialog.get_by_text('下一页').click()
    assert dialog.locator('footer span').inner_text().startswith('2 /')
    dialog.get_by_role('searchbox').fill('类别400')
    assert items.count() == 1
    items.first.click()
    dialog.wait_for(state='hidden')
    assert page.evaluate("""() => {
        const r=FullGraphView.renderer, area=r.activeRegions.areaForType('类别400');
        return r.typeFilter===null && r.displayDataset.edgeCount===400 && !r.groupOverview &&
          r.camera.x===area.x && r.camera.y===area.y;
    }""")
    page.locator('[data-fg="reset"]').click()
    page.get_by_role('button', name='类型目录', exact=True).click()
    assert dialog.locator('.fg-directory-options span').inner_text() == '401 类'
    page.keyboard.press('Escape')
    dialog.wait_for(state='hidden')
    assert errors == []


def test_full_graph_regions_stay_in_place_while_dense_batches_continue(overview_page):
    page, errors, _, state = overview_page
    _loaded(page)
    state.update(
        nodes=[dict(id=f'n{i}', kind='entity', type=('A' if i % 2 else 'B') if i <= 200 else 'Late',
                    text=f'实体{i}', version=1) for i in range(5100)],
        edges=[dict(id=f'edge-{i}', kind='relation', type='knows', subject_id=f'n{i}',
                    object_id=f'n{i + 1}', version=1) for i in range(600)],
        entity_count=5100, relation_count=600,
    )
    _restart(page)
    page.wait_for_function("() => FullGraphView.loader?.state === 'paused'")
    first = page.evaluate("""() => {
        const r = FullGraphView.renderer;
        return {areas:r.activeRegions.areas().map(a => a.type), position:[...r.renderPositions.slice(0, 8)],
                layout:r.stats().layout, canvas:r.canvas === document.querySelector('.fg-gl')};
    }""")
    assert first['areas'] == ['B', 'A']
    assert first['layout'] == 'type-regions-v1' and first['canvas']
    page.locator('[data-fg="auto"]').click()
    _loaded(page)
    page.wait_for_function("() => FullGraphView.renderer.drawnNodes === 5100")
    grown = page.evaluate("""() => {
        const r = FullGraphView.renderer;
        return {areas:r.activeRegions.areas().map(a => a.type), position:[...r.renderPositions.slice(0, 8)],
                pocket:r.activeRegions.areas().at(-1).typeCount, edges:r.stats().drawn_relations};
    }""")
    assert grown == dict(areas=['B', 'A', None], position=first['position'], pocket=1, edges=600)
    assert page.evaluate("""() => {
        const r = FullGraphView.renderer, record = r.dataset.records[200];
        r.focusRecord(record);
        return r.selected >= 0;
    }""")
    page.wait_for_function("() => FullGraphView.renderer.regionSelection?.records.length === 2")
    assert page.evaluate("""() => {
        const r = FullGraphView.renderer, dataset = r.dataset;
        return r.reflowRegions() && r.dataset === dataset && r.activeRegions.areas()[0].type === 'Late';
    }""")
    assert errors == []


def test_auto_continue_renews_a_stale_session_once_and_keeps_the_camera(overview_page):
    page, errors, _, state = overview_page
    _loaded(page)
    state.update(nodes=[dict(id=f'n{i}', kind='entity', type='Thing', text=f'实体{i}',
                            version=1, version_id=f'v{i}') for i in range(401)],
                 edges=[], entity_count=401, relation_count=0)
    _restart(page)
    page.wait_for_function("() => FullGraphView.loader.state === 'paused'")
    previous = page.evaluate("""() => {
        window.cameraBeforeRenewal = FullGraphView.renderer.camera;
        return FullGraphView.loader.manifest.id;
    }""")
    before = state['manifests']
    # The live service may still return the legacy 409 without a reason field.
    page.route('**/graph-sessions/*/page', lambda route: route.fulfill(status=409, json={
        'code': 'graph_session_invalid',
        'detail': '项目知识或来源已发生变化，请重新加载全量图以重新核对资格',
    }), times=1)
    page.locator('[data-fg="auto"]').click()
    page.wait_for_function("""() => document.querySelector('.full-graph-progress')
        .textContent.includes('已刷新首批图谱')""")
    assert state['manifests'] == before + 1
    assert page.evaluate('() => FullGraphView.loader.manifest.id') != previous
    assert page.evaluate('() => FullGraphView.renderer.camera === window.cameraBeforeRenewal')
    assert page.evaluate('() => FullGraphView.loader.dataset.nodeCount') == 200
    assert page.evaluate("() => FullGraphView.loader.state === 'paused' && !FullGraphView.loader.automatic")
    assert errors == []


def test_page_failure_is_not_empty_knowledge_and_can_retry(overview_page):
    page, errors, _, state = overview_page
    _loaded(page)
    state['fail_page'] = True
    _restart(page)
    assert page.evaluate('() => FullGraphView.loader.state') == 'error'
    text = page.locator('.full-graph-progress').inner_text()
    assert '不完整' in text and 'PostgreSQL' in text
    assert '没有实体' not in text
    state['fail_page'] = False
    _restart(page)
    _loaded(page)
    assert errors == []


def test_ledger_relation_navigation_keeps_exact_edge_and_ledger_scope(overview_page):
    page, errors, calls, _ = overview_page
    _loaded(page)
    page.evaluate("() => KnowledgeTabs.open('records')")
    page.click('[data-ledger-view="relation"]')
    page.wait_for_selector('#records tr[data-record-id="edge-exact"]')
    page.click('#scope-toggle')
    page.click('#query-platforms > summary')
    page.get_by_role('checkbox', name='台账平台', exact=True).check()
    page.click('#apply-scope')
    page.wait_for_selector('#records tr[data-record-id="edge-exact"]')
    before = len(calls)
    page.click('#records tr[data-record-id="edge-exact"] [data-locate-graph]')
    page.wait_for_function("() => document.querySelector('#graph-detail').dataset.recordId === 'edge-exact'")
    page.evaluate('() => GraphWorkspaceLayout.settled()')
    assert page.evaluate("() => wb.nodes.has('n0') && wb.nodes.has('n1') && wb.chart.getModel().getSeriesByIndex(0).option.links.some(edge=>edge.id==='edge-exact')")
    exact = [body for path, body in calls[before:] if path.endswith('/records/page') and body.get('record_ids') == ['edge-exact']]
    assert len(exact) == 1
    assert exact[0]['applicability']['platforms']['values'] == ['台账平台']
    neighborhood = [body for path, body in calls[before:] if path.endswith('/graph-neighborhood')]
    assert neighborhood and set(neighborhood[-1]['seeds']) == {'n0', 'n1'}
    assert neighborhood[-1]['applicability']['platforms']['values'] == ['台账平台']
    assert errors == []


def test_canvas_click_inspects_without_record_navigation_or_graph_rebuild(overview_page):
    page, errors, calls, _ = overview_page
    _loaded(page)
    before = len(calls)
    point = page.evaluate('''() => {const r=FullGraphView.renderer,d=r.displayDataset,i=d.nodeIndex.get('n0'),p=r.renderPositions||d.positions;return r.camera.worldToScreen(p[i*2],p[i*2+1],r.width,r.height);}''')
    canvas = page.locator('.full-graph-host canvas').first.bounding_box()
    page.mouse.click(canvas['x'] + point[0], canvas['y'] + point[1])
    page.wait_for_function("() => document.querySelector('#graph-detail').dataset.recordId === 'n0'")
    assert not any('/graph-sessions' in path for path, _ in calls[before:])
    assert page.evaluate('() => FullGraphView.mode') == 'full'
    assert errors == []


def test_local_frozen_navigation_replaces_prior_complete_overview_status(overview_page):
    page, errors, _, state = overview_page
    _loaded(page)
    assert '完整加载' in page.locator('#graph-workspace-state').inner_text()
    state['nodes'].append(dict(id='local-status', kind='entity', type='Thing', text='局部历史实体', version=1, version_id='local-status-v1'))
    page.evaluate("() => openKnowledgeRecord({id:'local-status',kind:'entity',scope:{known_at:'2025-01-01T00:00:00Z'}})")
    text = page.locator('#graph-workspace-state').inner_text()
    assert '局部' in text and '2025' in text
    assert '完整加载' not in text
    assert errors == []


def test_compact_full_canvas_node_inspection_enriches_details_without_moving_camera(overview_page):
    page, errors, calls, state = overview_page
    _loaded(page)
    state['detail_records']['n0'] = dict(class_label='详细条款', class_ontology_id='bound-release',
        class_parents=[dict(id='Rule', label='上位规则')], class_ancestors=[dict(id='Rule', label='上位规则')])
    value = dict(record_id='n0-code', version=1, version_id='n0-code-v1', value='QA-42',
                 value_preview='QA-42', datatype='string', accepted_support_count=1)
    attributes = dict(entity=state['nodes'][0], groups=[dict(predicate='code', label='法律编号',
        total_values=1, values=[value])], property_count=1, value_count=1, next_cursor=None, watermark=1)
    page.route('**/entities/n0/attributes', lambda route: route.fulfill(json=attributes))
    point = page.evaluate('''() => {const r=FullGraphView.renderer,d=r.displayDataset,i=d.nodeIndex.get('n0'),p=r.renderPositions||d.positions;
      window.__inspectionBefore={dataset:r.dataset,camera:[r.camera.x,r.camera.y,r.camera.scale]};
      return r.camera.worldToScreen(p[i*2],p[i*2+1],r.width,r.height);}''')
    before = len(calls)
    canvas = page.locator('.full-graph-host canvas').first.bounding_box()
    page.mouse.click(canvas['x'] + point[0], canvas['y'] + point[1])
    page.wait_for_function("() => document.querySelector('#graph-detail').textContent.includes('QA-42')")
    assert '上位规则' in page.locator('#graph-detail').inner_text()
    assert page.evaluate('''() => {const r=FullGraphView.renderer;return r.dataset===__inspectionBefore.dataset&&JSON.stringify([r.camera.x,r.camera.y,r.camera.scale])===JSON.stringify(__inspectionBefore.camera);}''')
    reads = [body for path, body in calls[before:] if path.endswith('/graph-neighborhood')]
    assert len(reads) == 1 and reads[0]['hops'] == 0 and reads[0]['max_nodes'] == 1
    assert not any('/graph-sessions' in path for path, _ in calls[before:])
    assert errors == []


def test_dropdown_selection_inspects_without_replacing_the_existing_local_canvas(overview_page):
    page, errors, calls, state = overview_page
    _loaded(page)
    page.evaluate("() => drawGraph('n0',0)")
    state['record_details']['n3'] = {'metadata': {'complete_marker': '完整下拉详情'}}
    page.click('#graph-settings')
    page.wait_for_selector('#graph-entity-choice option[value="n3"]', state='attached')
    summary = page.locator('#graph-summary').inner_text()
    ids = page.evaluate('() => [...wb.nodes.keys()]')
    page.evaluate('''() => {const s=wb.chart.getModel().getSeriesByIndex(0);window.__dropdownBefore={data:s.option.data,zoom:s.option.zoom,center:s.option.center};}''')
    before = len(calls)
    page.select_option('#graph-entity-choice', 'n3')
    page.wait_for_function("() => document.querySelector('#graph-detail').textContent.includes('完整下拉详情')")
    assert page.evaluate('() => [...wb.nodes.keys()]') == ids
    assert page.locator('#graph-summary').inner_text() == summary
    assert page.evaluate('() => FullGraphView.mode') == 'local'
    assert page.locator('#graph-canvas').is_visible()
    assert page.evaluate('''() => {const s=wb.chart.getModel().getSeriesByIndex(0);return s.option.data===__dropdownBefore.data&&s.option.zoom===__dropdownBefore.zoom&&JSON.stringify(s.option.center)===JSON.stringify(__dropdownBefore.center);}''')
    assert not any(path.endswith('/graph-neighborhood') or '/graph-sessions' in path for path, _ in calls[before:])
    assert page.locator('#graph-node').input_value() == 'n3'
    assert errors == []


def test_local_relation_reopen_focuses_without_another_neighborhood_read(overview_page):
    page, errors, calls, _ = overview_page
    _loaded(page)
    fixed = dict(known_at='2025-01-01T00:00:00Z', ontology_scope='ids', ontology_ids=['historical'])
    page.evaluate('(scope) => openKnowledgeRecord({id:"edge-exact",kind:"relation",scope})', fixed)
    before = len(calls)
    page.evaluate('(scope) => openKnowledgeRecord({id:"edge-exact",kind:"relation",scope})', fixed)
    assert not any(path.endswith('/graph-neighborhood') for path, _ in calls[before:])
    assert page.evaluate("() => wb.chart.getModel().getSeriesByIndex(0).option.links.some(edge=>edge.id==='edge-exact')")
    assert errors == []


def test_source_canonical_navigation_keeps_originating_scope_and_frozen_evidence(overview_page):
    page, errors, calls, _ = overview_page
    _loaded(page)
    document = dict(id='source-document', kind='document', version=1, text='历史来源正文',
                    metadata={'title': '历史来源', 'status': 'completed'}, derived_count=1)
    page.route('**/sources?*', lambda route: route.fulfill(json={'documents': [document]}))
    page.route('**/records/source-document*', lambda route: route.fulfill(json=document))
    page.route('**/assertions?document_id=source-document*', lambda route: route.fulfill(json={'assertions': [
        dict(id='source-assertion', kind='relation', status='accepted', canonical_record_id='edge-exact', payload={'text': '来源关系'}, quote='历史来源正文')]}))
    page.evaluate("() => KnowledgeTabs.open('sources')")
    page.click('#scope-toggle')
    page.click('#query-platforms > summary')
    page.get_by_role('checkbox', name='来源平台', exact=True).check()
    page.click('#apply-scope')
    page.evaluate('''() => {
      const value={...WorkspaceContext.read(current,'sources'),known_at:'2025-01-01T00:00:00Z'};
      WorkspaceContext.store.edit(current,'sources',value);WorkspaceContext.store.apply(current,'sources');WorkspaceContext.restore();
      document.dispatchEvent(new CustomEvent('workspace:scope-changed',{detail:{projectId:current,page:'sources',scope:value}}));
    }''')
    page.locator('#source-list .source-item').first.click()
    page.get_by_role('button', name='抽取结果', exact=True).click()
    before = len(calls)
    page.get_by_role('button', name='查看正式知识', exact=True).click()
    page.wait_for_function("() => document.querySelector('#graph-detail').dataset.recordId === 'edge-exact'")
    page.evaluate('() => GraphWorkspaceLayout.settled()')
    reads = [body for path, body in calls[before:] if
             (path.endswith('/records/page') and body.get('record_ids') == ['edge-exact'])
             or path.endswith('/graph-neighborhood') or path.endswith('/records/edge-exact/evidence')]
    assert len(reads) >= 3
    assert all(body.get('known_at') == '2025-01-01T00:00:00Z' for body in reads)
    assert all(body.get('applicability', {}).get('platforms', {}).get('values') == ['来源平台'] for body in reads)
    assert page.locator('#graph-detail [data-action="edit"]').is_disabled()
    assert page.locator('#graph-detail .evidence-danger button').is_disabled()
    assert page.evaluate("() => wb.nodes.has('n0') && wb.nodes.has('n1')")
    assert errors == []


def test_stale_search_hit_revision_is_rejected_without_focusing_a_newer_record(overview_page):
    page, errors, _, state = overview_page
    _loaded(page)
    hit = dict(state['nodes'][0])
    page.route('**/search', lambda route: route.fulfill(json={'active_mode': 'keyword', 'candidate_count': 1, 'hits': [hit], 'source_chunks': [], 'context_chunks': []}))
    page.select_option('#search-mode', 'keyword')
    page.fill('#query', '实体0')
    page.click('#search')
    page.wait_for_selector('#hits [data-graph-node="n0"]')
    page.evaluate('''() => {const r=FullGraphView.renderer;window.__staleHitBefore={dataset:r.dataset,camera:[r.camera.x,r.camera.y,r.camera.scale]};}''')
    state['nodes'][0] = {**state['nodes'][0], 'version': 2, 'version_id': 'n0-new-version', 'text': '较新实体'}
    page.click('#hits [data-graph-node="n0"]')
    page.wait_for_function("() => document.querySelector('#status').textContent.includes('版本已变化')")
    assert page.evaluate('() => FullGraphView.mode') == 'full'
    assert page.evaluate('''() => {const r=FullGraphView.renderer;return r.dataset===__staleHitBefore.dataset&&JSON.stringify([r.camera.x,r.camera.y,r.camera.scale])===JSON.stringify(__staleHitBefore.camera);}''')
    assert page.locator('#graph-detail').get_attribute('data-record-id') != 'n0'
    assert errors == []


def test_search_hit_keeps_originating_scope_with_current_display_restrictions(overview_page):
    page, errors, calls, state = overview_page
    _loaded(page)
    fixed = {'known_at': '2025-01-01T00:00:00Z', 'filters': {'field': 'metadata.city', 'op': 'eq', 'value': '原始城市'}}
    page.evaluate('''(fixed) => {WorkspaceContext.store.edit(current,'search',{...WorkspaceContext.read(current,'search'),...fixed});WorkspaceContext.store.apply(current,'search');WorkspaceContext.restore();document.dispatchEvent(new CustomEvent('workspace:scope-changed',{detail:{projectId:current,page:'search'}}));}''', fixed)
    _loaded(page)
    page.route('**/search', lambda route: route.fulfill(json={'active_mode': 'keyword', 'candidate_count': 1, 'hits': [state['nodes'][0]], 'source_chunks': [], 'context_chunks': []}))
    page.select_option('#search-mode', 'keyword')
    page.fill('#query', '实体0')
    page.click('#search')
    page.wait_for_selector('#hits [data-graph-node="n0"]')
    # Another owner restoration can occur while an already-rendered result is
    # still present; its explicit navigation retains its request's authority scope.
    page.evaluate('''() => {
      WorkspaceContext.store.edit(current,'search',{...WorkspaceContext.read(current,'search'),known_at:null,filters:null});WorkspaceContext.store.apply(current,'search');WorkspaceContext.restore();
      for(const [id,value] of [['type-scope','Thing'],['predicate-scope','knows']]){const select=document.getElementById(id);if(![...select.options].some(option=>option.value===value))select.add(new Option(value,value));select.value=value;}
    }''')
    before = len(calls)
    page.click('#hits [data-graph-node="n0"]')
    page.wait_for_function("() => document.querySelector('#graph-detail').dataset.recordId === 'n0'")
    exact = [body for path, body in calls[before:] if path.endswith('/records/page') and body.get('record_ids') == ['n0']]
    assert len(exact) == 1 and exact[0]['known_at'] == fixed['known_at']
    assert exact[0]['filters'] == fixed['filters']
    assert page.locator('#type-scope').input_value() == 'Thing'
    assert page.locator('#predicate-scope').input_value() == 'knows'
    assert errors == []


def test_project_empty_overview_offers_existing_destinations_and_actual_candidate_status(overview_page):
    page, errors, _, state = overview_page
    _loaded(page)
    state.update(nodes=[], edges=[], entity_count=0, relation_count=0)
    _restart(page)
    _loaded(page)
    assert page.locator('.full-graph-empty').count() == 1
    guidance = page.locator('.full-graph-empty')
    assert guidance.is_visible()
    assert '正式' in guidance.inner_text()
    for action in ['sources', 'jobs', 'candidates']:
        assert guidance.locator(f'[data-graph-empty-action="{action}"]').is_visible()
    page.wait_for_function("() => document.querySelector('.full-graph-empty').textContent.includes('7 条候选')")
    guidance.locator('[data-graph-empty-action="sources"]').click()
    assert page.locator('#tab-sources').is_visible()
    assert errors == []


def test_filtered_empty_overview_explains_and_operates_existing_filter_actions(overview_page):
    page, errors, _, state = overview_page
    _loaded(page)
    state.update(nodes=[], edges=[], entity_count=0, relation_count=0)
    page.click('#scope-toggle')
    page.click('#query-platforms > summary')
    page.get_by_role('checkbox', name='未命中平台', exact=True).check()
    page.click('#apply-scope')
    _loaded(page)
    assert page.locator('.full-graph-empty').count() == 1
    guidance = page.locator('.full-graph-empty')
    assert '筛选' in guidance.inner_text()
    assert not guidance.locator('[data-graph-empty-action="sources"]').count()
    guidance.locator('[data-graph-empty-action="adjust"]').click()
    assert page.locator('#cb-details').evaluate('(element) => element.open')
    page.click('#scope-close')
    guidance.locator('[data-graph-empty-action="reset"]').click()
    page.wait_for_function("() => !WorkspaceContext.read(current,'search').applicability")
    assert errors == []


@pytest.mark.parametrize('overview_page', [{'hold_initial_page': True}], indirect=True)
def test_abandoned_explicit_before_first_paint_restarts_default_on_reentry(overview_page):
    page, errors, calls, state = overview_page
    page.wait_for_function("() => FullGraphView.loader?.manifest && FullGraphView.loader.state === 'loading'")
    held_records = []

    def hold_exact(route):
        if route.request.post_data_json.get('record_ids') == ['n0']:
            held_records.append(route)
        else:
            route.fallback()

    page.route('**/records/page', hold_exact)
    with page.expect_request(lambda request: request.url.endswith('/records/page') and request.post_data_json.get('record_ids') == ['n0']):
        page.evaluate("() => {void openKnowledgeRecord({id:'n0',kind:'entity'});}")
    before = state['manifests']
    page.evaluate('() => GraphOverview.ensure()')
    assert state['manifests'] == before, 'active explicit navigation keeps its priority'
    state['hold_page'] = False
    page.evaluate("() => {KnowledgeTabs.open('records');KnowledgeTabs.open('search');}")
    _loaded(page)
    assert state['manifests'] == before + 1
    assert page.evaluate('() => FullGraphView.renderer.dataset.nodeCount') == 4
    assert page.locator('#graph-detail').get_attribute('data-record-id') != 'n0'
    assert errors == []


def test_successful_local_navigation_survives_page_reentry_without_a_default_reload(overview_page):
    page, errors, _, state = overview_page
    _loaded(page)
    state['nodes'].append(dict(id='local-reentry', kind='entity', type='Thing', text='已探索局部实体', version=1, version_id='local-reentry-v1'))
    page.evaluate("() => openKnowledgeRecord({id:'local-reentry',kind:'entity',scope:{known_at:'2025-01-01T00:00:00Z'}})")
    page.evaluate('''() => {const s=wb.chart.getModel().getSeriesByIndex(0);window.__localReentryBefore={data:s.option.data,zoom:s.option.zoom,center:s.option.center};}''')
    before = state['manifests']
    page.evaluate("() => {KnowledgeTabs.open('records');KnowledgeTabs.open('search');}")
    page.evaluate('() => GraphWorkspaceLayout.settled()')
    assert state['manifests'] == before
    assert page.evaluate('() => FullGraphView.mode') == 'local'
    assert page.evaluate('''() => {const s=wb.chart.getModel().getSeriesByIndex(0);return s.option.data===__localReentryBefore.data&&s.option.zoom===__localReentryBefore.zoom&&JSON.stringify(s.option.center)===JSON.stringify(__localReentryBefore.center);}''')
    assert errors == []


def test_failed_explicit_keeps_a_prior_authoritative_empty_guide_on_reentry(overview_page):
    page, errors, _, state = overview_page
    _loaded(page)
    state.update(nodes=[], edges=[], entity_count=0, relation_count=0)
    _restart(page)
    _loaded(page)
    before = state['manifests']
    page.evaluate("() => openKnowledgeRecord({id:'missing',kind:'entity'}).catch(() => null)")
    page.evaluate("() => {KnowledgeTabs.open('records');KnowledgeTabs.open('search');}")
    page.evaluate('() => GraphWorkspaceLayout.settled()')
    assert state['manifests'] == before
    assert page.locator('.full-graph-empty').is_visible()
    assert errors == []


@pytest.mark.parametrize('overview_page', [{'node_types': ['TypeA', 'TypeB', 'TypeA', 'TypeB']}], indirect=True)
def test_explicit_search_navigation_honors_active_full_type_chip_and_reuses_allowed_records(overview_page):
    page, errors, _, state = overview_page
    _loaded(page)
    page.locator('.full-graph-types [data-graph-type-toggle]').click()
    page.click('[data-fg-type="TypeA"]')
    assert '当前可见 2 实体' in page.locator('.full-graph-progress').inner_text()
    page.evaluate('''() => {window.__filteredBefore=FullGraphView.renderer.dataset;}''')
    page.route('**/search', lambda route: route.fulfill(json={'active_mode': 'keyword', 'candidate_count': 1, 'hits': [state['nodes'][1]], 'source_chunks': [], 'context_chunks': []}))
    page.select_option('#search-mode', 'keyword')
    page.fill('#query', '实体1')
    page.click('#search')
    page.wait_for_selector('#hits [data-graph-node="n1"]')
    page.click('#hits [data-graph-node="n1"]')
    page.wait_for_function("() => document.querySelector('#status').textContent.includes('筛选') || document.querySelector('#graph-detail').dataset.recordId === 'n1'")
    assert page.evaluate('() => FullGraphView.mode') == 'full'
    assert page.evaluate("() => FullGraphView.renderer.typeFilter") == 'TypeA'
    assert page.evaluate('() => FullGraphView.renderer.dataset === __filteredBefore')
    assert page.locator('#graph-detail').get_attribute('data-record-id') != 'n1'
    assert '筛选' in page.locator('#status').inner_text()
    before = state['manifests']
    page.evaluate("() => openKnowledgeRecord({id:'n0',kind:'entity',version_id:'v0'})")
    assert page.evaluate('() => FullGraphView.mode') == 'full'
    assert page.evaluate('() => FullGraphView.renderer.dataset === __filteredBefore')
    assert page.evaluate("() => FullGraphView.renderer.displayDataset.records[FullGraphView.renderer.selected]?.id") == 'n0'
    assert page.evaluate("() => FullGraphView.renderer.typeFilter") == 'TypeA'
    page.evaluate("() => {KnowledgeTabs.open('records');KnowledgeTabs.open('search');}")
    page.evaluate('() => GraphWorkspaceLayout.settled()')
    assert state['manifests'] == before
    assert page.evaluate("() => FullGraphView.renderer.typeFilter") == 'TypeA'
    page.click('[data-fg="all-types"]')
    assert '当前可见 4 实体' in page.locator('.full-graph-progress').inner_text()
    assert state['manifests'] == before
    assert errors == []
