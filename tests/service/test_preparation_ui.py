"""Browser workflow against deterministic API responses, without OCR/model work."""
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_chunk_preview_ui import browser, native_workbench


@pytest.fixture
def progress_workbench(browser):
    web = Path(__file__).resolve().parents[2] / 'knowledge_service' / 'web'
    markup = re.sub(r'<script\b[^>]*>.*?</script>|<link\b[^>]*>', '',
                    (web / 'index.html').read_text(encoding='utf-8'), flags=re.DOTALL)
    page = browser.new_page(viewport={'width': 1100, 'height': 800})
    page.set_default_timeout(5000)
    page.route('http://progress.test/', lambda r: r.fulfill(body=markup, content_type='text/html; charset=utf-8'))
    page.route('http://progress.test/api/**', lambda r: r.fulfill(json={
        'documents': [], 'items': [], 'concurrency_choices': ['auto']}))
    page.goto('http://progress.test/', wait_until='domcontentloaded', timeout=30000)
    page.evaluate("""() => {
      document.documentElement.classList.remove('auth-pending');
      window.$ = id => document.getElementById(id);
      window.current = 'p';
      $('project').replaceChildren(new Option('测试项目', 'p'));
      $('tab-sources').classList.remove('hidden');
      document.body.classList.add('is-admin');
      window.scope = () => ({});
      window.esc = value => String(value ?? '').replace(/[&<>"]/g,
        character => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[character]));
      window.Auth = {isAdmin: () => true};
      window.status = (message, error) => {if(error) throw Error(message);};
      window.api = async (url, data, method='POST') => {
        const response = await fetch(url, {method, ...(data && {body: JSON.stringify(data)})});
        if(!response.ok) throw Error('HTTP ' + response.status);
        return response.json();
      };
    }""")
    page.add_style_tag(content='.hidden { display: none !important }')
    for asset in ('library-workspace.css', 'ingest-batches.css', 'sources-library.css', 'document-preparation.css'):
        page.add_style_tag(path=str(web / asset))
    for asset in ('display-time.js', 'workspace-drawers.js', 'scope-fields.js', 'document-preparation.js', 'document-preparation-view.js',
                  'source-content.js', 'source-reader.js', 'ingest-batches.js', 'sources-view.js', 'library-workspace.js'):
        page.add_script_tag(path=str(web / asset))
    try:
        yield SimpleNamespace(page=page, project='p')
    finally:
        page.close()


@pytest.mark.parametrize('bulk', [False, True], ids=['single', 'bulk'])
def test_regulatory_upload_shows_and_saves_filter_fields(progress_workbench, bulk):
    page = progress_workbench.page
    page.evaluate("localStorage.setItem('kg_preparation:local:p:regulatory', 'law-draft')")
    evidence = {'id': 'law', 'original_name': '法规.md', 'status': 'staged', 'metadata_version': 1,
                'options': {'metadata': {'material_category': 'regulatory', 'regulatory_type': 'law'}}}
    draft = {'id': 'law-draft', 'items': [evidence]}
    draft_path = '**/projects/p/preparations/law-draft'
    page.route(draft_path, lambda route: route.fulfill(json=draft))

    def save(route):
        data = route.request.post_data_json
        metadata = data['fields' if bulk else 'options']['metadata']
        evidence['options']['metadata'].update(metadata)
        evidence['metadata_version'] += 1
        route.fulfill(json=draft if bulk else evidence)

    save_path = draft_path + ('/bulk' if bulk else '/items/law')
    page.route(save_path, save)
    page.get_by_role('button', name='监管依据', exact=True).click()
    page.get_by_role('button', name='上传监管依据', exact=True).click()
    page.get_by_role('button', name='下一步：配置资料', exact=True).click()
    summary = page.locator('.preparation-file-scope')
    assert summary.locator('dt').all_text_contents() == ['文件类型', '发布机关']
    assert summary.locator('dd').all_text_contents() == ['法律法规', '待确定']

    page.get_by_role('button', name='批量设置所选文件' if bulk else '设置法规资料', exact=True).click()
    editor = page.locator('#preparation-settings-editor')
    if bulk:
        editor.get_by_role('checkbox', name='修改文件类型', exact=True).check()
        editor.get_by_role('checkbox', name='修改发布机关', exact=True).check()
        editor.get_by_role('combobox', name='应用方式', exact=True).select_option('overwrite')
    editor.get_by_role('combobox', name='文件类型', exact=True).select_option('policy')
    editor.get_by_role('textbox', name='发布机关', exact=True).fill('国务院')
    with page.expect_request(save_path) as saved:
        editor.get_by_role('button', name='保存设置', exact=True).click()
    payload = saved.value.post_data_json['fields' if bulk else 'options']['metadata']
    assert payload['regulatory_type'] == 'policy'
    assert payload['regulatory_issuer'] == '国务院'
    page.get_by_text('国务院', exact=True).wait_for()
    assert summary.locator('dd').all_text_contents() == ['政策与规范性文件', '国务院']


@pytest.mark.parametrize(('mode', 'action'), [
    ('documents', '开始建立检索索引'),
    ('discovery', '开始发现候选'),
    ('ontology', '开始知识抽取'),
])
def test_regulatory_upload_saves_the_selected_processing_mode(progress_workbench, mode, action):
    page = progress_workbench.page
    page.evaluate("""() => {
      const mode = document.createElement('select');
      mode.id = 'extraction-mode';
      for (const value of ['ontology', 'discovery', 'documents']) mode.add(new Option(value, value));
      $('ingest-mode-slot').append(mode);
      window.readParseSettings = () => ({chunk_strategy: $('parse-strategy').value});
      window.IngestOntology = {
        refresh() {},
        settings(project, mode) { return mode === 'ontology' ? {ontology_id: 'released'} : {}; }
      };
      localStorage.setItem('kg_preparation:local:p:regulatory', 'law-draft');
    }""")
    evidence = {'id': 'law', 'original_name': '法规.md', 'status': 'staged',
                'metadata_version': 1, 'options': {'metadata': {'material_category': 'regulatory'}}}
    draft = {'id': 'law-draft', 'items': [evidence], 'settings_version': 0}
    draft_path = '**/projects/p/preparations/law-draft'
    submissions = []

    def configure(route):
        draft['publication_settings'] = route.request.post_data_json['settings']
        draft['settings_version'] += 1
        route.fulfill(json=draft)

    def parse(route):
        evidence.update(status='completed', result_ready=True, chunk_version='clauses')
        route.fulfill(json=draft)

    def publish(route):
        submissions.append(route.request.post_data_json)
        evidence['status'] = 'published'
        route.fulfill(status=202, json={'session': draft})

    page.route(draft_path, lambda route: route.fulfill(json=draft))
    page.route(draft_path + '/settings', configure)
    page.route(draft_path + '/parse', parse)
    page.route(draft_path + '/publish', publish)
    page.get_by_role('button', name='监管依据', exact=True).click()
    page.get_by_role('button', name='上传监管依据', exact=True).click()
    page.get_by_role('button', name='下一步：配置资料', exact=True).click()
    mode_select = page.locator('#extraction-mode')
    assert mode_select.is_visible()
    assert mode_select.input_value() == 'documents'
    if mode != 'documents':
        mode_select.select_option(mode)
    assert page.locator('#parse-strategy').input_value() == 'regulatory'
    assert page.locator('#parse-strategy').is_disabled()
    page.get_by_role('button', name='开始解析（1 份）', exact=True).click()
    page.get_by_role('button', name='下一步：确认处理', exact=True).click()
    with page.expect_response(draft_path + '/publish') as response:
        page.get_by_role('button', name=action + '（1 份）', exact=True).click()
    assert response.value.status == 202
    page.get_by_role('button', name='下一步：配置资料', exact=True).wait_for()
    assert mode_select.input_value() == 'documents'
    assert draft['publication_settings'] == {
        'chunk_strategy': 'regulatory', 'extraction_mode': mode,
        **({'ontology_id': 'released'} if mode == 'ontology' else {}),
    }
    assert submissions[0]['settings_version'] == draft['settings_version']
    assert submissions[0]['result_versions'] == {'law': 'clauses'}


