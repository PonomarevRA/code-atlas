import assert from 'node:assert/strict';
import { architectureGuideChoices, architectureGuidePlan, matchingArchitectureEdges } from '../web/architecture-guide.js';
import { solutionArchitecture } from '../web/solution-architecture.js';

const evidence = [{ repositoryId: 'service', file: 'Flow.cs', line: 42, rawNodeId: 'publish' }];
const publication = { source: 'api', target: 'orders', relation: 'publishes', factId: 'publish', evidence };
const anotherQueue = { source: 'api', target: 'other', relation: 'publishes', factId: 'other-publish', evidence };
const consumer = { source: 'orders', target: 'handler', relation: 'consumes', factId: 'consume', evidence };
const equallyNamedQueue = { ...consumer, source: 'orders-other-owner', factId: 'other-consume' };
const derived = { ...consumer, factId: 'summary', derived: true };
const nodes = [
  { id: 'api', label: 'API', kind: 'project', repositoryId: 'service' },
  { id: 'orders', label: 'Orders', kind: 'rabbit' },
  { id: 'orders-other-owner', label: 'Orders', kind: 'rabbit' },
  { id: 'handler', label: 'Handler', kind: 'project', repositoryId: 'worker' },
  { id: 'other', label: 'Other queue', kind: 'rabbit' },
];
const graph = { nodes, edges: [publication, anotherQueue, consumer, equallyNamedQueue, derived],
  snapshotId: 's1', repositories: [{ id: 'service', snapshotId: 's1' }, { id: 'worker', snapshotId: 's2' }] };

assert.deepEqual(matchingArchitectureEdges(publication, [publication, anotherQueue]), [publication]);
assert.deepEqual(matchingArchitectureEdges(publication, [anotherQueue]), []);
assert.deepEqual(matchingArchitectureEdges(derived, [consumer]), []);
const folded = solutionArchitecture(graph, { id: 'service', name: 'Publisher' }).edges
  .find(edge => edge.relation === 'publishes' && edge.target === 'orders');
assert.deepEqual(folded.factIds, ['publish']);
assert.deepEqual(matchingArchitectureEdges(publication, [folded]), [folded]);
const plan = architectureGuidePlan(graph, folded);
assert.deepEqual(architectureGuideChoices(plan, []), [publication]);
assert.deepEqual(architectureGuideChoices(plan, [publication]), [consumer]);
assert.deepEqual(architectureGuideChoices(plan, [publication, consumer]), []);
assert.deepEqual(architectureGuideChoices(plan, [consumer, publication]), []);
assert.equal(plan.repositories.get('worker').snapshotId, 's2');

const configuration = { source: 'api', target: 'other', relation: 'configured-http', evidence };
const unkeyed = { ...graph, edges: [configuration] };
const defaultScale = solutionArchitecture(unkeyed, { id: 'service', name: 'Publisher' }).edges[0];
assert.notEqual(defaultScale.source, configuration.source);
assert.deepEqual(architectureGuidePlan(unkeyed, defaultScale).startingEdges, [configuration]);

console.log('Architecture guide preserves canonical identity through projections and follows only confirmed directed endpoints');
