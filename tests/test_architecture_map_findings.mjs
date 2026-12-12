import assert from 'node:assert/strict';
import test from 'node:test';
import {architectureRunUrl, projectVisibleFindings} from '../web/architecture-map-findings.js';
import {architecturePortOffsets, spreadTopologyAnchor} from '../web/architecture-port-spread.js';
import {inlineFlowEdgeRouter} from '../web/inline-flow-edges.js';

const fixture = {
  projectId:'primary', snapshotId:'snapshot', runId:'run',
  items:[{id:'f1',nodeIds:['local','other','filtered'],codeProjectIds:['project-1','project-2']},
    {id:'f2',nodeIds:['other'],codeProjectIds:['project-3']}],
};

test('only exact visible owners in the checked repository receive a badge', () => {
  const visible = projectVisibleFindings(fixture, [
    {id:'local',repositoryId:'primary'},
    {id:'other',repositoryId:'secondary'},
    {id:'solution',repositoryId:'primary',solution:true,memberProjects:[
      {id:'project-1',repositoryId:'primary'},
      {id:'project-3',repositoryId:'secondary'}
    ]},
  ]);
  assert.deepEqual([...visible].map(([id, findings]) => [id, findings.map(item => item.id)]),
    [['local',['f1']],['solution',['f1']]]);
  assert.equal(architectureRunUrl('x&repo=other','base','run','finding'),
    '/architecture.html?repo=x%26repo%3Dother&snapshot=base&run=run&finding=finding#architecture-proof-heading');
});

test('shared flow ports preserve neighboring order and fixed card centers', () => {
  const edges = [{source:'a',target:'c',system:true},{source:'a',target:'b',system:true},
    {source:'a',target:'d',system:false}];
  const positions = new Map([
    ['a',{x:0,y:0,w:100,h:60}], ['b',{x:300,y:-70,w:100,h:60}],
    ['c',{x:300,y:70,w:100,h:60}], ['d',{x:300,y:0,w:100,h:60}],
  ]);
  const original = JSON.stringify([...positions]);
  const ports = architecturePortOffsets(edges,positions,'flow');
  assert.deepEqual(ports.get(edges[0]).source,{side:'right',offset:5});
  assert.deepEqual(ports.get(edges[1]).source,{side:'right',offset:-5});
  assert.equal(ports.has(edges[2]),false);
  const route = inlineFlowEdgeRouter(positions);
  assert.match(route(positions.get('a'),positions.get('b'),0,ports.get(edges[1])).d,/^M 50 -5 /u);
  assert.equal(JSON.stringify([...positions]),original);
});

test('shared topology ports stay on the original card side at non-overlapping positions', () => {
  const a={x:0,y:0,cardBounds:{left:-40,right:40,top:-20,bottom:20}};
  const positions = new Map([['a',a],['b',{x:100,y:0}],['c',{x:120,y:8}]]);
  const edges = [{source:'a',target:'b',system:true},{source:'a',target:'c',system:true}];
  const ports = architecturePortOffsets(edges,positions,'topology');
  assert.deepEqual(edges.map(edge => {
    const p=spreadTopologyAnchor(a,ports.get(edge).source);
    return [p.x,p.y];
  }),[[40,-5],[40,5]]);
  assert.deepEqual([a.x,a.y],[0,0]);
});

test('a shifted flow port falls back to a clear existing route when obstructed', () => {
  const source = {x:0,y:0,w:100,h:60};
  const target = {x:300,y:0,w:100,h:60};
  const obstruction = {x:75,y:-12,w:24,h:8};
  const positions = new Map([['source',source],['target',target],['obstruction',obstruction]]);
  const route = inlineFlowEdgeRouter(positions);
  const unchanged = route(source,target,0).d;
  assert.match(unchanged,/^M 50 0 /u);
  assert.equal(route(source,target,0,{source:{offset:-12}}).d,unchanged);
});