@pytest.mark.parametrize(('category', 'tab', 'strategy', 'width', 'window'), [
    ('platform_rule', '平台规则', 'fixed', 390, 20000),
    ('regulatory', '监管依据', 'regulatory', 1100, 18000),
])
def test_first_upload_adaptive_discovery_preview_and_batch(progress_workbench, category, tab, strategy, width, window):
    page = progress_workbench.page
    page.set_viewport_size({'width': width, 'height': 844})
    page.evaluate("""() => {
      const mode = document.createElement('select');
      mode.id = 'extraction-mode';
      for (const value of ['documents', 'discovery']) mode.add(new Option(value, value));
      $('ingest-mode-slot').append(mode);
      $('parse-strategy').value = 'fixed';
      window.readParseSettings = () => ({chunk_strategy: $('parse-strategy').value});
      window.IngestOntology = {refresh() {}, settings() {return {};}};
    }""")
    page.route('**/api/ingest/capabilities', lambda route: route.fulfill(json={
        'supported_extensions': ['.md'], 'max_file_bytes': 25000000,
        'concurrency_choices': ['auto', 1, 2], 'server_concurrency_limit': 2,
        'discovery_context': {'min_window_tokens': 1024, 'max_window_tokens': 262144, 'default_window_tokens': 18000},
    }))
    draft = {'id': 'first-upload', 'items': [], 'settings_version': 0}
    item = {'id': 'file', 'original_name': '抽取样本.md', 'status': 'staged', 'metadata_version': 1}
    calls = []

    def create(route):
        draft['defaults'] = route.request.post_data_json['defaults']
        assert draft['defaults']['metadata']['material_category'] == category
        route.fulfill(status=201, json=draft)

    def stage(route):
        item['options'] = draft['defaults']
        draft['items'] = [item]
        route.fulfill(status=201, json=item)

    def configure(route):
        draft['publication_settings'] = route.request.post_data_json['settings']
        draft['settings_version'] += 1
        route.fulfill(json=draft)

    def parse(route):
        calls.append('parse')
        item.update(status='completed', result_ready=True, chunk_version='previewed')
        route.fulfill(status=202, json=draft)

    def publish(route):
        calls.append(route.request.post_data_json)
        item['status'] = 'published'
        route.fulfill(status=202, json={'batch_id': 'first-batch', 'session': draft})

    root = '**/projects/p/preparations'
    start = root + '/' + draft['id']
    page.route(root, create)
    page.route(start, lambda route: route.fulfill(json=draft))
    page.route(start + '/files', stage)
    page.route(start + '/settings', configure)
    page.route(start + '/parse', parse)
    page.route(start + '/items/file/result', lambda route: route.fulfill(json={
        'text': '供核对的资料正文', 'chunks': [{'text': '供核对的资料正文',
            'metadata': {'article_number': '第一条'} if category == 'regulatory' else {}}],
    }))
    page.route(start + '/publish', publish)
    page.route('**/ingest-batches/first-batch/items?*', lambda route: route.fulfill(json={
        'batch': {'id': 'first-batch', 'status': 'completed_with_errors', 'total': 1,
                  'settings': draft['publication_settings'], 'counts': {'needs_attention': 1}},
        'items': [{'id': 'file', 'original_name': item['original_name'], 'status': 'needs_attention',
                   'stage': 'extracting', 'error_code': 'llm_timeout', 'public_error': '模型超时',
                   'failed_chunk_ordinal': 2048}],
    }))
    page.get_by_role('button', name=tab, exact=True).click()
    page.get_by_role('button', name='上传' + tab, exact=True).click()
    with page.expect_response(start + '/files'):
        page.locator('#preparation-files').set_input_files({
            'name': item['original_name'], 'mimeType': 'text/markdown', 'buffer': b'Example document',
        })
    page.get_by_role('button', name='下一步：配置资料', exact=True).click()
    assert page.locator('#parse-strategy').input_value() == strategy
    assert page.locator('#parse-strategy').is_disabled() == (category == 'regulatory')
    page.get_by_text('高级解析设置', exact=True).click()
    page.get_by_label('同时处理文件数').select_option('1')
    context = page.get_by_label('抽取范围')
    assert not context.is_visible()
    page.locator('#extraction-mode').select_option('discovery')
    context.select_option('adaptive')
    budget = page.get_by_label('正文窗口上限')
    budget.fill('1000')
    page.get_by_role('button', name='开始解析（1 份）', exact=True).click()
    page.locator('#preparation-window-tokens[aria-invalid="true"]').wait_for()
    assert calls == []
    budget.fill('')
    page.get_by_role('button', name='开始解析（1 份）', exact=True).click()
    page.get_by_text('提交处理后才开始知识抽取。', exact=False).wait_for()
    page.get_by_role('button', name='查看正文与切片', exact=True).click()
    preview = page.locator('#preparation-preview')
    preview.get_by_text('供核对的资料正文', exact=True).first.wait_for()
    assert preview.get_by_text('第一条', exact=False).is_visible() == (category == 'regulatory')
    page.get_by_role('button', name='关闭预览', exact=True).click()
    drawer = page.locator('#library-workspace-drawer')
    drawer.get_by_role('button', name='关闭 ×', exact=True).click()
    page.evaluate("LibraryWorkspace.projectChanged('p')")
    page.get_by_role('button', name='上传' + tab, exact=True).click()
    page.get_by_role('button', name='2  配置资料').click()
    assert context.input_value() == 'adaptive'
    assert page.locator('#ingest-concurrency').input_value() == '1'
    if window != 18000:
        budget.fill(str(window))
    page.get_by_role('button', name='4  确认处理').click()
    drawer.get_by_text(f'自适应长上下文 · 正文窗口 {window:,}', exact=False).wait_for()
    drawer.get_by_text('文件并发 1 份', exact=False).wait_for()
    assert draft['publication_settings'] == {
        'chunk_strategy': strategy, 'extraction_mode': 'discovery',
        'extraction_context': 'adaptive', 'extraction_window_tokens': window, 'requested_concurrency': 1,
    }
    page.get_by_role('button', name='开始发现候选（1 份）', exact=True).click()
    page.get_by_text('失败详情 · 长上下文抽取 · 抽取窗口失败', exact=True).wait_for()
    assert page.get_by_role('button', name='只重试失败窗口', exact=True).is_visible()
    assert page.get_by_role('button', name='从断点继续', exact=True).is_visible()
    assert '2049' not in drawer.inner_text()
    assert calls[0] == 'parse' and len(calls) == 2
    assert calls[1]['result_versions'] == {'file': 'previewed'}


def test_upload_entry_creates_a_draft_with_its_explicit_material_category(progress_workbench):
    page = progress_workbench.page
    drafts = {}
    scopes = []
    root = '**/projects/p'

    def create(route):
        defaults = route.request.post_data_json['defaults']
        category = defaults.get('metadata', {}).get('material_category')
        identifier = 'draft-' + str(len(drafts))
        drafts[identifier] = category
        route.fulfill(status=201, json={'id': identifier, 'defaults': defaults, 'items': []})

    def upload(route):
        identifier = route.request.url.split('/')[-2]
        route.fulfill(status=201, json={'id': identifier + '-file', 'original_name': '样本.md',
                                       'status': 'staged', 'metadata_version': 1, 'options': {}})

    def sources(route):
        scopes.append(route.request.post_data_json['filters'])
        route.fulfill(json={'documents': [], 'total': 0})

    page.route(root + '/preparations', create)
    page.route(root + '/preparations/*/files', upload)
    page.route(root + '/sources?*', sources)
    page.route('**/api/ingest/capabilities', lambda route: route.fulfill(json={
        'supported_extensions': ['.md'], 'max_file_bytes': 25_000_000,
    }))
    drawer = page.locator('#library-workspace-drawer')

    for tab, category in [('平台规则', 'platform_rule'), ('监管依据', 'regulatory')]:
        page.get_by_role('button', name=tab, exact=True).click()
        with page.expect_response(root + '/sources?*'):
            page.get_by_role('button', name='刷新', exact=True).click()
        source_upload = page.locator('#upload-source')
        assert source_upload.inner_text() == '上传' + tab
        source_upload.click()
        assert drawer.locator('#library-workspace-drawer-title').inner_text() == '上传' + tab
        with page.expect_response(root + '/preparations/*/files') as response:
            drawer.locator('#preparation-files').set_input_files({
                'name': '样本.md', 'mimeType': 'text/markdown', 'buffer': b'Test source',
            })
        identifier = response.value.url.split('/')[-2]
        assert drafts[identifier] == category
        drawer.get_by_role('button', name='关闭 ×', exact=True).click()
    classification = {'field': 'metadata.material_category', 'op': 'eq'}
    assert {'or': [{**classification, 'value': 'platform_rule'},
                   {**classification, 'op': 'exists', 'value': False}]} in scopes
    assert {**classification, 'value': 'regulatory'} in scopes


def test_library_reopens_the_current_file_progress_without_visiting_jobs(progress_workbench):
    page = progress_workbench.page
    library = page.locator('#tab-sources')
    batch_drawer = page.locator('#library-workspace-drawer')
    project = progress_workbench.project
    file = {'id': 'focused', 'document_id': 'receipt', 'original_name': '售后规则.md',
            'status': 'running', 'stage': 'ocr', 'progress': 35, 'source_version_id': 'fixed'}
    document = {'id': 'receipt', 'text': '用于核对的正文', 'metadata': {
        'title': '售后规则', 'status': 'processing', 'active_stage': 'ocr',
        'batch_id': 'active-batch', 'batch_item_id': 'focused', 'source_document_version_id': 'fixed'}}
    batch = {'id': 'active-batch', 'status': 'running', 'counts': {'running': 1, 'queued': 1},
             'total_items': 2, 'requested_concurrency': 'auto', 'effective_concurrency': 1}
    page.route(f'**/projects/{project}/sources?*', lambda r: r.fulfill(json={'documents': [document], 'total': 1}))
    page.route(f'**/projects/{project}/records/receipt', lambda r: r.fulfill(json=document))
    page.route(f'**/projects/{project}/source-documents/fixed', lambda r: r.fulfill(json={
        'document_id': 'receipt', 'version': 1, 'original_name': file['original_name'],
        'chunks': [{'id': 'part', 'version_id': 'part-version', 'text': '本批文件的解析切片'}],
    }))
    page.route(f'**/projects/{project}/source-documents/fixed/rendered',
               lambda r: r.fulfill(content_type='text/html', body='<p>用于核对的正文</p>'))
    page.route(f'**/projects/{project}/ingest-batches?*', lambda r: r.fulfill(json={'items': [batch]}))
    page.route(f'**/projects/{project}/ingest-batches/active-batch', lambda r: r.fulfill(json=batch))
    page.route(f'**/projects/{project}/ingest-batches/active-batch/items?*', lambda r: r.fulfill(json={
        'items': [file] if 'item_id=focused' in r.request.url else [
            file, {'id': 'other', 'original_name': '其他文件.md', 'status': 'queued'}]}))
    library.get_by_role('button', name='刷新', exact=True).click()
    progress = library.get_by_role('button', name='查看进度 · 售后规则', exact=True)
    for value in [35, 65]:
        file['progress'] = value
        progress.click()
        batch_drawer.get_by_text(f'当前阶段：图像识别 · {value}%', exact=True).wait_for()
        assert batch_drawer.get_by_text('其他文件.md', exact=True).count() == 0
        batch_drawer.get_by_role('button', name='查看本批全部文件').click()
        batch_drawer.get_by_text('其他文件.md', exact=True).wait_for()
        batch_drawer.get_by_role('button', name='关闭 ×', exact=True).click()
    progress.click()
    file_row = batch_drawer.get_by_role('article').filter(has_text=file['original_name']).last
    open_file = file_row.get_by_role('button', name='查看资料', exact=True)
    open_file.wait_for()
    assert file_row.get_by_role('button').all_text_contents() == ['查看资料']
    open_file.click()
    reader = page.locator('#source-reader')
    reader.get_by_text('用于核对的正文', exact=True).wait_for()
    reader.get_by_role('button', name='解析视图', exact=True).click()
    reader.locator('summary').filter(has_text='模型片段').click()
    reader.get_by_text('本批文件的解析切片', exact=True).wait_for()


