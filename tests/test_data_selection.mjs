/** Real data controllers and SVG scene, with deterministic request order and a minimal DOM. */
import assert from 'node:assert/strict';
import {test} from 'node:test';

/** Keep the event handlers and nested text that a user would see after a response. */
function element(tag) {
  return {tag, children: [], listeners: {}, classList: {toggle() {}}, style: {}, value: '', textContent: '',
    addEventListener(name, fn) {this.listeners[name] = fn;},
    setAttribute(name, value) {this[name] = value;},
    append(...children) {this.children.push(...children);},
    replaceChildren(...children) {this.children = children;},
    querySelectorAll() {return this.children.map(label => label.children[0]).filter(input => input.checked);},
    fire(name = 'click') {return this.listeners[name]();}};
}

/** Walk the generated table and SVG using actual rendered nodes, including row actions. */
function descendants(root) {
  return [root, ...root.children.flatMap(descendants)];
}
const controls = new Map();
const $ = id => document.getElementById(id);
globalThis.document = {
  getElementById(id) {if (!controls.has(id)) controls.set(id, element(id)); return controls.get(id);},
  createElement: element, createElementNS: (_, tag) => element(tag), createTextNode: element,
};
globalThis.Option = class { constructor(label, value) {this.label = label; this.value = value;} };
globalThis.location = {search: '?map=demo'};
globalThis.history = {replaceState() {}};
globalThis.window = {addEventListener() {}};

const map = {id: 'demo', title: 'Demo', snapshotId: 'v1', freshness: {status: 'current'}};
const files = [{path: 'sales.csv', sizeBytes: 20}];
const nodes = ['A', 'B'].map(id => ({kind: 'collection', id, label: id}));
nodes.push({id: 'S', kind: 'scenario', label: 'S'}, {id: 'R', kind: 'data-record', label: 'R'});
const calls = [];
let pending;

/** Hold exactly the next matching request until the test resolves or rejects it. */
function delay(operation) {
  const response = Promise.withResolvers();
  const sent = Promise.withResolvers();
  pending = {operation, response, sent};
  return {...response, sent: sent.promise};
}

/** First pages and cursors identify their collection even if the title is overwritten. */
function page(id) {
  return {...map, items: [{id, values: {sku: id + '-row'}}], nextCursor: 'cursor-' + id};
}

globalThis.fetch = async (path, options) => {
  const body = JSON.parse(options.body || '{}');
  const operation = path.split('?')[0].split('/').at(-1);
  calls.push({operation, body});
  let value;
  if (operation === pending?.operation) {
    const held = pending;
    pending = null;
    held.sent.resolve();
    value = await held.response.promise;
  } else if (operation === 'data-maps') value = {maps: [map], map};
  else if (operation === 'demo') value = map;
  else if (operation === 'data-files') value = {files};
  else if (operation === 'records') value = page(body.collectionId);
  else value = {...map, items: body.nodeId === 'data:demo' ? nodes : []};
  return {ok: true, json: async () => value};
};
await import('../web/data-controller.js');
const select = id => descendants($('graph')).find(node => node['aria-label'] === id).fire();
const discover = () => $('discover-form').fire('submit');
const create = () => $('create-form').fire('submit');
const checkbox = () => $('files').children[0].children[0];

test('changing root discards checked files and prevents a stale POST even without an input event', async () => {
  $('root').value = '/A';
  await discover();
  checkbox().checked = true;
  $('root').value = '/B';
  await create();
  assert.ok(!calls.some(call => call.body.files));
  $('root').value = '/A';
  await discover();
  checkbox().checked = true;
  $('root').value = '/B';
  $('root').fire('input');
  assert.equal($('files').children.length, 0);
  assert.equal($('create-form').hidden, true);
  await discover();
  assert.equal(checkbox().checked, false);
  checkbox().checked = true;
  await create();
  assert.equal(calls.find(call => call.body.files).body.root, '/B');
});

test('late discovery and errors cannot replace a newer list or undo a failed search', async () => {
  for (const failure of ['A', 'B']) {
    $('root').value = '/A';
    const held = delay('data-files');
    const first = discover();
    $('root').value = '/B';
    if (failure === 'B') {
      const second = delay('data-files');
      const search = discover();
      second.reject(new Error('B failed'));
      await search;
      held.resolve({files});
    } else {
      await discover();
      checkbox().checked = true;
      held.reject(new Error('A failed'));
    }
    await first;
    if (failure === 'B') {
      assert.equal($('create-form').hidden, true);
      assert.equal($('message').textContent, 'B failed');
    } else {
      assert.equal(checkbox().checked, true);
      assert.doesNotMatch($('message').textContent, /A failed/);
    }
  }
});

for (const operation of ['schema', 'records', 'trace', 'next', 'scenario', 'record']) {
  test('late ' + operation + ' cannot replace collection B or its cursor', async () => {
    if (operation === 'trace' || operation === 'next') await select('A');
    const held = delay(operation === 'next' ? 'records' : operation);
    let first;
    if (operation === 'trace') first = descendants($('records')).find(node => node.tag === 'button').fire();
    else if (operation === 'next') first = $('more').fire();
    else if (operation === 'scenario') first = select('S');
    else if (operation === 'record') first = select('R');
    else first = select('A');
    await held.sent;
    await select('B');
    const count = calls.length;
    const late = {...page('A'), nodes: ['A-trace'], freshness: {status: 'stale'}};
    if (operation === 'schema') late.items = [{id: 'C', label: 'C', kind: 'file'}];
    held.resolve(late);
    await first;
    assert.equal(calls.length, count, 'stale schema must not start a records request');
    assert.ok(!descendants($('graph')).some(node => node['aria-label'] === 'C'));
    assert.equal($('selection-title').textContent, 'B');
    assert.ok(descendants($('records')).some(node => node.textContent === 'B-row'));
    assert.doesNotMatch($('freshness').textContent, /изменились/);
    await $('more').fire();
    assert.equal(calls.at(-1).body.cursor, 'cursor-B');
  });
}

for (const outcome of ['success', 'failure']) {
  test('failed B stays selected after late A ' + outcome, async () => checkFailure(outcome));
}

/** A failed selection must keep its own error, with neither rows nor a pagination action. */
async function checkFailure(outcome) {
  await select('A');
  const prior = delay('records');
  const first = $('more').fire();
  const current = delay('records');
  const second = select('B');
  await current.sent;
  current.reject(new Error('B failed'));
  await second;
  if (outcome === 'failure') prior.reject(new Error('A failed'));
  else prior.resolve(page('A'));
  await first;
  assert.equal($('message').textContent, 'B failed');
  assert.equal($('selection-title').textContent, 'B');
  assert.equal($('records').children.length, 0);
  assert.equal($('more').hidden, true);
  const count = calls.length;
  await $('more').fire();
  assert.equal(calls.length, count);
}

test('project discovery uses the URL project for an explicit submit, ignoring root', async () => {
  controls.clear();
  calls.length = 0;
  location.search = '?project=project-1&file=sales.csv';
  await import('../web/data-controller.js?project-test');
  assert.equal(checkbox().checked, true);
  assert.ok(!calls.some(call => call.body.files));
  $('root').value = '/other';
  await create();
  const body = calls.find(call => call.body.files).body;
  assert.equal(body.projectId, 'project-1');
  assert.deepEqual(body.files, ['sales.csv']);
  assert.ok(!('root' in body));
});
