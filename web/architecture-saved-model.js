import {architectureExport, architecturePublicLabel} from './architecture-export.js';
import {architectureEdgeKey, architectureGuideChoices, architectureGuidePlan} from './architecture-guide.js';
import {ARCHITECTURE_LIMITS} from './architecture-session.js';

const LEGACY = 'atlas-architecture-v1';
const VERSION = 'atlas-architecture-view-v1';
const STORAGE_KEY = 'atlas.saved-architecture-v1';
export const MAX_ARCHITECTURE_FILE_BYTES = 4 * 1024 * 1024;
const MAX_RESUME_BYTES = 512 * 1024;
const fail = () => new Error('Схема повреждена, слишком велика или использует неизвестный формат.');

/** Accept bounded identity strings and ignore unsupported extra fields. */
function identifier(value) {
  if (typeof value !== 'string' || !value || value.length > 4096 || /[\u0000-\u001f\u007f]/u.test(value)) throw fail();
  return value;
}

/** Keep identity lists bounded and the saved route in its original order. */
function ids(list = [], cap = ARCHITECTURE_LIMITS.nodes) {
  if (!Array.isArray(list) || list.length > cap) throw fail();
  return list.map(identifier);
}

/** Use finite saved map coordinates without accepting arbitrary style values. */
function coordinate(value) {
  if (!Number.isFinite(value) || Math.abs(value) > 1e9) throw fail();
  return value;
}

/** Restrict the portable layout to the visible projection captured by Atlas. */
function readScene(scene) {
  if (!scene) return null;
  if (!Array.isArray(scene.nodes) || !Array.isArray(scene.edges)
      || scene.nodes.length > ARCHITECTURE_LIMITS.nodes || scene.edges.length > ARCHITECTURE_LIMITS.edges) throw fail();
  const nodes = [], present = new Set();
  for (const node of scene.nodes) {
    const id = identifier(node?.id);
    if (present.has(id)) throw fail();
    present.add(id);
    nodes.push({id, label:architecturePublicLabel(node.label), x:coordinate(node.x), y:coordinate(node.y)});
  }
  const edges = [];
  for (const edge of scene.edges) {
    if (!Array.isArray(edge) || edge.length !== 2 || !edge.every(id => present.has(id))) throw fail();
    edges.push([edge[0], edge[1]]);
  }
  return {nodes, edges};
}

/** Accept a route only when each edge follows the actual captured endpoint. */
export function savedGuideEdges(graph, route, startKeys = route.slice(0, 1)) {
  if (!route.length && !startKeys.length) return [];
  const byKey = new Map();
  for (const edge of graph.edges) {
    const key = architectureEdgeKey(edge);
    byKey.set(key, byKey.has(key) ? null : edge);
  }
  const start = byKey.get(route[0] || startKeys[0]);
  if (!start) throw fail();
  const plan = architectureGuidePlan(graph, start);
  const candidates = startKeys.map(key => byKey.get(key));
  if (candidates.some(edge => !edge || edge.relation !== start.relation || !plan.edges.includes(edge))) throw fail();
  plan.startingEdges = candidates;
  const steps = [];
  for (const key of route) {
    const current = byKey.get(key);
    if (!current || !architectureGuideChoices(plan, steps).includes(current)) throw fail();
    steps.push(current);
  }
  return steps;
}

/** Reuse the architecture export allowlist to strip all arbitrary input fields. */
function canonicalGraph(source) {
  if (source?.schemaVersion !== LEGACY) throw fail();
  identifier(source.projectId);
  identifier(source.snapshotId);
  if (!Array.isArray(source.nodes) || !Array.isArray(source.edges) ||
      source.nodes.length > ARCHITECTURE_LIMITS.nodes || source.edges.length > ARCHITECTURE_LIMITS.edges) throw fail();
  for (const edge of source.edges) {
    identifier(edge?.source);
    identifier(edge?.target);
    identifier(edge?.relation);
  }
  return JSON.parse(architectureExport(source, {format:'json', projectId:source.projectId, snapshotId:source.snapshotId,
    pinnedIds:ids(source.pinnedIds, ARCHITECTURE_LIMITS.pins), positions:source.positions}).text);
}

/** Read local or untrusted v1/v2 files as a bounded read-only description. */
export function decodeArchitectureSavedView(text) {
  if (typeof text !== 'string' || text.length > MAX_ARCHITECTURE_FILE_BYTES
      || new TextEncoder().encode(text).length > MAX_ARCHITECTURE_FILE_BYTES) throw fail();
  try {
    const data = JSON.parse(text);
    if (data?.schemaVersion === LEGACY) {
      return {schemaVersion:VERSION, graph:canonicalGraph(data), scene:null, route:[], startKeys:[], legacy:true};
    }
    if (data?.schemaVersion !== VERSION) throw fail();
    const graph = canonicalGraph(data.graph);
    const scene = readScene(data.scene);
    const nodeIds = new Set([...graph.nodes.map(node => node.id), ...graph.projection.displayNodeIds]);
    for (const node of scene?.nodes || []) {
      const position = graph.positions[node.id];
      if (!nodeIds.has(node.id) || node.x !== position?.x || node.y !== position?.y) throw fail();
    }
    const route = ids(data.route, 32);
    const startKeys = ids(data.startKeys, 32);
    if (route.length && !startKeys.includes(route[0])) throw fail();
    if (route.length || startKeys.length) savedGuideEdges(graph, route, startKeys);
    return {schemaVersion:VERSION, graph, scene, route, startKeys};
  } catch {
    throw fail();
  }
}

