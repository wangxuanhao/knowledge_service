"""Offline checks of the production ontology canvas and inspector; no backend writes.

Run with the existing llm_model Python environment, without pytest/PG fixtures.
"""
import json
import re
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / 'knowledge_service' / 'web'
OUTPUT = ROOT / '.benchmarks' / 'ontology-clarity'


def check_inheritance(page, width):
    inspector = page.locator('#om-detail-host')
    measurements = []
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for iri, state in [('urn:thing', 'empty'), ('urn:person', 'existing')]:
        page.evaluate('(iri)=>OntologyModel.select(iri)', iri)
        editor = inspector.locator('.om-constraint-edit')
        editor.locator(':scope > summary').click()
        picker = editor.locator('.om-type-picker')
        picker.scroll_into_view_if_needed()
        measurements.append({'state': state, 'picker': picker.bounding_box(),
            'summary': picker.locator(':scope > summary').bounding_box()})
        page.screenshot(path=str(OUTPUT / f'parents-{state}-{width}.png'), full_page=True)
    print(json.dumps({'inheritance_measurements':measurements}), flush=True)
    for item in measurements:
        assert item['picker']['height'] <= item['summary']['height'] + 4, 'a closed picker must not leave blank content below its caption'
    # Existing parent names must be visible without opening a nested selector.
    page.evaluate("OntologyModel.select('urn:person')")
    editor = inspector.locator('.om-constraint-edit')
    assert '业务对象' in editor.locator(':scope > summary').inner_text(), 'the collapsed editor must display existing parents'
    editor.locator(':scope > summary').click()
    picker = editor.locator('.om-type-picker')
    picker.locator(':scope > summary').click()
    assert picker.get_by_role('checkbox', name='业务对象', exact=True).is_checked()
    assert picker.locator('input[value="urn:person"]').count() == 0, 'a class cannot inherit itself'
    picker.get_by_role('checkbox', name='通知', exact=True).check()
    picker.get_by_role('checkbox', name='业务对象', exact=True).uncheck()
    picker.get_by_role('button', name='应用选择', exact=True).click()
    page.wait_for_function('writes.length===1')
    assert page.evaluate('writes[0]') == {'action':'batch','commands':[
        {'action':'remove_parent','target_iri':'urn:person','value':'urn:thing'},
        {'action':'add_parent','target_iri':'urn:person','value':'urn:notice'},
    ]}
    assert '通知' in editor.locator(':scope > summary').inner_text(), 'parent preview follows the successfully applied selection'
    assert inspector.evaluate('e=>e.scrollWidth<=e.clientWidth+1')
    return {'width':width,'checks':'inheritance empty spacing, existing parents, checked values, add/remove parents'}