@pytest.mark.parametrize('width', [390, 1280])
def test_bulk_discovery_failure_preserves_the_searchable_source(progress_workbench, width):
    page = progress_workbench.page
    page.set_viewport_size({'width': width, 'height': 820})
    library = page.locator('#tab-sources')
    drawer = page.locator('#library-workspace-drawer')
    title = '关于存量经营类目权限的通知.md'
    model_error = '当前项目未配置大语言模型。请在「项目设置 → 模型配置」中选择模型，再重试。'
    document = {'id': 'rule', 'metadata': {'title': title, 'source_file': title, 'status': 'ready',
                'extraction_mode': 'documents', 'source_document_version_id': 'fixed'}}
    batch = {'id': 'reprocess', 'status': 'completed_with_errors', 'total': 1,
             'counts': {'needs_attention': 1}, 'settings': {'extraction_mode': 'discovery'}}
    item = {'id': 'rule-job', 'original_name': title, 'status': 'needs_attention', 'stage': 'extraction',
            'error_code': 'llm_not_configured', 'failed_chunk_ordinal': 0, 'public_error': model_error}

    def reprocess(route):
        assert route.request.post_data_json['document_ids'] == ['rule']
        assert route.request.post_data_json['extraction_mode'] == 'discovery'
        document['processing_task'] = {'batch_id': batch['id'], 'batch_item_id': item['id'],
                                       'status': 'failed', 'extraction_mode': 'discovery'}
        route.fulfill(status=202, json={'batch': batch, 'accepted_count': 1, 'skipped': []})

    page.route('**/projects/p/sources?*', lambda r: r.fulfill(json={'documents': [document], 'total': 1}))
    page.route('**/projects/p/documents/reprocess', reprocess)
    page.route('**/projects/p/ingest-batches?*', lambda r: r.fulfill(json={'items': [batch]}))
    page.route('**/projects/p/ingest-batches/reprocess/items?*',
               lambda r: r.fulfill(json={'batch': batch, 'items': [item]}))
    library.get_by_role('button', name='刷新', exact=True).click()
    library.get_by_role('button', name='批量重处理', exact=True).click()
    library.get_by_role('checkbox', name='全选本页').check()
    library.get_by_role('button', name='配置重处理', exact=True).click()
    page.locator('#source-batch-submit').click()
    drawer.get_by_text(model_error, exact=True).wait_for()
    assert drawer.get_by_text('处理失败', exact=True).is_visible()
    assert drawer.get_by_text('失败详情 · 抽取 · 第 1 个切片', exact=True).is_visible()
    assert drawer.get_by_role('button', name='只重试失败切片', exact=True).count() == 0
    assert drawer.locator('.workspace-drawer-body').evaluate('(node) => node.scrollWidth <= node.clientWidth + 1')
    drawer.get_by_role('button', name='关闭 ×', exact=True).click()
    row = library.locator('.source-directory-row')
    row.get_by_text('重处理失败', exact=True).wait_for()
    assert '已入库 · 仅文档检索' in row.inner_text()
    assert row.evaluate('(node) => node.scrollWidth <= node.clientWidth + 1')
    library.get_by_role('button', name='批量重处理', exact=True).click()
    assert library.get_by_role('checkbox', name='选择 ' + title).is_enabled()


def test_regulatory_directory_matches_a_selected_article(progress_workbench):
    page = progress_workbench.page
    web = Path(__file__).resolve().parents[2] / 'knowledge_service' / 'web'
    page.add_style_tag(path=str(web / 'regulatory-comparison.css'))
    page.add_script_tag(path=str(web / 'regulatory-comparison.js'))
    root = f'**/projects/{progress_workbench.project}'
    regulation = {'id': 'law', 'text': '法规正文', 'metadata': {
        'title': '监管办法', 'status': 'ready', 'material_category': 'regulatory', 'regulatory_type': 'law',
    }}
    article = {'document_id': 'law', 'document_title': '监管办法', 'article_number': '第十八条',
               'chunk_version_id': 'article-18', 'text': '自动续费前五日提醒用户。'}
    sent = []
    page.route(root + '/sources?*', lambda route: route.fulfill(json={
        'documents': [regulation], 'total': 1,
    }))
    page.route(root + '/records/law', lambda route: route.fulfill(json=regulation))
    page.route(root + '/regulatory-comparison/articles/law', lambda route: route.fulfill(json={'items': [article]}))
    page.route(root + '/regulatory-comparison/documents/law?*', lambda route: route.fulfill(json={'items': [], 'next_offset': None}))

    def match(route):
        sent.append(route.request.post_data_json)
        route.fulfill(json={'candidate_count': 2, 'complete': True, 'match_id': 'match-1'})

    page.route(root + '/regulatory-comparison/match', match)
    page.get_by_role('button', name='监管依据', exact=True).click()
    assert page.get_by_role('button', name='上传监管依据', exact=True).is_visible()
    page.locator('.source-item').filter(has_text='监管办法').click()
    detail = page.locator('#source-detail-drawer')
    detail.get_by_role('button', name='条款与关联', exact=True).click()
    detail.get_by_role('button', name='手动关联', exact=True).click()
    detail.locator('blockquote').get_by_text('自动续费前五日提醒用户。', exact=True).wait_for()
    detail.get_by_label('平台（可选）', exact=True).fill('淘宝')
    detail.get_by_text('查找当前片段的候选', exact=True).click()
    detail.get_by_text('补充匹配要求（可选）', exact=True).click()
    detail.get_by_label('匹配要求', exact=True).fill('续费前提醒')
    detail.get_by_role('button', name='查找对应规则', exact=True).click()
    detail.get_by_text('找到 2 条候选', exact=False).wait_for()
    assert sent == [{'chunk_version_id': 'article-18', 'platform': '淘宝', 'requirement': '续费前提醒'}]
    assert detail.get_by_text('记录未找到对应规则', exact=True).is_visible()


def test_regulatory_tab_reuses_pending_requests_and_can_retry(progress_workbench):
    page = progress_workbench.page
    web = Path(__file__).resolve().parents[2] / 'knowledge_service' / 'web'
    page.add_script_tag(path=str(web / 'regulatory-comparison.js'))
    root = f'**/projects/{progress_workbench.project}'
    regulation = {'id': 'law', 'text': '法规正文', 'metadata': {
        'title': '监管办法', 'status': 'ready', 'material_category': 'regulatory',
    }}
    article = {'article_number': '第十八条', 'chunk_version_id': 'article-18', 'text': '自动续费前五日提醒用户。'}
    article_requests, result_requests = [], []

    def articles(route):
        article_requests.append(route)
        if len(article_requests) > 1:
            route.fulfill(json={'items': [article]})

    def results(route):
        result_requests.append(route.request.url)
        route.fulfill(json={'items': [], 'next_offset': None})

    page.route(root + '/sources?*', lambda route: route.fulfill(json={'documents': [regulation], 'total': 1}))
    page.route(root + '/records/law', lambda route: route.fulfill(json=regulation))
    page.route(root + '/regulatory-comparison/articles/law', articles)
    page.route(root + '/regulatory-comparison/documents/law*', results)
    page.get_by_role('button', name='监管依据', exact=True).click()
    page.locator('.source-item').filter(has_text='监管办法').click()
    detail = page.locator('#source-detail-drawer')
    comparison = detail.get_by_role('button', name='条款与关联', exact=True)
    with page.expect_request('**/regulatory-comparison/articles/law'):
        comparison.click()
    comparison.click()
    detail.get_by_role('button', name='原文', exact=True).click()
    comparison.click()
    detail.get_by_text('正在读取法规条款…', exact=True).wait_for()
    assert (len(article_requests), len(result_requests)) == (1, 0)
    article_requests[0].fulfill(status=503)
    detail.get_by_role('status').filter(has_text='条款读取失败').wait_for()

    detail.get_by_role('button', name='重试加载条款', exact=True).click()
    detail.get_by_role('button', name='手动关联', exact=True).click()
    detail.locator('blockquote').get_by_text(article['text'], exact=True).wait_for()
    assert (len(article_requests), len(result_requests)) == (2, 0)
    detail.get_by_text('已关联结果', exact=True).click()
    empty_results = detail.get_by_text('该资料暂无已确认的法规对照。', exact=True)
    empty_results.wait_for()
    assert (len(article_requests), len(result_requests)) == (2, 1)


