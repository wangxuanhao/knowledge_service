"""Real DOM source navigation with immutable, character-level evidence mappings."""
import json
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright
from test_chunk_preview_ui import browser

WEB = Path(__file__).resolve().parents[2] / 'knowledge_service' / 'web'


def test_reader_locates_entity_without_painting_whole_blocks(tmp_path):
    prefix = '开头😀同样提到《电子商务法》，但不是本条证据。'
    evidence = '根据《电子商务法》处理投诉。'
    paragraph = prefix + ' ' + evidence + ' 后续无关说明。'
    start = paragraph.index(evidence)
    end = start + len(evidence)
    chunk_text = '# 平台规则\n\n' + paragraph
    chunk_start = chunk_text.index(paragraph)
    mapped = dict(block_id='evidence', chunk_version_id='chunk-v',
                  block_start_char=start, block_end_char=end,
                  chunk_start_char=chunk_start + start, chunk_end_char=chunk_start + end)
    doc = dict(original_name='投诉须知.md', version=1, sha256='fixed-hash',
               blocks=[dict(block_id='evidence', type='paragraph', normalized_text=paragraph,
                            source_start_line=3, source_end_line=3)], assets=[],
               chunks=[dict(id='model-chunk', version_id='chunk-v', text=chunk_text,
                            metadata={'article_number': '第十五条'}, spans=[mapped])])
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True, executable_path=
            r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
            args=['--disable-gpu', '--disable-gpu-compositing'])
        page = browser.new_page(viewport={'width': 1280, 'height': 800})

        def respond(route):
            path = route.request.url.split('reader.test', 1)[-1]
            if path.endswith('/rendered'):
                route.fulfill(content_type='text/html', body=
                    '<p>无关开头</p>' * 30 + '<p data-block-id="evidence">' + prefix +
                    ' 根据<strong>《电子商务法》</strong>处理投诉。 后续无关说明。</p>' + '<p>无关末尾</p>' * 30)
            elif path.endswith('/source'):
                route.fulfill(content_type='text/plain; charset=utf-8', body='# 投诉须知\n\n' + paragraph)
            elif '/source-documents/' in path:
                route.fulfill(json=doc)
            else:
                route.fulfill(content_type='text/html', body='<button>打开</button>')

        page.route('http://reader.test/**', respond)
        page.goto('http://reader.test/')
        page.add_style_tag(path=str(WEB / 'source-reader.css'))
        page.add_script_tag(path=str(WEB / 'source-content.js'))
        page.add_script_tag(path=str(WEB / 'source-reader.js'))
        page.evaluate('(options)=>SourceReader.open(options)', dict(projectId='p', versionId='v',
                      focusText='《电子商务法》', location=dict(document_version_id='v', status='available',
                      precision='evidence', spans=[mapped])))
        marks = page.locator('.source-reader-body mark')
        assert marks.count() == 1, 'only the selected entity occurrence should be marked'
        assert marks.inner_text() == '《电子商务法》'
        assert page.locator('#source-reader > .source-reader-note').inner_text().startswith('第十五条 · 固定版本')
        assert page.locator('p.source-highlight,section.source-highlight').count() == 0, 'no whole paragraph yellow'
        assert marks.evaluate('(n)=>{const r=n.getBoundingClientRect(),b=n.closest("article").getBoundingClientRect();return r.top>=b.top&&r.bottom<=b.bottom;}')
        page.get_by_role('button', name='解析视图').click()
        page.locator('.source-parsed-block[open]').wait_for()
        chunk = page.locator('details[data-chunk-version-id="chunk-v"]')
        assert chunk.get_attribute('open') is not None
        assert chunk.locator('summary').inner_text() == '第十五条'
        assert chunk.locator('mark').inner_text() == '《电子商务法》'
        assert page.locator('section[data-block-id="evidence"] mark').inner_text() == '《电子商务法》'
        page.screenshot(path=str(tmp_path / 'source-reader-exact-parsed.png'))
        page.get_by_role('button', name='原始视图').click()
        page.get_by_role('link', name='下载固定版本原文件').wait_for()
        assert '投诉须知' in page.locator('.source-reader-body').inner_text()
        browser.close()


