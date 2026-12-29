import assert from 'node:assert/strict';
import test from 'node:test';
import {callLocations, checkedLines, routeCamera, routeSteps} from '../web/key-map-route-model.js';
import {routeLabels} from '../web/key-map-route-labels.js';
import {groupNeighbors} from '../web/key-map-neighbors.js';

const source = {ord: 0, id: 'caller', label: 'Resolve', file: 'first.cs', x: 20, y: 25};
const target = {ord: 1, id: 'callee', label: 'Resolve', file: 'second.cs', x: 300, y: 48};
const step = {source: source.id, target: target.id, direction: 'incoming', relations: []};
const incoming = {ord: 1, target: source, direction: 'incoming'};
const result = {nodes: [target, source], distance: 1, steps: [step]};
const location = {file: source.file, nodeId: source.id, line: 17, edgeOrdinal: 0, sourceHash: 'a'.repeat(64)};

test('only identical directions, raw IDs and relation names share a neighbor row', () => {
  const edge = {node: source, direction: 'incoming', relation: 'calls'};
  const peers = [edge, {...edge, node: target}, {...edge, relation: 'imports'}, edge, {...edge, direction: 'outgoing'}];
  const grouped = groupNeighbors(peers);
  assert.deepEqual(grouped.map(item => item.count), [2, 1, 1, 1]);
  assert.equal(grouped[0].node, source);
  assert.equal(grouped[1].node, target);
  assert.equal(edge.count, undefined);
});

test('bind reversed steps to actual IDs and reject a mixed path or older format', () => {
  const [pair] = routeSteps(result, incoming);
  assert.equal(pair.source, source);
  assert.equal(pair.target, target);
  for (const wrong of [{steps: undefined}, {distance: 2}, {steps: [{...step, source: target.id}]},
    {steps: [{...step, direction: 'outgoing'}]}, {steps: [{...step, relations: [null]}]}]) {
    assert.equal(routeSteps({...result, ...wrong}, incoming), null);
  }
  assert.equal(routeSteps(result, {...incoming, ord: 3}), null);
  assert.deepEqual(routeSteps({nodes: [source], distance: 0, steps: []}, {...incoming, ord: 0}), []);
});

test('only exact call coordinates enable a read, never an import or declaration fallback', () => {
  const relation = {relation: 'calls', status: 'available', locations: [location, {...location, line: 18}]};
  assert.deepEqual(callLocations(relation, source), relation.locations);
  for (const wrong of [{status: 'unknown'}, {relation: 'imports'}, {locations: []},
    {locations: [{...location, line: 0}, {...location, nodeId: target.id}, {...location, sourceHash: null}]}]) {
    assert.deepEqual(callLocations({...relation, ...wrong}, source), []);
  }
  const excerpt = {...location, snapshotId: 'a', text: 'one\r\ntwo', startLine: 16};
  assert.deepEqual(checkedLines(excerpt, location, 'a'), ['one', 'two']);
  for (const wrong of [{file: 'other'}, {nodeId: 'other'}, {edgeOrdinal: 2}, {snapshotId: 'b'}, {line: 3},
    {startLine: 0}, {startLine: 18}, {startLine: 1}, {sourceHash: 'b'.repeat(64)}]) {
    assert.equal(checkedLines({...excerpt, ...wrong}, location, 'a'), null);
  }
});

test('keep visible points fixed and pan without rescaling when the target falls outside', () => {
  const camera = {x: 0, y: 0, scale: 2};
  const svg = {clientWidth: 800, clientHeight: 300};
  assert.equal(routeCamera(camera, svg, {source, target}), camera);
  assert.deepEqual(routeCamera(camera, svg, {source, target: {...target, x: 400}}), {...camera, x: -16});
  assert.deepEqual(routeCamera(camera, svg, {source, target: {...target, y: 700}}), {...camera, y: -1116});
  assert.deepEqual(camera, {x: 0, y: 0, scale: 2});
});

test('journey evidence keeps Russian and English labels aligned', () => {
  const en = routeLabels('en-US'), ru = routeLabels('ru');
  assert.deepEqual(Object.keys(en).sort(), Object.keys(ru).sort());
  assert.deepEqual(Object.keys(en.types).sort(), Object.keys(ru.types).sort());
  assert.notEqual(en.show, ru.show);
});