def test_manual_regulatory_link_is_usable_with_a_narrow_drawer(progress_workbench):
    page = progress_workbench.page
    page.set_viewport_size({'width': 430, 'height': 850})
    web = Path(__file__).resolve().parents[2] / 'knowledge_service' / 'web'
    page.add_style_tag(path=str(web / 'regulatory-comparison.css'))
    page.add_script_tag(path=str(web / 'regulatory-comparison.js'))
    root = f'**/projects/{progress_workbench.project}'
    received = []
    regulation = {'id': 'law', 'metadata': {'title': '监管办法', 'status': 'ready', 'material_category': 'regulatory'}}
    article = {'chunk_version_id': 'law-1', 'article_number': '第一条', 'text': '到期五日前告知用户。'}
    evidence = {'chunk_version_id': 'rule-1', 'document_title': '平台协议', 'text': '提前五天提醒。'}
    page.route(root + '/sources?*', lambda route: route.fulfill(json={
        'documents': [{'id': 'rule', 'metadata': {'title': '平台协议'}}]
        if 'limit=12' in route.request.url else [regulation],
        'total': 1,
    }))
    page.route(root + '/regulatory-comparison/articles/law', lambda route: route.fulfill(json={'items': [article]}))
    page.route(root + '/regulatory-comparison/rule-chunks/rule', lambda route: route.fulfill(json={'items': [evidence]}))
    page.route(root + '/regulatory-comparison/documents/law?*', lambda route: route.fulfill(json={
        'items': [], 'next_offset': None,
    }))

    def save(route):
        received.append(route.request.post_data_json)
        route.fulfill(json={'status': 'confirmed'})

    page.route(root + '/regulatory-comparison/manual', save)
    page.get_by_role('button', name='监管依据', exact=True).click()
    page.get_by_role('button', name='条款与关联 · 监管办法').click()
    drawer = page.locator('#regulatory-reading-drawer')
    drawer.get_by_role('heading', name='自动匹配平台规则').wait_for()
    drawer.get_by_role('button', name='手动关联', exact=True).click()
    assert drawer.get_by_role('heading', name='自动匹配平台规则').is_hidden()
    drawer.get_by_label('资料名称或关键词', exact=True).fill('平台')
    drawer.get_by_role('button', name='查找资料', exact=True).click()
    drawer.get_by_role('button', name='平台协议', exact=True).click()
    drawer.get_by_text('提前五天提醒。', exact=True).last.wait_for()
    confirm = drawer.get_by_role('button', name='确认手动关联', exact=True)
    assert confirm.is_enabled()
    assert drawer.get_by_label('关联依据', exact=True).count() == 0
    confirm.click()
    drawer.get_by_text('已保存关联', exact=False).wait_for()
    assert received == [{'regulation_chunk_version': 'law-1', 'rule_chunk_version': 'rule-1',
                         'platform': ''}]
    assert drawer.locator('.workspace-drawer-body').evaluate('(body) => body.scrollWidth <= body.clientWidth + 1')


def test_library_restores_submission_preview_progress_after_closing_the_drawer(progress_workbench):
    page = progress_workbench.page
    drawer = page.locator('#library-workspace-drawer')
    close = drawer.get_by_role('button', name='关闭 ×', exact=True)
    project = progress_workbench.project
    item = {'id': 'file', 'original_name': '待解析规则.md', 'status': 'running', 'options': {},
            'progress': {'completed': 2, 'total': 8}}
    draft = {'id': 'draft', 'items': [item]}
    page.route(f'**/projects/{project}/preparations', lambda r: r.fulfill(json={'items': [draft]}))
    page.route(f'**/projects/{project}/preparations/draft', lambda r: r.fulfill(json=draft))
    sources = page.locator('#tab-sources')
    upload = sources.get_by_role('button', name='上传平台规则', exact=True)
    sources.get_by_role('button', name='处理进度', exact=True).click()
    assert drawer.get_by_role('button', name='上传草稿与解析', exact=True).count() == 0
    assert drawer.get_by_role('button', name='上传平台规则', exact=True).count() == 0
    close.click()
    upload.click()
    drawer.get_by_text('未提交的文件与解析进度', exact=True).click()
    drawer.get_by_role('button', name='待解析规则.md · 1 份 · 1 份解析中').click()
    progress = drawer.locator('[data-preparation-step="2"] progress')
    progress.wait_for()
    assert progress.get_attribute('value') == '2'
    close.click()
    item['progress']['completed'] = 6
    upload.click()
    drawer.locator('[data-preparation-step="2"] progress[value="6"]').wait_for()


@pytest.mark.parametrize('width', [390, 1280])
def test_upload_configure_parse_and_publish_are_separate(browser, width):
    web = Path(__file__).resolve().parents[2] / 'knowledge_service' / 'web'
    page = browser.new_page(viewport={'width': width, 'height': 844})
    try:
        calls = []
        publication_settings = {}
        item = {'id': 'a', 'original_name': 'rules.md', 'status': 'staged', 'options': {}, 'metadata_version': 1, 'chunk_version': 1}

        def route(request):
            nonlocal publication_settings
            path = request.request.url.split('http://test')[1]
            method = request.request.method
            calls.append((method, path))
            result = {'id': 's', 'items': [item], 'publication_settings': publication_settings}
            if path == '/api/ingest/capabilities':
                result = {'supported_extensions': ['.md'], 'max_file_bytes': 25000000}
            elif path.endswith('/preparations') and method == 'POST':
                result = {'id': 's', 'items': []}
            elif path.endswith('/preparations') and method == 'GET':
                result = {'items': []}
            elif path.endswith('/files'):
                result = item
            elif path.endswith('/settings'):
                publication_settings = request.request.post_data_json['settings']
                result['publication_settings'] = publication_settings
            elif '/items/a' in path and method == 'PATCH':
                item['options'] = request.request.post_data_json['options']
                item['metadata_version'] += 1
                result = item
            elif path.endswith('/parse'):
                item['status'] = 'completed'
            elif path.endswith('/result'):
                result = {'text': '这是规则正文', 'chunks': [{'text': '这是规则正文'}], 'warnings': []}
            elif path.endswith('/publish'):
                item['status'] = 'published'
                result = {'batch_id': 'b', 'session': {'id': 's', 'items': [item]}}
            request.fulfill(json=result)

        page.route('http://test/api/**', route)
        page.route('http://test/', lambda r: r.fulfill(
            body='''<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
            <body><datalist id="doc-platform-options"></datalist><div id="host"></div>
            <div id="ingest-mode-slot"><label for="extraction-mode">解析模式</label>
            <select id="extraction-mode" aria-describedby="extraction-mode-help">
                <option value="documents">仅文档检索</option>
            </select><p id="extraction-mode-help">仅保存原文、切片和向量。</p></div>
            <details id="advanced"><summary>高级解析设置</summary></details></body></html>''',
            content_type='text/html'))
        page.goto('http://test/')
        page.add_style_tag(path=str(web / 'document-preparation.css'))
        page.add_script_tag(path=str(web / 'document-preparation.js'))
        page.add_script_tag(path=str(web / 'document-preparation-view.js'))
        page.evaluate("""window.view=PreparationView.mount(document.querySelector('#host'), {
            project: () => 'p', settings: () => ({extraction_mode: 'documents'}),
            modeSlot: document.querySelector('#ingest-mode-slot'), advanced: document.querySelector('#advanced')
        }); view.open()""")
        help_toggle = page.locator('summary').filter(has_text='ZIP 打包说明')
        help_toggle.wait_for(timeout=3000)
        file_choosers = []
        page.on('filechooser', lambda chooser: file_choosers.append(chooser))
        example = page.get_by_text('规则.zip', exact=False)
        assert example.is_hidden()
        help_toggle.click()
        example.wait_for()
        assert '规则.md' in example.inner_text() and 'assets/' in example.inner_text()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        help_toggle.press('Enter')
        assert example.is_hidden()
        assert not file_choosers
        page.locator('#preparation-files').set_input_files({'name': 'rules.md', 'mimeType': 'text/markdown', 'buffer': b'# Rules'})
        page.get_by_text('待解析', exact=False).first.wait_for()
        assert page.get_by_text('单文件最大 25.0 MB。', exact=True).is_visible()
        assert not page.get_by_text('ZIP 无需 manifest.json', exact=False).is_visible()
        assert not any(path.endswith('/parse') for _, path in calls)
        page.get_by_role('button', name='下一步：配置资料').click()
        batch_settings = page.get_by_role('region', name='本批解析设置')
        assert batch_settings.get_by_label('解析模式').is_visible()
        assert batch_settings.get_by_text('仅保存原文、切片和向量。').is_visible()
        assert batch_settings.get_by_text('高级解析设置', exact=True).is_visible()
        files = page.get_by_role('region', name='待处理文件')
        assert files.get_by_role('button', name='刷新未完成文件').is_visible()
        assert files.get_by_text('已选 1 / 1 份', exact=True).is_visible()
        file_row = files.get_by_role('article')
        assert file_row.get_by_text('平台', exact=True).is_visible()
        file_row.get_by_role('checkbox').uncheck()
        assert files.get_by_text('已选 0 / 1 份', exact=True).is_visible()
        assert files.get_by_role('button', name='批量设置所选文件').is_disabled()
        files.get_by_role('button', name='全选', exact=True).click()
        assert file_row.get_by_role('checkbox').is_checked()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        file_row.get_by_role('button', name='设置此文件', exact=True).click()
        assert page.locator('.preparation-editor').evaluate("e => e.closest('.preparation-file')?.dataset.itemId") == 'a'
        page.locator('#preparation-edit-title').fill('美团规则')
        platform_picker = page.get_by_label('添加已有平台', exact=True)
        platform_value = page.get_by_label('平台值（逗号分隔）', exact=True)
        assert platform_picker.is_hidden()
        page.get_by_label('平台范围', exact=True).select_option('specific')
        assert platform_picker.is_visible() and platform_picker.is_disabled()
        assert platform_picker.locator('option').inner_text() == '暂无已有平台'
        page.evaluate("""() => {
          const list = document.getElementById('doc-platform-options');
          list.append(new Option('美团', '美团'), new Option('京东', '京东'));
        }""")
        platform_picker.select_option('美团')
        platform_picker.select_option('美团')
        assert platform_value.input_value() == '美团'
        platform_value.fill('美团，其他平台')
        platform_picker.select_option('京东')
        assert platform_value.input_value() == '美团，其他平台，京东'
        assert platform_picker.input_value() == ''
        file_row.get_by_role('button', name='设置此文件', exact=True).click()
        file_row.get_by_text('请先保存或取消当前设置。', exact=True).wait_for()
        assert page.locator('#preparation-edit-title').input_value() == '美团规则'
        page.get_by_role('button', name='保存设置').click()
        assert item['options']['applicability']['platforms'] == {
            'mode': 'specific', 'values': ['美团', '其他平台', '京东'],
        }
        assert not any(path.endswith('/parse') for _, path in calls)
        page.get_by_role('button', name='开始解析（1 份）').click()
        page.get_by_role('button', name='查看正文与切片').click()
        page.get_by_text('这是规则正文', exact=True).first.wait_for()
        page.get_by_role('button', name='关闭预览').click()
        page.get_by_role('button', name='下一步：确认处理').click()
        page.get_by_role('button', name='开始建立检索索引（1 份）').click()
        assert sum(path.endswith('/parse') for _, path in calls) == 1
        assert sum(path.endswith('/publish') for _, path in calls) == 1
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    finally:
        page.close()


