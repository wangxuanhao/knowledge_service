"""Real Edge UI fixtures for the shared rich reader (no parser/object-store claim)."""
import io
import base64
from pathlib import Path

from PIL import Image
from playwright.sync_api import sync_playwright

WEB = Path(__file__).resolve().parents[2] / 'knowledge_service' / 'web'
OUTPUT = WEB.parents[1] / '.benchmarks' / 'source-rich-reading'
EDGE = r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe'
HOST = 'http://rich-reader.test'


def reader_page(browser, width=1440, include_ocr=False, include_pdf=False, include_video=False, link_pdf=True,
                first_attachment_read_unavailable=False, include_oriented_image=False):
    page = browser.new_page(viewport={'width': width, 'height': 960})
    calls, errors = [], []
    page.on('pageerror', lambda error: errors.append(str(error)))
    data = io.BytesIO()
    Image.new('RGB', (960, 320), '#b6d4c9').save(data, format='PNG')
    rich = ('<h1 data-block-id="title">平台规则 · 图文原文</h1>'
            '<p data-block-id="before">BEFORE：图片前的说明，保持文档的阅读顺序。</p>'
            '<p data-block-id="picture"><img data-asset-id="good" width="960" height="320" '
            'src="/api/projects/p/source-documents/v/assets/good" alt="业务处理流程图"></p>'
            '<p data-block-id="after">AFTER：图片后的补充说明。</p>'
            '<table data-block-id="table"><thead><tr>' + '<th>很长的表格列名</th>' * 12 +
            '</tr></thead><tbody><tr>' + '<td>一项需要保留的条款说明</td>' * 12 + '</tr></tbody></table>'
            '<p><img data-asset-id="failed" src="/api/projects/p/source-documents/v/assets/failed" alt="附录图片"></p>'
            '<p><img data-asset-id="outside" src="https://outside.invalid/leak.png" alt="外部未固化图片"></p>'
            '<p>' + '后续正文。' * 800 + '</p>'
            '<p><img data-asset-id="lazy" width="960" height="320" src="/api/projects/p/source-documents/v/assets/lazy" alt="后文图片"></p>')
    if include_oriented_image:
        rotated = io.BytesIO()
        exif = Image.Exif()
        exif[274] = 6
        Image.new('RGB', (180, 72), '#b6d4c9').save(rotated, format='JPEG', exif=exif)
        rich = ('<p><img data-asset-id="oriented" width="180" height="72" '
                'src="/api/projects/p/source-documents/v/assets/oriented" alt="竖向图片"></p>') + rich
    if include_pdf:
        rich = '<span hidden data-package-pdf-list></span>' + rich
        if link_pdf:
            rich += '<p><a href="assets/manual.pdf" data-pdf-attachment-id="1">查看规则附件</a></p>'
        rich += '<p>正文后半部分。</p>' * 30
        pdf_image = io.BytesIO()
        Image.new('RGB', (680, 1500), '#ede8df').save(pdf_image, format='PNG')
    record = {'id': 'one', 'text': '已保存纯文本 BEFORE AFTER', 'metadata': {
        'title': '平台图文规则', 'source_file': 'guide.md', 'source_format': 'md',
        'status': 'completed', 'source_document_version_id': 'v'}}
    if include_video:
        record['metadata'].update(source_file='clip.mp4', source_format='mp4')
        rich = '<video data-asset-id="clip" src="/api/projects/p/source-documents/v/assets/clip"></video>'
        clip = (WEB.parents[1] / 'tests/docs/cases/spoken-video.mp4').read_bytes()

    def respond(route):
        url = route.request.url
        calls.append(url)
        path = url.split(HOST, 1)[-1]
        if path.startswith('/api/') and route.request.headers.get('authorization') != 'Bearer fixture':
            return route.fulfill(status=401, json={'detail': 'unauthorized'})
        if path.endswith('/rendered'):
            return route.fulfill(content_type='text/html; charset=utf-8', body=rich)
        if path.endswith('/assets/good/ocr'):
            return route.fulfill(json={'run': {'id': 'ocr-v1', 'status': 'completed', 'blocks': [
                {'text': '图中文字', 'x': .1, 'y': .2, 'width': .4, 'height': .2},
            ]}})
        if include_video and path.endswith('/assets/clip/asr'):
            return route.fulfill(json={'run': {'status': 'completed', 'segments': [
                {'id': 's1', 'start_ms': 4000, 'end_ms': 5000, 'normalized_text': '资料视频片段'},
            ]}})
        if include_video and path.endswith('/assets/clip'):
            return route.fulfill(content_type='video/mp4', body=clip)
        if include_oriented_image and path.endswith('/assets/oriented'):
            return route.fulfill(content_type='image/jpeg', body=rotated.getvalue())
        if '/assets/' in path:
            if path.endswith('/failed'):
                return route.fulfill(status=404, body='missing')
            return route.fulfill(content_type='image/png', body=data.getvalue())
        if path.endswith('/source'):
            return route.fulfill(content_type='text/markdown', body='# 原始 Markdown\nBEFORE AFTER')
        if path.endswith('/package'):
            return route.fulfill(content_type='application/zip', body=b'PK\x03\x04fixture-package')
        if include_pdf and path.endswith('/attachments'):
            if first_attachment_read_unavailable and sum(url.endswith('/attachments') for url in calls) == 1:
                return route.fulfill(json={'attachments': [], 'package_unavailable': True})
            return route.fulfill(json={'attachments': [{'id': 1, 'name': 'manual.pdf', 'status': 'available',
                                                         'package_path': 'assets/manual.pdf'}]})
        if include_pdf and path.endswith('/attachments/1/pdf-preview?page=1'):
            return route.fulfill(json={'page_number': 1, 'page_count': 1, 'width': 680, 'height': 1500,
                                       'mime_type': 'image/png',
                                       'image_base64': base64.b64encode(pdf_image.getvalue()).decode()})
        if '/source-documents/' in path:
            return route.fulfill(json={'original_name': 'guide.md', 'format': 'markdown',
                                       'mime_type': 'application/zip', 'version': 1,
                                       'source_text': '# 解析正文',
                                       'blocks': [{'block_id': 'before', 'type': 'paragraph',
                                                   'source_start_line': 3, 'source_end_line': 3,
                                                   'normalized_text': '解析正文片段'}],
                                       'chunks': [{'id': 'chunk-1', 'version_id': 'chunk-v1', 'text': '模型输入片段'}],
                                       'assets': [{'id': 'good', 'original_path': '流程图.png', 'status': 'completed',
                                                   'width': 960, 'height': 320}] if include_ocr else []})
        if '/records/one' in path:
            return route.fulfill(json=record)
        if '/sources' in path:
            return route.fulfill(json={'documents': [record], 'total': 1})
        if path.startswith('/api/'):
            return route.fulfill(json={'versions': [], 'assertions': [], 'runs': []})
        return route.fulfill(content_type='text/html', body='''<!doctype html><html lang="zh-CN"><head><style>
          :root{--ks-line:#d9e1e1;--ks-sunken:#f4f7f5;--ks-muted:#647875;--text:#253d3b;--panel:#fff}
          *{box-sizing:border-box}body{margin:0;font:14px/1.8 "Microsoft YaHei",sans-serif;color:#253d3b}
          button,a{font:inherit}button{cursor:pointer}.hidden{display:none}#tab-sources{padding:24px}
          .workspace-drawer{width:min(900px,100vw);height:100vh;max-height:100vh;margin:0 0 0 auto;border:1px solid #d9e1e1;padding:0}
          .workspace-drawer-heading{display:flex;justify-content:space-between;gap:12px;padding:20px;border-bottom:1px solid #d9e1e1}
          .workspace-drawer-body{padding:24px;overflow:auto;height:calc(100vh - 130px)}
          </style></head><body><select id="project"><option>p</option><option>other</option></select>
          <section id="tab-sources"><div class="source-actions-row">
          <button id="load-sources">刷新</button><button id="upload-source">上传</button></div>
          <div class="source-layout"><div id="source-list"></div><article><h3 id="source-title"></h3><div id="source-body"></div></article></div></section></body></html>''')

    page.route('**/*', respond)
    page.goto(HOST)
    page.evaluate("""() => {window.$=id=>document.getElementById(id);window.current='p';window.scope=()=>({});
      window.esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
      window.Auth={isAdmin:()=>false};window.status=()=>{};
      const original=fetch.bind(window);window.fetch=(url,options={})=>original(url,{...options,headers:{...options.headers,Authorization:'Bearer fixture'}});
      window.api=async(url,body,method='GET')=>{const r=await fetch(url,{method});if(!r.ok)throw Error('HTTP '+r.status);return r.json()};
      window.KnowledgeTabs={open:()=>{}};
      const originalCreate=URL.createObjectURL.bind(URL),originalRevoke=URL.revokeObjectURL.bind(URL);window.liveUrls=new Set();
      URL.createObjectURL=blob=>{const url=originalCreate(blob);liveUrls.add(url);return url};URL.revokeObjectURL=url=>{liveUrls.delete(url);originalRevoke(url)};
    }""")
    for name in ('library-workspace.css', 'source-reader.css', 'sources-library.css', 'document-preview.css'):
        page.add_style_tag(path=str(WEB / name))
    for name in ('display-time.js', 'workspace-drawers.js', 'source-content.js', 'source-reader.js', 'sources-view.js'):
        if (WEB / name).exists():
            page.add_script_tag(path=str(WEB / name))
    return page, calls, errors