def check_relations(page, width):
    inspector = page.locator('#om-detail-host')
    page.evaluate("OntologyModel.select('urn:works')")
    editor = inspector.locator('.om-constraint-edit')
    heading = editor.locator(':scope > summary')
    assert '人员' in heading.inner_text() and '组织' in heading.inner_text()
    assert editor.locator('.om-endpoint-summary').is_visible()
    heading.click()
    for index, iri in [(0, 'urn:person'), (1, 'urn:org')]:
        picker = editor.locator('.om-type-picker').nth(index)
        assert picker.bounding_box()['height'] <= picker.locator(':scope > summary').bounding_box()['height'] + 4
        picker.locator(':scope > summary').click()
        assert picker.locator(f'input[value="{iri}"]').is_checked()
        picker.locator(':scope > summary').click()
    print(f'{width}: relationship preview and picker spacing passed', flush=True)

    page.evaluate('''() => {
      const original=window.api;
      fixtureSummary.classes.find(c=>c.id==='urn:person').label_zh='平台规则';
      fixtureSummary.classes.find(c=>c.id==='urn:org').label_zh='法律法规';
      fixtureSummary.relations[0].domain=[];fixtureSummary.relations[0].range=[];
      window.fixtureUsage={used:4,source:'published',declared:{domain:[],range:[]},
        inferred:{domain:[{iri:'urn:person',label:'平台规则',count:4}],range:[{iri:'urn:org',label:'法律法规',count:4}]},
        missing:{domain:true,range:true},samples:[
          {subject:'美团侵权投诉须知',subject_type:'平台规则',object:'《中华人民共和国电子商务法》',object_type:'法律法规'},
          {subject:'美团侵权投诉须知',subject_type:'平台规则',object:'《中华人民共和国民法典》',object_type:'法律法规'},
          {subject:'美团侵权投诉须知',subject_type:'平台规则',object:'《信息网络传播权保护条例》',object_type:'法律法规'},
        ]};
      window.api=async url=>url.includes('/ontology/relation-usage')?structuredClone(fixtureUsage):original(url);
      OntologyModel.select('urn:works');
    }''')
    recommendation = inspector.locator('.om-endpoints')
    recommendation.locator(':scope > summary').click()
    recommendation.locator('.om-usage-head').wait_for()
    assert '4 条知识' in recommendation.locator('.om-usage-head').inner_text()
    sides = recommendation.locator('.om-usage-side')
    assert '平台规则' in sides.nth(0).inner_text() and '4 次' in sides.nth(0).inner_text()
    assert '法律法规' in sides.nth(1).inner_text() and '4 次' in sides.nth(1).inner_text()
    evidence = recommendation.locator('.om-usage-samples')
    assert not evidence.evaluate('e=>e.open')
    assert not evidence.locator('.om-usage-sample').first.is_visible()
    assert page.evaluate('writes.length') == 0
    OUTPUT.mkdir(parents=True, exist_ok=True)
    page.locator('.om-inspector-shell').screenshot(path=str(OUTPUT / f'recommendation-compact-{width}.png'))
    evidence.locator(':scope > summary').click()
    assert evidence.locator('.om-usage-sample').count() == 3
    assert '《信息网络传播权保护条例》' in evidence.inner_text()
    assert inspector.evaluate('e=>e.scrollWidth<=e.clientWidth+1')
    page.locator('.om-inspector-shell').screenshot(path=str(OUTPUT / f'recommendation-evidence-{width}.png'))
    recommendation.get_by_role('button', name='将推荐写入草案', exact=True).click()
    page.wait_for_function('writes.length===2')
    commands = page.evaluate('writes')
    assert [(cmd['action'], cmd['target_iri'], cmd['value']) for cmd in commands] == [
        ('add_domain', 'urn:works', 'urn:person'), ('add_range', 'urn:works', 'urn:org')]
    page.evaluate("fixtureSummary.relations[0].domain=['urn:person'];fixtureSummary.relations[0].range=['urn:org'];OntologyModel.S.preview={id:'history'};OntologyModel.select('urn:works')")
    assert inspector.locator('.om-type-picker, .om-usage-apply').count() == 0
    assert '平台规则' in inspector.inner_text() and '法律法规' in inspector.inner_text(), 'historical endpoint declarations remain readable'
    return {'width':width,'checks':'current endpoints, preselection, closed spacing, recommendation counts, folded evidence, explicit draft commands, history'}