@pytest.mark.parametrize('width', [390, 1280])
def test_native_file_entry_uses_staged_api_and_documents_mode(native_workbench, width):
    page = native_workbench.page
    page.set_viewport_size({'width': width, 'height': 900})
    calls = []
    page.on('request', lambda request: calls.append(request.url))
    page.set_input_files('#preparation-files', {
        'name': 'standalone.txt', 'mimeType': 'text/plain',
        'buffer': '# 独立资料标题\n\n生效时间：2026年3月1日\n失效时间：2026年4月1日\n\n可以直接核对的独立资料正文。'.encode('utf-8'),
    })
    page.locator('[data-preparation-step="0"]').get_by_text('待解析', exact=False).wait_for()
    assert not any(url.endswith('/parse') for url in calls)
    page.get_by_role('button', name='原件预览', exact=True).click()
    page.locator('#preparation-preview pre').wait_for()
    assert '独立资料正文' in page.locator('#preparation-preview').inner_text()
    page.get_by_role('button', name='关闭预览').click()
    assert not any(url.endswith('/parse') for url in calls)
    page.get_by_role('button', name='下一步：配置资料').click()
    page.select_option('#extraction-mode', 'discovery')
    assert '优先复用已发布的类、关系和属性' in page.locator('#extraction-mode-help').inner_text()
    page.select_option('#extraction-mode', 'documents')
    artifacts = Path('.benchmarks/preparation-ui')
    artifacts.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(artifacts / f'configuration-{width}.png'), full_page=True)
    page.get_by_role('button', name='开始解析（1 份）').click()
    page.get_by_role('button', name='查看正文与切片').wait_for(timeout=15000)
    page.get_by_role('button', name='查看正文与切片').click()
    preview = page.locator('#preparation-preview')
    preview.get_by_role('heading', name='standalone.txt · 正文与切片', exact=True).wait_for()
    preview.locator('pre').first.wait_for()
    assert '原文标题 · 独立资料标题' in preview.inner_text()
    assert '独立资料正文' in preview.inner_text()
    assert '业务生效' in preview.inner_text()
    assert '业务失效' in preview.inner_text()
    preview.get_by_text('识别依据', exact=True).click()
    assert '文首日期字段' in preview.inner_text()
    page.get_by_role('button', name='关闭预览').click()
    assert not any(url.endswith('/publish') for url in calls)
    page.reload(wait_until='load')
    page.wait_for_function("document.querySelectorAll('#project option').length > 1")
    page.select_option('#project', native_workbench.project)
    if not page.locator('[data-tab="sources"]').is_visible():
        page.get_by_role('button', name='工作区菜单', exact=True).click()
    page.click('[data-tab="sources"]')
    page.click('#upload-source')
    page.get_by_role('button', name='查看正文与切片').wait_for(timeout=10000)
    assert page.locator('#extraction-mode').input_value() == 'documents'
    page.get_by_role('button', name='下一步：确认处理').click()
    with page.expect_response(lambda response: response.url.endswith('/publish'), timeout=30000) as publication:
        page.get_by_role('button', name='开始建立检索索引（1 份）').click()
    assert publication.value.status == 202
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def test_zip_pdf_preview_actions_stay_outside_the_sandbox(native_workbench):
    import io
    import zipfile
    from PIL import Image
    from source_test_images import png

    page = native_workbench.page
    page.set_default_timeout(12000)
    original = io.BytesIO()
    Image.new('RGB', (300, 400), 'red').save(original, 'PDF', save_all=True,
        append_images=[Image.new('RGB', (600, 840), 'blue')] * 26, resolution=72)
    pdf = original.getvalue()
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, 'w') as archive:
        archive.writestr('main.md', '# ZIP rule\n\n![Illustration](assets/figure.png)\n\n'
                         '[Attachment](assets/rules.pdf)\n\n[Website](https://example.com/notice.pdf)')
        archive.writestr('assets/figure.png', png())
        archive.writestr('assets/rules.pdf', pdf)
        archive.writestr('assets/extra/unlinked.pdf', pdf)
    page.set_input_files('#preparation-files', {
        'name': 'rules.zip', 'mimeType': 'application/zip', 'buffer': bundle.getvalue()})
    page.get_by_role('button', name='原件预览', exact=True).click()
    modal = page.locator('#preparation-preview')
    assert 'allow-scripts' not in modal.locator('iframe').get_attribute('sandbox').split()
    frame = modal.frame_locator('iframe')
    frame.locator('img').wait_for()
    frame.get_by_role('link', name='Website').click()
    attachment = page.get_by_role('dialog', name='PDF 附件')
    link = attachment.get_by_role('link', name='在新标签页打开')
    assert link.get_attribute('target') == '_blank'
    assert link.get_attribute('href') == 'https://example.com/notice.pdf'
    attachment.get_by_role('button', name='关闭附件预览').click()
    frame.get_by_role('link', name='Attachment').click()
    assert attachment.evaluate("element => element.matches(':modal')")
    assert attachment.bounding_box()['width'] >= page.viewport_size['width'] * .92
    attachment.locator('.pdfViewer .page[data-page-number="1"] canvas').wait_for()
    page_number = attachment.get_by_role('spinbutton', name='PDF 页码')
    assert page_number.input_value() == '1'
    attachment.get_by_role('button', name='缩略图', exact=True).click()
    thumbnail = attachment.get_by_role('button', name='查看第 2 页缩略图')
    thumbnail.locator('canvas').wait_for()
    bounds = thumbnail.evaluate("""button => {
      const card = button.getBoundingClientRect();
      const page = button.querySelector('canvas').getBoundingClientRect();
      return { cardBottom: card.bottom, pageBottom: page.bottom,
        pageWidth: page.width, pageHeight: page.height,
        nextTop: button.nextElementSibling.getBoundingClientRect().top };
    }""")
    assert bounds['cardBottom'] - bounds['pageBottom'] >= 16, bounds
    assert abs(bounds['pageWidth'] / bounds['pageHeight'] - 600 / 840) < .02, bounds
    assert bounds['nextTop'] > bounds['cardBottom'], bounds
    assert thumbnail.inner_text() == '2'
    thumbnail.click()
    attachment.locator('.pdfViewer .page[data-page-number="2"] canvas').wait_for()
    assert page_number.input_value() == '2'
    assert thumbnail.get_attribute('aria-current') == 'page'
    attachment.get_by_role('combobox', name='PDF 缩放').select_option('page-width')
    wide_page = attachment.locator('.pdfViewer .page[data-page-number="2"]').bounding_box()['width']
    attachment.get_by_role('button', name='对照正文', exact=True).click()
    assert not attachment.evaluate("element => element.matches(':modal')")
    page.wait_for_function(
        """width => document.querySelector('.pdfViewer .page[data-page-number="2"]').getBoundingClientRect().width < width * .85""",
        arg=wide_page)
    assert page_number.input_value() == '2'
    attachment.get_by_role('button', name='阅读 PDF', exact=True).click()
    assert attachment.evaluate("element => element.matches(':modal')")
    with page.expect_download() as received:
        attachment.get_by_role('button', name='下载', exact=True).click()
    assert received.value.suggested_filename == 'rules.pdf'
    assert received.value.path().read_bytes() == pdf
    attachment.get_by_role('button', name='关闭附件预览').click()
    assert frame.get_by_role('link', name='Attachment').evaluate('element => element === document.activeElement')
    modal.get_by_text('包内附件', exact=True).click()
    files = modal.get_by_role('list')
    unlinked = files.get_by_role('button', name='查看 unlinked.pdf', exact=True)
    unlinked.wait_for()
    assert files.get_by_role('listitem').count() == 2
    assert unlinked.get_by_text('assets/extra/unlinked.pdf', exact=True).is_visible()
    assert unlinked.get_by_text('PDF', exact=True).is_visible()
    unlinked.click()
    attachment.locator('.pdfViewer .page[data-page-number="1"] canvas').wait_for()
    attachment.get_by_role('button', name='关闭附件预览').click()
    assert unlinked.evaluate('element => element === document.activeElement')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


