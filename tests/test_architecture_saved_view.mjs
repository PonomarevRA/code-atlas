/** The portable format keeps route/geometry while dropping detached executable fields. */
import assert from 'node:assert/strict';
import {architectureEdgeKey} from '../web/architecture-guide.js';
import {architectureExport} from '../web/architecture-export.js';
import {
  decodeArchitectureSavedView, forgetSavedArchitecture, getSavedArchitecture,
  putSavedArchitecture, saveArchitectureView,
} from '../web/architecture-saved-model.js';
import {architectureSavedHtml} from '../web/architecture-saved-reader.js';

const owner = {id:'api', label:'API <script type=module>', kind:'project', repositoryId:'demo'};
const topic = {id:'orders', label:'Orders', kind:'kafka', ownerId:'api', resourceKind:'topic'};
const consumer = {id:'worker', label:'Worker', kind:'project', repositoryId:'demo'};
const evidence = [{
  file:'src/Flow.cs', line:17, repositoryId:'demo', sourceHash:'a'.repeat(64),
  sourceText:'never expose this body', credential:'never expose this credential',
}];
const publish = {id:'publish', factId:'publish', source:'api', target:'orders', relation:'publishes', evidence};
const consume = {id:'consume', factId:'consume', source:'orders', target:'worker', relation:'consumes', evidence};
const graph = {
  nodes:[owner, topic, consumer], edges:[publish, consume], projectId:'demo', snapshotId:'snapshot-a',
  repositories:[{id:'demo', name:'Demo', snapshotId:'snapshot-a', remote:'https://user:secret@example.invalid/repo'}],
  coverage:{limited:true, complete:false}, projection:{scale:'projects', displayNodeIds:['api','orders','worker']},
};
const options = {
  projectId:'demo', snapshotId:'snapshot-a', pinnedIds:['orders'],
  positions:{api:{x:20,y:50},orders:{x:250,y:50},worker:{x:500,y:50}},
};
const args = {graph, options, display:{nodes:graph.nodes, edges:graph.edges},
  route:[publish,consume].map(architectureEdgeKey), startKeys:[architectureEdgeKey(publish)]};

const {text,view} = saveArchitectureView(args);
assert.equal(text,saveArchitectureView(args).text);
assert.deepEqual(view.route,args.route);
assert.deepEqual(view.scene.nodes.map(node=>[node.x,node.y]),[[20,50],[250,50],[500,50]]);
assert.deepEqual(view.graph.pinnedIds,['orders']);
assert.equal(view.graph.coverage.complete,false);
assert.ok(!text.includes('never expose') && !text.includes('example.invalid'));

const legacy = architectureExport(graph,{...options,format:'json'}).text;
const opened = decodeArchitectureSavedView(legacy);
assert.equal(opened.legacy,true);
assert.deepEqual(opened.graph.edges.map(edge=>edge.relation),view.graph.edges.map(edge=>edge.relation));
assert.deepEqual(opened.route,[]);
assert.doesNotMatch(architectureSavedHtml(opened),/Сохранённый сценарий/);

const html = architectureSavedHtml(view);
assert.match(html,/Шаг 2\. Orders → Worker · consumes/);
assert.match(html,/Сохранённый сценарий/);
assert.match(html,/Порядок выполнения неизвестен/);
assert.match(html,/Асинхронная передача/);
assert.match(html,/Возможность исключения неизвестна/);
assert.match(html,/class="node pinned"/);
assert.match(html,/API &lt;script type=module&gt;/);
assert.match(html,/default-src 'none'/);
assert.match(html,/Покрытие частичное/);
assert.doesNotMatch(html,/<script\b|\.invalid|never expose/i);