def test_adaptive_batch_window_is_hidden_until_selected_and_round_trips_from_the_mobile_drawer():
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True, executable_path=EDGE)
        page, _, errors = reader_page(browser, width=390)
        page.set_default_timeout(8000)
        page.evaluate("""() => {
          const oldApi=window.api;
          window.Auth.isAdmin=()=>true;
          window.api=(url,body,method)=>{
            if(url==='/api/ingest/capabilities')return Promise.resolve({discovery_context:{
              default_window_tokens:18000,min_window_tokens:1024,max_window_tokens:262144}});
            if(url.endsWith('/documents/reprocess')){
              window.adaptiveSubmission=body;
              return Promise.resolve({batch:{id:'adaptive-batch'},accepted_count:1,skipped:[]});
            }
            return oldApi(url,body,method);
          };
          window.LibraryWorkspace={openBatch:options=>{window.openBatchId=options.batchId;}};
        }""")
        page.locator('#source-batch-select').click()
        page.locator('#source-list input[type="checkbox"]').check()
        page.locator('#source-batch-review').click()
        page.locator('#source-batch-confirm[open]').wait_for()
        choice = page.get_by_label('抽取范围', exact=True)
        window_limit = page.get_by_label('正文窗口上限', exact=True)
        assert choice.input_value() == 'chunks'
        assert not window_limit.is_visible()
        choice.select_option('adaptive')
        assert window_limit.is_visible() and window_limit.get_attribute('placeholder') == '18000'
        window_limit.fill('100')
        page.get_by_role('button', name='创建处理批次').click()
        assert window_limit.get_attribute('aria-invalid') == 'true'
        assert page.evaluate('window.adaptiveSubmission === undefined')
        window_limit.fill('24000')
        page.get_by_role('button', name='创建处理批次').click()
        page.wait_for_function("window.openBatchId === 'adaptive-batch'")
        assert page.evaluate('window.adaptiveSubmission.extraction_window_tokens') == 24000
        assert page.evaluate('window.adaptiveSubmission.extraction_context') == 'adaptive'
        assert not errors
        browser.close()


