import { keyMapBlockCaption, keyMapEdgePath, keyMapLandmarkCaption, keyMapPointRadius } from './key-map-geometry.js';
import { placeBlockRoots, placeFileLandmarks } from './key-map-landmarks.js';
import { groupColor, mapColorMode, nodeColor, ownerColor } from './colors.js';
import { intersectsWindow } from './svg-viewport.js';

const NS = 'http://www.w3.org/2000/svg';
const painted = new WeakMap();
let labelContext;

/** Create an SVG element with text treated as plain content. */
export function svgElement(tag, attributes = {}, text = '') {
  const item = document.createElementNS(NS, tag);
  for (const [name, value] of Object.entries(attributes)) item.setAttribute(name, value);
  if (text) item.textContent = text;
  return item;
}

/** Expose map objects to the same pointer and keyboard gestures as the code graph. */
export function selectable(item, label, activate) {
  item.classList.add('graph-node');
  item.setAttribute('tabindex', '0');
  item.setAttribute('role', 'button');
  item.setAttribute('aria-label', label);
  item.addEventListener('click', activate);
  item.addEventListener('keydown', event => {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    event.preventDefault();
    activate();
  });
}

/** Measure SVG captions using the same font as the displayed text. */
export function measureLabel(text, font) {
  labelContext ??= document.createElement('canvas').getContext('2d');
  labelContext.font = font;
  return labelContext.measureText(text).width;
}

/** Project and file surfaces take the owner accent; area surfaces take the group accent. */
function blockColor(block) {
  return block.level === 1 ? groupColor(block) : ownerColor(block).stroke;
}

/** Style focus without modifying the source graph or point geometry. */
function focusClass(active, reached) {
  if (!active) return '';
  return reached ? ' key-map-traced' : ' key-map-muted';
}

/** Paint a fixed pigment envelope per group with one reusable gradient. */
function groupPigment(defs) {
  const known = new Map();
  return color => {
    if (!known.has(color)) {
      const id = `key-map-pigment-${known.size}`;
      const gradient = svgElement('radialGradient', {id});
      gradient.append(svgElement('stop', {offset: '0%', 'stop-color': color, 'stop-opacity': .26}));
      gradient.append(svgElement('stop', {offset: '58%', 'stop-color': color, 'stop-opacity': .13}));
      gradient.append(svgElement('stop', {offset: '100%', 'stop-color': color, 'stop-opacity': 0}));
      defs.append(gradient);
      known.set(color, `url(#${id})`);
    }
    return known.get(color);
  };
}

/** Anchor a screen-sized caption to the world-space block, independent of camera zoom. */
function blockCaption(caption, scale, color) {
  const group = svgElement('g', {class: 'key-map-block-label', 'aria-hidden': 'true',
    transform: `translate(${caption.x} ${caption.y}) scale(${1 / scale})`});
  group.append(svgElement('rect', {width: caption.width, height: caption.height, rx: 5,
    stroke: color, 'stroke-opacity': .48}));
  group.append(svgElement('text', {x: 6, y: 14}, caption.name));
  if (caption.count) {
    group.append(svgElement('text', {x: 6, y: 28, class: 'key-map-block-count'}, caption.count));
  }
  return group;
}

/** Keep the full drill-down target but fade its pigment toward neighboring groups. */
function blockShape(block, scale, color, pigment, activate, caption, tracing = false) {
  const group = svgElement('g', {class: 'key-map-block' + focusClass(tracing, block.focused), 'data-key-block': block.level});
  group.append(svgElement('rect', {x: block.x, y: block.y, width: block.width, height: block.height,
    rx: Math.min(block.width, block.height) * (block.level === 2 ? .12 : .17),
    class: 'key-map-field', fill: pigment, 'fill-opacity': activate ? 1 : .45,
    stroke: color, 'vector-effect': 'non-scaling-stroke'}));
  if (!activate) {
    group.setAttribute('pointer-events', 'none');
    return group;
  }
  selectable(group, block.label, () => activate(block));
  if (caption) group.append(blockCaption(caption, scale, color));
  const title = [block.file || block.label, block.root?.label, `${block.total} узлов`].filter(Boolean).join('\n');
  group.append(svgElement('title', {}, title));
  return group;
}

