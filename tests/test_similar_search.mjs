/** Progressive similarity search retains bounded levels and ignores superseded map replies. */
import assert from 'node:assert/strict';
import {createSimilarSearch, readSimilarPage} from '../web/similar-search.js';

class Element {
  value = '';
  children = [];
  listeners = {};
  addEventListener(type, handler) { this.listeners[type] = handler; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute(name, value) { this[name] = value; }
  focus() { document.activeElement = this; }
  contains() { return false; }
}
const fields = new Map();
const field = id => {
  if (!fields.has(id)) fields.set(id, new Element());
  return fields.get(id);
};
globalThis.document = {getElementById:field, createElement:() => new Element()};
let scope = {projectId:'a/b', snapshotId:'old'};
const query = field('similar-query'), results = field('similar-results');
const requests = [], selected = [];
const api = (path, body, options) => new Promise(resolve => requests.push({path,body,options,resolve}));
const search = createSimilarSearch({api, getScope:() => scope, onSelect:row => selected.push(row.id)});
const answer = async (level, row, overrides = {}) => {
  requests.at(-1).resolve({snapshotId:'old', sourceKind:'map-similarity', approximate:true, level,
    results:[{codeProjectId:'a', ...row}], ...overrides});
  await new Promise(resolve => setImmediate(resolve));
};
const submit = text => {
  query.value = text;
  query.listeners.input();
  field('similar-form').listeners.submit({preventDefault(){}});
};
field('navigation-search').value = 'unrelated';
submit('first');
assert.equal(requests[0].path, '/projects/a%2Fb/search-nodes');
assert.deepEqual(JSON.parse(JSON.stringify(requests[0].body)), {query:'first',snapshotId:'old',explore:true,limit:10});
await answer('projects', {label:'A',path:'module/a',fileCount:4});
assert.match(results.children[0].children[1].textContent,/module\/a/);
results.children[0].listeners.click();
assert.equal(requests[1].body.codeProjectId, 'a');
await answer('files', {label:'B.cs',file:'lib/B.cs', score:0});
assert.match(field('similar-status').textContent,/первые записи/);
submit('second');
assert.equal(requests[2].body.codeProjectId,'a');
await answer('files', {label:'C.cs',file:'lib/C.cs'});
results.children[0].listeners.click();
assert.equal(requests[3].body.file, 'lib/C.cs');
const symbol = {label:'<b>Run</b>',id:'raw:123',file:'lib/C.cs',line:9,groupId:'g',groupOffset:51,codeProjectId:'a'};
await answer('symbols', symbol);
assert.equal(results.children[0].children[0].textContent, symbol.label);
await results.children[0].listeners.click();
assert.deepEqual(selected,['raw:123']);
field('similar-back').listeners.click();
assert.equal(results.children[0].children[0].textContent,'C.cs');
assert.equal(query.value,'second');
field('similar-back').listeners.click();
assert.equal(query.value,'first');
assert.equal(requests.length,4);
assert.equal(field('navigation-search').value,'unrelated');
submit('late');
scope = {...scope,snapshotId:'new'};
search.sync();
assert.ok(requests.at(-1).options.signal.aborted);
await answer('projects',{label:'stale'});
assert.equal(results.children.length,0);
submit('new');
await answer('projects',{label:'stale'});
assert.match(field('similar-status').textContent,/не соответствует/);
assert.equal(results.children.length,0);

const data = {snapshotId:'new',metadata:{snapshotId:'new',groupingAlgorithm:'graphistry'},groupId:'g',
  projectScope:'a',offset:48,total:52,nodes:[symbol],edges:[]};
const pageApi = async path => {
  const request = new URL(path,'http://localhost');
  assert.equal(request.pathname,'/projects/a%2Fb/map-group');
  for (const [name,value] of Object.entries({groupId:'g',projectScope:'a',offset:'48',limit:'48'})) {
    assert.equal(request.searchParams.get(name),value);
  }
  return data;
};
const map = {...scope,algorithm:'graphistry'};
assert.equal((await readSimilarPage(pageApi,map,symbol)).page.offset,48);
await assert.rejects(readSimilarPage(pageApi,map,{...symbol,id:'absent'}),/нет выбранного/);
console.log('Similarity scope, stale replies and bounded page PASS');
