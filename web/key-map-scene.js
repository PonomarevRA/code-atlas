import { keyMapBlockCaption, keyMapEdgePath, keyMapLandmarkCaption, keyMapPointRadius } from './key-map-geometry.js';
import { placeBlockRoots, placeFileLandmarks } from './key-map-landmarks.js';
import { groupColor, mapColorMode, nodeColor, ownerColor } from './colors.js';
import { intersectsWindow } from './svg-viewport.js';

const NS = 'http://www.w3.org/2000/svg';
const CARD_WIDTH = 210;
const CARD_HEIGHT = 95;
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

/** Trim a captured label so the card fits even for generated identifiers. */
function shorten(text, limit) {
  return text.length > limit ? text.slice(0, limit - 1) + '…' : text;
}

/** Measure SVG captions using the same font as the displayed text. */
function measureLabel(text, font) {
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
      gradient.append(svgElement('stop', {offset: '100%', 'stop-color': color, 'stop-opacity': .015}));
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

/** Render one project, expert area, or file with the original block outline. */
function blockShape(block, scale, color, pigment, activate, caption, tracing = false) {
  const group = svgElement('g', {class: 'key-map-block' + focusClass(tracing, block.focused), 'data-key-block': block.level});
  group.append(svgElement('rect', {x: block.x, y: block.y, width: block.width, height: block.height,
    rx: Math.min(block.width, block.height) * (block.level === 2 ? .12 : .17),
    fill: pigment, 'fill-opacity': activate ? 1 : .45,
    stroke: color, 'stroke-opacity': activate ? .52 : .22, 'vector-effect': 'non-scaling-stroke'}));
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
    attributes['stroke-width'] = .8 + strength * 1.45;
    attributes['stroke-opacity'] = .26 + strength * .42;
  }
  else attributes['stroke-opacity'] = tracing && edge.focused ? .9 : .42;
  const path = svgElement('path', attributes);
  const label = aggregate ? `Связанных пар символов: ${edge.weight}` : edge.relation;
  path.append(svgElement('title', {}, continuation ? `${label} · за пределами экрана` : label));
  return path;
}

/** Match the connection boundary to the displayed symbol geometry. */
function symbolBounds(node, cards) {
  const width = cards ? CARD_WIDTH : 0, height = cards ? CARD_HEIGHT : 0;
  return {x: node.x - width / 2, y: node.y - height / 2, width, height};
}

/** Route edges touching the viewport, retaining the real geometry of their unseen endpoint. */
function paintConnections(content, links, endpoints, visible, {bounds, area, scale, color, tracing, aggregate = true}) {
  for (const edge of links) {
    const fromVisible = visible.has(edge.source), toVisible = visible.has(edge.target);
    if (!fromVisible && !toVisible) continue;
    const from = endpoints.get(edge.source), to = endpoints.get(edge.target);
    if (!from || !to) continue;
    const continuation = fromVisible === toVisible ? null : {area, fromVisible, toVisible};
    const path = edgeShape(bounds(from), bounds(to), scale, edge, aggregate,
      color(fromVisible ? from : to), tracing, continuation);
    if (path) content.append(path);
  }
}

/** Use the same file centers for landmarks and their finer-grained dependencies. */
function landmarkBounds(block) {
  return {x: block.x + block.width / 2, y: block.y + block.height / 2, width: 0, height: 0};
}