def test_reader_tabs_wait_until_initial_source_metadata_is_ready():
    doc = dict(original_name='规则.md', version=1, sha256='fixed', assets=[], chunks=[],
               blocks=[dict(block_id='body', type='paragraph', normalized_text='已加载正文',
                            source_start_line=1, source_end_line=1)])
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True, executable_path=
            r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe')
        page = browser.new_page()

        def respond(route):
            if route.request.url.endswith('/rendered'):
                route.fulfill(content_type='text/html', body='<p>已加载正文</p>')
            elif '/source-documents/' in route.request.url:
                route.fulfill(json=doc)
            else:
                route.fulfill(content_type='text/html', body='<button>打开</button>')

        page.route('http://reader.test/**', respond)
        page.goto('http://reader.test/')
        page.add_script_tag(path=str(WEB / 'source-content.js'))
        page.add_script_tag(path=str(WEB / 'source-reader.js'))
        page.evaluate('''doc => {
            const originalFetch = window.fetch.bind(window);
            window.fetch = (url, ...args) => {
                if (String(url).endsWith('/source-documents/v') && !window.metadataReleased) {
                    return new Promise(resolve => {
                        window.releaseMetadata = () => {
                            window.metadataReleased = true;
                            resolve(new Response(JSON.stringify(doc), {
                                headers: {'Content-Type': 'application/json'}
                            }));
                        };
                    });
                }
                return originalFetch(url, ...args);
            };
            void SourceReader.open({projectId: 'p', versionId: 'v'});
        }''', doc)
        parsed = page.get_by_role('button', name='解析视图', exact=True)
        assert parsed.is_disabled(), 'view clicks must wait for their source-specific handlers'
        page.evaluate('window.releaseMetadata()')
        parsed.click()
        page.locator('.source-parsed-block').wait_for()
        assert parsed.get_attribute('aria-pressed') == 'true'
        assert '已加载正文' in page.locator('.source-reader-body').inner_text()
        browser.close()


@pytest.mark.parametrize('chunk_version_id', [None, 'frozen-chunk'])
def test_reader_initial_parsed_view_reuses_matching_source(browser, chunk_version_id):
    page = browser.new_page()
    base = 'http://reader.test/api/projects/p/source-documents/v'
    reads = []

    def respond(route):
        url = route.request.url
        if url == base or url.startswith(base + '?'):
            reads.append(url.removeprefix(base))
            return route.fulfill(json=dict(original_name='规则.md', assets=[], chunks=[], blocks=[
                dict(block_id='body', kind='paragraph', normalized_text=f'正文 {len(reads)}')]))
        if url == base + '/rendered':
            return route.fulfill(content_type='text/html', body='<p>图文正文</p>')
        return route.fulfill(content_type='text/html', body='<button>打开</button>')

    page.route('http://reader.test/**', respond)
    page.goto('http://reader.test/')
    page.add_script_tag(path=str(WEB / 'source-content.js'))
    page.add_script_tag(path=str(WEB / 'source-reader.js'))
    location = {'tab': 'parsed'}
    if chunk_version_id:
        location['chunk_version_id'] = chunk_version_id
    page.evaluate('(options)=>SourceReader.open(options)', dict(projectId='p', versionId='v', location=location))
    expected_reads = ['?chunk_version_id=frozen-chunk'] if chunk_version_id else ['']
    assert reads == expected_reads
    assert page.locator('.source-parsed-block pre').inner_text() == f'正文 {len(expected_reads)}'
    page.get_by_role('button', name='阅读视图').click()
    page.get_by_text('图文正文').wait_for()
    page.get_by_role('button', name='解析视图').click()
    page.locator('.source-parsed-block pre').wait_for()
    assert reads == [*expected_reads, expected_reads[-1]]
    assert page.locator('.source-parsed-block pre').inner_text() == f'正文 {len(expected_reads) + 1}'
    page.close()