@pytest.mark.parametrize('exit_attempt', ['collapse', 'start', 'discard', 'save'])
@pytest.mark.parametrize('editor_kind', ['bulk', 'single'])
def test_preparation_settings_do_not_leave_hidden_edits(progress_workbench, editor_kind, exit_attempt):
    page = progress_workbench.page
    page.evaluate("""() => {
      const mode = document.createElement('select');
      mode.id = 'extraction-mode';
      mode.add(new Option('仅文档检索', 'documents'));
      $('ingest-mode-slot').append(mode);
      window.readParseSettings = () => ({chunk_strategy: 'paragraph'});
      window.IngestOntology = {refresh() {}, settings: () => ({})};
      localStorage.setItem('kg_preparation:local:p', 'settings-draft');
    }""")
    item = dict(id='a', original_name='规则.md', status='staged', options={}, metadata_version=1)
    draft = dict(id='settings-draft', items=[item], settings_version=0)
    draft_path = '**/projects/p/preparations/settings-draft'
    writes = []

    def write(route):
        action = route.request.url.rsplit('/', 1)[-1]
        writes.append(action)
        if action in ('bulk', 'a'):
            item['metadata_version'] += 1
        elif action == 'parse':
            assert route.request.post_data_json['versions'] == {'a': item['metadata_version']}
            item.update(status='completed', result_ready=True)
        route.fulfill(json=item if action == 'a' else draft)

    page.route(draft_path, lambda route: route.fulfill(json=draft))
    for action in ('settings', 'bulk', 'items/a', 'parse'):
        page.route(draft_path + '/' + action, write)
    page.locator('#upload-source').click()
    page.get_by_role('button', name='下一步：配置资料', exact=True).click()
    toggle = page.get_by_role('button', name='批量设置所选文件' if editor_kind == 'bulk' else '设置此文件', exact=True)
    start = page.get_by_role('button', name='开始解析（1 份）', exact=True)
    editor = page.locator('#preparation-settings-editor')
    toggle.click()
    editor.wait_for(state='visible')
    if exit_attempt == 'collapse':
        toggle.click()
        editor.wait_for(state='hidden')
        assert toggle.get_attribute('aria-expanded') == 'false'
    elif exit_attempt in ('discard', 'save'):
        if editor_kind == 'bulk':
            editor.get_by_role('checkbox', name='修改平台', exact=True).check()
        editor.get_by_label('平台范围', exact=True).select_option('all')
        toggle.click()
        assert editor.is_visible()
        assert toggle.get_attribute('aria-expanded') == 'true'
        start.click()
        assert writes == []
        assert editor.get_by_text('请先保存或取消当前设置。', exact=True).is_visible()
        editor.get_by_role('button', name='保存设置' if exit_attempt == 'save' else '取消设置', exact=True).click()
        editor.wait_for(state='hidden')
    start.click()
    page.get_by_role('button', name='下一步：确认处理', exact=True).wait_for()
    save_action = 'bulk' if editor_kind == 'bulk' else 'a'
    assert writes == ([save_action] if exit_attempt == 'save' else []) + ['settings', 'parse']


def test_native_same_name_files_and_mixed_platform_bulk_configuration(native_workbench):
    page = native_workbench.page
    calls = []
    page.on('request', lambda request: calls.append(request.url))
    page.route('**/applicability-values', lambda route: route.fulfill(json={
        'platforms': ['美团', '京东'], 'businesses': ['到店'], 'audiences': [],
    }))
    page.evaluate('loadApplicabilityVocabulary()')
    page.evaluate("""() => {
      const input=document.querySelector('#preparation-files'), files=new DataTransfer();
      files.items.add(new File(['第一份资料正文'], 'rules.txt', {type:'text/plain',lastModified:123}));
      files.items.add(new File(['第二份资料正文'], 'rules.txt', {type:'text/plain',lastModified:123}));
      input.files=files.files;input.dispatchEvent(new Event('change'));
    }""")
    page.wait_for_function(
        "document.querySelectorAll('[data-preparation-step=\"0\"] .preparation-file[data-item-id]').length===2",
        timeout=20000,
    )
    page.get_by_role('button', name='下一步：配置资料').click()
    page.get_by_role('button', name='批量设置所选文件').click()
    editor = page.locator('.preparation-editor')
    assert editor.evaluate("e => !e.closest('.preparation-file') && Boolean(e.compareDocumentPosition(document.querySelector('[data-preparation-step=\"1\"] .preparation-files')) & Node.DOCUMENT_POSITION_FOLLOWING)")
    editor.get_by_role('checkbox', name='修改平台', exact=True).check()
    editor.get_by_label('平台范围', exact=True).select_option('specific')
    editor.get_by_label('添加已有平台', exact=True).select_option('美团')
    editor.get_by_role('checkbox', name='修改业务', exact=True).check()
    editor.get_by_label('业务范围', exact=True).select_option('specific')
    editor.get_by_label('添加已有业务', exact=True).select_option('到店')
    editor.get_by_role('button', name='保存设置').click()
    editor.wait_for(state='hidden')
    page.get_by_role('button', name='设置此文件', exact=True).nth(1).click()
    assert editor.evaluate("e => e.closest('.preparation-file') === document.querySelectorAll('[data-preparation-step=\"1\"] .preparation-file')[1]")
    editor.get_by_label('平台值（逗号分隔）', exact=True).fill('抖音')
    editor.get_by_role('button', name='保存设置').click()
    editor.wait_for(state='hidden')
    scopes = page.locator('[data-preparation-step="1"] .preparation-scope').all_text_contents()
    assert '平台：美团' in scopes[0] and '业务：到店' in scopes[0]
    assert '平台：抖音' in scopes[1] and '业务：到店' in scopes[1]
    assert not any(url.endswith('/parse') for url in calls)



def test_preview_toolbar_and_media_layout_across_formats(browser):
    web = Path(__file__).resolve().parents[2] / 'knowledge_service' / 'web'
    clip = (web.parents[1] / 'tests/docs/cases/spoken-video.mp4').read_bytes()
    items = [
        dict(id=str(index), original_name='sample.' + suffix, status='staged', options={}, metadata_version=1)
        for index, suffix in enumerate(('mp4', 'txt', 'zip', 'docx', 'pdf', 'png'))
    ]
    from base64 import b64encode
    from source_test_images import png
    from test_pdf_page_preview import pdf_bytes

    embedded = '<p>Video attachment</p><video controls src="data:video/mp4;base64,' + b64encode(clip).decode() + '"></video>'
    originals = [(clip, 'video/mp4'), (b'plain text', 'text/plain'), (b'zip', 'application/zip'),
                 (b'word', 'application/octet-stream'), (pdf_bytes(), 'application/pdf'), (png(), 'image/png')]
    page = browser.new_page(viewport={'width': 390, 'height': 640})
    page.set_default_timeout(5000)

    def route(request):
        path = request.request.url
        if path.endswith('/capabilities'):
            request.fulfill(json={'supported_extensions': ['.mp4', '.txt', '.zip', '.docx', '.pdf', '.png']})
        elif path.endswith('/original'):
            data, mime = originals[int(path.split('/')[-2])]
            request.fulfill(body=data, content_type=mime)
        elif path.endswith('/preview'):
            request.fulfill(json={'html': embedded if '/items/2/' in path else '<p>Word content</p>'})
        elif '/assets/' in path:
            asset = web / path.rsplit('/', 1)[-1]
            if asset.is_file():
                request.fulfill(path=str(asset))
            else:
                request.fulfill(status=404)
        elif '/api/' in path:
            request.fulfill(json={'id': 's', 'items': items})
        else:
            request.fulfill(content_type='text/html',
                            body='<link rel="stylesheet" href="/assets/document-preparation.css">'
                                 '<link rel="stylesheet" href="/assets/document-preview.css"><div id="host"></div>')

    page.route('http://test/**', route)
    page.goto('http://test/')
    for asset in ('source-content.js', 'document-preparation.js', 'document-preparation-view.js'):
        page.add_script_tag(path=str(web / asset))
    page.evaluate("""() => {
        localStorage.setItem('kg_preparation:local:p', 's');
        return PreparationView.mount(document.querySelector('#host'), {project: () => 'p'}).open();
    }""")
    for index, item in enumerate(items):
        page.get_by_role('button', name='原件预览', exact=True).nth(index).click()
        preview = page.get_by_role('dialog', name=item['original_name'])
        download = preview.locator('header').get_by_role('link', name='下载原件')
        download.wait_for()
        if index == 0:
            video = preview.locator('video')
            page.wait_for_function("document.querySelector('#preparation-preview video')?.readyState >= 1")
            assert video.evaluate("(node) => node.controls && node.playsInline && getComputedStyle(node).objectFit === 'contain'")
            assert video.bounding_box()['height'] < 380
        elif index == 1:
            preview.get_by_text('plain text', exact=True).wait_for()
        elif index == 2:
            video = preview.frame_locator('iframe').locator('video')
            assert video.evaluate("(node) => getComputedStyle(node).objectFit === 'contain'")
            iframe = preview.locator('iframe')
            assert 'allow-scripts' not in iframe.get_attribute('sandbox')
            assert iframe.get_attribute('allowfullscreen') is not None
            with page.expect_download() as received:
                download.click()
            assert received.value.suggested_filename == 'sample.zip'
            assert received.value.path().read_bytes() == b'zip'
        elif index == 3:
            preview.frame_locator('iframe').get_by_text('Word content', exact=True).wait_for()
        elif index == 4:
            assert preview.locator('iframe').get_attribute('src').startswith('blob:')
        else:
            page.wait_for_function("document.querySelector('#preparation-preview img')?.naturalWidth > 0")
        assert preview.evaluate('(node) => node.scrollWidth <= node.clientWidth')
        preview.get_by_role('button', name='关闭预览').click()
    page.close()


def test_failed_preparation_cannot_advance_to_publication(browser):
    web = Path(__file__).resolve().parents[2] / 'knowledge_service' / 'web'
    page = browser.new_page()
    item = dict(id='a', original_name='rule.md', status='staged', options={}, metadata_version=1)
    def route(request):
        path = request.request.url
        result = dict(id='s', items=[item])
        if path.endswith('/capabilities'): result = dict(supported_extensions=['.md'])
        elif path.endswith('/files'): result = item
        elif path.endswith('/parse'):
            item.update(status='failed', result_ready=False, error='附件识别失败，请重试')
        request.fulfill(json=result)
    page.route('http://test/api/**', route)
    page.route('http://test/', lambda r:r.fulfill(body='<div id="host"></div>', content_type='text/html'))
    page.goto('http://test/')
    page.add_script_tag(path=str(web/'document-preparation.js'))
    page.add_script_tag(path=str(web/'document-preparation-view.js'))
    page.evaluate("PreparationView.mount(document.querySelector('#host'),{project:()=> 'p'}).open()")
    page.locator('#preparation-files').set_input_files(dict(name='rule.md', mimeType='text/markdown', buffer=b'# rule'))
    page.get_by_role('button', name='下一步：配置资料').click()
    page.get_by_role('button', name='开始解析（1 份）').click()
    page.get_by_text('附件识别失败，请重试', exact=False).first.wait_for()
    assert page.get_by_role('button', name='下一步：确认处理').is_disabled()
    page.close()