def test_library_reads_video_transcript_without_opening_a_second_reader():
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True, executable_path=EDGE)
        page, calls, errors = reader_page(browser, width=390, include_video=True)
        page.set_default_timeout(5000)
        page.locator('.source-item').click()
        body = page.locator('#source-detail-drawer #source-body')
        body.get_by_text('语音转写', exact=True).click()
        body.get_by_role('button', name='00:04 资料视频片段').click()
        page.wait_for_function("Math.abs(document.querySelector('#source-body video').currentTime - 4) < 0.01")
        assert body.locator('video').evaluate("(node) => getComputedStyle(node).objectFit === 'contain'")
        assert not page.locator('#source-reader').is_visible()
        assert sum(path.endswith('/asr') for path in calls) == 1
        assert not errors
        browser.close()


def test_library_opens_unlinked_pdf_from_package_list():
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True, executable_path=EDGE)
        page, calls, errors = reader_page(browser, include_pdf=True, link_pdf=False,
                                          first_attachment_read_unavailable=True)
        page.set_default_timeout(5000)
        page.locator('.source-item').click()
        drawer = page.locator('#source-detail-drawer')
        disclosure = drawer.get_by_text('包内附件', exact=True)
        disclosure.wait_for()
        assert not any(url.endswith('/attachments') for url in calls)
        disclosure.click()
        drawer.get_by_text('无法读取包内附件，请重新展开重试。', exact=True).wait_for()
        disclosure.click()
        disclosure.click()
        drawer.get_by_role('button', name='查看 manual.pdf', exact=True).click()
        drawer.get_by_role('dialog', name='PDF 附件').get_by_role(
            'img', name='manual.pdf · 第 1 页').wait_for()
        assert sum(url.endswith('/attachments') for url in calls) == 2
        assert not errors
        browser.close()