def test_reader_uses_each_assertion_verified_range_with_the_same_quote(browser):
    page = browser.new_page()
    page.set_default_timeout(5000)
    quote = '处置措施'
    sections = ['规则标题', '前一份说明涉及处置措施。', '后一份说明也涉及处置措施。']
    spans = []
    offset = 0
    for index, text in enumerate(sections):
        spans.append(dict(block_id=f'block-{index}', chunk_version_id='chunk-v',
                          chunk_start_char=offset, chunk_end_char=offset + len(text),
                          block_start_char=0, block_end_char=len(text)))
        offset += len(text) + 1
    doc = dict(original_name='规则.md', assets=[], blocks=[
        dict(block_id=f'block-{index}', normalized_text=text)
        for index, text in enumerate(sections)])

    def location(index):
        span = spans[index]
        start = sections[index].index(quote)
        return dict(document_version_id='v', status='available', precision='evidence', spans=[{
            **span, 'chunk_start_char': span['chunk_start_char'] + start,
            'chunk_end_char': span['chunk_start_char'] + start + len(quote),
            'block_start_char': start, 'block_end_char': start + len(quote),
        }])

    def respond(route):
        url = route.request.url
        if url.endswith('/rendered'):
            return route.fulfill(content_type='text/html', body=''.join(
                f'<p data-block-id="block-{index}">{text}</p>' for index, text in enumerate(sections)))
        if '/locate?' in url:
            return route.fulfill(json={'status':'available', 'spans':spans})
        if url.endswith(('/source-documents/v', '/source-documents/v?chunk_version_id=chunk-v')):
            return route.fulfill(json=doc)
        if url.endswith('/assertions/first/evidence'):
            return route.fulfill(json={'source_location':location(1), 'location':{'mode':'exact'}})
        if url.endswith('/assertions/second/evidence'):
            return route.fulfill(json={'source_location':location(2), 'location':{'mode':'exact'}})
        if url.endswith('/assertions/unverified/evidence'):
            source = dict(document_version_id='v', status='available', precision='chunk', spans=spans)
            return route.fulfill(json={'source_location':source, 'location':{'mode':'chunk'}})
        if url.endswith('/assertions/mismatched/evidence'):
            return route.fulfill(json={'source_location':{**location(2), 'document_version_id':'other-v'},
                                       'location':{'mode':'exact'}})
        return route.fulfill(content_type='text/html', body='<button>打开</button>')

    page.route('http://reader.test/**', respond)
    page.goto('http://reader.test/')
    page.add_script_tag(path=str(WEB / 'source-content.js'))
    page.add_script_tag(path=str(WEB / 'source-reader.js'))
    marks = page.locator('.source-reader-body mark')
    for assertion_id, block_id in [('first', 'block-1'), ('second', 'block-2')]:
        page.evaluate('(options)=>SourceReader.open(options)', dict(projectId='p', versionId='v',
                      assertionId=assertion_id, focusText=quote))
        assert marks.all_inner_texts() == [quote]
        assert marks.evaluate('(mark)=>mark.parentElement.dataset.blockId') == block_id
    page.evaluate('(options)=>SourceReader.open(options)', dict(projectId='p', versionId='v',
                  assertionId='second', chunkVersionId='chunk-v', focusText=quote))
    assert marks.evaluate('(mark)=>mark.parentElement.dataset.blockId') == 'block-2'
    for assertion_id, message in [('unverified', '未核验精确引文位置'), ('mismatched', '未找到证据位置')]:
        page.evaluate('(options)=>SourceReader.open(options)', dict(projectId='p', versionId='v',
                      assertionId=assertion_id, focusText=quote))
        assert marks.count() == 0
        assert message in page.locator('.source-reader-note').first.inner_text()
        assert sections[0] in page.locator('.source-reader-body').inner_text()
    page.close()


