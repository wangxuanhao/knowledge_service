const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function load() {
  const context = vm.createContext({window: {}, Float32Array});
  const web = path.join(__dirname, '../../knowledge_service/web');
  for (const file of ['full-graph.js', 'full-graph-regions.js']) {
    vm.runInContext(fs.readFileSync(path.join(web, file), 'utf8'), context);
  }
  return {...context.window.FullGraph, ...context.window.GraphRegions};
}

function addTypes(dataset, groups) {
  dataset.addNodes(groups.flatMap(([type, count]) => Array.from({length: count}, (_, i) => ({
    id: `${type}-${dataset.nodeCount + i}`, type,
  }))));
}

test('overview combines reciprocal region links, skips internal edges and updates after appends',()=>{
  const {GraphDataset,Layout}=load(),d=new GraphDataset();
  addTypes(d,[['A',2],['B',1]]);
  const layout=new Layout(d,{width:1000,height:480});
  d.addEdges([{id:'aa',subject_id:'A-0',object_id:'A-1'},{id:'ab',subject_id:'A-0',object_id:'B-0'}]);
  const links=layout.connections(d);
  assert.equal(links.length,1);assert.equal(links[0].count,1);
  d.addEdges([{id:'ba',subject_id:'B-0',object_id:'A-1'}]);
  assert.equal(layout.connections(d)[0].count,2);
  assert.equal(layout.connections(d)[0].count,2);
});

function geometry(area) {
  const {x, y, rx, ry} = area;
  return {x, y, rx, ry};
}

test('thousands of late types share one directory and can be searched without losing their exact IDs',()=>{
  const {Layout,GraphDataset}=load(),source=new GraphDataset();
  addTypes(source,Array.from({length:8},(_,i)=>['Main'+i,10-i]));
  const layout=new Layout(source,{width:1600,height:500});
  addTypes(source,Array.from({length:2500},(_,i)=>['Later'+i,1]));
  assert.equal(layout.areas().length,9);
  assert.equal(new Set(layout.areas().map(a=>a.y)).size,3);
  assert.equal(layout.areas()[0].x,0);assert.equal(layout.areas()[0].y,0);
  const label=t=>t==='Later2499'?'特别分类':t;
  const page=layout.directory({label,more:true,page:1,size:12});
  assert.equal(page.total,2500);assert.equal(page.items.length,12);
  assert.ok(page.items.every(row=>!layout.main.has(row.type)));
  assert.equal(layout.directory({label,query:'特别'}).items[0].type,'Later2499');
  assert.equal(layout.directory({label,query:'later2499'}).items[0].count,1);
  assert.equal(layout.directory({label,query:'不存在'}).total,0);
  assert.equal(layout.directory({label}).total,2508);
});

function contains(area, x, y) {
  return Math.hypot((x - area.x) / area.rx, (y - area.y) / area.ry) <= 1;
}

test('desktop and narrow plans rank loaded types and keep their areas apart', () => {
  const {Layout, GraphDataset} = load();
  const source = new GraphDataset();
  addTypes(source, [['H', 2], ['I', 1], ['G', 3], ['F', 4], ['E', 5], ['D', 6], ['C', 7], ['B', 8], ['A', 8]]);
  const desktop = new Layout(source, {width: 1200, height: 600});
  const narrow = new Layout(source, {width: 420, height: 600});
  assert.deepEqual(Array.from(desktop.areas(), area => area.type), ['A', 'B', 'C', 'D', 'E', 'F', 'G', 'H', null]);
  assert.deepEqual(Array.from(narrow.areas(), area => area.type), ['A', 'B', 'C', 'D', 'E', null]);
  assert.equal(desktop.areas().at(-1).count, 1);
  assert.equal(desktop.areas().at(-1).typeCount, 1);
  assert.equal(narrow.areas().at(-1).count, 10);
  assert.equal(narrow.areas().at(-1).typeCount, 4);
  assert.ok(desktop.fitBounds.rx / desktop.fitBounds.ry > 1.75);
  for (const area of desktop.areas()) {
    assert.ok(Math.abs(area.x) + area.rx <= desktop.fitBounds.rx);
    assert.ok(Math.abs(area.y) + area.ry <= desktop.fitBounds.ry);
    for (const other of desktop.areas()) {
      if (area.type === other.type) continue;
      assert.ok(Math.abs(area.x - other.x) >= area.rx + other.rx ||
        Math.abs(area.y - other.y) >= area.ry + other.ry);
    }
  }
  const projected = desktop.positionsFor(source);
  assert.equal(projected.length, source.nodeCount * 2);
  for (let i = 0; i < source.nodeCount; i += 1) {
    const area = desktop.areaForType(source.records[i].type);
    assert.ok(contains(area, projected[i * 2], projected[i * 2 + 1]));
  }
});