def test_library_body_and_pdf_pane_scroll_independently():
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True, executable_path=EDGE)
        page, _, errors = reader_page(browser, include_pdf=True)
        page.set_default_timeout(5000)
        page.locator('.source-item').click()
        drawer = page.locator('#source-detail-drawer')
        link = drawer.get_by_role('link', name='查看规则附件', exact=True)
        link.scroll_into_view_if_needed()
        article = drawer.locator('.source-pdf-article')
        assert article.evaluate('node => node.scrollHeight > node.clientHeight')
        before = link.bounding_box()['y']
        link.click()
        pane = drawer.get_by_role('dialog', name='PDF 附件')
        preview = pane.get_by_role('img', name='manual.pdf · 第 1 页')
        preview.wait_for()
        assert pane.evaluate("element => element.matches(':modal')")
        pane.get_by_role('button', name='对照正文', exact=True).click()
        assert not pane.evaluate("element => element.matches(':modal')")
        page.wait_for_function("document.querySelector('.source-pdf-attachments img').naturalHeight === 1500")
        surface = pane.locator('.source-pdf-attachment-body')
        surface.evaluate('node => {node.scrollTop = 120;}')
        assert surface.evaluate('node => node.scrollTop > 0')
        assert abs(link.bounding_box()['y'] - before) <= 2
        pane.get_by_role('button', name='关闭附件预览').click()
        assert link.evaluate('node => node === document.activeElement')
        assert abs(link.bounding_box()['y'] - before) <= 2
        assert not errors
        browser.close()


def test_library_shows_parsing_alongside_rich_and_plain_reading():
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True, executable_path=EDGE)
        page, calls, errors = reader_page(browser, width=390, include_ocr=True)
        page.set_default_timeout(3000)
        page.locator('.source-item').click()
        drawer = page.locator('#source-detail-drawer')
        body = drawer.locator('#source-body')
        body.locator('h1').wait_for()
        assert not any(url.endswith('/source-documents/v') for url in calls)
        parsed = drawer.get_by_role('button', name='解析', exact=True)
        parsed.click()
        body.get_by_text('解析正文片段', exact=True).wait_for()
        body.locator('summary').filter(has_text='chunk-1').click()
        assert body.get_by_text('模型输入片段', exact=True).is_visible()
        assert parsed.get_attribute('aria-pressed') == 'true'
        assert drawer.is_visible() and page.locator('#source-reader').is_hidden()
        body.get_by_role('button', name='定位原图文字 1').click()
        body.locator('.source-region-focus').wait_for()
        assert drawer.is_visible() and page.locator('#source-reader').is_hidden()
        drawer.get_by_role('button', name='纯文本', exact=True).click()
        assert body.inner_text() == '已保存纯文本 BEFORE AFTER'
        drawer.get_by_role('button', name='图文', exact=True).click()
        body.locator('h1').wait_for()
        assert drawer.evaluate('(node) => node.scrollWidth <= node.clientWidth + 1')
        assert not errors
        browser.close()


def test_library_rich_reading_widths_zoom_and_fallback():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True, executable_path=EDGE,
                                         args=['--disable-gpu', '--disable-gpu-compositing'])
        for width in (1440, 768, 390):
            page, calls, errors = reader_page(browser, width)
            page.locator('.source-item').click()
            body = page.locator('#source-body')
            body.locator('h1').wait_for()
            image = body.locator('img[data-asset-id="good"]')
            page.wait_for_function("document.querySelector('img[data-asset-id=good]').naturalWidth===960")
            assert body.locator('[data-block-id="before"]').evaluate('(n)=>n.getBoundingClientRect().top') < image.evaluate('(n)=>n.getBoundingClientRect().top')
            assert image.evaluate('(n)=>n.getBoundingClientRect().bottom') < body.locator('[data-block-id="after"]').evaluate('(n)=>n.getBoundingClientRect().top')
            assert image.evaluate('(n)=>n.naturalHeight') == 320
            assert not any('outside.invalid' in url for url in calls), 'external image must not issue a browser request'
            assert not any('/assets/lazy' in url for url in calls), 'offscreen image stays lazy'
            opener = image.locator('..')
            opener.click()
            zoom = page.get_by_role('dialog', name='图片全屏查看')
            assert zoom.is_visible()
            assert zoom.locator('img').evaluate('(n)=>n.naturalWidth') == 960
            assert page.evaluate('liveUrls.size') == 2
            page.keyboard.press('Escape')
            assert not zoom.count()
            assert opener.evaluate('(n)=>n===document.activeElement')
            assert page.evaluate('liveUrls.size') == 1
            page.screenshot(path=str(OUTPUT / f'library-rich-{width}.png'), full_page=True)
            failed = body.locator('img[data-asset-id="failed"]')
            # A fast 404 already hides the image; its visible wrapper retains the
            # failure message and is the stable scroll target in either state.
            failed.locator('../..').scroll_into_view_if_needed()
            body.get_by_text('图片读取失败', exact=False).wait_for()
            assert '附录图片' in body.inner_text()
            assert page.locator('#source-detail-drawer').evaluate('(n)=>n.scrollWidth<=n.clientWidth+1')
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+1')
            page.get_by_role('button', name='纯文本', exact=True).click()
            assert body.inner_text() == '已保存纯文本 BEFORE AFTER'
            assert page.evaluate('liveUrls.size') == 0
            page.get_by_role('button', name='图文', exact=True).click()
            body.locator('h1').wait_for()
            page.get_by_role('button', name='关闭 ×', exact=True).first.click()
            assert page.evaluate('liveUrls.size') == 0
            assert errors == []
            page.close()
        browser.close()


