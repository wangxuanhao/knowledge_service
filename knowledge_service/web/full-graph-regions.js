(function (root) {
  'use strict';

  const narrowWidth = 680;
  const desktopTypes = 8;
  const narrowTypes = 5;
  const nodeInset = .84;

  function gridAreas(types, width, height) {
    const count = types.length;
    const aspect = width / height;
    let columns = 1;
    let bestScore = Infinity;
    for (let candidate = 1; candidate <= count; candidate += 1) {
      const rows = Math.ceil(count / candidate);
      const cellAspect = aspect * rows / candidate;
      const emptyShare = (candidate * rows - count) / count;
      const score = Math.abs(Math.log(cellAspect / 1.6)) + emptyShare * .8;
      if (score < bestScore) {
        bestScore = score;
        columns = candidate;
      }
    }
    // A balanced grid keeps the busiest type near the middle, leaving
    // short routes to the other types and a fixed place for the directory.
    if(count===9)columns=3;
    const rows = Math.ceil(count / columns);
    const stepX = 2 * width / columns;
    const stepY = 2 * height / rows;
    return types.map((type, rank) => {
      const i=count===9?[4,3,5,1,7,0,2,6,8][rank]:rank;
      const row = Math.floor(i / columns);
      const usedColumns = Math.min(columns, count - row * columns);
      return {
        type,
        x: (i % columns - (usedColumns - 1) / 2) * stepX,
        y: ((rows - 1) / 2 - row) * stepY,
        rx: stepX * .45,
        ry: stepY * .43,
      };
    });
  }

  function intersects(box, {left, right, bottom, top}) {
    return box.x + box.rx >= left && box.x - box.rx <= right &&
      box.y + box.ry >= bottom && box.y - box.ry <= top;
  }

  class Layout {
    constructor(source, {width, height}) {
      const aspect = Math.max(.55, Math.min(2.6, width / Math.max(1, height)));
      this.fitBounds = {x: 0, y: 0, rx: .9 * aspect, ry: .9};

      const ranked = [...source.types].sort(([a, left], [b, right]) =>
        right.nodes.length - left.nodes.length || (a < b ? -1 : a > b ? 1 : 0));
      const types = ranked.slice(0, width < narrowWidth ? narrowTypes : desktopTypes)
        .map(([type]) => type);
      // Keep a slot for later types even when the first page fits in dedicated areas.
      const areas = gridAreas([...types, null], this.fitBounds.rx, this.fitBounds.ry);
      this.overflow = areas.pop();
      this.main = new Map(areas.map(area => [area.type, area]));
      this.subregions = new Map();

      // An inscribed rectangle keeps all overflow subregions inside the ellipse.
      const {x, y, rx, ry} = this.overflow;
      this.overflowRoot = {x, y, rx: rx * .68, ry: ry * .68};
      this.freeSlots = [this.overflowRoot];
      this.nextSlot = 0;
      for (const [type] of ranked.slice(types.length)) this.assignSubregion(type);
      this.setSource(source);
    }

    setSource(source) {
      if (this.source === source) return;
      this.source = source;
      this.sourceTypes = source.types.keys();
      this.syncedTypeCount = 0;
      this.positions = new WeakMap();
      this.links = new WeakMap();
    }

    // A single undirected overview line represents all links between two
    // displayed areas. Preserve individual directed edges in the source.
    connections(dataset) {
      let state = this.links.get(dataset);
      if (!state) {
        const areas = [...this.main.values(), this.overflow];
        const slots = new Map(areas.map((area, i) => [area.type, i]));
        state = {areas, slots, pairs: new Map(), scanned: 0};
        this.links.set(dataset, state);
      }
      const {areas, slots, pairs} = state;
      const slot = id => slots.get(String(dataset.records[dataset.nodeIndex.get(id)].type || '')) ?? areas.length - 1;
      for (; state.scanned < dataset.edgeCount; state.scanned++) {
        const edge = dataset.edges[state.scanned];
        const a = slot(edge.subject_id), b = slot(edge.object_id);
        if (a === b) continue;
        const key = Math.min(a,b) * areas.length + Math.max(a,b);
        if (!pairs.has(key)) pairs.set(key, {from: areas[a], to: areas[b], count: 0});
        pairs.get(key).count++;
      }
      return [...pairs.values()];
    }

    assignSubregion(type) {
      // Claim a quadrant and subdivide the three open quadrants in breadth-first
      // order. This adds room for new types without resizing any existing area.
      const slot = this.freeSlots[this.nextSlot];
      this.freeSlots[this.nextSlot] = null;
      this.nextSlot += 1;
      const {x, y, rx, ry} = slot;
      const halfX = rx / 2;
      const halfY = ry / 2;
      slot.area = {type, x: x - halfX, y: y + halfY, rx: halfX * .86, ry: halfY * .86};
      slot.children = [
        {x: x + halfX, y: y + halfY, rx: halfX, ry: halfY},
        {x: x - halfX, y: y - halfY, rx: halfX, ry: halfY},
        {x: x + halfX, y: y - halfY, rx: halfX, ry: halfY},
      ];
      this.freeSlots.push(...slot.children);
      this.subregions.set(type, slot.area);
    }

    syncTypes() {
      // GraphDataset appends to its type index. Do not exhaust the iterator:
      // its next entry may be a type arriving on a later page.
      while (this.syncedTypeCount < this.source.types.size) {
        const {value: type} = this.sourceTypes.next();
        if (!this.main.has(type) && !this.subregions.has(type)) this.assignSubregion(type);
        this.syncedTypeCount += 1;
      }
    }

    areas() {
      const areas = [];
      let mainCount = 0;
      for (const area of this.main.values()) {
        const count = this.source.types.get(area.type)?.nodes.length;
        if (count) {
          areas.push({...area, count, typeCount: 1});
          mainCount += count;
        }
      }
      const count = this.source.nodeCount - mainCount;
      if (count) {
        areas.push({...this.overflow, count, typeCount: this.source.types.size - areas.length});
      }
      return areas;
    }

    areaForType(type) {
      const count = this.source.types.get(type)?.nodes.length;
      if (!count) return null;
      this.syncTypes();
      return {...(this.main.get(type) || this.subregions.get(type)), count, typeCount: 1};
    }

    directory({label,query='',more=false,page=0,size=12}) {
      const needle=query.trim().toLowerCase(),rows=[];
      for(const [type,bucket] of this.source.types){
        if(more&&this.main.has(type))continue;
        const name=label(type);
        if(needle&&!name.toLowerCase().includes(needle)&&!type.toLowerCase().includes(needle))continue;
        rows.push({type,name,count:bucket.nodes.length});
      }
      rows.sort((a,b)=>b.count-a.count||a.name.localeCompare(b.name,'zh-CN'));
      const pages=Math.max(1,Math.ceil(rows.length/size));
      page=Math.max(0,Math.min(page,pages-1));
      return {items:rows.slice(page*size,(page+1)*size),page,pages,total:rows.length};
    }

    positionsFor(dataset) {
      this.syncTypes();
      const count = dataset.nodeCount;
      const length = count * 2;
      const previous = this.positions.get(dataset);
      if (previous?.view.length === length) return previous.view;

      let buffer = previous?.buffer;
      if (!buffer || buffer.length < length) {
        buffer = new Float32Array(Math.max(length, (buffer?.length || 0) * 2));
        if (previous) buffer.set(previous.view);
      }
      const source = this.source;
      for (let i = (previous?.view.length || 0) / 2; i < count; i += 1) {
        const record = dataset.records[i];
        const sourceIndex = dataset === source ? i : source.nodeIndex?.get(record.id);
        const canonical = sourceIndex === undefined ? dataset.positions : source.positions;
        const offset = (sourceIndex ?? i) * 2;
        const type = String(record.type || '');
        const area = this.main.get(type) || this.subregions.get(type) || this.overflow;
        buffer[i * 2] = area.x + canonical[offset] * area.rx * nodeInset;
        buffer[i * 2 + 1] = area.y + canonical[offset + 1] * area.ry * nodeInset;
      }
      const view = buffer.subarray(0, length);
      this.positions.set(dataset, {buffer, view});
      return view;
    }

    visibleSubregions(viewport, limit = 24) {
      this.syncTypes();
      const boxes = [];
      const pending = [this.overflowRoot];
      for (let i = 0; i < pending.length && boxes.length < limit; i += 1) {
        const slot = pending[i];
        if (!slot.area || !intersects(slot, viewport)) continue;
        const {area} = slot;
        const count = this.source.types.get(area.type)?.nodes.length;
        if (count && intersects(area, viewport)) boxes.push({...area, count, typeCount: 1});
        pending.push(...slot.children);
      }
      return boxes;
    }
  }

  root.GraphRegions = {Layout};
})(typeof window !== 'undefined' ? window : globalThis);