def check_canvas_link(page, width):
    button = page.get_by_role('button', name='新增约束关系', exact=True)
    parent_button = page.get_by_role('button', name='新增继承关系', exact=True)
    button.scroll_into_view_if_needed()
    stage = page.locator('.om-canvas-stage')
    page.evaluate('''() => {
      OntologyModel.select(null);
      OntologyModel.setInspector(false);
      const cy=OntologyCanvas.__cy(), rect=cy.container().getBoundingClientRect();
      const hit=[...document.querySelectorAll('.om-canvas-bar button')]
        .find(button=>button.textContent==='新增约束关系').getBoundingClientRect();
      cy.stop(true,false);cy.zoom(1);cy.pan({x:0,y:0});
      for(const [id, x, y] of [['urn:person',.31,.25],['urn:org',.71,.42],
        ['urn:thing',.18,-.4],['urn:staff',.35,-.4]])
        cy.$id(id).position({x:rect.width*x,y:rect.height*y});
      cy.$id('urn:notice').position({x:hit.left+hit.width/2-rect.left,y:hit.top+hit.height/2-rect.top});
      window.linkTaps=[];
      cy.on('tap', 'node', event=>linkTaps.push(event.target.id()));
    }''')
    camera = "(() => {const cy=OntologyCanvas.__cy();return {pan:cy.pan(),zoom:cy.zoom()};})()"
    before = page.evaluate(camera)
    style = """e => {
        const css = getComputedStyle(e);
        return {fontSize: css.fontSize, fontWeight: css.fontWeight, color: css.color,
          background: css.backgroundColor, border: css.borderColor,
          radius: css.borderRadius, padding: css.padding, height: e.getBoundingClientRect().height};
    }"""
    rest = parent_button.evaluate(style)
    toolbar = stage.locator('.om-canvas-bar')
    for label in ['新增约束关系', '适应画布', '重新布局']:
        measured = toolbar.get_by_role('button', name=label, exact=True).evaluate(style)
        assert measured == rest, (label, rest, measured)
    assert rest['height'] >= 34
    assert parent_button.is_enabled()
    button.click()
    assert button.get_attribute('aria-pressed') == 'true'
    assert button.evaluate(style)['background'] != rest['background']
    assert page.evaluate('linkTaps') == [], 'using the toolbar must not tap the class under the button'
    assert page.evaluate('OntologyModel.S.selected') is None, 'launching relation creation must not select a class'
    assert page.evaluate(camera) == before, 'launching relation creation must preserve the canvas view'

    confirm = stage.locator('.om-canvas-confirm')
    assert confirm.is_visible() and '点选主体类' in confirm.inner_text()
    box = confirm.bounding_box()
    assert box['y'] + box['height'] <= toolbar.bounding_box()['y']
    assert int(confirm.locator('h3').evaluate('e=>parseFloat(getComputedStyle(e).fontSize)')) >= 16

    def tap(iri):
        pos = page.evaluate('iri=>OntologyCanvas.__cy().$id(iri).renderedPosition()', iri)
        box = stage.bounding_box()
        page.mouse.click(box['x'] + pos['x'], box['y'] + pos['y'])

    tap('urn:person')
    assert '人员' in confirm.inner_text() and '点选客体类' in confirm.inner_text()
    assert page.evaluate("OntologyCanvas.__cy().nodes('.is-focus').map(n=>n.id())") == ['urn:person']
    tap('urn:org')
    assert '组织' in confirm.inner_text()
    assert set(page.evaluate("OntologyCanvas.__cy().nodes('.is-focus').map(n=>n.id())")) == {'urn:person','urn:org'}
    assert page.evaluate(camera) == before
    assert page.evaluate('OntologyModel.S.selected') is None
    field = confirm.get_by_role('textbox', name='约束关系名')
    assert field.bounding_box()['height'] >= 40
    assert field.evaluate('e=>parseFloat(getComputedStyle(e).fontSize)') >= 14
    assert confirm.evaluate('e=>e.scrollWidth<=e.clientWidth+1')
    field.fill('隶属于')
    assert page.evaluate('linkTaps') == ['urn:person','urn:org']
    page.evaluate('() => {writes.length=0; OntologyModel.createTerm=async spec=>writes.push(spec);}')
    OUTPUT.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(OUTPUT / f'new-relation-{width}.png'))
    confirm.get_by_role('button', name='确认新增约束关系', exact=True).click()
    writes = page.evaluate('writes')
    assert writes == [{
        'kind':'relation', 'label':'隶属于', 'label_zh':'隶属于',
        'domains':['urn:person'], 'ranges':['urn:org']}], writes
    assert not confirm.is_visible()
    assert page.evaluate(camera) == before

    page.evaluate('writes.length=0')
    parent_button.click()
    assert parent_button.get_attribute('aria-pressed') == 'true'
    assert '点选子类' in confirm.inner_text() and '点选父类' in confirm.inner_text()
    tap('urn:person')
    assert '人员' in confirm.inner_text() and '点选父类' in confirm.inner_text()
    tap('urn:org')
    assert '组织' in confirm.inner_text()
    assert confirm.get_by_role('textbox').count() == 0
    assert page.evaluate('writes.length') == 0
    assert page.evaluate('OntologyModel.S.selected') is None
    assert page.evaluate(camera) == before
    assert confirm.evaluate('e=>e.scrollWidth<=e.clientWidth+1')
    page.screenshot(path=str(OUTPUT / f'new-inheritance-{width}.png'))
    save_parent = confirm.get_by_role('button', name='确认新增继承', exact=True)
    page.evaluate('failWrite=true')
    save_parent.click()
    assert save_parent.is_enabled() and '组织' in confirm.inner_text()
    assert page.evaluate('writes.length') == 0
    page.evaluate('failWrite=false')
    save_parent.click()
    assert page.evaluate('writes') == [{
        'action': 'add_parent', 'target_iri': 'urn:person', 'parent_iri': 'urn:org',
        'value': 'urn:org', 'reason': '画布连线：建立父级',
    }]
    assert not confirm.is_visible()
    assert parent_button.get_attribute('aria-pressed') == 'false'
    parent_button.click()
    tap('urn:person')
    confirm.get_by_role('button', name='取消', exact=True).click()
    assert not confirm.is_visible() and page.evaluate('writes.length') == 1
    assert page.evaluate(camera) == before
    return {'width':width, 'checks':'matching toolbar styles, two explicit picks, draft writes, retry, cancel, stationary camera'}


