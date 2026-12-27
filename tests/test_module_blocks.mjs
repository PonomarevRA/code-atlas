/** Exercise the inspector without a network, including transports that ignore cancellation. */
import assert from 'node:assert/strict';
import {mountModuleBlocks} from '../web/module-blocks.js';

class Element {
  children = [];
  listeners = {};
  text = '';
  /** Match the browser's text-only replacement semantics, including on retry. */
  set textContent(value) { this.text = value; this.children = []; }
  get textContent() { return [this.text, ...this.children.map(child => child.textContent)].join(' '); }
  set innerHTML(value) { throw new Error('Repository markup was interpreted: ' + value); }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.text = ''; this.children = children; }
  addEventListener(name, callback) { this.listeners[name] = callback; }
  setAttribute(key, value) { this[key] = value; }
  focus() { document.activeElement = this; }
  contains(node) { return this === node || this.children.some(child => child.contains(node)); }
  /** Find the first clickable descendant whose visible label matches a user intent. */
  action(pattern) {
    if (this.listeners.click && pattern.test(this.textContent)) return this;
    for (const item of this.children) {
      const match = item.action(pattern);
      if (match) return match;
    }
  }
}

globalThis.document = {createElement: () => new Element(), activeElement:new Element()};
const session = new AbortController();
const content = new Element(), status = new Element(), title = new Element();
const requests = [];
const fetcher = (url, options) => new Promise(resolve => {
  requests.push({url, signal:options.signal, body:JSON.parse(options.body), resolve});
});
const coverage = {partial:true, files:12, imports:4, unresolved:1};
const block = {id:'core', label:'Core', responsibility:'<img onerror=alert(1)>', fileCount:1,
  incomingCount:2, outgoingCount:1, incoming:[{id:'api',count:2,evidence:[{file:'api/index.ts',line:15,targetFile:'core/credit.ts'}]}], outgoing:[{id:'data',count:1}],
  interfaces:[{name:'Credit', file:'core/credit.ts', line:9, basis:'declared-public'},
    {name:'read',file:'core/store.ts',line:null,basis:'imported-symbol'}],
  recommendations:[{reason:'Общая зависимость', suggestedFolder:'services/data', functions:['read','load'], files:['a.ts','b.ts']}], files:['core/credit.ts']};

/** Return a single bounded page, retaining explicit snapshot control for negative cases. */
function respond(index, items, extra = {}) {
  const data = {snapshotId:'pinned', grouping:'functional', coverage, total:items.length, items, nextOffset:null, ...extra};
  requests[index].resolve({ok:true, json:async () => data});
}

const start = mountModuleBlocks({projectId:'a/b', snapshotId:'pinned', signal:session.signal,
  isCurrent:() => !session.signal.aborted, fetcher, content, status, title});
assert.equal(requests[0].url, '/api/projects/a%2Fb/module-blocks');
assert.deepEqual(requests[0].body, {snapshotId:'pinned',depth:2,offset:0,limit:20,grouping:'functional'});
assert.equal(content['aria-busy'],'true');
const outside = document.activeElement;
respond(0,[block],{nextOffset:1,total:2});
await start;
assert.equal(document.activeElement, outside, 'A background result must not steal focus');
assert.match(content.textContent,/частичное/);
assert.match(content.textContent,/<img onerror/);
assert.doesNotMatch(content.textContent,/credit.ts/);
const next = content.action(/Далее/).listeners.click();
assert.equal(requests[1].body.offset,1);
respond(1,[{...block,id:'services'}],{total:2});
await next;
const detail = content.action(/services/).listeners.click();
assert.equal(requests[2].body.blockId,'services');
respond(2,[{...block,id:'services'}]);
await detail;
assert.match(content.textContent,/core\/credit.ts:9/);
assert.match(content.textContent,/Импортируется из другого блока/);
assert.match(content.textContent,/read, load/);
assert.match(content.textContent,/a.ts, b.ts/);
assert.ok(content.textContent.includes('api/index.ts:15 → core/credit.ts'));
assert.ok(content.textContent.includes('Возможная папка — services/data'));
const first = content.action(/api/).listeners.click();
const second = content.action(/data/).listeners.click();
assert.equal(requests[3].signal.aborted,true);
respond(4,[{...block,id:'data',label:'Current detail',interfaceCount:3}]);
respond(3,[{...block,id:'api',label:'Stale detail'}]);
await Promise.all([first,second]);
assert.match(content.textContent,/Current detail/);
assert.doesNotMatch(content.textContent,/Stale detail/);
const imports = content.action(/Все импорты/).listeners.click();
assert.equal(requests[5].body.collection,'imports');
respond(5,[{file:'store.ts',line:18,targetFile:'model.ts',deferred:true}],{blockId:'data',collection:'imports'});
await imports;
assert.ok(content.textContent.includes('store.ts:18 → model.ts · отложенный'));
content.action(/К блоку/).listeners.click();
const interfaces = content.action(/Все интерфейсы/).listeners.click();
const scope = {blockId:'data',collection:'interfaces',total:3};
respond(6,block.interfaces,{...scope,nextOffset:2});
await interfaces;
const more = content.action(/Далее/).listeners.click();
assert.equal(requests[7].body.collection,'interfaces');
assert.equal(requests[7].body.blockId,'data');
assert.equal(requests[7].body.offset,2);
respond(7,[{name:'Another',file:'store.ts',line:5,basis:'declared-public'}],scope);
await more;
assert.match(content.textContent,/Another/);
content.action(/К блоку/).listeners.click();
content.action(/К списку/).listeners.click();
assert.match(content.textContent,/services/);
assert.equal(requests.length,8);
const stale = content.action(/Назад/).listeners.click();
respond(8,[],{snapshotId:'stale'});
await stale;
assert.match(status.textContent,/Не удалось/);
assert.match(content.textContent,/services/);
const retry = status.action(/Повторить/).listeners.click();
const folders = content.action(/Только папки/).listeners.click();
assert.equal(requests[9].signal.aborted,true);
assert.equal(requests[10].body.grouping,'folder');
respond(10,[block],{grouping:'folder'});
await Promise.all([retry, folders]);
const folderDetail = content.action(/core/).listeners.click();
assert.equal(requests[11].body.grouping,'folder');
session.abort();
await folderDetail;
assert.equal(requests[11].signal.aborted,true);
console.log('Module blocks pinned pagination, late responses, focus and cancellation PASS');