def test_library_images_fit_proportionally_without_enlarging_originals():
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True, executable_path=EDGE,
                                         args=['--disable-gpu', '--disable-gpu-compositing'])
        for width in (1440, 390):
            page, _, errors = reader_page(browser, width, include_oriented_image=True)
            page.evaluate("""() => { const read = fetch;
                window.fetch = (url, options) => String(url).endsWith('/assets/oriented')
                    ? new Promise(resolve => { window.releaseImage = () => resolve(read(url, options)); })
                    : read(url, options);
            }""")
            page.locator('.source-item').click()
            body = page.locator('#source-body')
            small = body.locator('img[data-asset-id="oriented"]')
            wide = body.locator('img[data-asset-id="good"]')
            page.wait_for_function("typeof window.releaseImage === 'function'")
            assert small.evaluate('(img) => img.clientWidth') == 180
            page.evaluate('releaseImage()')
            page.wait_for_function("document.querySelector('img[data-asset-id=oriented]')?.naturalWidth === 72")
            page.wait_for_function("document.querySelector('img[data-asset-id=good]')?.naturalWidth === 960")
            dimensions = '(img) => [img.clientWidth, img.clientHeight]'
            small_size = small.evaluate(dimensions)
            wide_width, wide_height = wide.evaluate(dimensions)
            assert 0 < wide_width <= min(960, body.evaluate('(n) => n.clientWidth'))
            assert abs(wide_width / 3 - wide_height) <= 1

            small.locator('..').click()
            zoom = page.get_by_role('dialog', name='图片全屏查看')
            zoom_image = zoom.locator('img')
            page.wait_for_function("document.querySelector('.source-image-viewport img')?.naturalWidth === 72")
            zoom_size = zoom_image.evaluate(dimensions)
            assert (small_size, zoom_size) == ([72, 180], [72, 180]), (width, small_size, zoom_size)
            scale = zoom.get_by_role('slider', name='图片缩放比例')
            scale.fill('200')
            assert zoom_image.evaluate(dimensions) == [144, 360]
            zoom.get_by_role('button', name='原始比例').click()
            assert zoom_image.evaluate(dimensions) == [72, 180]
            page.keyboard.press('Escape')
            assert errors == []
            page.close()
        browser.close()


def test_fixed_reader_downloads_and_late_read_cancellation():
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True, executable_path=EDGE)
        page, calls, errors = reader_page(browser)
        page.evaluate("SourceReader.open({projectId:'p',versionId:'v'})")
        page.locator('.source-reader-body h1').wait_for()
        page.get_by_role('button', name='原始视图', exact=True).click()
        with page.expect_download() as download:
            page.get_by_role('link', name='下载当前 Markdown', exact=True).click()
        assert download.value.suggested_filename == 'guide.md'
        with page.expect_download() as package:
            page.get_by_role('link', name='下载原始 ZIP 知识包', exact=True).click()
        assert package.value.suggested_filename == 'guide.zip'
        assert any(url.endswith('/package') for url in calls)
        page.keyboard.press('Escape')
        page.wait_for_function("!document.getElementById('source-reader').open && liveUrls.size===0")
        assert page.evaluate('liveUrls.size') == 0
        # Deliberately ignore abort to prove stale responses cannot repaint a closed drawer.
        page.evaluate("""() => {const previous=fetch;window.fetch=(url,options)=>String(url).endsWith('/rendered')?new Promise(resolve=>{window.lateRead={resolve,signal:options.signal}}):previous(url,options)}""")
        page.locator('.source-item').click()
        page.wait_for_function('Boolean(window.lateRead)')
        page.get_by_role('button', name='关闭 ×', exact=True).first.click()
        assert page.evaluate('lateRead.signal.aborted')
        page.evaluate("lateRead.resolve(new Response('<p>STALE CONTENT</p>',{status:200}))")
        page.wait_for_timeout(100)
        assert page.locator('#source-body').inner_text() == ''
        assert page.evaluate('liveUrls.size') == 0
        assert errors == []
        browser.close()