@pytest.mark.parametrize('entry', ['preview', 'row', 'batch'])
def test_reparse_recovers_expired_result_without_reupload(browser, entry):
    web = Path(__file__).resolve().parents[2] / 'knowledge_service' / 'web'
    page = browser.new_page()
    page.set_default_timeout(5000)
    stale = dict(id='a', original_name='md-assets-no-manifest.zip', status='completed' if entry=='preview' else 'stale',
        result_ready=entry=='preview', options={'title':'资料标题'}, metadata_version=7)
    healthy = dict(id='b', original_name='other.md', status='completed', result_ready=True, options={}, metadata_version=2)
    calls = []
    def route(request):
        path = request.request.url
        result = dict(id='s', items=[stale] if entry=='row' else [stale, healthy])
        if path.endswith('/capabilities'):
            result = dict(supported_extensions=['.zip','.md'])
        elif path.endswith('/result'):
            request.fulfill(status=409, json={'detail':'解析器或模型已变化，请明确重新开始解析'})
            return
        elif path.endswith(('/parse', '/retry')):
            calls.append(request.request.post_data_json)
            stale.update(status='queued', result_ready=False)
        request.fulfill(json=result)
    page.route('http://test/api/**', route)
    page.route('http://test/', lambda r:r.fulfill(body='<div id="host"></div>', content_type='text/html'))
    page.goto('http://test/')
    page.evaluate("localStorage.setItem('kg_preparation:local:p','s')")
    page.add_script_tag(path=str(web/'document-preparation.js'))
    page.add_script_tag(path=str(web/'document-preparation-view.js'))
    page.evaluate("PreparationView.mount(document.querySelector('#host'),{project:()=> 'p'}).open()")
    if entry=='preview':
        page.locator('.preparation-file[data-item-id="a"]').get_by_role('button', name='查看正文与切片').click()
        page.get_by_text('解析器或模型已变化', exact=False).wait_for()
        page.get_by_role('button', name='重新解析此文件', exact=True).click()
        assert not page.locator('#preparation-preview').is_visible()
    elif entry=='row':
        page.locator('.preparation-file[data-item-id="a"]').get_by_role('button', name='重新解析', exact=True).click()
    else:
        page.get_by_role('button', name='重试失败或过期项', exact=False).click()
    page.locator('.preparation-file[data-item-id="a"][data-status="queued"]').wait_for()
    assert len(calls)==1 and calls[0]['item_ids']==['a']
    assert calls[0]['versions']=={'a':7}
    if entry!='row':
        assert page.locator('.preparation-file[data-item-id="b"][data-status="completed"]').is_visible()
    assert not page.locator('#preparation-preview').is_visible()
    page.close()



def test_filtered_ocr_notice_is_not_rendered_as_preparation_error(browser):
    page=browser.new_page();page.set_default_timeout(5000)
    web=Path(__file__).resolve().parents[2]/'knowledge_service'/'web'
    item=dict(id='a',original_name='rule.zip',status='completed',result_ready=True,options={},metadata_version=1)
    warning=dict(code='ocr_text_filtered',severity='warning',message='已保留 2 块可靠文字，1 块模糊文字未采用。')
    def route(request):
        if request.request.url.endswith('/result'):result=dict(text='可靠文字',chunks=[{'text':'可靠文字'}],warnings=[warning])
        elif request.request.url.endswith('/capabilities'):result={}
        else:result=dict(id='s',items=[item])
        request.fulfill(json=result)
    page.route('http://test/api/**',route)
    page.route('http://test/',lambda r:r.fulfill(content_type='text/html',body='<div id="host"></div>'))
    page.goto('http://test/');page.evaluate("localStorage.setItem('kg_preparation:local:p','s')")
    page.add_script_tag(path=str(web/'document-preparation.js'));page.add_script_tag(path=str(web/'document-preparation-view.js'))
    page.evaluate("PreparationView.mount(document.querySelector('#host'),{project:()=> 'p'}).open()")
    page.get_by_role('button',name='查看正文与切片').click()
    notice=page.get_by_text(warning['message'],exact=True)
    notice.wait_for();assert 'preparation-error' not in (notice.get_attribute('class') or '')
    assert page.get_by_role('button',name='重新解析此文件',exact=True).count()==0
    page.close()



@pytest.mark.parametrize('mode,button',[('documents','开始建立检索索引'),('ontology','开始知识抽取'),('discovery','开始发现候选')])
def test_publication_uses_processing_mode_and_clears_submitted_files(browser,mode,button):
    page=browser.new_page();page.set_default_timeout(5000)
    web=Path(__file__).resolve().parents[2]/'knowledge_service'/'web'
    items=[dict(id='a',original_name='pending.md',status='completed',result_ready=True,metadata_version=1,options={}),
        dict(id='b',original_name='submitted.md',status='published',metadata_version=1,options={})]
    calls=[];pending=[]
    def route(request):
        path=request.request.url;result=dict(id='s',items=items,publication_settings={'extraction_mode':mode})
        if path.endswith('/capabilities'):result={}
        elif path.endswith('/publish'):
            calls.append(request.request.post_data_json)
            pending.append((request,result))
            page.evaluate('window.publishRequests = (window.publishRequests || 0) + 1')
            return
        request.fulfill(json=result)
    page.route('http://test/api/**',route)
    page.route('http://test/',lambda r:r.fulfill(content_type='text/html',body='<div id="host"></div>'))
    page.goto('http://test/', wait_until='domcontentloaded', timeout=20000)
    page.evaluate("localStorage.setItem('kg_preparation:local:p','s')")
    page.add_script_tag(path=str(web/'document-preparation.js'));page.add_script_tag(path=str(web/'document-preparation-view.js'))
    page.evaluate("window.view=PreparationView.mount(document.querySelector('#host'),{project:()=> 'p',onPublished:r=>window.openedBatch=r.batch_id});view.open()")
    assert page.locator('.preparation-file[data-item-id="b"]').count()==0
    page.get_by_role('button',name='下一步：确认处理',exact=True).click()
    submit=page.get_by_role('button',name=button+'（1 份）',exact=True)
    status=page.locator('.preparation-submit-status')
    submit.click()
    status.wait_for()
    assert '正在创建处理批次' in status.inner_text()
    assert page.get_by_role('button',name='正在提交…',exact=True).is_disabled()
    assert page.evaluate('view.snapshot().step===3 && !window.openedBatch')
    page.wait_for_function('window.publishRequests===1')
    if mode=='discovery':
        pending.pop(0)[0].fulfill(status=409,json={'detail':'提交失败，请重试'})
        page.get_by_text('提交失败，请重试',exact=True).wait_for()
        assert status.is_hidden() and submit.is_enabled()
        submit.click()
        status.wait_for()
        page.wait_for_function('window.publishRequests===2')
    request,result=pending.pop(0)
    items[0]['status']='published'
    request.fulfill(json={'batch_id':'batch','session':result})
    page.wait_for_function('view.snapshot().step===0')
    assert page.evaluate('window.openedBatch')=='batch'
    assert status.is_hidden()
    assert page.locator('.preparation-file').count()==0
    assert page.evaluate("localStorage.getItem('kg_preparation:local:p')") is None
    assert calls[0]['item_ids']==['a']
    page.close()


def test_finished_drafts_are_not_restored_and_recovery_only_lists_pending_files(browser):
    page=browser.new_page();page.set_default_timeout(5000)
    web=Path(__file__).resolve().parents[2]/'knowledge_service'/'web'
    published=dict(id='done',original_name='done.md',status='published',options={})
    pending=dict(id='pending',original_name='continue.md',status='failed',options={})
    def route(request):
        path=request.request.url
        if path.endswith('/capabilities'):result={}
        elif path.endswith('/preparations'):result={'items':[{'id':'finished','items':[published]},{'id':'pending','items':[published,pending]}]}
        else:result={'id':'s','items':[published]}
        request.fulfill(json=result)
    page.route('http://test/api/**',route);page.route('http://test/',lambda r:r.fulfill(content_type='text/html',body='<div id="host"></div>'))
    page.goto('http://test/');page.evaluate("localStorage.setItem('kg_preparation:local:p','s')")
    page.add_script_tag(path=str(web/'document-preparation.js'));page.add_script_tag(path=str(web/'document-preparation-view.js'))
    page.evaluate("window.view=PreparationView.mount(document.querySelector('#host'),{project:()=> 'p'});view.open()")
    assert page.locator('.preparation-file').count()==0
    page.get_by_text('未提交的文件与解析进度',exact=True).click()
    page.get_by_role('button',name='continue.md · 1 份 · 查看详情',exact=True).wait_for()
    assert page.get_by_role('button',name='finished',exact=False).count()==0
    page.close()