def check_attributes(page, width):
    catalog = page.locator('.om-catalog-list')
    page.evaluate('''() => {
      const summary=structuredClone(fixtureSummary);
      summary.attributes.push({id:'urn:source',label_zh:'来源链接',domain:[],range:[]});
      OntologyModel.S.summary=summary;
      OntologyModel.select('urn:person');
    }''')
    assert '1 项属性未指定适用类型' in page.locator('.om-catalog-count').inner_text()
    assert '未指定适用类型' in catalog.get_by_role('button', name=re.compile('来源链接')).inner_text()
    inspector = page.locator('#om-detail-host')
    sections = inspector.locator('.om-attributes, .om-identity-policy')
    assert sections.first.evaluate("e=>e.classList.contains('om-attributes')")
    assert '适用平台' in sections.last.inner_text() and '筛选' in sections.last.inner_text()
    picker = inspector.locator('.om-attribute-picker')
    picker.locator('summary').click()
    picker.get_by_role('searchbox', name='搜索已有属性').fill('来源链接')
    picker.get_by_role('checkbox', name=re.compile('来源链接')).check()
    assert page.evaluate('writes.length') == 0
    picker.get_by_role('button', name='应用关联', exact=True).click()
    page.wait_for_function('writes.length===1')
    assert page.evaluate('writes[0]') == {'action':'batch', 'commands':[
        {'action':'add_domain', 'target_iri':'urn:source', 'value':'urn:person'}]}
    page.evaluate('''() => {
      const summary=structuredClone(OntologyModel.S.summary);
      summary.attributes.at(-1).domain=['urn:person'];
      OntologyModel.S.summary=summary;
      OntologyModel.select('urn:staff');
    }''')
    assert '来源链接' in inspector.locator('.om-inherited-attributes').inner_text()
    assert '人员' in inspector.locator('.om-inherited-attributes').inner_text()
    assert '未指定适用类型' not in page.locator('.om-catalog-count').inner_text()
    assert inspector.evaluate('e=>e.scrollWidth<=e.clientWidth+1')
    OUTPUT.mkdir(parents=True, exist_ok=True)
    page.locator('.om-inspector-shell').screenshot(path=str(OUTPUT / f'attribute-identity-{width}.png'))
    return {'width':width, 'checks':'unassigned attributes, association command, inherited attributes, identity guidance'}


def check_dense_views(page, width):
    page.evaluate('''() => {
      const term = (kind, i) => ({id:`urn:${kind}:${i}`, label_zh:`${kind}定义 ${i}`,
        description:'较长的术语说明，用于验证卡片内容在窄列和多行布局下仍处于边框内。'});
      OntologyModel.S.summary = {classes:Array.from({length:87}, (_,i)=>term('实体类型',i)),
        relations:Array.from({length:77}, (_,i)=>term('关系类型',i)),attributes:[]};
      OntologyModel.select(null);
    }''')
    page.get_by_role('button', name='术语卡片', exact=True).click()
    cards = page.locator('.om-cards-host')
    assert cards.locator('.om-type-card').count() == 164
    assert cards.evaluate('''host => [...host.children].every(card => {
      const box = card.getBoundingClientRect();
      const last = card.lastElementChild.getBoundingClientRect();
      return last.bottom <= box.bottom - 4;
    })'''), 'all card contents fit inside their own grid row'
    first = cards.locator('.om-type-card.om-type-class').first
    expected = first.locator('.om-type-card-title').inner_text()
    description = first.locator('.om-type-description').bounding_box()
    page.mouse.click(description['x'] + 8, description['y'] + description['height'] / 2)
    inspector = page.get_by_role('complementary', name='定义详情', exact=True)
    assert inspector.is_visible()
    assert expected in inspector.locator('#om-detail-host').inner_text()
    selected = page.evaluate('OntologyModel.S.selected')
    inspector.get_by_role('button', name='关闭定义详情', exact=True).click()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    cards.screenshot(path=str(OUTPUT / f'term-cards-{width}.png'))
    page.get_by_role('button', name='继承层级', exact=True).click()
    page.wait_for_function('OntologyCanvas.__cy().zoom() >= .8')
    assert page.locator('.om-canvas-band').count() == 0
    page.get_by_text('当前本体尚未定义继承关系', exact=False).wait_for()
    page.locator('.om-canvas-stage').screenshot(path=str(OUTPUT / f'flat-hierarchy-{width}.png'))
    page.evaluate("""parent => {
      const child = OntologyModel.S.summary.classes.find(term => term.id !== parent);
      child.parents = [parent];
      OntologyModel.select(null);
    }""", selected)
    stage = page.locator('.om-canvas-stage')
    assert stage.locator('.om-canvas-band-label').all_text_contents() == [
        '第 1 层（根类）', '第 2 层', '未参与继承的类 · 85']
    stage.screenshot(path=str(OUTPUT / f'sparse-hierarchy-{width}.png'))
    for view in ['继承层级', '类型卡片']:
        page.get_by_role('button', name=view, exact=True).click()
        # Locate the same class in both canvases, then use the real pointer hit target.
        page.evaluate('id => OntologyCanvas.focus(id)', selected)
        canvas = stage.locator('.om-canvas-surface')
        box = canvas.bounding_box()
        point = page.evaluate('id => OntologyCanvas.__cy().$id(id).renderedPosition()', selected)
        page.mouse.click(box['x'] + point['x'], box['y'] + point['y'])
        assert inspector.is_visible()
        assert expected in inspector.locator('#om-detail-host').inner_text()
        inspector.get_by_role('button', name='关闭定义详情', exact=True).click()
    page.evaluate("window.Auth={isAdmin:()=>true};OntologyModel.select(null)")
    if width <= 650:
        page.get_by_role('button', name='术语目录', exact=True).click()
    page.get_by_role('button', name='导入 Turtle 本体', exact=True).click()
    dialog = page.get_by_role('dialog', name='导入 Turtle 本体')
    save = dialog.get_by_role('button', name='加入草案', exact=True)
    assert save.is_disabled()
    assert dialog.locator('pre,textarea').count() == 0
    dialog.locator('input[type=file]').set_input_files({
        'name': 'rules.ttl', 'mimeType': 'text/turtle', 'buffer': b'<urn:New> a <urn:Type> .',
    })
    dialog.get_by_text('文件已选，等待加入草案。').wait_for()
    assert page.evaluate('writes.length') == 0
    assert dialog.locator('pre,textarea').count() == 0
    dialog.screenshot(path=str(OUTPUT / f'turtle-import-{width}.png'))
    page.evaluate('failWrite=true')
    save.click()
    dialog.get_by_text('模拟提交失败', exact=True).wait_for()
    page.evaluate('failWrite=false')
    save.click()
    dialog.get_by_text('已加入草案，可前往草案变更核对。').wait_for()
    assert page.evaluate("writes.length===1 && writes[0].action==='import_turtle'")
    return {'width': width, 'checks': 'term cards, readable hierarchy, Turtle selection and submission'}