@pytest.mark.parametrize('missing_step', ['metadata', 'locate', 'rendered'])
def test_reader_preserves_frozen_evidence_when_source_read_returns_404(browser, missing_step):
    page = browser.new_page()
    page.set_default_timeout(5000)
    base = '/api/projects/p/source-documents/frozen-v1'
    quote = '保存的引文 <img src=x>。'

    def respond(route):
        url = route.request.url
        if url.endswith(base):
            if missing_step == 'metadata':
                return route.fulfill(status=404, json={'detail':'源版本不存在'})
            return route.fulfill(json={'original_name':'平台规则.md', 'assets':[], 'blocks':[]})
        if url.endswith('/assertions/a1/evidence'):
            if missing_step == 'locate':
                return route.fulfill(status=404, json={'detail':'定位不存在'})
            return route.fulfill(json={'source_location':{'document_version_id':'frozen-v1',
                'status':'available', 'precision':'chunk', 'spans':[]}, 'location':{'mode':'chunk'}})
        if url.endswith(base + '/rendered'):
            if missing_step == 'rendered':
                return route.fulfill(status=404, json={'detail':'原文内容不存在'})
            return route.fulfill(content_type='text/html', body='<p>已打开固定版本正文</p>')
        return route.fulfill(content_type='text/html', body='<button>打开</button>')

    page.route('http://reader.test/**', respond)
    page.goto('http://reader.test/')
    page.add_script_tag(path=str(WEB / 'source-content.js'))
    page.add_script_tag(path=str(WEB / 'source-reader.js'))
    page.evaluate('(options)=>SourceReader.open(options)', dict(projectId='p', versionId='frozen-v1',
                  assertionId='a1', fallbackEvidence=dict(documentTitle='平台规则.md',
                  documentVersionId='receipt-v1', quote=quote)))
    if missing_step == 'locate':
        assert '已打开固定版本正文' in page.locator('.source-reader-body').inner_text()
        assert '未找到证据位置' in page.locator('.source-reader-note').first.inner_text()
    else:
        assert page.locator('.source-reader-body pre').inner_text() == quote
        assert '已保存引文' in page.locator('.source-reader-body').inner_text()
        assert page.locator('.source-reader-body img').count() == 0
    page.close()


if __name__ == '__main__':
    import sys
    output = Path(sys.argv[1]) if len(sys.argv) > 1 else Path('.benchmarks/source-reader-location')
    output.mkdir(parents=True, exist_ok=True)
    test_reader_locates_entity_without_painting_whole_blocks(output)
    print(json.dumps({'source_reader_entity_location': 'passed'}))



@pytest.mark.parametrize('video_bytes', [None, 26_000_000], ids=['standard', 'over-25-mb'])
def test_standalone_video_transcript_seeks_in_the_reading_view(browser, video_bytes):
    page = browser.new_page()
    page.set_default_timeout(5000)
    clip = (WEB.parents[1] / 'tests/docs/cases/spoken-video.mp4').read_bytes()
    if video_bytes is not None:
        # A valid MP4 free-space box increases the file size without altering its tracks.
        padding = video_bytes - len(clip)
        clip += padding.to_bytes(4, 'big') + b'free' + bytes(padding - 8)
    url = '/api/projects/p/source-documents/v'
    asset = dict(id='clip', kind='local', status='available', provenance={'media_type': 'video'})
    doc = dict(original_name='clip.mp4', version=1, sha256='hash', assets=[asset], blocks=[], chunks=[])

    def route(request):
        path = request.request.url
        if path.endswith('/rendered'):
            request.fulfill(content_type='text/html', body=f'<video data-asset-id="clip" src="{url}/assets/clip"></video>')
        elif path.endswith('/asr'):
            request.fulfill(json={'run': {'status': 'completed', 'segments': [
                {'id': 's1', 'start_ms': 4000, 'end_ms': 5500, 'normalized_text': '语音片段'}
            ]}})
        elif path.endswith('/assets/clip'):
            request.fulfill(content_type='video/mp4', body=clip)
        elif path.endswith(url):
            request.fulfill(json=doc)
        else:
            request.fulfill(content_type='text/html', body='<body></body>')

    page.route('http://127.0.0.1/**', route)
    page.goto('http://127.0.0.1/')
    page.add_script_tag(path=str(WEB / 'source-content.js'))
    page.add_script_tag(path=str(WEB / 'source-reader.js'))
    page.evaluate('SourceReader.open({projectId:"p",versionId:"v"})')
    reader = page.get_by_role('dialog', name='clip.mp4')
    reader.locator('header').get_by_role('link', name='下载原件').wait_for()
    reader.get_by_text('语音转写', exact=True).click()
    reader.get_by_role('button', name='00:04 语音片段').click()
    page.wait_for_function("Math.abs(document.querySelector('#source-reader video').currentTime - 4) < 0.01")
    assert reader.get_by_role('button', name='阅读视图').get_attribute('aria-pressed') == 'true'
    video = reader.locator('video')
    assert video.is_visible()
    video.evaluate('(player) => { player.muted = true; return player.play(); }')
    page.wait_for_function("document.querySelector('#source-reader video').currentTime > 4.2")
    page.close()