const call = {id:'call', source:'api', target:'worker', relation:'calls', evidence};
const directFollowup = {id:'delegate', source:'worker', target:'orders', relation:'calls', evidence};
const catches = {id:'exception', source:'worker', target:'api', relation:'catches', evidence:[
  {file:'src/Errors.cs', line:29, repositoryId:'demo', sourceText:'never expose exception handler'},
]};
const directGraph = {...graph, edges:[...graph.edges,call,directFollowup,catches]};
const direct = saveArchitectureView({...args, graph:directGraph, route:[call,directFollowup].map(architectureEdgeKey),
  startKeys:[architectureEdgeKey(call)]}).view;
const directHtml = architectureSavedHtml(direct);
assert.match(directHtml,/Шаг 1\. API &lt;script type=module&gt; → Worker · calls/);
assert.match(directHtml,/Шаг 2\. Worker → Orders · calls/);
assert.match(directHtml,/Прямой вызов/);
assert.match(directHtml,/Другие связи в этой точке/);
assert.match(directHtml,/Связь обработки исключения · Worker → API &lt;script type=module&gt; · catches · src\/Errors.cs:29/);
assert.match(directHtml,/Момент их возникновения неизвестен/);
assert.doesNotMatch(directHtml,/Шаг [0-9][^<]*catches|never expose/);
const exception = saveArchitectureView({...args, graph:directGraph, route:[call,catches].map(architectureEdgeKey),
  startKeys:[architectureEdgeKey(call)]}).view;
const exceptionHtml = architectureSavedHtml(exception);
assert.match(exceptionHtml,/Шаг 2\. Worker → API &lt;script type=module&gt; · catches/);
assert.match(exceptionHtml,/Условие, момент и результат обработки неизвестны/);
assert.match(exceptionHtml,/Другие связи в этой точке/);

const altered = {...JSON.parse(text), route:[architectureEdgeKey(publish),architectureEdgeKey(publish)]};
assert.throws(()=>decodeArchitectureSavedView(JSON.stringify(altered)), /Схема повреждена/);
const unknownLayout = {...JSON.parse(text), scene:{nodes:[{id:'ghost',x:0,y:0}],edges:[]}};
assert.throws(()=>decodeArchitectureSavedView(JSON.stringify(unknownLayout)), /Схема повреждена/);
assert.throws(()=>decodeArchitectureSavedView(' '.repeat(4*1024*1024+1)), /Схема повреждена/);

const stored = new Map();
const storage = {getItem:key=>stored.get(key), setItem:(key,value)=>stored.set(key,value)};
const settings = {
  scale:'projects', display:'flow', kind:'kafka', camera:{x:5,y:7,scale:2},
  systems:false, query:'private search', projectIds:['api'], relatedIds:['related'], visits:['produce'],
  expanded:['orders'], revealed:['api','orders'], page:2, isolatedRoot:'orders', repositories:graph.repositories,
  pinned:['orders','hidden'], pinAnchors:[['hidden',{x:641,y:249,width:150,height:90}]],
};
putSavedArchitecture(storage,view,settings);
const previous = getSavedArchitecture(storage,'demo');
assert.equal(previous.view.graph.snapshotId,'snapshot-a');
assert.deepEqual(previous.settings.repositories,[['demo','snapshot-a']]);
assert.equal(previous.settings.query,'private search');
assert.deepEqual(previous.settings.camera,settings.camera);
assert.equal(previous.settings.display,'flow');
assert.deepEqual(previous.settings.pinned,['orders','hidden']);
assert.deepEqual(previous.settings.pinAnchors,settings.pinAnchors);
assert.ok(!JSON.stringify(previous.view).includes('hidden'));
assert.deepEqual(previous.view.route,args.route);
assert.ok(!architectureSavedHtml(view).includes('private search'));
const blocked = {...storage,setItem:() => {throw new Error('quota');}};
assert.throws(()=>putSavedArchitecture(blocked,view,settings),/Хранилище/);
assert.deepEqual(getSavedArchitecture(storage,'demo').view,previous.view);
forgetSavedArchitecture(storage,'demo');
assert.equal(getSavedArchitecture(storage,'demo'),null);
console.log('Portable architecture archives validate shape, route, geometry, legacy and safe offline HTML.');