def test_late_image_blob_is_discarded_on_project_change_and_binary_view_is_labeled():
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True, executable_path=EDGE)
        page, calls, errors = reader_page(browser)
        page.evaluate("""() => {const previous=fetch;window.fetch=(url,options)=>String(url).endsWith('/assets/good')?
          new Promise(resolve=>{window.lateImage={resolve,signal:options.signal}}):previous(url,options)}""")
        page.locator('.source-item').click()
        page.wait_for_function('Boolean(window.lateImage)')
        page.evaluate("current='other';document.getElementById('project').dispatchEvent(new Event('change'))")
        assert page.evaluate('lateImage.signal.aborted')
        page.evaluate("lateImage.resolve(new Response(new Blob(['late-image'],{type:'image/png'}),{status:200}))")
        page.wait_for_timeout(100)
        assert page.locator('#source-body').inner_text() == ''
        assert page.evaluate('liveUrls.size') == 0
        page.route('**/source-documents/binary', lambda route: route.fulfill(json={
            'original_name': 'guide.pdf', 'format': 'pdf', 'mime_type': 'application/pdf',
            'source_text': '来自 PDF 的解析正文', 'blocks': [], 'assets': []}))
        png = io.BytesIO()
        Image.new('RGB', (300, 400), '#1c63b7').save(png, 'PNG')
        def pdf_page(route):
            calls.append(route.request.url)
            assert route.request.headers.get('authorization') == 'Bearer fixture'
            number = int(route.request.url.rsplit('=', 1)[-1])
            return route.fulfill(json={'page_number': number, 'page_count': 2,
                'page_width': 300, 'page_height': 400, 'width': 300, 'height': 400,
                'mime_type': 'image/png', 'image_base64': base64.b64encode(png.getvalue()).decode()})
        page.route('**/source-documents/binary/pdf-preview?*', pdf_page)
        page.evaluate("SourceReader.open({projectId:'other',versionId:'binary'})")
        page.locator('#source-reader').wait_for()
        page.wait_for_function("document.querySelector('.source-pdf-page img')?.naturalWidth===300")
        assert page.locator('.source-pdf-page img').evaluate('(n)=>n.naturalHeight') == 400
        page.get_by_role('button', name='下一页', exact=True).click()
        page.wait_for_function("document.querySelector('.source-pdf-page img')?.alt.includes('第 2 页')")
        assert page.get_by_role('button', name='下一页', exact=True).is_disabled()
        assert page.evaluate('liveUrls.size') == 1, 'page replacement releases its previous PNG URL'
        assert sum('/binary/pdf-preview?' in url for url in calls) == 2
        preview_reads = sum(url.endswith('/binary/source') for url in calls)
        assert preview_reads == 0, 'page preview does not decode or embed PDF bytes'
        page.get_by_role('button', name='原始视图', exact=True).click()
        page.get_by_text('下方是解析后的正文；原始二进制文件请通过下载入口查看。', exact=True).wait_for()
        assert page.locator('.source-reader-body pre').inner_text() == '来自 PDF 的解析正文'
        assert page.locator('.source-reader-body iframe,.source-reader-body embed').count() == 0
        assert sum(url.endswith('/binary/source') for url in calls) == preview_reads, 'raw view must not fetch/decode PDF bytes as text'
        page.keyboard.press('Escape')
        page.wait_for_function('liveUrls.size===0')
        assert errors == []
        browser.close()


if __name__ == '__main__':
    test_library_rich_reading_widths_zoom_and_fallback()
    test_fixed_reader_downloads_and_late_read_cancellation()
    test_late_image_blob_is_discarded_on_project_change_and_binary_view_is_labeled()
    print('source rich reading browser fixtures passed')