def check_directory(page, width):
    page.evaluate("""() => {
      const classes = Array.from({length:94}, (_, i) => ({
        id:`urn:dir:${i}`, label_zh:`目录术语 ${String(i).padStart(2, '0')}`,
        parents:i===1?['urn:dir:0']:[],
      }));
      OntologyModel.S.summary = {classes, relations:[], attributes:[]};
      OntologyModel.select(null);
    }""")
    if width <= 650:
        page.get_by_role('button', name='术语目录', exact=True).click()
    catalog = page.locator('.om-catalog-list')
    disclosure = page.locator('.om-hierarchy-directory > summary')
    disclosure.scroll_into_view_if_needed()
    start = catalog.bounding_box()
    header = disclosure.bounding_box()
    disclosure.click()
    opened = catalog.bounding_box()
    opened_header = disclosure.bounding_box()
    assert page.evaluate('OntologyModel.S.selected') is None
    parent = page.locator('.om-tree-select[data-sel="urn:dir:0"]')
    parent.scroll_into_view_if_needed()
    bounds = parent.bounding_box()
    x, y = bounds['x'] + 14, bounds['y'] + bounds['height'] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 45, y, steps=6)
    page.mouse.up()
    drag_selection = page.evaluate('({term:OntologyModel.S.selected, text:window.getSelection().toString()})')
    assert abs(opened['height'] - start['height']) <= 1, (start, opened, drag_selection)
    assert abs(opened_header['y'] - header['y']) <= 1
    assert drag_selection == {'term': None, 'text': ''}, drag_selection
    disclosure.scroll_into_view_if_needed()
    bounds = disclosure.bounding_box()
    page.mouse.move(bounds['x'] + 10, bounds['y'] + bounds['height'] / 2)
    page.mouse.down()
    page.mouse.move(bounds['x'] + 65, bounds['y'] + bounds['height'] / 2, steps=6)
    page.mouse.up()
    assert disclosure.locator('..').evaluate('node => node.open')
    inspector = page.get_by_role('complementary', name='定义详情', exact=True)
    assert not inspector.is_visible()
    branch = page.locator('[data-tree-toggle="urn:dir:0"]')
    branch.press('Enter')
    assert branch.get_attribute('aria-expanded') == 'false'
    assert branch.evaluate('node => node === document.activeElement')
    assert page.evaluate('OntologyModel.S.selected') is None
    branch.press('Space')
    assert branch.get_attribute('aria-expanded') == 'true'
    child = page.locator('.om-tree-select[data-sel="urn:dir:1"]')
    child.click()
    assert page.evaluate('OntologyModel.S.selected') == 'urn:dir:1'
    assert inspector.is_visible()
    inspector.get_by_role('button', name='关闭定义详情', exact=True).click()
    disclosure.click()
    assert not disclosure.locator('..').evaluate('node => node.open')
    assert page.evaluate('OntologyModel.S.selected') == 'urn:dir:1'
    assert not inspector.is_visible()

    page.evaluate('''() => {
      const summary=structuredClone(fixtureSummary);
      summary.classes.push({id:'urn:legacy',label_zh:'旧类型',active:false});
      OntologyModel.S.summary=summary;OntologyModel.select(null);
    }''')
    kind = page.get_by_role('combobox', name='术语种类')
    kind.select_option('relation')
    assert catalog.get_by_role('button', name=re.compile('任职于')).is_visible()
    page.get_by_role('button', name='继承层级', exact=True).click()
    assert kind.is_visible() and kind.input_value() == 'relation'
    active = page.get_by_role('checkbox', name='只看有效术语')
    assert active.is_visible()
    tree = page.get_by_role('tree', name='实体类继承导航')
    results = page.locator('#om-hierarchy-results')
    assert not tree.is_visible()
    assert results.get_by_role('button', name=re.compile('任职于')).is_visible()
    assert not results.get_by_role('button', name=re.compile('姓名')).is_visible()
    kind.select_option('attribute')
    assert not tree.is_visible()
    attribute = results.get_by_role('button', name=re.compile('姓名'))
    attribute.click()
    assert '姓名' in inspector.locator('#om-detail-host').inner_text()
    assert attribute.is_visible()
    inspector.get_by_role('button', name='关闭定义详情', exact=True).click()
    kind.select_option('class')
    assert not results.is_visible()
    legacy = tree.get_by_role('button', name=re.compile('旧类型.*已停用'))
    assert legacy.is_visible()
    active.check()
    assert not legacy.is_visible()
    branch = tree.locator('[data-tree-toggle="urn:thing"]')
    branch.click()
    search = page.get_by_role('searchbox', name='搜索本体术语')
    search.fill('urn:staff')
    assert tree.get_by_role('treeitem').count() == 3
    for name in ['业务对象', '人员', '员工']:
        assert tree.get_by_role('button', name=name, exact=True).is_visible()
    assert page.evaluate("OntologyCanvas.__cy().nodes().length") == 5
    tree.get_by_role('button', name='员工', exact=True).click()
    assert '员工' in inspector.locator('#om-detail-host').inner_text()
    assert page.evaluate("OntologyCanvas.__cy().$id('urn:staff').hasClass('is-focus')")
    inspector.get_by_role('button', name='关闭定义详情', exact=True).click()
    search.fill('搜索不到的类')
    assert tree.get_by_text('未找到匹配的实体类型').is_visible()
    search.fill('')
    assert branch.get_attribute('aria-expanded') == 'false'
    kind.select_option('')
    assert tree.is_visible() and results.is_visible()
    search.fill('任职于')
    assert results.get_by_role('button', name=re.compile('任职于')).is_visible()
    assert not results.get_by_role('button', name=re.compile('姓名')).is_visible()
    page.get_by_role('button', name='术语卡片', exact=True).click()
    assert kind.is_visible() and kind.input_value() == ''
    assert search.is_visible() and search.input_value() == '任职于' and active.is_checked()
    assert page.locator('.om-cards-host').get_by_role('button', name='任职于', exact=True).is_visible()
    return {'width': width, 'checks': 'directory gestures, shared filters, related terms, ancestor paths and canvas focus'}