/** Draw a link between the visible frames or points, with aggregate weight encoded by stroke. */
function edgeShape(from, to, scale, edge, aggregate, color, tracing, continuation) {
  const d = keyMapEdgePath(from, to, scale, continuation);
  if (!d) return null;
  const attributes = {class: 'key-map-edge' + focusClass(tracing, edge.focused), d, stroke: color};
  if (continuation) attributes.class += ' key-map-continuation';
  if (aggregate) {
    const strength = Math.min(1, Math.log2(1 + edge.weight) / 9);
    attributes['stroke-width'] = .65 + strength * 1.25;
    attributes['stroke-opacity'] = tracing && edge.focused ? .85 : .21 + strength * .32;
  }
  else attributes['stroke-opacity'] = tracing && edge.focused ? .9 : .34;
  const path = svgElement('path', attributes);
  const label = aggregate ? `Связанных пар символов: ${edge.weight}` : edge.relation;
  path.append(svgElement('title', {}, continuation ? `${label} · за пределами экрана` : label));
  return path;
}

/** A click changes the preview only. Edges always terminate at the symbol. */
function symbolBounds(node) {
  return {x: node.x, y: node.y, width: 0, height: 0};
}

/** Route edges touching the viewport, retaining the real geometry of their unseen endpoint. */
function paintConnections(content, links, endpoints, visible, {bounds, area, scale, color, tracing, aggregate = true, step}) {
  // File links are unordered aggregates. Raw symbol arrows must match the actual direction.
  const source = aggregate ? step?.source.fileBlock : step?.source.id;
  const target = aggregate ? step?.target.fileBlock : step?.target.id;
  for (const edge of links) {
    const fromVisible = visible.has(edge.source), toVisible = visible.has(edge.target);
    if (!fromVisible && !toVisible) continue;
    const from = endpoints.get(edge.source), to = endpoints.get(edge.target);
    if (!from || !to) continue;
    const continuation = fromVisible === toVisible ? null : {area, fromVisible, toVisible};
    const path = edgeShape(bounds(from), bounds(to), scale, edge, aggregate,
      color(fromVisible ? from : to), tracing, continuation);
    if (!path) continue;
    if (step && edge.focused && ((edge.source === source && edge.target === target)
        || (aggregate && edge.source === target && edge.target === source))) path.classList.add('key-route-edge');
    content.append(path);
  }
}

/** Use the same file centers for landmarks and their finer-grained dependencies. */
function landmarkBounds(block) {
  return {x: block.x + block.width / 2, y: block.y + block.height / 2, width: 0, height: 0};
}

/** Keep incident edges visible even when the center of a screen-filling block is outside. */
function blockPort(block, area) {
  const center = landmarkBounds(block);
  return intersectsWindow(center, area) ? center : block;
}

/** Keep centers labelled first. Reserve a single screen-sized hit area at every zoom. */
function symbolShape(node, labels, scale, selected, activate, color, tracing, dots) {
  const active = node.ord === selected;
  const group = svgElement('g', {class: 'key-map-symbol' + focusClass(tracing, node.focused || active),
    'data-key-symbol': 'point'});
  selectable(group, node.label, () => activate(node));
  const dot = svgElement('circle', {cx: node.x, cy: node.y, fill: color,
    class: node.center ? 'key-map-center' : 'key-map-point'});
  if (active) dot.setAttribute('data-key-card-anchor', '');
  group.append(dot);
  dots.push({point: node, dot, center: node.center});
  group.append(svgElement('circle', {cx: node.x, cy: node.y, r: 11 / scale, fill: 'transparent',
    class: 'key-map-hit'}));
  if (labels || node.center) {
    // Limit each caption to its symbol's own cell. Text stays legible at maximum zoom.
    const width = Math.min(184, 210 * scale);
    const {label} = keyMapLandmarkCaption(node.label, measureLabel, width);
    if (label) group.append(svgElement('text', {class: 'key-map-symbol-name', 'text-anchor': 'middle', y: 26,
      transform: `translate(${node.x} ${node.y}) scale(${1 / scale})`}, label));
  }
  group.append(svgElement('title', {}, node.file ? `${node.label}\n${node.file}` : node.label));
  return group;
}

/** Keep the point and its optional badge together as one keyboard-accessible representative. */
function landmarkShape({file, block, label, x, y, badge}, scene, color, dots) {
  const {scale, tracing, selected, selectRepresentative} = scene;
  const target = file || block;
  const title = file ? file.file : `${block.root.label} · ${block.label}`;
  const active = selected != null && selected === target.rootOrdinal;
  const attributes = {class: 'key-map-file-landmark' + focusClass(tracing, target.focused || active),
    transform: `translate(${x} ${y}) scale(${1 / scale})`};
  if (file) attributes['data-key-file'] = file.file;
  else attributes['data-key-root'] = block.id;
  const marker = svgElement('g', attributes);
  selectable(marker, `Ключевой узел · ${title}`, () => selectRepresentative(target, {x, y}));
  marker.append(svgElement('circle', {r: 11, fill: 'transparent'}));
  const dot = svgElement('circle', {fill: color, class: 'key-map-file-dot key-map-center'});
  if (active) {
    dot.setAttribute('data-key-card-anchor', target.id);
    dot.setAttribute('data-world-x', x);
    dot.setAttribute('data-world-y', y);
  }
  marker.append(dot);
  dots.push({point: {x, y}, dot, center: true, scale: 1});
  if (badge) {
    const left = (badge.x - x) * scale, top = (badge.y - y) * scale;
    marker.append(svgElement('rect', {x: left, y: top, width: badge.width * scale, height: badge.height * scale, rx: 5}));
    marker.append(svgElement('text', {x: left + 6, y: top + 13}, label));
  }
  marker.append(svgElement('title', {}, title));
  return marker;
}

