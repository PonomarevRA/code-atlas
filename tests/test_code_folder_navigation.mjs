/** Folder drill-down preserves real edges, history addresses and accessible card geometry. */
import assert from 'node:assert/strict';
import { architectureGraph } from '../web/architecture.js';
import { codeFolderTrail, parentCodeNavigation } from '../web/code-folder-navigation.js';
import { codeBlockSummary } from '../web/code-block-summary.js';
import { createCodeNavigation } from '../web/code-navigation-controller.js';
import { normalizeRoute, readRoute, writeRoute, resolveNavigation, navigationSnapshot } from '../web/navigation-history.js';
import { summaryPageCapacity } from '../web/group-overview-model.js';
import { GraphView } from '../web/graph.js';
import { createMapBlocks, blockMembers } from '../web/map-blocks.js';
import { Svg } from './svg_fixture.mjs';

const graph = { metadata: { snapshotId: 'snapshot' }, codeProjects: [{ id: 'p', path: 'pkg', label: 'Package', manifest: 'pkg/package.json' }], nodes: [
  { id: 'a', file: 'pkg/src/a.js', codeProjectId: 'p', label: 'start()', kind: 'function' },
  { id: 'b', file: 'pkg/src/a.js', codeProjectId: 'p', label: 'helper()', kind: 'function' },
  { id: 'c', source_file: 'pkg\\src\\nested\\c.js', codeProjectId: 'p', label: 'worker()', kind: 'function' },
  { id: 'd', file: 'pkg/src-other/d.js', codeProjectId: 'p', label: 'Other' },
  { id: 'reference', codeProjectId: 'p', label: 'Unresolved' },
  { id: 'invalid', file: '../escape.js', codeProjectId: 'p', label: 'Unsafe' },
  { id: 'other', file: 'pkg/src/a.js', codeProjectId: 'q', label: 'Another owner' },
], edges: [{ source: 'a', target: 'b', relation: 'calls' },
  { source: 'a', target: 'c', relation: 'calls' }, { source: 'a', target: 'c', relation: 'calls' },
  { source: 'c', target: 'a', relation: 'references' }, { source: 'a', target: 'other', relation: 'calls' }] };
const before = JSON.stringify(graph);
const options = { folderMode: true, summaryCards: true, pageSize: 6 };
const root = architectureGraph(graph, graph.nodes, options);
const project = root.groups.find(item => item.targetProjectId === 'p');
assert.equal(project.nodeCount, 6);
assert.equal(project.fileCount, 3, 'Count files, not AST symbols, and normalize source_file');
assert.equal(project.groupSummary.references, 1);
assert.equal(project.groupSummary.invalidPaths, 1);
assert.equal(codeBlockSummary(project).kindLabel, 'Проект сборки');
const folders = architectureGraph(graph, graph.nodes, { ...options, level: 'files', projectId: 'p' });
const src = folders.groups.find(item => item.targetFolder === 'pkg/src/');
assert.equal(src.fileCount, 2);
assert.equal(src.nodeCount, 3);
const files = architectureGraph(graph, graph.nodes, { ...options, level: 'files', projectId: 'p', file: src.targetFolder });
assert.deepEqual(files.scopedNodes.map(node => node.id), ['a', 'b', 'c']);
assert.equal(files.groups[0].isDirectory, true, 'Directories precede their file siblings');
const ordered = architectureGraph(graph, [...graph.nodes, { id: 'tool', codeProjectId: 'p', file: 'pkg/.agents/tool.js' }],
  { ...options, level: 'files', projectId: 'p' });
assert.ok(['pkg/src/', 'pkg/src-other/'].includes(ordered.groups[0].targetFolder));
assert.ok(ordered.groups.findIndex(item => item.targetFolder === 'pkg/.agents/') > ordered.groups.findIndex(item => item.targetFolder === 'pkg/src-other/'));
const nested = files.groups.find(item => item.targetFolder === 'pkg/src/nested/');
const leaf = files.groups.find(item => item.targetFile === 'pkg/src/a.js');
assert.equal(files.edges.find(edge => edge.source === leaf.id && edge.target === nested.id).weight, 2);
assert.equal(files.edges.find(edge => edge.source === nested.id && edge.target === leaf.id).weight, 1);
const symbols = architectureGraph(graph, graph.nodes, { ...options, level: 'symbols', projectId: 'p', file: 'pkg/src/nested/c.js' });
assert.deepEqual(symbols.nodes.map(node => node.id), ['c']);
assert.equal(symbols.nodes[0].id, graph.nodes[2].id);
assert.deepEqual(blockMembers({ kind: 'folder', projectId: 'p', file: src.targetFolder }, graph.nodes).map(node => node.id), ['a', 'b', 'c']);
assert.equal(JSON.stringify(graph), before, 'Projection must not change raw IDs, node facts or edge duplicates');

const navigation = { level: 'symbols', projectId: 'p', file: 'pkg/src/nested/c.js', page: 2 };
assert.deepEqual(codeFolderTrail(navigation, 'pkg'), [{ label: 'src', file: 'pkg/src/' }, { label: 'nested', file: 'pkg/src/nested/' }]);
const parent = parentCodeNavigation(navigation, 'pkg');
assert.equal(parent.file, 'pkg/src/nested/');
assert.equal(parentCodeNavigation(parent, 'pkg').file, 'pkg/src/');
assert.equal(parentCodeNavigation(parentCodeNavigation(parent, 'pkg'), 'pkg').file, null);
assert.equal(parentCodeNavigation({ level: 'files', projectId: 'p', file: null }, 'pkg').level, 'projects');
const route = { repo: 'repo', view: 'architecture', project: 'p', level: 'files', file: 'pkg/src/nested/', page: 2, display: 'flow' };
assert.deepEqual(readRoute(writeRoute(route, 'http://localhost/')), normalizeRoute(route));
assert.equal(normalizeRoute({ ...route, file: '../unsafe/' }).file, null);
assert.equal(normalizeRoute({ ...route, file: '/absolute/' }).file, null);
const restored = resolveNavigation(navigationSnapshot({ route, snapshotId: 'snapshot', camera: { x: 7, y: 8, scale: 1 } }),
  { projects: [{ id: 'repo' }], nodes: graph.nodes, snapshotId: 'snapshot' }).snapshot;