/** Draw a dot or code card only after its geometry actually intersects the viewport. */
function symbolShape(node, cards, scale, selected, activate, color, tracing, dots) {
  const group = svgElement('g', {class: 'key-map-symbol' + focusClass(tracing, node.focused || node.id === selected),
    'data-key-symbol': cards ? 'card' : 'point'});
  if (selected === node.id) group.classList.add('selected');
  selectable(group, node.label, () => activate(node));
  if (cards) {
    group.classList.add('topology-card');
    const left = node.x - CARD_WIDTH / 2, top = node.y - CARD_HEIGHT / 2;
    group.append(svgElement('rect', {x: left, y: top, width: CARD_WIDTH, height: CARD_HEIGHT, rx: 13,
      class: node.center ? 'topology-card-shell key-map-center' : 'topology-card-shell'}));
    const dot = svgElement('circle', {cx: left + CARD_WIDTH - 15, cy: top + 15, fill: color});
    group.append(dot);
    dots.push({point: node, dot, center: node.center, size: .7});
    group.append(svgElement('text', {x: left + 13, y: top + 21, class: 'topology-card-location'},
      shorten(node.kind || 'Символ', 31)));
    group.append(svgElement('text', {x: left + 13, y: top + 47, class: 'topology-card-title'}, shorten(node.label, 25)));
    const location = node.file.split('/').at(-1) || 'Без файла';
    group.append(svgElement('text', {x: left + 13, y: top + 73, class: 'topology-card-location'},
      shorten(`${location}${node.line ? ':' + node.line : ''}`, 29)));
  } else {
    const dot = svgElement('circle', {cx: node.x, cy: node.y, fill: color,
      class: node.center ? 'key-map-center' : ''});
    group.append(dot);
    dots.push({point: node, dot, center: node.center});
    group.append(svgElement('circle', {cx: node.x, cy: node.y, r: 11 / scale, fill: 'transparent'}));
  }
  group.append(svgElement('title', {}, node.file ? `${node.label}\n${node.file}` : node.label));
  return group;
}

