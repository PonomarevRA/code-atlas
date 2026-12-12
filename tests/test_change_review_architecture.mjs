import assert from 'node:assert/strict';
import {test} from 'node:test';
import {reviewArchitectureLayout, visibleReviewArchitecture} from '../web/change-review-architecture.js';

const owner = {id:'project',status:'unchanged',before:{label:'Owner'},after:{label:'Owner'}};
const shared = {id:'stable',status:'unchanged',before:{label:'Common'},after:{label:'Common'}};
const afterOnly = {id:'new',status:'unknown',after:{label:'New'}};
const priorOnly = {id:'old',status:'removed',before:{label:'Old'}};
const model = {nodes:[owner,shared,afterOnly,priorOnly],edges:[
  {source:'project',target:'stable',status:'unchanged',before:{},after:{}},
  {source:'project',target:'old',status:'removed',before:{}},
  {source:'project',target:'new',status:'unknown',after:{}},
]};

test('both revisions use one layout and keep opposite-only facts out of isolated views',()=>{
  const layout = reviewArchitectureLayout(model.nodes);
  const old = visibleReviewArchitecture(model,'before');
  const current = visibleReviewArchitecture(model,'after');
  assert.deepEqual(old.nodes.map(node=>node.id),['project','stable','old']);
  assert.deepEqual(current.nodes.map(node=>node.id),['project','stable','new']);
  assert.deepEqual(layout.positions.get('project'),{x:20,y:18});
  assert.equal(layout.positions.size,4);
});

test('delta retains edge endpoints and includes evidence-only changes without classifying them as semantic',()=>{
  const changes = visibleReviewArchitecture(model,'changes');
  assert.deepEqual(changes.nodes.map(node=>node.id),['project','new','old']);
  assert.deepEqual(changes.edges.map(edge=>edge.status),['removed','unknown']);
  const evidenceChange = {nodes:model.nodes,edges:[{...model.edges[0],evidenceChanged:true}]};
  assert.deepEqual(visibleReviewArchitecture(evidenceChange,'changes').edges.map(edge=>edge.status),['unchanged']);
});
