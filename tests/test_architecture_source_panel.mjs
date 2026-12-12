import assert from 'node:assert/strict';
import { ArchitectureSourcePanel, architectureSourcePanelEnabled } from '../web/architecture-source-panel.js';

/** A minimal DOM harness for exact excerpt, focus, and asynchronous ownership. */
function fixture() {
  const owner = {activeElement:null, createElement:() => element()};
  function element() {
    return {
      ownerDocument:owner, dataset:{}, hidden:false, isConnected:true, children:[], textContent:'',
      addEventListener() {},
      append(...children) { this.children.push(...children); },
      replaceChildren(...children) { this.children = children; this.textContent = ''; },
      closest() { return null; },
      focus() { owner.activeElement = this; },
      querySelector(selector) {
        return this.children.find(child => child.className?.includes(selector.slice(1)));
      },
    };
  }
  const names = ['close','title','relation','snapshot','status','signature','code'];
  const fields = Object.fromEntries(names.map(name => [name, element()]));
  const root = element();
  root.hidden = true;
  root.querySelector = selector => fields[selector.match(/"([^"]+)"/)?.[1]];
  const requests = [];
  const panel = new ArchitectureSourcePanel(root, {fetcher:(url, options) =>
    new Promise(resolve => requests.push({url, options, resolve}))});
  const trigger = element(), fallback = element();
  let current = true;
  const selection = {relation:'Publisher → orders · publishes', trigger, resolveFocus:() => fallback,
    isCurrent:() => current};
  return {owner, root, panel, fields, requests, selection, fallback, expire() { current = false; }};
}

const context = {projectId:'p', snapshotId:'s', nodeId:'node', expectedFile:'event.py',
  expectedSourceHash:'a'.repeat(64), line:2};
const response = {snapshotId:'s', file:'event.py', sourceByteHash:context.expectedSourceHash,
  text:'from kafka import Producer\nproducer.publish(order)\nfinish()'};

/** Resolve one controlled transport call without relying on test wall-clock time. */
function complete(request, data, status = 200) {
  request.resolve({ok:status === 200, status, json:async () => data});
}

assert.equal(architectureSourcePanelEnabled('?sourceView=panel'), true);
for (const route of ['', '?sourceView=dialog', '?sourceView=other']) {
  assert.equal(architectureSourcePanelEnabled(route), false);
}

const good = fixture();
const success = good.panel.open(context, good.selection);
assert.equal(good.fields.status.dataset.state, 'loading');
assert.equal(good.owner.activeElement, good.fields.close);
assert.equal(good.requests[0].url, '/api/projects/p/source');
assert.deepEqual(JSON.parse(good.requests[0].options.body), {nodeId:'node', snapshotId:'s'});
complete(good.requests[0], response);
await success;
assert.equal(good.fields.status.dataset.state, 'verified');
const highlighted = good.fields.code.querySelector('.source-line-selected');
assert.equal(highlighted.dataset.line, '2');
assert.equal(highlighted.children[1].textContent, 'producer.publish(order)');
assert.match(good.fields.relation.textContent, /Publisher → orders · publishes/);
good.panel.close(true);
assert.equal(good.owner.activeElement, good.selection.trigger);
assert.equal(good.fields.code.children.length, 0);

for (const rejected of [{file:'other.py'}, {snapshotId:'old'}, {sourceByteHash:'b'.repeat(64)}, {text:'one line'}]) {
  const bad = fixture();
  const failure = bad.panel.open(context, bad.selection);
  complete(bad.requests[0], {...response, ...rejected});
  await failure;
  assert.equal(bad.fields.status.dataset.state, 'stale');
  assert.equal(bad.fields.code.children.length, 0);
}

const unavailable = fixture();
const absent = unavailable.panel.open(context, unavailable.selection);
complete(unavailable.requests[0], {error:'Файл недоступен'}, 404);
await absent;
assert.equal(unavailable.fields.status.dataset.state, 'unavailable');
assert.equal(unavailable.fields.code.children.length, 0);

const racing = fixture();
const first = racing.panel.open(context, racing.selection);
const second = racing.panel.open({...context, line:3}, racing.selection);
assert.equal(racing.requests[0].options.signal.aborted, true);
complete(racing.requests[1], response);
await second;
complete(racing.requests[0], {...response, text:'old\nwrong'});
await first;
assert.equal(racing.fields.code.querySelector('.source-line-selected').dataset.line, '3');
racing.selection.trigger.isConnected = false;
racing.panel.close(true);
assert.equal(racing.owner.activeElement, racing.fallback);

const expired = fixture();
const afterChange = expired.panel.open(context, expired.selection);
expired.expire();
complete(expired.requests[0], response);
await afterChange;
assert.equal(expired.root.hidden, true);
assert.equal(expired.fields.code.children.length, 0);