/** Reuse the marker element whenever its anchor and badge placement stay put. */
function samePlacement(entry, previous) {
  return entry.file === previous.file && entry.block === previous.block
    && entry.badge?.x === previous.badge?.x && entry.badge?.y === previous.badge?.y;
}

/** Move only the landmark overlay when panning changes its visible label placements. */
function paintFileLandmarks(scene, files, area, scale) {
  if (!scene.landmarkLayer) return;
  const placements = placeFileLandmarks(files, area, scale, scene.captions,
    name => keyMapLandmarkCaption(name, measureLabel));
  if (placements.length === scene.landmarks.length && placements.every((entry, index) =>
    samePlacement(entry, scene.landmarks[index]))) return;
  scene.landmarks = placements;
  scene.fileDots = [];
  scene.landmarkLayer.replaceChildren(...placements.map(entry =>
    landmarkShape(entry, scene, ownerColor(entry.file).stroke, scene.fileDots)));
}

/** Place missing block labels after the established captions and named file landmarks. */
function paintBlockRoots(scene, area, scale) {
  if (!scene.rootLayer) return;
  const placements = placeBlockRoots(scene.unlabelled, area, scale, scene.captions, scene.landmarks,
    (name, maxWidth) => keyMapLandmarkCaption(name, measureLabel, maxWidth));
  if (placements.length === scene.roots.length && placements.every((entry, index) =>
    samePlacement(entry, scene.roots[index]))) return;
  scene.roots = placements;
  scene.rootDots = [];
  scene.rootLayer.replaceChildren(...placements.map(entry =>
    landmarkShape(entry, scene, nodeColor(entry.block.root), scene.rootDots)));
}

/** Resize points in place during pan, leaving world coordinates and event targets intact. */
function resizeDots(scene, area) {
  for (const dots of [scene.dots, scene.fileDots, scene.rootDots]) {
    for (const {point, dot, center, scale = scene.scale, size = 1} of dots) {
      dot.setAttribute('r', size * keyMapPointRadius(point, area, center) / scale);
    }
  }
}

/**
 * Replace one bounded scene, keeping the optional active pair separate from the full traced path.
 * @param {SVGGElement} layer World-space scene.
 * @param {object} data Buffered window of graph objects.
 * @param {object} area Visible world-space bounds.
 * @param {number} scale Screen pixels per world unit.
 * @param {boolean} labels Draw names at the current zoom.
 * @param {number|null} selected Inspected symbol ordinal.
 * @param {Function} onBlock Open a group.
 * @param {Function} onNode Select a raw symbol.
 * @param {Function} selectRepresentative Select a group representative.
 * @param {boolean} tracing Whether the current window carries focus data.
 * @param {object|null} step Expanded directed pair, absent for normal navigation.
 * @returns {number} Visible symbols and blocks.
 */