/** Generate stable JSON after building the archive from the actual bounded view. */
export function saveArchitectureView({graph, options, display, route, startKeys}) {
  const archive = JSON.parse(architectureExport(graph, {...options, format:'json'}).text);
  const visible = new Set();
  const nodes = [];
  for (const node of display.nodes) {
    const position = archive.positions[node.id];
    if (!position) continue;
    visible.add(node.id);
    nodes.push({id:node.id, label:architecturePublicLabel(node.label), x:position.x, y:position.y});
  }
  const edges = display.edges.filter(edge => visible.has(edge.source) && visible.has(edge.target))
    .map(edge => [edge.source, edge.target]);
  const view = {schemaVersion:VERSION, graph:archive, scene:{nodes, edges}, route, startKeys};
  const text = JSON.stringify(view, null, 2) + '\n';
  return {view:decodeArchitectureSavedView(text), text};
}

/** Read bounded, unique local pin anchors independently of the filtered archive. */
function pinAnchors(input = [], pinned = []) {
  if (!Array.isArray(input) || input.length > ARCHITECTURE_LIMITS.pins) throw fail();
  const allowed = new Set(pinned);
  const seen = new Set();
  return input.map(([id, position]) => {
    if (!allowed.has(id) || seen.has(id)) throw fail();
    seen.add(id);
    return [id, {x:coordinate(position.x), y:coordinate(position.y),
      width:coordinate(position.width), height:coordinate(position.height)}];
  });
}

/** Normalize private browser resume data, never part of the portable archive. */
function resumeSettings(input) {
  const scale = input?.scale === 'projects' ? 'projects' : 'repositories';
  const display = input?.display === 'flow' ? 'flow' : 'topology';
  const kind = ['http','database','kafka','rabbit','package','external-project'].includes(input?.kind) ? input.kind : '';
  const camera = input?.camera && input.camera.scale > 0 && input.camera.scale <= 128
    ? {x:coordinate(input.camera.x), y:coordinate(input.camera.y), scale:coordinate(input.camera.scale)} : null;
  const repositories = (input?.repositories || []).map(({id, snapshotId}) => [identifier(id), identifier(snapshotId)]);
  if (repositories.length > 9) throw fail();
  const pinned = input?.pinned == null ? null : [...new Set(ids(input.pinned, ARCHITECTURE_LIMITS.pins))];
  return {
    scale, display, kind, camera, systems:input?.systems !== false, packages:input?.packages === true,
    query: typeof input?.query === 'string' ? input.query.slice(0, 500) : '',
    projectIds:input?.projectIds == null ? null : ids(input.projectIds, 240),
    relatedIds:ids(input?.relatedIds, 8).sort(), visits:ids(input?.visits, ARCHITECTURE_LIMITS.visits),
    expanded:ids(input?.expanded), revealed:ids(input?.revealed),
    pinned, pinAnchors:pinAnchors(input?.pinAnchors, pinned || []),
    page:Number.isInteger(input?.page) && input.page >= 0 ? Math.min(input.page, 239) : 0,
    isolatedRoot:input?.isolatedRoot ? identifier(input.isolatedRoot) : null,
    repositories:repositories.sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0),
  };
}

/** Read the local collection with a fixed entry/byte budget and no side effects. */
function savedEntries(storage) {
  try {
    const text = storage?.getItem(STORAGE_KEY);
    if (!text || new TextEncoder().encode(text).length > 4 * MAX_RESUME_BYTES) return [];
    const value = JSON.parse(text);
    return Array.isArray(value) ? value.slice(0, 4) : [];
  } catch {
    return [];
  }
}

/** Get a local saved slot; keep project/revision mismatches visible to the caller. */
export function getSavedArchitecture(storage, projectId) {
  try {
    const entry = savedEntries(storage).find(item => item?.projectId === projectId);
    if (!entry) return null;
    const view = decodeArchitectureSavedView(JSON.stringify(entry.view));
    if (view.graph.projectId !== projectId) return null;
    return {view, settings:resumeSettings({...entry.settings,
      repositories:(entry.settings.repositories || []).map(([id, snapshotId]) => ({id, snapshotId}))})};
  } catch {
    return null;
  }
}

/** Replace one project slot only after validation; storage errors retain the old slot. */
export function putSavedArchitecture(storage, view, input) {
  const projectId = view.graph.projectId;
  const settings = resumeSettings(input);
  const entry = {projectId, view, settings};
  if (!storage || new TextEncoder().encode(JSON.stringify(entry)).length > MAX_RESUME_BYTES) throw new Error('Недостаточно места для сохранения схемы. Скачайте её файлом.');
  const rest = savedEntries(storage).filter(item => item?.projectId !== projectId).slice(0, 3);
  try { storage.setItem(STORAGE_KEY, JSON.stringify([entry, ...rest])); }
  catch { throw new Error('Хранилище схем недоступно. Скачайте схему файлом.'); }
}

/** An explicit exploration reset forgets only that project's current slot. */
export function forgetSavedArchitecture(storage, projectId) {
  try { storage?.setItem(STORAGE_KEY, JSON.stringify(savedEntries(storage).filter(item => item?.projectId !== projectId))); }
  catch { /* Storage is optional in private browsing. */ }
}
