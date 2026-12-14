"""Inline filters and library focus/hover states in the actual browser UI."""
from pathlib import Path

import pytest
from test_workspace_redesign_ui import redesign_page  # noqa: F401


def test_regulatory_filter_is_in_shared_panel_and_keeps_tab_scopes_separate(redesign_page):
    page, errors = redesign_page
    page.route('**/metadata/facets?field=regulatory_issuer*',
               lambda route: route.fulfill(json={'values': ['国家药监局'], 'has_more': False}))
    page.route('**/applicability-values?material_category=regulatory',
               lambda route: route.fulfill(json={'businesses': ['药品零售'], 'audiences': ['药品经营企业']}))
    page.evaluate("KnowledgeTabs.open('sources')")
    page.get_by_role('button', name='监管依据', exact=True).click()
    page.locator('#scope-toggle').click()
    page.locator('#query-businesses > summary').click()
    page.get_by_role('checkbox', name='药品零售', exact=True).check()
    page.locator('#query-audiences > summary').click()
    page.get_by_role('checkbox', name='药品经营企业', exact=True).check()
    page.locator('#scope-material-type > summary').click()
    page.get_by_role('checkbox', name='标准', exact=True).check()
    page.locator('#scope-material-issuer > summary').click()
    page.get_by_role('searchbox', name='搜索发布机关').fill('药监')
    page.get_by_role('checkbox', name='国家药监局', exact=True).check()
    with page.expect_request(lambda request: '/sources?' in request.url and
                             'regulatory_issuer' in (request.post_data or '')) as request:
        page.locator('#apply-scope').click()
    conditions = request.value.post_data_json['filters']['and']
    assert {'field': 'metadata.regulatory_type', 'op': 'in', 'value': ['standard']} in conditions
    assert {'field': 'metadata.regulatory_issuer', 'op': 'in', 'value': ['国家药监局']} in conditions
    applicability = request.value.post_data_json['applicability']
    assert applicability['businesses'] == {'mode': 'specific', 'values': ['药品零售']}
    assert applicability['audiences'] == {'mode': 'specific', 'values': ['药品经营企业']}
    assert '文件类型：标准' in page.locator('#applied-scope-chips').inner_text()
    assert '发布机关：国家药监局' in page.locator('#applied-scope-chips').inner_text()
    page.get_by_role('button', name='平台规则', exact=True).click()
    assert '发布机关' not in page.locator('#applied-scope-chips').inner_text()
    assert '药品零售' not in page.locator('#applied-scope-chips').inner_text()
    page.get_by_role('button', name='监管依据', exact=True).click()
    assert '发布机关：国家药监局' in page.locator('#applied-scope-chips').inner_text()
    assert '适用业务：药品零售' in page.locator('#applied-scope-chips').inner_text()
    assert '适用对象：药品经营企业' in page.locator('#applied-scope-chips').inner_text()
    assert page.get_by_role('button', name='上传监管依据', exact=True).is_enabled()
    page.locator('#scope-toggle').click()
    page.locator('#reset-scope').click()
    assert page.locator('#applied-scope-chips').inner_text() == ''
    assert not errors


def test_graph_material_filter_stays_in_graph_scope(redesign_page):
    page, errors = redesign_page
    page.evaluate("KnowledgeTabs.open('search')")
    page.locator('#scope-toggle').click()
    page.locator('#scope-material-category').select_option('regulatory')
    page.locator('#scope-material-type > summary').click()
    page.get_by_role('checkbox', name='法律法规', exact=True).check()
    page.locator('#apply-scope').click()
    assert page.evaluate('GraphWorkspaceContext.read().scope.source_material') == {
        'category': 'regulatory', 'types': ['law'], 'issuers': [],
    }
    assert 'source_material' not in page.evaluate('scope()')
    assert '图谱来源：监管依据' in page.locator('#applied-scope-chips').inner_text()
    page.evaluate("KnowledgeTabs.open('qa')")
    assert '图谱来源' not in page.locator('#applied-scope-chips').inner_text()
    assert not errors


@pytest.mark.parametrize(('width', 'side_by_side'), [(1440, True), (320, True), (280, False)])
def test_graph_scope_selects_have_room_for_labels_and_next_fields(redesign_page, width, side_by_side):
    page, _ = redesign_page
    page.set_viewport_size({'width': width, 'height': 850})
    page.evaluate("KnowledgeTabs.open('search')")
    page.locator('#scope-toggle').click()
    purpose = page.locator('#scope-purpose')
    source = page.locator('#scope-material-category')
    purpose_box = purpose.bounding_box()
    source_box = source.bounding_box()
    assert abs(purpose_box['width'] - source_box['width']) <= 1
    if side_by_side:
        assert abs(purpose_box['y'] - source_box['y']) <= 1
        assert source_box['x'] - purpose_box['x'] - purpose_box['width'] >= 10
    else:
        assert abs(purpose_box['x'] - source_box['x']) <= 1

    for select, box in ((purpose, purpose_box), (source, source_box)):
        label = select.locator('xpath=..')
        text_box = label.evaluate('''label => {
            const text = document.createRange();
            text.selectNodeContents(label.firstChild);
            const {top, bottom} = text.getBoundingClientRect();
            return {top, bottom};
        }''')
        assert box['y'] - text_box['bottom'] >= 6
        if not side_by_side and select == source:
            assert text_box['top'] - purpose_box['y'] - purpose_box['height'] >= 12

    source_bottom = source_box['y'] + source_box['height']
    assert page.locator('#scope-applicability').bounding_box()['y'] - source_bottom >= 18
    source.select_option('regulatory')
    assert page.locator('#scope-material-fields').bounding_box()['y'] - source_bottom >= 18