/** Keep the point and its optional badge together as one drill-down target. */
function landmarkShape({file, block, label, x, y, badge}, scale, activate, color, tracing, dots) {
  const target = file || block;
  const title = file ? file.file : `${block.root.label} · ${block.label}`;
  const attributes = {class: 'key-map-file-landmark' + focusClass(tracing, target.focused),
    transform: `translate(${x} ${y}) scale(${1 / scale})`};
  if (file) attributes['data-key-file'] = file.file;
  else attributes['data-key-root'] = block.id;
  const marker = svgElement('g', attributes);
  selectable(marker, `Приблизить · ${title}`, () => activate(target));
  marker.append(svgElement('circle', {r: 11, fill: 'transparent'}));
  const dot = svgElement('circle', {fill: color, class: 'key-map-file-dot'});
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
function paintFileLandmarks(scene, files, area, scale, onBlock) {
  if (!scene.landmarkLayer) return;
  const placements = placeFileLandmarks(files, area, scale, scene.captions,
    name => keyMapLandmarkCaption(name, measureLabel));
  if (placements.length === scene.landmarks.length && placements.every((entry, index) =>
    samePlacement(entry, scene.landmarks[index]))) return;
  scene.landmarks = placements;
  scene.fileDots = [];
  scene.landmarkLayer.replaceChildren(...placements.map(entry =>
    landmarkShape(entry, scale, onBlock, ownerColor(entry.file).stroke, scene.tracing, scene.fileDots)));
}

/** Place missing block labels after the established captions and named file landmarks. */
function paintBlockRoots(scene, area, scale, onBlock) {
  if (!scene.rootLayer) return;
  const placements = placeBlockRoots(scene.unlabelled, area, scale, scene.captions, scene.landmarks,
    (name, maxWidth) => keyMapLandmarkCaption(name, measureLabel, maxWidth));
  if (placements.length === scene.roots.length && placements.every((entry, index) =>
    samePlacement(entry, scene.roots[index]))) return;
  scene.roots = placements;
  scene.rootDots = [];
  scene.rootLayer.replaceChildren(...placements.map(entry =>
    landmarkShape(entry, scale, onBlock, nodeColor(entry.block.root), scene.tracing, scene.rootDots)));
}

/** Resize points in place during pan, leaving world coordinates and event targets intact. */
function resizeDots(scene, area) {
  for (const dots of [scene.dots, scene.fileDots, scene.rootDots]) {
    for (const {point, dot, center, scale = scene.scale, size = 1} of dots) {
      dot.setAttribute('r', size * keyMapPointRadius(point, area, center) / scale);
    }
  }
}

/** Replace a single bounded scene; offscreen DOM and raw edges never accumulate. */
export function paintKeyMap(layer, data, area, scale, cards, selected, onBlock, onNode, tracing = false) {
  const halfW = cards ? CARD_WIDTH / 2 : 11 / scale;
  const halfH = cards ? CARD_HEIGHT / 2 : 11 / scale;
  const visibleNodes = data.nodes.filter(node => intersectsWindow(
    {x: node.x - halfW, y: node.y - halfH, width: halfW * 2, height: halfH * 2}, area));
  const visibleBlocks = data.blocks.filter(block => intersectsWindow(block, area));
  const context = data.context.filter(block => intersectsWindow(block, area));
  const density = data.density.filter(cell => intersectsWindow({x: cell.x, y: cell.y, width: 0, height: 0}, area));
  const overviewPoints = (data.overviewPoints || []).filter(point =>
    intersectsWindow({x: point.x, y: point.y, width: 0, height: 0}, area));
  const landmarks = (data.fileLandmarks || []).filter(file => intersectsWindow(landmarkBounds(file), area));
  const visible = [...visibleNodes, ...visibleBlocks, ...context, ...density, ...overviewPoints, ...landmarks];
  const previous = painted.get(layer);
  const mode = mapColorMode();
  if (previous?.data === data && previous.scale === scale && previous.cards === cards && previous.selected === selected
      && previous.tracing === tracing && previous.mode === mode
      && previous.visible.length === visible.length && visible.every((item, index) => previous.visible[index] === item)
      && layer.firstChild) {
    paintFileLandmarks(previous, data.fileLandmarks, area, scale, onBlock);
    paintBlockRoots(previous, area, scale, onBlock);
    resizeDots(previous, area);
    return visibleNodes.length + visibleBlocks.length;
  }
  const scene = {data, scale, cards, selected, visible, tracing, mode, dots: [], fileDots: [], rootDots: [],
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
    {bounds: block => block, area, scale, color: blockColor, tracing});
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
    const caption = keyMapBlockCaption(block, scale, measureLabel);
    if (caption) {
      caption.x = block.x + 4 / scale;
      caption.y = block.y + 5 / scale;
      scene.captions.push({x: caption.x, y: caption.y, width: caption.width / scale, height: caption.height / scale});
    }
    else if (block.root) scene.unlabelled.push(block);
    const color = blockColor(block);
    content.append(blockShape(block, scale, color, pigment(color), onBlock, caption, tracing));
  }
  const nodes = new Map([...data.nodes, ...(data.symbolEdgeAnchors || [])].map(node => [node.id, node]));
  paintConnections(content, [...data.edges, ...(data.boundaryEdges || [])], nodes,
    new Set(visibleNodes.map(node => node.id)),
    {bounds: node => symbolBounds(node, cards), area, scale, color: nodeColor, tracing, aggregate: false});
  for (const node of visibleNodes) {
    content.append(symbolShape(node, cards, scale, selected, onNode, nodeColor(node), tracing, scene.dots));
  }
  if (data.fileLandmarks?.length) {
    scene.landmarkLayer = svgElement('g', {class: 'key-map-file-landmarks'});
    paintFileLandmarks(scene, data.fileLandmarks, area, scale, onBlock);
    content.append(scene.landmarkLayer);
  }
  if (scene.unlabelled.length) {
    scene.rootLayer = svgElement('g', {class: 'key-map-block-roots'});
    paintBlockRoots(scene, area, scale, onBlock);
    content.append(scene.rootLayer);
  }
  resizeDots(scene, area);
  layer.replaceChildren(content);
  return visibleNodes.length + visibleBlocks.length;
}