def test_reader_can_switch_independent_video_locations_in_one_chunk(browser):
    page=browser.new_page()
    page.set_default_timeout(5000)
    assets=[dict(id='v'+str(i),kind='local',status='available',original_path='clip'+str(i)+'.mp4',
        provenance={'media_type':'video'}) for i in range(2)]
    doc=dict(original_name='mixed.md',version=1,sha256='hash',assets=assets,blocks=[],chunks=[])
    def route(request):
        path=request.request.url
        if path.endswith('/rendered'):
            request.fulfill(content_type='text/html',body=''.join('<video controls data-asset-id="'+a['id']+'" data-asset-url="/api/projects/p/source-documents/v/assets/'+a['id']+'"></video>' for a in assets))
        elif '/assets/' in path:request.fulfill(content_type='video/mp4',body=b'')
        elif '/source-documents/' in path:request.fulfill(json=doc)
        else:request.fulfill(content_type='text/html',body='<body></body>')
    page.route('http://test/**',route);page.goto('http://test/')
    page.add_script_tag(path=str(WEB/'source-content.js'))
    page.add_script_tag(path=str(WEB/'source-reader.js'))
    page.evaluate("""() => {
      window.seeks=[];const create=SourceContent.createSession;
      SourceContent.createSession=options=>{const session=create(options),seek=session.seekVideo;
        session.seekVideo=(...args)=>{window.seeks.push(args);return seek(...args);};return session;};
    }""")
    groups=[dict(source_kind='video_asr',asset_id='v'+str(i),asr_run_id='r'+str(i),
        start_ms=100+i*40000,end_ms=900+i*40000,boxes=[],segments=[]) for i in range(2)]
    page.evaluate('location=>SourceReader.open({projectId:"p",versionId:"v",location})',
        dict(status='available',spans=[],asset_id=None,media_locations=groups))
    page.get_by_role('button',name='定位视频 2',exact=False).click()
    page.wait_for_function('window.seeks.some(s=>s[0]==="v1"&&s[1]===40100)')
    assert page.get_by_role('button',name='定位视频 1',exact=False).is_visible()
    page.close()



def test_reader_shows_filtered_ocr_as_completed_with_notice(browser):
    from source_test_images import png
    page=browser.new_page();page.set_default_timeout(5000)
    asset=dict(id='image',kind='local',status='completed',original_path='photo.png',width=8,height=8,provenance={})
    blocks=[dict(id='b'+str(i),text=text,normalized_text=text,confidence=.95,x=.1,y=.1,width=.5,height=.5)
        for i,text in enumerate(['可靠文字','有效规则'])]
    run=dict(id='run',status='completed',average_confidence=.95,blocks=blocks,
        processing_details={'quality':{'accepted_blocks':2,'discarded_blocks':1,'review_recommended':True}})
    doc=dict(original_name='rule.md',version=1,sha256='hash',assets=[asset],blocks=[],chunks=[])
    def route(request):
        path=request.request.url
        if path.endswith('/rendered'):request.fulfill(content_type='text/html',body='<p>正文</p>')
        elif path.endswith('/ocr'):request.fulfill(json={'run':run,'runs':[run],'blocks':blocks})
        elif path.endswith('/assets/image'):request.fulfill(content_type='image/png',body=png())
        elif '/source-documents/' in path:request.fulfill(json=doc)
        else:request.fulfill(content_type='text/html',body='<body></body>')
    page.route('http://test/**',route);page.goto('http://test/')
    page.add_script_tag(path=str(WEB/'source-content.js'));page.add_script_tag(path=str(WEB/'source-reader.js'))
    page.evaluate('SourceReader.open({projectId:"p",versionId:"v"})')
    page.get_by_role('button',name='解析视图',exact=True).click()
    page.get_by_text('OCR 状态：识别完成（部分模糊文字未采用）',exact=True).wait_for()
    assert page.get_by_text('已采用 2 块可靠文字，1 块模糊文字未采用，请核对原图。',exact=True).is_visible()
    assert page.get_by_role('button',name='重试 OCR',exact=True).count()==0
    page.close()