@pytest.mark.parametrize('width', [1440, 320])
def test_scope_choice_checkboxes_align_with_their_labels_and_apply(redesign_page, width):
    page, errors = redesign_page
    choices = {
        'platforms': ['京东', '小红书', '抖音电商'],
        'businesses': ['零售', '售后'],
        'audiences': ['商家', '消费者'],
    }
    page.route('**/applicability-values', lambda route: route.fulfill(json=choices))
    page.evaluate("KnowledgeTabs.open('search')")
    page.set_viewport_size({'width': width, 'height': 850})
    page.locator('#scope-toggle').click()
    selected = {}
    for dimension, values in choices.items():
        picker = page.locator(f'#query-{dimension}')
        picker.locator('summary').click()
        checkbox = picker.get_by_role('checkbox', name=values[1], exact=True)
        checkbox.wait_for()
        option = picker.locator('label').filter(has_text=values[1])
        layout = option.evaluate('''row => {
          const box = row.querySelector('input').getBoundingClientRect();
          const range = document.createRange();
          range.selectNode(row.lastChild);
          const text = range.getBoundingClientRect();
          return {width: box.width, gap: text.left - box.right,
            centerOffset: Math.abs((box.top + box.bottom - text.top - text.bottom) / 2)};
        }''')
        assert 12 <= layout['width'] <= 18 and layout['gap'] >= 4 and layout['centerOffset'] <= 3, layout
        option.click()
        assert checkbox.is_checked()
        selected[dimension] = values[1]
    page.locator('#apply-scope').click()
    applied = page.evaluate("WorkspaceContext.read('p','search').applicability")
    assert {dimension: value['values'][0] for dimension, value in applied.items()} == selected
    assert not errors


@pytest.mark.parametrize('width', [1440, 768, 390, 320])
def test_inline_scope_entries_and_qa_popover(redesign_page, width):
    page, errors = redesign_page
    page.route('**/applicability-values*', lambda route: route.fulfill(json=dict(platforms=['筛选测试平台'])))
    page.set_viewport_size({'width': width, 'height': 950})
    assert page.locator('#scope-to-qa').count() == 0
    for tab, host in [('sources', '.source-actions-row'),
                      ('records', '.panel > .row'), ('qa', '.qa-page-heading')]:
        page.evaluate('(tab) => KnowledgeTabs.open(tab)', tab)
        panel = page.locator(f'#tab-{tab} {host} #scope')
        assert panel.count() == 1, f'{tab} owns its inline filter entry'
        page.locator('#scope-toggle').click()
        popup = page.locator('#cb-details').bounding_box()
        assert popup['x'] >= -1 and popup['x'] + popup['width'] <= width + 1, popup
        assert popup['y'] >= 0 and popup['y'] + popup['height'] <= 951, popup
        assert page.locator('#query-platforms').is_visible()
        page.locator('#query-platforms > summary').click()
        page.get_by_role('checkbox', name='筛选测试平台', exact=True).check()
        page.locator('#apply-scope').click()
        assert page.evaluate(f"WorkspaceContext.read('p','{tab}').applicability.platforms.values") == ['筛选测试平台']
        assert page.locator('#scope-toggle').inner_text() == ('问答范围 · 1' if tab == 'qa' else '筛选 · 1')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
    output = Path('.benchmarks/page-scope-layout')
    output.mkdir(parents=True, exist_ok=True)
    page.locator('#scope-toggle').click()
    page.screenshot(path=str(output / f'qa-{width}.png'), full_page=True)
    assert errors == []


@pytest.mark.parametrize('width', [1440, 390])
def test_library_focus_belongs_to_field_and_hover_highlights_document(redesign_page, width):
    page, errors = redesign_page
    page.set_viewport_size({'width': width, 'height': 950})
    page.evaluate("KnowledgeTabs.open('sources')")
    field = page.locator('.source-search__field')
    search = page.get_by_role('searchbox', name='搜索资料')
    search.click()
    style = search.evaluate('(el) => ({outline:getComputedStyle(el).outlineStyle,shadow:getComputedStyle(el).boxShadow})')
    assert style == {'outline': 'none', 'shadow': 'none'}, style
    assert field.evaluate('(el) => getComputedStyle(el).boxShadow') != 'none'
    card = page.locator('#source-list .source-item').first
    page.wait_for_function("document.querySelectorAll('#source-list .source-item').length > 0")
    surface = card.locator('xpath=..')
    assert 'source-directory-row' in surface.get_attribute('class').split()
    page.mouse.move(0, 0)
    normal = surface.evaluate('(el) => getComputedStyle(el).borderColor')
    card.hover()
    highlighted = surface.evaluate('(el) => getComputedStyle(el).borderColor')
    assert normal != highlighted
    assert surface.evaluate('(el) => parseFloat(getComputedStyle(el).borderTopWidth)') >= 1
    assert errors == []