def check(width=1600, inheritance_only=False, relations_only=False, link_only=False,
          attributes_only=False, dense_only=False, directory_only=False):
    html = re.sub(r'<script\b[^>]*>[\s\S]*?</script>', '',
                  (WEB / 'index.html').read_text(encoding='utf-8'), flags=re.I)

    def style(match):
        name = re.search(r'href="/assets/([^"?]+\.css)', match.group())
        return '<style>' + (WEB / name[1]).read_text(encoding='utf-8') + '</style>' if name else ''

    html = re.sub(r'<link\b[^>]*>', style, html, flags=re.I)
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True,
            executable_path=r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
            args=['--disable-gpu', '--disable-accelerated-2d-canvas'], timeout=20000)
        page = browser.new_page(viewport={'width': width, 'height': 1000}, reduced_motion='reduce')
        page.set_default_timeout(8000)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.route('**/*', lambda route: route.abort())
        page.set_content(html, wait_until='domcontentloaded')
        page.evaluate('''() => {
          window.current='p';window.endpoint=suffix=>'/api/projects/p'+suffix;
          document.documentElement.classList.remove('auth-pending');document.body.classList.add('is-admin');
          document.querySelectorAll('main>.tab').forEach(tab=>tab.classList.toggle('hidden',tab.id!=='tab-ontology-model'));
          window.status=()=>{};window.wb={clearVersionContext(){},setVersionContext(){}};
          window.fixtureSummary={classes:[
            {id:'urn:thing',label_zh:'业务对象',description:'业务模型中的基础对象。'},
            {id:'urn:person',label_zh:'人员',parents:['urn:thing'],description:'参与业务活动的人员。'},
            {id:'urn:staff',label_zh:'员工',parents:['urn:person']},
            {id:'urn:org',label_zh:'组织',parents:['urn:thing']},
            {id:'urn:notice',label_zh:'通知',parents:[]},
          ],relations:[{id:'urn:works',label_zh:'任职于',domain:['urn:person'],range:['urn:org']}],
          attributes:[{id:'urn:name',label_zh:'姓名',domain:['urn:person'],range:['http://www.w3.org/2001/XMLSchema#string']}]};
          window.writes=[];window.failWrite=false;
          window.api=async url=>url.includes('relation-usage')?{declared:{domain:[],range:[]},inferred:{domain:[],range:[]},missing:{}}:
            url.endsWith('/ontologies')?{versions:[]}:{};
        }''')
        for name in ['vendor/cytoscape.min.js', 'ontology-model-catalog.js', 'ontology-model-attributes.js',
                     'ontology-model-identity.js', 'ontology-model.js', 'ontology-model-canvas.js', 'ontology-model-panel.js']:
            page.add_script_tag(content=(WEB / name).read_text(encoding='utf-8'))
        page.evaluate('''() => {
          Object.assign(OntologyModel.S,{summary:fixtureSummary,ontologyId:'published',view:'types'});
          OntologyModel.select('urn:thing');OntologyModel.select(null);
          OntologyModel.sendCommand=async command=>{if(failWrite)throw Error('模拟提交失败');writes.push(command);};
        }''')
        page.evaluate("OntologyModel.setInspector(false)")
        directory = page.get_by_role('button', name='术语目录', exact=True)
        if width <= 650:
            assert directory.get_attribute('aria-expanded') == 'false'
            assert not page.get_by_role('searchbox', name='搜索本体术语').is_visible()
            directory.click()
            assert page.get_by_role('searchbox', name='搜索本体术语').is_visible()
            directory.click()
            assert directory.get_attribute('aria-expanded') == 'false'
        page.get_by_role('button', name='适应画布', exact=True).click()
        initial_zoom = page.evaluate('OntologyCanvas.__cy().zoom()')
        page.get_by_role('button', name='放大画布', exact=True).click()
        assert page.evaluate('OntologyCanvas.__cy().zoom()') > initial_zoom
        page.get_by_role('button', name='缩小画布', exact=True).click()
        assert abs(page.evaluate('OntologyCanvas.__cy().zoom()') - initial_zoom) < .001
        if inheritance_only:
            result = check_inheritance(page, width)
            assert not errors, errors
            browser.close()
            return result
        if relations_only:
            result = check_relations(page, width)
            assert not errors, errors
            browser.close()
            return result
        if link_only:
            result = check_canvas_link(page, width)
            assert not errors, errors
            browser.close()
            return result
        if attributes_only:
            if width <= 650:
                directory.click()
            result = check_attributes(page, width)
            assert not errors, errors
            browser.close()
            return result
        if directory_only:
            result = check_directory(page, width)
            assert not errors, errors
            browser.close()
            return result
        if dense_only:
            result = check_dense_views(page, width)
            assert not errors, errors
            browser.close()
            return result
        # Help is absent in the old UI: this also makes the visual simplification red-capable.
        page.evaluate("OntologyModel.select('urn:person')")
        help_button = page.locator('#om-detail-host .om-help-button').first
        assert help_button.count(), 'field explanations need an adjacent question-mark control'
        help_button.hover()
        tooltip = page.locator('#om-detail-host [role=tooltip]:visible').first
        tooltip.wait_for(state='visible')
        assert tooltip.inner_text().strip()
        tip_box = tooltip.bounding_box()
        assert tip_box['x'] >= 0 and tip_box['x'] + tip_box['width'] <= width
        help_button.focus()
        help_button.press('Escape')
        assert not tooltip.is_visible()
        help_button.blur()
        help_button.focus()
        assert page.locator('#om-detail-host [role=tooltip]:visible').count() == 1
        help_button.press('Escape')
        notes = page.locator('#om-detail-host > .om-detail-card > .om-detail-sec > .om-detail-note').all_text_contents()
        assert not any('做什么' in note for note in notes), 'routine field explanations are in help popovers'
        print(f'{width}: help controls passed', flush=True)

        # Actual node click must travel through the canonical controller and move the camera.
        page.evaluate("OntologyModel.select(null);OntologyModel.setInspector(false);OntologyCanvas.__cy().$id('urn:person').position({x:750,y:500});OntologyCanvas.__cy().zoom(.55);OntologyCanvas.__cy().pan({x:-90,y:0})")
        canvas = page.locator('.om-canvas-stage')
        canvas.scroll_into_view_if_needed()
        point = page.evaluate("OntologyCanvas.__cy().$id('urn:person').renderedPosition()")
        rect = canvas.bounding_box()
        page.mouse.click(rect['x'] + point['x'], rect['y'] + point['y'])
        page.wait_for_function("OntologyModel.S.selected==='urn:person'")
        assert page.locator('#tab-ontology-model').evaluate("e=>e.classList.contains('om-inspector-open')")
        assert page.evaluate("OntologyCanvas.__cy().$id('urn:person').hasClass('is-focus')")
        assert page.evaluate("OntologyCanvas.__cy().$id('urn:notice').hasClass('is-muted')")
        focused = page.evaluate('''() => {const cy=OntologyCanvas.__cy(),node=cy.$id('urn:person');
          return {point:node.renderedPosition(),width:cy.width(),height:cy.height(),zoom:cy.zoom(),
            card:node.boundingBox(),inspector:document.getElementById('om-inspector-shell').getBoundingClientRect().toJSON()};}''')
        assert focused['zoom'] > .55, focused
        if width > 1280:
            assert abs(focused['point']['x'] - focused['width'] / 2) < 2
        print(f'{width}: node click and camera passed', flush=True)

        page.evaluate("OntologyModel.select('urn:works')")
        inspector = page.locator('#om-detail-host')
        editor = inspector.locator('.om-constraint-edit')
        editor.locator('summary').first.click()
        picker = editor.locator('.om-type-picker').first
        picker.locator('summary').click()
        picker.get_by_placeholder('搜索实体类型').fill('员工')
        picker.get_by_role('checkbox', name='员工', exact=True).check()
        picker.get_by_placeholder('搜索实体类型').fill('')
        picker.get_by_role('checkbox', name='人员', exact=True).uncheck()
        assert page.evaluate('writes.length') == 0, 'selection changes stay local until Apply'
        page.evaluate('failWrite=true')
        picker.get_by_role('button', name='应用选择', exact=True).click()
        picker.get_by_text('模拟提交失败', exact=True).wait_for()
        assert page.evaluate('writes.length') == 0
        assert picker.get_by_role('checkbox', name='员工', exact=True).is_checked()
        page.evaluate('failWrite=false')
        picker.get_by_role('button', name='应用选择', exact=True).click()
        page.wait_for_function('writes.length===1')
        assert page.evaluate('writes[0]') == {'action':'batch','commands':[
            {'action':'remove_domain','target_iri':'urn:works','value':'urn:person'},
            {'action':'add_domain','target_iri':'urn:works','value':'urn:staff'},
        ]}
        assert picker.get_by_role('button', name='应用选择', exact=True).is_disabled()
        picker.get_by_role('button', name='应用选择', exact=True).dispatch_event('click')
        assert page.evaluate('writes.length') == 1, 'unchanged selection cannot create another command'
        print(f'{width}: type selection and retry passed', flush=True)
        OUTPUT.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(OUTPUT / f'type-picker-{width}.png'), full_page=True)

        # Persisted unknown/inactive endpoint declarations must survive selecting another type.
        page.evaluate("fixtureSummary.relations[0].range=['urn:legacy'];OntologyModel.select('urn:works')")
        inspector.locator('.om-constraint-edit > summary').click()
        target = inspector.locator('.om-type-picker').nth(1)
        target.locator('summary').click()
        assert target.locator('input[type=checkbox][value="urn:legacy"]').is_checked()
        target.get_by_role('checkbox', name='组织', exact=True).check()
        target.get_by_role('button', name='应用选择', exact=True).click()
        page.wait_for_function('writes.length===2')
        assert page.evaluate('writes[1].commands') == [
            {'action':'add_range','target_iri':'urn:works','value':'urn:org'}]
        page.evaluate("OntologyModel.S.preview={id:'history'};OntologyModel.select('urn:works')")
        assert inspector.locator('.om-type-picker').count() == 0, 'historical definitions stay read-only'
        page.evaluate("OntologyModel.S.preview=null;fixtureSummary.relations[0].range=['urn:org'];OntologyModel.select(null);OntologyModel.setInspector(false)")
        page.get_by_role('button', name='重新布局', exact=True).click()
        page.evaluate("OntologyModel.select('urn:person')")
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        assert inspector.evaluate('e=>e.scrollWidth<=e.clientWidth+1')
        if width <= 1280:
            assert inspector.evaluate('e=>e.clientHeight>e.parentElement.clientHeight-100'), 'drawer details use the available height'
        assert not inspector.locator('.om-retire').evaluate('e=>e.open'), 'lifecycle actions start collapsed'
        page.screenshot(path=str(OUTPUT / f'ontology-{width}.png'), full_page=True)
        assert not errors, errors
        browser.close()
        return {'width':width,'console_errors':errors,'checks':'focus, help, type selection, retry, legacy values, history, containment'}


if __name__ == '__main__':
    import sys
    parent_mode = '--parents' in sys.argv
    relation_mode = '--relations' in sys.argv
    link_mode = '--link' in sys.argv
    attribute_mode = '--attributes' in sys.argv
    dense_mode = '--dense-views' in sys.argv
    directory_mode = '--directory' in sys.argv
    sizes = [int(arg) for arg in sys.argv[1:] if not arg.startswith('--')] or [1600, 1280, 390]
    for viewport in sizes:
        print(json.dumps(check(viewport, inheritance_only=parent_mode, relations_only=relation_mode,
                               link_only=link_mode, attributes_only=attribute_mode,
                               dense_only=dense_mode, directory_only=directory_mode), ensure_ascii=False), flush=True)
