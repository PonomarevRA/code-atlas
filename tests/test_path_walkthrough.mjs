import assert from 'node:assert/strict';
import test from 'node:test';
import { describeReadingStep, pathReadingSteps, sequenceReadingSteps } from '../web/path-walkthrough.js';

test('reading order follows the captured call sites and keeps one address per reachable block', () => {
  const nodes = ['root', 'early', 'late', 'shared', 'orphan', 'path-entry:start'].map(id => ({ id, label: id }));
  const early = { source: 'root', target: 'early', relation: 'calls', sourceLine: 12, caption: 'истина' };
  const edges = [
    { source: 'root', target: 'late', sourceLine: 18 },
    early,
    { source: 'early', target: 'shared' },
    { source: 'late', target: 'shared' },
    { source: 'shared', target: 'root' },
    { source: 'early', target: 'missing' },
    { source: 'root', target: 'path-entry:start' },
  ];
  const before = JSON.stringify({ nodes, edges });
  const steps = pathReadingSteps('root', nodes, edges);
  assert.deepEqual(steps.map(step => step.id), ['root', 'early', 'shared', 'late']);
  assert.equal(steps[1].via, early);
  assert.equal(steps[2].from.id, 'early');
  assert.deepEqual(pathReadingSteps('missing-root', nodes, edges), []);
  assert.equal(JSON.stringify({ nodes, edges }), before);
});

test('source reading keeps the separately visible occurrences of a repeated call', () => {
  const first = { id: 'entry::call:4', kind: 'call', label: 'resolve()', file: 'src/entry.py', line: 4 };
  const second = { ...first, id: 'entry::call:9', line: 9 };
  const bridge = { id: 'join', kind: 'join', label: 'join' };
  const elements = new Map([[first.id, { interactive: true, inspectionId: 'resolve' }],
    [second.id, { interactive: true, inspectionId: 'resolve' }], [bridge.id, { interactive: false }]]);
  const steps = sequenceReadingSteps({ visuals: [first, bridge, second] }, elements);
  assert.deepEqual(steps.map(step => [step.id, step.nodeId]), [[first.id, 'resolve'], [second.id, 'resolve']]);
  assert.deepEqual(steps.map(step => step.description.evidence), ['Вызов · entry.py:4', 'Вызов · entry.py:9']);
});

test('the explanation distinguishes candidate edges and stays source-bound', () => {
  const node = { id: 'service', label: 'Resolve', file: 'src/Service.cs', line: 42,
    documentation: { summary: 'Находит нужную реализацию.' }, typeContext: { documentation: { summary: 'Описание всего класса.' } } };
  const from = { id: 'port', label: 'Resolve', file: 'src/IPort.cs' };
  const candidate = describeReadingStep({ node, from, via: { relation: 'dispatches_to', confidence: 'candidate', sourceLine: 7 } });
  assert.equal(candidate.title, 'Service.Resolve');
  assert.match(candidate.evidence, /^Возможный переход от IPort.Resolve.*строка связи 7.*Service.cs:42$/);
  assert.equal(candidate.summary, 'Находит нужную реализацию.');
  const ownerOnly = describeReadingStep({ node: { ...node, documentation: null } });
  assert.equal(ownerOnly.summary, '');
  assert.match(ownerOnly.evidence, /^Начальный блок пути/);
});

test('handoff follows selected graph calls only, never siblings, indirect candidates or changed sources', async () => {
  const {selectedRoute}=await import('../web/agent-route.js');
  const snapshotId='snap',projectId='project',hash='2'.repeat(64),file='src/source.py';
  const nodes=new Map(),steps=[],edges=[];
  for(let i=0;i<11;i++){
    const nodeId='node'+i;
    nodes.set(nodeId,{id:nodeId,file,line:i+1});
    steps.push({nodeId,file,line:99,sourceProvenance:{status:'match',snapshotId,file,sourceKind:'working-tree',
      currentSourceHash:hash,capturedSourceHash:hash}});
    if(i>0)edges.push({source:'node'+(i-1),target:nodeId,relation:'calls',confidence:'graph'});
  }
  const context={projectId,snapshotId,nodes,path:{snapshotId,steps,edges}};
  let route=null;
  for(let i=0;i<9;i++)route=selectedRoute(route,context,'node'+i);
  assert.deepEqual(route.payload.steps.map(step=>step.line),[2,3,4,5,6,7,8,9]);
  assert.deepEqual(Object.keys(route.payload.steps[0]),['nodeId','file','line','sourceHash']);
  edges.push({source:'node7',target:'node10',relation:'calls',confidence:'graph'});
  const sibling=selectedRoute(route,context,'node10');
  assert.equal(sibling.payload.steps.length,1);
  edges[8].confidence='candidate';
  assert.equal(selectedRoute(route,context,'node9').payload.steps.length,1);
  assert.equal(selectedRoute(route,{...context,snapshotId:'new'},'node8'),null);
  steps[8].sourceProvenance.currentSourceHash='3'.repeat(64);
  assert.equal(selectedRoute(route,context,'node8'),null);
});