@pytest.mark.parametrize(('width', 'paragraphs'), [(1180, 25), (1180, 1), (390, 25)])
def test_saved_markdown_pdf_attachments_open_from_body_without_losing_place(browser, width, paragraphs):
    import base64
    from source_test_images import png

    page = browser.new_page(viewport={'width': width, 'height': 790})
    page.set_default_timeout(5000)
    doc = dict(original_name='rules.md', format='markdown', version=1, sha256='hash',
               assets=[], blocks=[], chunks=[])

    def route(request):
        path = request.request.url
        if path.endswith('/rendered'):
            request.fulfill(content_type='text/html', body='<p>正文段落</p>' * paragraphs +
                            '<p><a href="assets/100%done.pdf" data-pdf-attachment-id="1">Manual</a> '
                            '<a href="https://example.com/news">News</a></p>' + '<p>后续段落</p>' * paragraphs)
        elif path.endswith('/attachments'):
            request.fulfill(json={'attachments': [{'id': 1, 'name': '100%done.pdf', 'status': 'available'}]})
        elif path.endswith('/attachments/1/pdf-preview?page=1'):
            request.fulfill(json={'page_number': 1, 'page_count': 1, 'width': 8, 'height': 8,
                                  'mime_type': 'image/png', 'image_base64': base64.b64encode(png()).decode()})
        elif '/source-documents/' in path:
            request.fulfill(json=doc)
        else:
            request.fulfill(content_type='text/html', body='<body></body>')

    try:
        page.route('http://test/**', route)
        page.goto('http://test/')
        page.add_style_tag(path=str(WEB / 'source-reader.css'))
        page.add_script_tag(path=str(WEB / 'source-content.js'))
        page.add_script_tag(path=str(WEB / 'source-reader.js'))
        page.evaluate('SourceReader.open({projectId:"p",versionId:"v"})')
        inline = page.get_by_role('link', name='Manual', exact=True)
        inline.scroll_into_view_if_needed()
        attachments = page.get_by_role('dialog', name='PDF 附件')
        before = inline.bounding_box()['y']
        inline.click()
        attachments.get_by_role('img', name='100%done.pdf · 第 1 页').wait_for()
        assert attachments.evaluate("element => element.matches(':modal')")
        if width >= 800:
            attachments.get_by_role('button', name='对照正文', exact=True).click()
            assert not attachments.evaluate("element => element.matches(':modal')")
            assert attachments.bounding_box()['x'] > inline.bounding_box()['x']
            assert abs(inline.bounding_box()['y'] - before) <= 2
        else:
            assert attachments.get_by_role('button', name='对照正文', exact=True).is_hidden()
        attachments.get_by_role('button', name='关闭附件预览').click()
        assert inline.evaluate('element => element === document.activeElement')
        assert abs(inline.bounding_box()['y'] - before) <= 2
        assert page.get_by_role('link', name='News', exact=True).is_visible()
    finally:
        page.close()


