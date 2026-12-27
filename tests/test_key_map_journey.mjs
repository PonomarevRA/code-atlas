import assert from 'node:assert/strict';
import test from 'node:test';
import {dependencyFocus, traceParameters} from '../web/key-map-trace.js';
import {extendTrail, MAX_VIEW_NODES} from '../web/key-map-journey.js';
import {journeyLabels} from '../web/key-map-journey-labels.js';

test('window, pattern, path and saved selection share ordinal zero and a zero-depth limit', () => {
  const start = {ord: 0, label: 'Start'};
  const focus = dependencyFocus(start, 'incoming', 0);
  assert.deepEqual(traceParameters({...focus, target: start}),
    {dependencyRoot: 0, dependencyDirection: 'incoming', dependencyDepth: 0, dependencyTarget: 0});
  assert.deepEqual(traceParameters(dependencyFocus(start)), {dependencyRoot: 0, dependencyDirection: 'outgoing'});
  assert.deepEqual(traceParameters(null), {});
});

test('a direct walk keeps repeated visits, isolates history and signals overflow without moving the root', () => {
  const start = {ord: 4, label: 'A', x: 4};
  const previous = extendTrail(start);
  const branch = extendTrail({ord: 7, label: 'B'}, previous);
  let walked = extendTrail(start, branch);
  assert.deepEqual(previous, [{ord: 4, label: 'A'}]);
  assert.deepEqual(walked.map(step => step.ord), [4, 7, 4]);
  while (walked.length <= MAX_VIEW_NODES) walked = extendTrail(start, walked);
  assert.equal(MAX_VIEW_NODES, 120);
  assert.equal(extendTrail(start, walked), walked);
});

test('journey controls and traversal outcomes exist in both Atlas languages', () => {
  const en = journeyLabels('en-US');
  const ru = journeyLabels('ru-RU');
  assert.deepEqual(Object.keys(en).sort(), Object.keys(ru).sort());
  for (const key of ['path', 'no-path', 'depth-exhausted', 'budget-exhausted', 'visited', 'open']) {
    assert.ok(en[key] && ru[key]);
    assert.notEqual(en[key], ru[key]);
  }
});