test('append transforms only new records and activates the reserved overflow without moving the graph', () => {
  const {Layout, GraphDataset} = load();
  const source = new GraphDataset();
  addTypes(source, [['A', 3], ['B', 2]]);
  const layout = new Layout(source, {width: 1200, height: 600});
  const original = layout.positionsFor(source);
  const canonical = source.positions.slice();
  const fit = geometry(layout.fitBounds);
  const firstArea = geometry(layout.areaForType('A'));
  assert.deepEqual(Array.from(layout.areas(), area => area.type), ['A', 'B']);
  const firstCount = source.nodeCount;
  source.records = new Proxy(source.records, {
    get(target, prop, receiver) {
      if (/^\d+$/.test(String(prop)) && Number(prop) < firstCount) {
        assert.fail('a loaded record was visited again on append');
      }
      return Reflect.get(target, prop, receiver);
    },
  });
  addTypes(source, [['C', 11], ['A', 2]]);
  const next = layout.positionsFor(source);
  assert.equal(next.length, source.nodeCount * 2);
  assert.equal(layout.positionsFor(source), next);
  assert.deepEqual(next.slice(0, original.length), original);
  assert.deepEqual(source.positions.slice(0, canonical.length), canonical);
  assert.deepEqual(geometry(layout.fitBounds), fit);
  assert.deepEqual(geometry(layout.areaForType('A')), firstArea);
  assert.equal(layout.areaForType('A').count, 5);
  assert.equal(layout.areas().at(-1).type, null);
  assert.equal(layout.areas().at(-1).count, 11);
  const subregion = layout.areaForType('C');
  assert.ok(contains(layout.areas().at(-1), subregion.x, subregion.y));
  assert.ok(contains(subregion, next[firstCount * 2], next[firstCount * 2 + 1]));
  const reranked = new Layout(source, {width: 1200, height: 600});
  assert.equal(reranked.areas()[0].type, 'C');
});

test('unindexed projections retain the source coordinates and grow in projection order', () => {
  const {Layout, GraphDataset} = load();
  const source = new GraphDataset();
  addTypes(source, [['A', 3], ['B', 2]]);
  const projection = new GraphDataset({indexTypes: false});
  const layout = new Layout(source, {width: 420, height: 600});
  const p = layout.positionsFor(source);
  projection.addNodes([source.records[4], source.records[1]], new Float32Array(4));
  const projected = layout.positionsFor(projection);
  assert.deepEqual(Array.from(projected), [p[8], p[9], p[2], p[3]]);
  projection.addNodes([source.records[0]], new Float32Array(2));
  assert.deepEqual(Array.from(layout.positionsFor(projection)), [p[8], p[9], p[2], p[3], p[0], p[1]]);
  assert.deepEqual(Array.from(projection.positions), Array(6).fill(0));
});

test('refresh preserves assigned boxes and recomputes positions for a different source order', () => {
  const {Layout, GraphDataset} = load();
  const first = new GraphDataset();
  addTypes(first, [['A', 3], ['B', 1]]);
  const layout = new Layout(first, {width: 420, height: 600});
  addTypes(first, [['Late', 1]]);
  const positions = layout.positionsFor(first);
  const late = geometry(layout.areaForType('Late'));
  const second = new GraphDataset();
  second.addNodes([first.records.at(-1), first.records[0]]);
  layout.setSource(second);
  assert.deepEqual(Array.from(layout.areas(), area => area.type), ['A', null]);
  assert.equal(layout.areaForType('B'), null);
  assert.deepEqual(geometry(layout.areaForType('Late')), late);
  assert.deepEqual(layout.positionsFor(second), new Float32Array([positions[8], positions[9], positions[0], positions[1]]));
  second.addNodes([first.records[3]]);
  assert.equal(layout.areaForType('B').count, 1);
  addTypes(second, [['New', 2]]);
  assert.deepEqual(geometry(layout.areaForType('Late')), late);
  assert.equal(layout.areas().at(-1).typeCount, 2);
});

test('visible overflow boxes respect the viewport, remain separate and obey a label budget', () => {
  const {Layout, GraphDataset} = load();
  const source = new GraphDataset();
  addTypes(source, [['A', 2]]);
  const layout = new Layout(source, {width: 420, height: 600});
  addTypes(source, Array.from({length: 90}, (_, i) => [`Late${i}`, 1]));
  const outer = layout.areas().at(-1);
  const boxes = Array.from({length: 90}, (_, i) => layout.areaForType(`Late${i}`));
  const visible = layout.visibleSubregions({left: -10, right: 10, bottom: -10, top: 10}, 9);
  assert.equal(visible.length, 9);
  for (const [i, area] of boxes.entries()) {
    assert.equal(area.count, 1);
    assert.ok(contains(outer, area.x + area.rx, area.y + area.ry));
    for (const other of boxes.slice(i + 1)) {
      assert.ok(Math.abs(area.x - other.x) >= area.rx + other.rx ||
        Math.abs(area.y - other.y) >= area.ry + other.ry);
    }
  }
  const target = boxes.at(-1);
  const viewport = {left: target.x - target.rx, right: target.x + target.rx,
    bottom: target.y - target.ry, top: target.y + target.ry};
  assert.deepEqual(Array.from(layout.visibleSubregions(viewport), area => area.type), [target.type]);
  assert.equal(layout.visibleSubregions({left: 10, right: 20, bottom: 10, top: 20}).length, 0);
});
