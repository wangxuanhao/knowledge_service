const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {runInNewContext} = require('node:vm');

function editor() {
  const window = {};
  const source = readFileSync('knowledge_service/web/source-scope-correction.js', 'utf8');
  runInNewContext(source, {window});
  return window.SourceScopeCorrection;
}

const plain = value => JSON.parse(JSON.stringify(value));

test('scope correction sends only edited fields and preserves untouched timestamp precision', () => {
  const {draft, changes} = editor();
  const original = draft({valid_from:'2025-04-03T12:50:00Z', metadata:{applicability:{
    platforms:{mode:'specific',values:['美团']}, businesses:{mode:'all'}}}});
  const updated = {...original, audiencesMode:'specific', audiencesValues:'骑手\n骑手\n 商户 '};
  assert.deepEqual(plain(changes(original, updated)), {applicability:{
    platforms:{mode:'specific',values:['美团']}, businesses:{mode:'all'},
    audiences:{mode:'specific',values:['骑手','商户']}}});
  assert.deepEqual(plain(changes(original, {...original, valid_from:''})), {valid_from:null});
});

test('scope correction can clear an issuer and rejects a specific scope without a value', () => {
  const {draft, changes} = editor();
  const original = draft({metadata:{material_category:'regulatory',regulatory_issuer:'原机关'}});
  assert.deepEqual(plain(changes(original, {...original, regulatory_issuer:'  '})), {regulatory_issuer:null});
  assert.throws(() => changes(original, {...original, platformsMode:'specific'}), /适用平台/);
});

test('applying requires a current preview and sends that preview fingerprint with the expected revision', async () => {
  const {mount} = editor();
  const ownerDocument = {createElement(tag) {
    return {tag,ownerDocument,children:[],events:{},value:'',isConnected:true,
      append(...children) { this.children.push(...children); },
      replaceChildren(...children) { this.children=children; },
      setAttribute() {}, addEventListener(type,handler) { this.events[type]=handler; }};
  }};
  const host=ownerDocument.createElement('div');
  const calls=[];
  let saved;
  mount(host,{document:{version:7},endpoint:'/scope-correction',accepts:()=>true,onSaved:value=>{saved=value;},
    async request(path,body) {
      calls.push([path,plain(body)]);
      return path.endsWith('/preview')?{before:{},after:body.changes,preview_fingerprint:'captured',
        impact:{relations:{count:5,items:[{id:'r1'},{id:'r2'},{id:'r3'},{label:'第四条关系'}]},
          chunks:{count:2,items:[{label:'原文片段'}]},evidence:{count:2,items:[{label:'原文片段'}]}}}:{ok:true};
    }});
  const form=host.children[0].children.find(node=>node.tag==='form');
  const control=label=>form.children.find(node=>node.textContent===label).children[0];
  const [preview,apply]=form.children.find(node=>node.className==='row').children;
  const date=control('业务生效日期'), reason=control('更正原因（必填）');
  const help=form.children.at(-2);
  date.value='2026-01-01';
  assert.equal(preview.formNoValidate,true);
  assert.equal(apply.disabled,true);
  await form.onsubmit({preventDefault(){}});
  const affected = form.children.at(-1).children[1].children;
  const shown = JSON.stringify(affected, (key,value)=>['ownerDocument','events'].includes(key)?undefined:value);
  assert.match(shown,/第四条关系/);
  assert.match(shown,/另有 1 项/);
  assert.equal(apply.disabled,true);
  assert.match(help.textContent,/预览已完成.*填写更正原因/);
  const groups=affected.map(item=>item.children[0].children[0].textContent);
  assert.ok(groups.includes('随资料更新的切片 2 项'));
  assert.ok(groups.includes('保留原文引用的证据 2 项'));
  reason.value='更正录入日期';form.events.input({target:reason});
  assert.equal(apply.disabled,false);
  assert.match(help.textContent,/可以确认更正/);

  date.value='2026-02-01';form.events.input({target:date});
  assert.equal(apply.disabled,true);
  assert.match(help.textContent,/预览影响/);
  await form.onsubmit({preventDefault(){}});
  await apply.onclick();
  assert.deepEqual(calls.at(-1),['/scope-correction/apply',{
    expected_version:7,changes:{valid_from:'2026-02-01'},preview_fingerprint:'captured',reason:'更正录入日期',
  }]);
  assert.deepEqual(saved,{ok:true});
});