def test_submitting_good_file_keeps_failed_upload_available_for_retry(browser):
    page=browser.new_page();page.set_default_timeout(5000)
    web=Path(__file__).resolve().parents[2]/'knowledge_service'/'web'
    items=[];attempts=0
    def route(request):
        nonlocal attempts
        path=request.request.url;result={'id':'s','items':items,'publication_settings':{'extraction_mode':'documents'}}
        if path.endswith('/capabilities'):result={'supported_extensions':['.md'],'max_file_bytes':1000000}
        elif path.endswith('/files'):
            failed=b'retry.md' in request.request.post_data_buffer
            if failed:
                attempts+=1
                if attempts==1:request.fulfill(status=422,json={'detail':'模拟上传失败'});return
            item=dict(id='b' if failed else 'a',original_name='retry.md' if failed else 'ok.md',status='staged',options={},metadata_version=1)
            items.append(item);result=item
        elif path.endswith('/parse'):items[0].update(status='completed',result_ready=True)
        elif path.endswith('/publish'):
            items[0]['status']='published';result={'batch_id':'batch','session':result}
        request.fulfill(json=result)
    page.route('http://test/api/**',route);page.route('http://test/',lambda r:r.fulfill(content_type='text/html',body='<div id="host"></div>'))
    page.goto('http://test/');page.add_script_tag(path=str(web/'document-preparation.js'));page.add_script_tag(path=str(web/'document-preparation-view.js'))
    page.evaluate("window.view=PreparationView.mount(document.querySelector('#host'),{project:()=> 'p',settings:()=>({extraction_mode:'documents'})});view.open()")
    page.locator('#preparation-files').set_input_files([{'name':name,'mimeType':'text/markdown','buffer':b'# rules'} for name in ['ok.md','retry.md']])
    page.get_by_role('button',name='重试上传',exact=True).wait_for()
    page.get_by_role('button',name='下一步：配置资料',exact=True).click()
    page.get_by_role('button',name='开始解析（1 份）',exact=True).click()
    page.get_by_role('button',name='下一步：确认处理',exact=True).click()
    page.get_by_role('button',name='开始建立检索索引（1 份）',exact=True).click()
    page.wait_for_function('view.snapshot().step===0')
    page.get_by_role('button',name='重试上传',exact=True).click()
    page.locator('.preparation-file[data-item-id="b"]').wait_for()
    assert attempts==2 and page.locator('.preparation-file[data-item-id="a"]').count()==0
    page.close()


def test_partial_parse_and_publication_allow_more_uploads_during_progress(browser):
    page = browser.new_page()
    page.set_default_timeout(5000)
    web = Path(__file__).resolve().parents[2] / 'knowledge_service' / 'web'
    items, actions, held_reads = {}, [], []
    hold_read = False
    base = 'http://preparation.test'

    def route(intercepted):
        nonlocal hold_read
        request = intercepted.request
        path = request.url
        data = {'id': 's', 'publication_settings': {'extraction_mode': 'documents'},
                'items': list(items.values())}
        if path.endswith('/capabilities'):
            data = {'supported_extensions': ['.md'], 'max_file_bytes': 1000000}
        elif path.endswith('/files'):
            name = next(name for name in ('first', 'second', 'third')
                        if f'{name}.md'.encode() in request.post_data_buffer)
            items[name] = data = {'id': name, 'original_name': f'{name}.md', 'status': 'staged',
                                  'options': {}, 'metadata_version': 1, 'chunk_version': name}
        elif path.endswith(('/parse', '/publish')):
            action = path.rsplit('/', 1)[1]
            ids = request.post_data_json['item_ids']
            actions.append((action, ids))
            for identifier in ids:
                items[identifier]['status'] = 'running' if action == 'parse' else 'published'
            if action == 'publish':
                data = {'batch_id': 'batch', 'session': data}
        elif request.method == 'GET' and path.endswith('/preparations/s') and hold_read:
            hold_read = False
            held_reads.append((intercepted, json.loads(json.dumps(data))))
            return
        intercepted.fulfill(json=data)

    page.route(base + '/api/**', route)
    page.route(base + '/', lambda r: r.fulfill(content_type='text/html', body='<div id="host"></div>'))
    try:
        page.goto(base + '/')
        page.add_script_tag(path=str(web / 'document-preparation.js'))
        page.add_script_tag(path=str(web / 'document-preparation-view.js'))
        page.evaluate("window.view=PreparationView.mount(document.querySelector('#host'),"
                      "{project:()=> 'p',settings:()=>({extraction_mode:'documents'})});view.open()")

        def upload_names(*names):
            page.locator('#preparation-files').set_input_files([
                {'name': f'{name}.md', 'mimeType': 'text/markdown', 'buffer': f'# {name}'.encode()}
                for name in names])
            page.locator(f'.preparation-file[data-item-id="{names[-1]}"]').wait_for()

        upload_names('first', 'second')
        page.get_by_role('button', name='下一步：配置资料', exact=True).click()
        page.get_by_role('checkbox', name='选择 second.md').uncheck()
        page.get_by_role('button', name='开始解析（1 份）').click()
        page.locator('.preparation-file[data-item-id="first"][data-status="running"]').wait_for()
        page.get_by_role('button', name='1  上传核对').click()
        hold_read = True
        with page.expect_request(lambda request: request.method == 'GET' and request.url.endswith('/preparations/s')):
            page.evaluate('() => { view.close(); window.poll = view.open(); }')
        upload_names('third')
        assert len(held_reads) == 1
        old_read, snapshot = held_reads.pop()
        assert [item['id'] for item in snapshot['items']] == ['first', 'second']
        old_read.fulfill(json=snapshot)
        page.evaluate('() => window.poll')
        page.locator('.preparation-file[data-item-id="third"][data-status="staged"]').wait_for()
        page.locator('.preparation-file[data-item-id="second"][data-status="staged"]').wait_for()

        items['first'].update(status='completed', result_ready=True)
        page.evaluate('() => { view.close(); return view.open(); }')
        page.get_by_role('button', name='3  解析与检查').click()
        page.get_by_role('button', name='下一步：确认处理').click()
        assert page.get_by_role('checkbox', name='选择 third.md').is_disabled()
        page.get_by_role('button', name='开始建立检索索引（1 份）').click()
        page.locator('.preparation-file[data-item-id="third"][data-status="staged"]').wait_for()
        page.get_by_role('button', name='2  配置资料').click()
        assert not page.get_by_role('checkbox', name='选择 second.md').is_checked()
        page.get_by_role('button', name='开始解析（1 份）').click()
        page.locator('.preparation-file[data-item-id="third"][data-status="running"]').wait_for()
        assert actions == [('parse', ['first']), ('publish', ['first']), ('parse', ['third'])]
        assert items['second']['status'] == 'staged'
    finally:
        page.close()


def test_rechunk_applies_current_chunk_settings_on_completed_file(browser):
    """解析完成的文件必须能按当前切片设置重新拆分（正文复用），不必重新识别。"""
    page=browser.new_page();page.set_default_timeout(5000)
    web=Path(__file__).resolve().parents[2]/'knowledge_service'/'web'
    item=dict(id='a',original_name='rules.md',status='completed',result_ready=True,
        options={'chunk_strategy':'fixed','chunk_size':1800,'chunk_overlap':200},metadata_version=3)
    calls=[]
    def route(request):
        path=request.request.url
        result=dict(id='s',items=[item],publication_settings={'extraction_mode':'documents'},settings_version=0)
        if path.endswith('/capabilities'):result=dict(supported_extensions=['.md'],max_file_bytes=1000000)
        elif path.endswith('/settings'):
            calls.append(('settings',request.request.post_data_json))
            result=dict(id='s',items=[item],settings_version=1,
                publication_settings=request.request.post_data_json.get('settings'),defaults={})
        elif path.endswith('/parse'):
            calls.append(('parse',request.request.post_data_json))
            item['status']='reused'
        request.fulfill(json=result)
    page.route('http://test/api/**',route);page.route('http://test/',lambda r:r.fulfill(content_type='text/html',body='<div id="host"></div>'))
    page.goto('http://test/');page.evaluate("localStorage.setItem('kg_preparation:local:p','s')")
    page.add_script_tag(path=str(web/'document-preparation.js'));page.add_script_tag(path=str(web/'document-preparation-view.js'))
    page.evaluate("window.view=PreparationView.mount(document.querySelector('#host'),{project:()=> 'p',"
                  "settings:()=>({extraction_mode:'documents',chunk_strategy:'fixed',chunk_size:300,chunk_overlap:50})});view.open()")
    page.get_by_role('button',name='重新拆分',exact=True).click()
    page.get_by_text('已按当前切片设置重新拆分',exact=False).first.wait_for()
    assert [name for name,_ in calls]==['settings','parse'],calls
    assert calls[0][1]['settings']['chunk_size']==300 and calls[0][1]['settings']['chunk_overlap']==50
    assert calls[1][1]['item_ids']==['a']
    assert page.locator('.preparation-file[data-item-id="a"][data-status="reused"]').is_visible()
    page.close()


def test_project_switch_resets_pending_upload_list(browser):
    """未提交的上传草稿不能被带到另一个项目（避免跨项目误入库）。"""
    page=browser.new_page();page.set_default_timeout(5000)
    web=Path(__file__).resolve().parents[2]/'knowledge_service'/'web'
    project={'id':'p'}
    items=[dict(id='a',original_name='draft.md',status='staged',options={},metadata_version=1)]
    def route(request):
        path=request.request.url
        result=dict(id='s',items=items,publication_settings={'extraction_mode':'documents'})
        if path.endswith('/capabilities'):result=dict(supported_extensions=['.md'],max_file_bytes=1000000)
        elif path.endswith('/files'):
            new=dict(id=items[-1]['id']+items[-1]['id'],original_name='draft.md',status='staged',options={},metadata_version=1)
            items.append(new);result=new
        request.fulfill(json=result)
    page.route('http://test/api/**',route);page.route('http://test/',lambda r:r.fulfill(content_type='text/html',body='<div id="host"></div>'))
    page.goto('http://test/')
    page.add_script_tag(path=str(web/'document-preparation.js'));page.add_script_tag(path=str(web/'document-preparation-view.js'))
    page.evaluate("window.__project={id:'p'};window.view=PreparationView.mount(document.querySelector('#host'),{project:()=> window.__project.id});view.open()")
    page.locator('#preparation-files').set_input_files(dict(name='draft.md',mimeType='text/markdown',buffer=b'# draft'))
    page.locator('.preparation-file[data-item-id="aa"]').wait_for()
    # 切换项目后清单必须清空，未提交内容不进入新项目。
    page.evaluate("()=>{window.__project.id='q';view.projectChanged('q');}")
    assert page.locator('#preparation-workflow .preparation-file').count()==0
    page.close()