// A header-only direction stays separate from imports, including on drill-down and return.
{
  const start = requests.length;
  const headers = {...coverage, includes:8, crossBlockIncludes:8, includeCoverage:{raw:8}};
  const site = {file:'src/main.cpp', line:2, targetFile:'include/api.h',
    provider:'native-cpp', confidence:'EXTRACTED', relation:'includes'};
  const src = {...block, id:'src', label:'src', outgoing:[], outgoingCount:0, incomingIncludes:[],
    incomingIncludesCount:0, outgoingIncludesCount:1, outgoingIncludes:[{id:'include', count:8, evidence:[site]}]};
  const first = mountModuleBlocks({projectId:'demo', snapshotId:'pinned', signal:new AbortController().signal,
    isCurrent:() => true, fetcher, content, status, title});
  respond(start, [src], {depth:2, coverage:headers});
  await first;
  const shallow = content.action(/Верхний уровень папок/).listeners.click();
  const scope = {depth:1, grouping:'folder', coverage:headers};
  respond(start+1, [src], scope);
  await shallow;
  const detail = content.action(/\bsrc\b/).listeners.click();
  assert.equal(requests[start+2].body.depth, 1);
  respond(start+2, [src], scope);
  await detail;
  assert.ok(content.action(/^include · 8$/));
  const page = content.action(/Все #include блока/).listeners.click();
  assert.equal(requests[start+3].body.collection, 'includes');
  assert.equal(requests[start+3].body.depth, 1);
  respond(start+3, [site], {...scope, blockId:'src', collection:'includes'});
  await page;
  assert.match(content.textContent, /src\/main.cpp:2 → include\/api.h · #include · native-cpp · EXTRACTED/);
  content.action(/К блоку/).listeners.click();
  assert.ok(content.action(/Все импорты блока/));
}
console.log('Header navigation, depth and independent import evidence PASS');

// Exercise the real lazy host too. Dismissal during import must not start an HTTP request.
const {SystemArchitectureView} = await import('../web/system-architecture.js');
const elements = new Map();
document.getElementById = id => {
  if (!elements.has(id)) elements.set(id, new Element());
  return elements.get(id);
};
const get = document.getElementById;
get('view-mode').value = 'system';
let restored = 0;
let reportRequest;
const started = new Promise(resolve => { reportRequest = resolve; });
const host = new SystemArchitectureView({
  state:{project:{id:'repo'}, graph:{metadata:{snapshotId:'pinned'}}}, view:{},
  fetcher:(...args) => { reportRequest(); return fetcher(...args); },
  onInspectBlocks:() => () => { restored++; },
});
const initial = requests.length;
const opening = host.openBlocks();
host.closeBlocks(true);
await opening;
assert.equal(requests.length,initial);
assert.equal(restored,1);
assert.equal(document.activeElement,get('module-blocks-open'));
const active = host.openBlocks();
await started;
assert.equal(requests.length,initial+1);
assert.equal(get('module-blocks').hidden,false);
host.cancelPending();
await active;
assert.equal(requests.at(-1).signal.aborted,true);
assert.equal(get('module-blocks').hidden,true);
assert.equal(get('module-blocks-open')['aria-expanded'],'false');
assert.equal(restored,1,'A path transition must not reopen the old inspector');
console.log('Lazy host activation and path handoff PASS');