export function paintKeyMap(layer, data, area, scale, labels, selected, onBlock, onNode, selectRepresentative, tracing = false, step = null) {
  const radius = 11 / scale;
  const visibleNodes = data.nodes.filter(node => intersectsWindow(
    {x: node.x - radius, y: node.y - radius, width: radius * 2, height: radius * 2}, area));
  const visibleBlocks = data.blocks.filter(block => intersectsWindow(block, area));
  const context = data.context.filter(block => intersectsWindow(block, area));
  const density = data.density.filter(cell => intersectsWindow({x: cell.x, y: cell.y, width: 0, height: 0}, area));
  const overviewPoints = (data.overviewPoints || []).filter(point =>
    intersectsWindow({x: point.x, y: point.y, width: 0, height: 0}, area));
  const landmarks = (data.fileLandmarks || []).filter(file => intersectsWindow(landmarkBounds(file), area));
  const visible = [...visibleNodes, ...visibleBlocks, ...context, ...density, ...overviewPoints, ...landmarks];
  const previous = painted.get(layer);
  const mode = mapColorMode();
  if (previous?.data === data && previous.scale === scale && previous.labels === labels && previous.selected === selected
      && previous.tracing === tracing && previous.mode === mode && previous.step === step
      && previous.visible.length === visible.length && visible.every((item, index) => previous.visible[index] === item)
      && layer.firstChild) {
    paintFileLandmarks(previous, data.fileLandmarks, area, scale);
    paintBlockRoots(previous, area, scale);
    resizeDots(previous, area);
    return visibleNodes.length + visibleBlocks.length;
  }
  const scene = {data, scale, labels, selected, selectRepresentative, visible, tracing, mode, step, dots: [], fileDots: [], rootDots: [],
    captions: [], landmarks: [], landmarkLayer: null, unlabelled: [], roots: [], rootLayer: null};
  painted.set(layer, scene);

  const content = document.createDocumentFragment();
  const defs = svgElement('defs'), pigment = groupPigment(defs);
  content.append(defs);
  for (const block of context) {
    const color = blockColor(block);
    content.append(blockShape(block, scale, color, pigment(color)));
  }
  for (const cell of density) {
    content.append(svgElement('circle', {class: 'key-map-density', cx: cell.x, cy: cell.y,
      r: Math.min(13, 2 + Math.log2(cell.count + 1)) / scale}));
  }
  const blocks = new Map([...data.blocks, ...(data.blockEdgeAnchors || [])].map(block => [block.id, block]));
  paintConnections(content, data.blockLinks, blocks, new Set(visibleBlocks.map(block => block.id)),
    {bounds: block => blockPort(block, area),
      area, scale, color: blockColor, tracing, step});
  if (data.landmarkLinks?.length && landmarks.length) {
    const connections = svgElement('g', {class: 'key-map-landmark-links'});
    const files = new Map([...data.fileLandmarks, ...(data.landmarkEdgeAnchors || [])].map(file => [file.id, file]));
    paintConnections(connections, data.landmarkLinks, files, new Set(landmarks.map(file => file.id)),
      {bounds: landmarkBounds, area, scale, color: blockColor, tracing});
    content.append(connections);
  }
  for (const point of overviewPoints) {
    const dot = svgElement('circle', {cx: point.x, cy: point.y, fill: ownerColor(point).stroke,
      class: 'key-map-overview-point' + focusClass(tracing, point.focused)});
    scene.dots.push({point, dot, size: .72});
    content.append(dot);
  }
  for (const block of visibleBlocks) {
    let caption = keyMapBlockCaption(block, scale, measureLabel);
    // Small blocks use a compact label next to their actual root instead.
    if (block.root && caption && block.height * scale < 2 * (caption.height + 14)) caption = null;
    if (caption) {
      caption.x = block.x + (block.width - caption.width / scale) / 2;
      caption.y = block.y + Math.max(3 / scale, block.height / 2 - (caption.height + 11) / scale);
      scene.captions.push({x: caption.x, y: caption.y, width: caption.width / scale, height: caption.height / scale});
    } else if (block.root) scene.unlabelled.push(block);
    const color = blockColor(block);
    const shape = blockShape(block, scale, color, pigment(color), onBlock, caption, tracing);
    if (step && block.level === 2 && (block.id === step.source.fileBlock || block.id === step.target.fileBlock)) {
      shape.classList.add('key-route-node');
    }
    content.append(shape);
    if (caption && block.root) {
      const {x, y} = landmarkBounds(block);
      content.append(landmarkShape({block, x, y}, scene, color, scene.dots));
    }
  }
  const nodes = new Map([...data.nodes, ...(data.symbolEdgeAnchors || [])].map(node => [node.id, node]));
  paintConnections(content, [...data.edges, ...(data.boundaryEdges || [])], nodes,
    new Set(visibleNodes.map(node => node.id)),
    {bounds: symbolBounds, area, scale, color: nodeColor, tracing, aggregate: false, step});
  for (const node of visibleNodes) {
    const shape = symbolShape(node, labels, scale, selected, onNode, nodeColor(node), tracing, scene.dots);
    if (step && (step.source.id === node.id || step.target.id === node.id)) shape.classList.add('key-route-node');
    content.append(shape);
  }
  if (data.fileLandmarks?.length) {
    scene.landmarkLayer = svgElement('g', {class: 'key-map-file-landmarks'});
    paintFileLandmarks(scene, data.fileLandmarks, area, scale);
    content.append(scene.landmarkLayer);
  }
  if (scene.unlabelled.length) {
    scene.rootLayer = svgElement('g', {class: 'key-map-block-roots'});
    paintBlockRoots(scene, area, scale);
    content.append(scene.rootLayer);
  }
  resizeDots(scene, area);
  layer.replaceChildren(content);
  return visibleNodes.length + visibleBlocks.length;
}
