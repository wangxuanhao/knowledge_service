"""Source confirmations and ingestion history stay distinct in the real drawer."""
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from test_workspace_redesign_ui import redesign_page


@pytest.mark.parametrize('width,height', [(1440, 950), (390, 844)])
def test_source_pagination_keeps_the_directory_bounded(redesign_page, width, height):
    page, errors = redesign_page
    page.set_viewport_size({'width': width, 'height': height})

    def sources(route):
        query = parse_qs(urlparse(route.request.url).query)
        start = int(query.get('cursor', ['0'])[0])
        end = min(1000, start + int(query['limit'][0]))
        route.fulfill(json={'documents': [
            {'id': f'd-{index}', 'metadata': {'title': f'资料 {index}', 'status': 'completed'}}
            for index in range(start, end)
        ], 'total': 1000, 'next_cursor': str(end) if end < 1000 else None,
            'counts': {'all': 1000, 'ready': 1000, 'processing': 0, 'failed': 0}})

    page.route('**/api/projects/p/sources?*', sources)
    page.evaluate("() => window.KnowledgeTabs.open('sources')")
    rows = page.locator('#source-list .source-item')
    status = page.locator('#source-page-status')
    previous = page.locator('#source-page-prev')
    next_page = page.locator('#source-page-next')
    next_page.wait_for()
    assert previous.is_disabled()
    assert status.inner_text() == '第 1 / 50 页 · 每页 20 条'
    next_page.click()
    page.locator('#source-list [data-source="d-20"]').wait_for()
    assert rows.count() == 20
    assert status.inner_text() == '第 2 / 50 页 · 每页 20 条'
    assert rows.first.locator('b').inner_text() == '资料 20'
    for viewport_width in (1440, 1024, 800) if width == 1440 else (width,):
        page.set_viewport_size({'width': viewport_width, 'height': height})
        bounds = page.locator('.source-results-toolbar').evaluate('''node => {
            const summary = node.querySelector('.source-summary');
            const centers = ['#source-processing-mode', '#source-file-type', '.source-summary',
                '#source-page-prev', '#source-page-next'].map(selector => {
                const rect = node.querySelector(selector).getBoundingClientRect();
                return rect.y + rect.height / 2;
            });
            return {width: node.clientWidth, scrollWidth: node.scrollWidth, centers,
                summaryHeight: summary.getBoundingClientRect().height,
                lineHeight: parseFloat(getComputedStyle(summary).lineHeight)};
        }''')
        assert bounds['scrollWidth'] <= bounds['width'] + 1, (viewport_width, bounds)
        if viewport_width >= 1024:
            assert max(bounds['centers']) - min(bounds['centers']) <= 1, (viewport_width, bounds)
            assert bounds['summaryHeight'] <= bounds['lineHeight'] + 1, (viewport_width, bounds)
    previous.click()
    page.locator('#source-list [data-source="d-0"]').wait_for()
    assert rows.count() == 20
    assert previous.is_disabled()
    assert errors == []


@pytest.mark.parametrize('width,height', [(1440, 950), (390, 844)])
def test_published_source_facts_are_visible_beside_discovery_history(redesign_page, width, height):
    page, errors = redesign_page
    page.set_viewport_size({'width': width, 'height': height})
    document = {'id': 'd', 'kind': 'document', 'text': '平台基础规则原文',
                'metadata': {'title': '平台基础规则_未成年人模式使用须知.md', 'status': 'completed'}}
    page.route('**/api/projects/p/records/d', lambda route: route.fulfill(json=document))
    page.route('**/api/projects/p/ingest-runs**', lambda route: route.fulfill(json={'runs': [{
        'id': 'discovery-run', 'status': 'completed', 'active_stage': 'completed',
        'created_at': '2026-10-22T05:51:13Z', 'attempt': 1,
        'counts': {'chunks_total': 1, 'chunks_failed': 0, 'records_accepted': 1, 'assertions_pending': 0},
        'readiness': {'document_ready': True, 'keyword_ready': True, 'semantic_ready': True,
                      'candidate_ready': True, 'graph_ready': False},
    }]}))
    page.route('**/api/projects/p/assertions**', lambda route: route.fulfill(json={'assertions': [{
        'document_id': 'd', 'kind': 'entity', 'status': 'accepted', 'canonical_record_id': 'formal-fact',
    }]}))
    page.evaluate("() => window.KnowledgeTabs.open('sources')")
    page.locator('#source-list .source-item').first.click()
    page.locator('.source-detail-tabs button').filter(has_text='处理记录').click()
    page.wait_for_function("document.querySelector('.source-graph-status')?.textContent.includes('已确认入图事实：1 条')")
    drawer = page.locator('#source-detail-drawer')
    assert '当次入图：未直接入图' in drawer.inner_text()
    assert '正式图谱：尚未就绪' not in drawer.inner_text()
    assert drawer.locator('.source-readiness').get_attribute('aria-label') == '当次处理结果'
    assert drawer.evaluate('(node) => node.scrollWidth <= node.clientWidth + 1')
    screenshots = Path(__file__).resolve().parents[2] / '.benchmarks' / 'source-graph-status'
    screenshots.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(screenshots / f'drawer-{width}.png'), full_page=True)
    assert errors == []