def test_pdf_ocr_focus_uses_original_page_without_duplicate_scan(browser):
    import io,base64
    from PIL import Image
    page=browser.new_page();page.set_default_timeout(5000)
    data=io.BytesIO();Image.new('RGB',(300,400),'white').save(data,format='PNG')
    asset=dict(id='scan',kind='local',status='completed',width=1800,height=2400,original_path='assets/page-1.png',
        provenance={'kind':'scanned_page','page_no':1,'locations':[{'page_no':1,'bbox':{'l':0,'t':0,'r':600,'b':800,'coord_origin':'TOPLEFT'}}]})
    doc=dict(original_name='agreement.pdf',format='pdf',mime_type='application/pdf',version=1,sha256='hash',assets=[asset],blocks=[],chunks=[])
    box=dict(id='b',asset_id='scan',x=.1,y=.2,width=.3,height=.1,text='协议正文')
    def route(request):
        path=request.request.url
        if '/pdf-preview?' in path:request.fulfill(json={'page_number':1,'page_count':2,'page_width':600,'page_height':800,'width':300,'height':400,'mime_type':'image/png','image_base64':base64.b64encode(data.getvalue()).decode()})
        elif path.endswith('/ocr'):request.fulfill(json={'run':{'status':'completed','blocks':[box]},'blocks':[box]})
        elif '/assets/' in path:request.fulfill(content_type='image/png',body=data.getvalue())
        elif '/source-documents/' in path:request.fulfill(json=doc)
        else:request.fulfill(content_type='text/html',body='<body></body>')
    page.route('http://test/**',route);page.goto('http://test/')
    page.add_style_tag(path=str(WEB/'source-reader.css'))
    page.add_script_tag(path=str(WEB/'source-content.js'));page.add_script_tag(path=str(WEB/'source-reader.js'))
    page.evaluate('location=>SourceReader.open({projectId:"p",versionId:"v",location})',{'status':'available','asset_id':'scan','boxes':[box]})
    marker=page.locator('.source-pdf-page .source-region-focus');marker.wait_for()
    assert marker.evaluate('e=>e.style.width')=='30%'
    assert marker.evaluate('e=>e.style.height')=='10%'
    assert page.locator('.source-reader-body figure.source-reader-image').count()==0
    page.close()


def test_reader_shows_regulatory_comparison_in_the_source_view(browser):
    page = browser.new_page()
    page.set_default_timeout(5000)
    calls = []
    evidence = {
        'document_title': 'Related regulation',
        'source_version_id': 'related-v2',
        'text': 'Advance notice required',
    }

    def respond(route):
        path = route.request.url.split('http://reader.test', 1)[1]
        if '/regulatory-comparison/' in path:
            calls.append(path)
            route.fulfill(json={'items': [{'status': 'confirmed', 'regulation': evidence}],
                                'next_offset': None})
        elif path.endswith('/rendered'):
            text = evidence['text'] if '/related-v2/' in path else 'Current document text'
            route.fulfill(content_type='text/html', body=f'<p>{text}</p>')
        elif '/source-documents/' in path:
            version = path.rsplit('/', 1)[-1]
            route.fulfill(json=dict(document_id='rule', original_name=version + '.md',
                                    version=1, sha256='fixed', blocks=[], assets=[], chunks=[]))
        else:
            route.fulfill(content_type='text/html', body='<body></body>')

    page.route('http://reader.test/**', respond)
    page.goto('http://reader.test/')
    page.evaluate("""() => {
        window.current = 'p';
        window.api = async (path, body, method) => (await fetch(path, {method})).json();
    }""")
    for asset in ('workspace-drawers.js', 'source-content.js', 'source-reader.js', 'regulatory-comparison.js'):
        page.add_script_tag(path=str(WEB / asset))
    page.evaluate("SourceReader.open({projectId:'p', versionId:'rule-v1'})")
    reader = page.get_by_role('dialog', name='rule-v1.md')
    body = reader.locator('.source-reader-body')
    reading = reader.get_by_role('button', name='阅读视图', exact=True)
    compare = reader.get_by_role('button', name='法规对照', exact=True)

    compare.click()
    assert compare.get_attribute('aria-pressed') == 'true'
    assert reading.get_attribute('aria-pressed') == 'false'
    body.get_by_text(evidence['text'], exact=True).wait_for()
    assert page.get_by_role('dialog').count() == 1
    assert calls == ['/api/projects/p/regulatory-comparison/documents/rule?source_version=rule-v1&offset=0']

    reading.click()
    body.get_by_text('Current document text', exact=True).wait_for()
    assert compare.get_attribute('aria-pressed') == 'false'

    compare.click()
    body.get_by_role('button', name='在原文中定位').click()
    related_reader = page.get_by_role('dialog', name='related-v2.md')
    related_reader.get_by_text(evidence['text'], exact=True).wait_for()
    assert related_reader.get_by_role('button', name='阅读视图').get_attribute('aria-pressed') == 'true'
    page.close()