assert.equal(restored.route.file, route.file);
assert.equal(restored.camera.scale, 1);
const missingDirectory = resolveNavigation(navigationSnapshot({ route: { ...route, file: 'pkg/missing/' } }),
  { projects: [{ id: 'repo' }], nodes: graph.nodes }).snapshot;
assert.equal(missingDirectory.route.file, null);
const aliasFile = resolveNavigation(navigationSnapshot({ route: { ...route, level: 'symbols', file: 'pkg/src/nested/c.js' } }),
  { projects: [{ id: 'repo' }], nodes: graph.nodes }).snapshot;
assert.equal(aliasFile.route.level, 'symbols');

// Render the actual shared SVG factories at both text sizes, including keyboard entry.
class Element extends Svg {
  constructor(tag) { super(tag); this.value = ''; this.dataset = {}; this.style = { setProperty() {} }; }
  getAttribute(name) { return this.attributes[name] ?? null; }
  focus() { document.activeElement = this; }
}
const elements = new Map();
for (const id of ['view-mode', 'relation', 'architecture-preset', 'selection', 'answer', 'visible-count',
  'architecture-navigation', 'architecture-breadcrumbs', 'architecture-page', 'architecture-previous', 'architecture-next', 'view-title',
  'view-instruction', 'back-overview', 'empty', 'node-count', 'graph-stats', 'focus', 'results-count', 'results', 'more', 'search', 'project-blocks']) elements.set(id, new Element('div'));
elements.get('view-mode').value = 'architecture';
elements.get('architecture-preset').value = 'dependencies';
let font = 16;
globalThis.document = { getElementById: id => elements.get(id), createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag) };
globalThis.Option = class extends Element { constructor(text, value) { super('option'); this.textContent = text; this.value = value; } };
globalThis.ResizeObserver = class { observe() {} };
const svg = new Element('svg'), viewport = new Element('g');
svg.ownerDocument = { documentElement: { ownerDocument: { defaultView: { getComputedStyle: () => ({ fontSize: String(font) }) } } } };
viewport.setAttribute('id', 'viewport'); svg.append(viewport);
const view = new GraphView(svg, () => {}, () => {});
view.setDisplayProvider('flow');
const state = { graph, nodes: new Map(graph.nodes.map(node => [node.id, node])), architecture: { level: 'projects' }, ingress: {}, answerRevision: 0 };
const entered = [];
const blocks = createMapBlocks({ state, view, filteredNodes: () => graph.nodes, communityId: () => '',
  selectNode: id => { throw new Error('Synthetic card passed as raw node: ' + id); }, navigate: next => entered.push(next),
  analyzePath() {}, isolate() {}, draw() {}, controls() {}, checkpoint() {}, commit() {}, reveal() {} });
for (const width of [1100, 320]) for (const scale of [1, 2]) {
  font = 16 * scale; svg.clientWidth = width;
  const capacity = summaryPageCapacity({ width, height: 800, textScale: scale });
  assert.ok(capacity >= 1 && capacity <= 6);
  view.renderOverview([src], [], null);
  const card = view.communityElements.get(src.id).group;
  const geometry = view.positions.get(src.id);
  assert.equal(geometry.width, 300 * scale);
  assert.match(card.querySelector('.flow-card-context').attributes.style, new RegExp(`font-size:${11 * scale}px`));
  assert.equal(card.querySelectorAll('.flow-card-context').length <= 4, true);
  assert.equal(card.querySelector('.node-action-enter').querySelector('text').attributes['font-size'], 12 * scale);
  card.querySelector('.node-action-enter').listeners.keydown({ key: 'Enter', stopPropagation() {}, preventDefault() {} });
  assert.deepEqual(entered.at(-1), { level: 'files', projectId: 'p', file: 'pkg/src/', page: 0 });
  assert.equal(view.inlineSceneActive, false);
}
const navigationController = createCodeNavigation({ state, view, model: { architecture: (nodes, config) => architectureGraph(graph, nodes, config) },
  filteredNodes: () => graph.nodes, renderIngress() {}, renderContextExpansion() {}, refreshRegexSearch() {},
  selectNode() {}, selectBlock() {}, resetBlocks: () => blocks.reset(), draw() {}, controls() {}, onDocumentation() {} });
state.architecture = { level: 'files', projectId: 'p', file: 'pkg/src/' };
navigationController.render(false);
assert.equal(state.architecture.file, 'pkg/src/');
assert.equal(state.architectureGroups.length, 2, 'Compact path cards fit two full-sized rows at text200');
navigationController.open(nested.id);
assert.equal(state.architecture.file, nested.targetFolder);
assert.equal(state.architecture.level, 'files');
navigationController.back(); assert.equal(state.architecture.file, 'pkg/src/');
state.architecture = { level: 'symbols', projectId: 'p', file: 'pkg/src/nested/c.js' };
navigationController.render(false);
assert.ok(elements.get('results').textContent.includes('pkg/src/nested/c.js'));
assert.equal(JSON.stringify(graph), before);
console.log('Folder projection, truthful counts, weighted edges, routes, keyboard entry and scaled SVG PASS');
