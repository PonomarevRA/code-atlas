import { mapColorMode, projectColor } from './colors.js';
import { keyMapEdgePath, keyMapLandmarkCaption, keyMapPointRadius } from './key-map-geometry.js';
import { measureLabel, selectable, svgElement } from './key-map-scene.js';
import { intersectsWindow } from './svg-viewport.js';

// Use the same coordinate order of magnitude as the indexed camera for zoom wheel limits.
export const PATTERN_UNIT = 1200;

/** Give a deterministic home rectangle surrounding all the current particles. */
export function patternBounds(frame) {
  const padding = 2 * PATTERN_UNIT;
  const x = Math.min(...frame.x) * PATTERN_UNIT - padding;
  const y = Math.min(...frame.y) * PATTERN_UNIT - padding;
  return {x, y, width: Math.max(...frame.x) * PATTERN_UNIT - x + padding,
    height: Math.max(...frame.y) * PATTERN_UNIT - y + padding};
}

/** Pick the nearest connected file when entering the indexed dependency layers. */
export function closestPatternFile(data, frame, x, y) {
  const connected = new Set();
  for (const [source, target] of data.edges) {
    connected.add(source);
    connected.add(target);
  }
  const candidates = connected.size ? connected : data.files.keys();
  let nearest, distance = Infinity;
  for (const index of candidates) {
    const dx = frame.x[index] * PATTERN_UNIT - x;
    const dy = frame.y[index] * PATTERN_UNIT - y;
    const squared = dx * dx + dy * dy;
    if (squared > distance || (squared === distance && index >= nearest)) continue;
    distance = squared;
    nearest = index;
  }
  return data.files[nearest].block;
}

/** Keep one reusable set of progress points, with no links, hit targets, or labels to update. */
export function patternProgress(layer, files) {
  const dots = files.map(file => svgElement('circle', {class: 'key-map-pattern-progress',
    fill: particleColor(file), 'pointer-events': 'none'}));
  layer.replaceChildren(...dots);
  return (from, to, fraction, scale, area) => {
    for (let index = 0; index < dots.length; index++) {
      const dot = dots[index];
      const x = (from.x[index] + fraction * (to.x[index] - from.x[index])) * PATTERN_UNIT;
      const y = (from.y[index] + fraction * (to.y[index] - from.y[index])) * PATTERN_UNIT;
      dot.setAttribute('cx', x);
      dot.setAttribute('cy', y);
      dot.setAttribute('r', .65 * keyMapPointRadius({x, y}, area) / scale);
    }
  };
}

/** Share project ownership colors with the other map modes. */
function particleColor(file) {
  return projectColor(file.project, {unassigned: file.project === 'Вне подпроектов'}).stroke;
}

// A completed simulation owns at most one decoded texture per theme.
const fields = new WeakMap();

/** Keep the low-resolution Turing field aligned with its world samples while panning. */
function patternBackground(field, tracing) {
  const mode = mapColorMode();
  const {domain, width, height} = field;
  let image = fields.get(field);
  if (!image || image.mode !== mode) {
    const canvas = document.createElement('canvas');
    canvas.width = width;
    canvas.height = height;
    canvas.getContext('2d').putImageData(new ImageData(field[mode], width, height), 0, 0);
    const dx = (domain.maxX - domain.minX) / (width - 1);
    const dy = (domain.maxY - domain.minY) / (height - 1);
    image = {mode, element: svgElement('image', {class: 'key-map-pattern-field', href: canvas.toDataURL(),
      x: (domain.minX - dx / 2) * PATTERN_UNIT, y: (domain.minY - dy / 2) * PATTERN_UNIT,
      width: width * dx * PATTERN_UNIT, height: height * dy * PATTERN_UNIT,
      preserveAspectRatio: 'none', 'pointer-events': 'none'})};
    fields.set(field, image);
  }
  image.element.setAttribute('opacity', tracing ? .22 : .65);
  return image.element;
}

/** One adjacent cell covers the largest two radii and the four-pixel ring margin. */
function crowded(grid, point, x, y, scale) {
  for (let row = y - 1; row <= y + 1; row++) {
    for (let col = x - 1; col <= x + 1; col++) {
      const bucket = grid.get(row + ',' + col);
      if (!bucket) continue;
      for (const other of bucket) {
        const gap = point.anchor || other.anchor ? 4 : .75;
        const distance = Math.hypot(point.x - other.x, point.y - other.y) * scale;
        if (distance < point.radius + other.radius + gap) return true;
      }
    }
  }
  return false;
}

/** Resolve collisions in screen space. Every zoom uses the original, unmoved particles. */
export function patternDots(points, area, scale, zoom) {
  const grid = new Map(), kept = [];
  const step = 20;
  const growth = Math.min(1, Math.max(0, Math.log2(zoom) / 2.8));
  points.sort((a, b) => b.priority - a.priority || b.file.block.degree - a.file.block.degree || a.index - b.index);
  for (const point of points) {
    const size = keyMapPointRadius(point, area, point.anchor);
    point.radius = point.anchor ? 2.8 + .31 * size + growth : 1 + .16 * size + 1.8 * growth;
    const x = Math.floor((point.x - area.x) * scale / step);
    const y = Math.floor((point.y - area.y) * scale / step);
    // A gutter protects a hub's ring. As the camera approaches, nearby files clear it.
    if (!point.pinned && crowded(grid, point, x, y, scale)) continue;
    const key = y + ',' + x;
    if (!grid.has(key)) grid.set(key, []);
    grid.get(key).push(point);
    kept.push(point);
  }
  return kept;
}

/**
 * Draw a stable pattern viewport with the exact projected file pairs for a shortest path.
 * @param {SVGGElement} layer Shared SVG container for the active map.
 * @param {object} data Sampled file blocks and aggregate edges.
 * @param {object} frame Positions after the last simulation step.
 * @param {object} area Visible world bounds.
 * @param {number} scale World-to-screen scale.
 * @param {Function} selectFile Activate a file through a dot or its label.
 * @param {object|null} focus Highlighted file IDs and optional exact path edge keys.
 * @param {boolean} fileLabels Include non-landmark file names at higher zoom.
 * @param {number|null} selected Ordinal chosen in the inspector, independent of the traversal root.
 * @param {number} zoom Magnification relative to the fitted overview.
 * @returns {{shown: number, total: number}} Drawn and in-window counts for the current sample.
 */
export function paintPatternOverview(layer, data, frame, area, scale, selectFile, focus, fileLabels = false, selected = null, zoom = 1) {
  const points = data.files.map((file, index) => ({file, index, x: frame.x[index] * PATTERN_UNIT,
    y: frame.y[index] * PATTERN_UNIT, width: 0, height: 0}));
  const candidates = points.filter(point => intersectsWindow(point, area));
  const content = document.createDocumentFragment(), anchors = new Set();
  if (frame.field) content.append(patternBackground(frame.field, focus));
  for (const group of frame.groups) {
    let anchor = group.members[0];
    for (const index of group.members) {
      if (points[index].file.block.degree > points[anchor].file.block.degree) anchor = index;
    }
    anchors.add(anchor);
  }
  for (const point of candidates) {
    const {block, root} = point.file;
    point.chosen = selected === block.rootOrdinal;
    point.anchor = root || anchors.has(point.index);
    point.reached = !!isReached(point, focus);
    point.pinned = point.chosen || focus?.rootFile === block.id || (!!focus?.edges && point.reached);
    point.priority = point.chosen ? 6 : point.pinned ? 5 : point.reached ? 4 : root ? 3 : point.anchor ? 2 : 1;
  }
  const visible = patternDots(candidates, area, scale, zoom);
  for (const point of candidates) point.hidden = true;
  for (const point of visible) point.hidden = false;
  paintConnections(content, data, points, visible, scale, focus);
  paintDots(content, visible, scale, focus, selectFile);
  paintLabels(content, visible, area, scale, selectFile, focus, fileLabels);
  layer.replaceChildren(content);
  return {shown: visible.length, total: candidates.length};
}

/** Keep aggregate and real file links separate. Highlighted file links get the budget first. */
function paintConnections(content, data, points, visible, scale, focus) {
  const inView = new Set(visible.map(point => point.index));
  const roots = new Map();
  for (const point of visible) {
    if (point.file.root && !roots.has(point.file.g)) roots.set(point.file.g, point);
  }
  let projectEdges = 0;
  for (const [source, target, weight] of data.links) {
    const from = roots.get(source), to = roots.get(target);
    if (!from || !to || data.groups[source].id === '0' || data.groups[target].id === '0') continue;
    // Aggregate project connections provide context, but are not individual traced dependencies.
    drawConnection(content, from, to, weight, scale, 'key-map-pattern-project-edge' + traceClass(focus, false));
    if (++projectEdges === 80) break;
  }
  const connections = [];
  for (const [source, target, weight] of data.edges) {
    const sourceVisible = inView.has(source), targetVisible = inView.has(target);
    if (!sourceVisible && !targetVisible) continue;
    const from = points[source], to = points[target];
    if (from.hidden || to.hidden) continue;
    // File edges in the pattern are undirected aggregates. A path may touch both ends of a shortcut.
    const reached = focus?.edges ? focus.edges.has(fileEdgeKey(from.file.block.id, to.file.block.id))
      : isReached(from, focus) && isReached(to, focus);
    const continuation = sourceVisible && targetVisible ? '' : ' key-map-continuation';
    connections.push({from, to, weight, reached, continuation});
    if (!focus && connections.length === 360) break;
  }
  if (focus) connections.sort((a, b) => Number(b.reached) - Number(a.reached));
  const step = focus?.step;
  const active = step && fileEdgeKey(step.source.fileBlock, step.target.fileBlock);
  for (const {from, to, weight, reached, continuation} of connections.slice(0, 360)) {
    const selected = active && reached && active === fileEdgeKey(from.file.block.id, to.file.block.id);
    const style = 'key-map-pattern-edge' + traceClass(focus, reached) + continuation;
    drawConnection(content, from, to, weight, scale, selected ? style + ' key-route-edge' : style);
  }
}

/** Draw key points last so their hit targets remain above any coincident path markers. */
function paintDots(content, visible, scale, focus, selectFile) {
  for (let i = visible.length - 1; i >= 0; i--) {
    const point = visible[i];
    const {block, project} = point.file;
    const focused = traceClass(focus, isReached(point, focus));
    const active = focus?.rootFile === block.id ? ' key-map-pattern-selected' : '';
    const dot = svgElement('circle', {class: 'key-map-pattern-dot' + focused + active, cx: point.x, cy: point.y,
      r: point.radius / scale, fill: particleColor(point.file),
      'data-key-pattern-file': block.id});
    if (point.anchor) dot.classList.add('key-map-center');
    const step = focus?.step;
    if (step && (step.source.fileBlock === block.id || step.target.fileBlock === block.id)) {
      dot.classList.add('key-route-node');
    }
    if (point.chosen) {
      dot.setAttribute('data-key-card-anchor', '');
      dot.classList.remove('key-map-muted');
    }
    const name = block.file ? block.label : project;
    dot.append(svgElement('title', {}, block.file || project));
    selectable(dot, name, () => selectFile(block, point));
    content.append(dot);
  }
}

/**
 * Match either direction of an aggregate to a reported path step.
 * @param {number} source ID of the first file block.
 * @param {number} target ID of the second file block.
 * @returns {string} Stable unordered pair, independent of the displayed file indices.
 */
export function fileEdgeKey(source, target) {
  return Math.min(source, target) + ':' + Math.max(source, target);
}

/** Test reachability of a file particle against the current focus projection. */
function isReached(point, focus) {
  return focus?.files.has(point.file.block.id);
}

/** Dim context only while a dependency focus is present. */
function traceClass(focus, reached) {
  if (!focus) return '';
  return reached ? ' key-map-traced' : ' key-map-muted';
}

/** Draw file dependencies and distinguish aggregated cross-project connections. */
function drawConnection(content, from, to, weight, scale, style) {
  const path = keyMapEdgePath(from, to, scale);
  if (!path) return;
  content.append(svgElement('path', {class: `key-map-edge ${style}`, d: path,
    stroke: particleColor(from.file), 'stroke-width': Math.min(2, .45 + Math.log1p(weight) * .24)}));
}

/** Try short offsets first, keeping the label outside all protected key-node rings. */
function labelBox(point, width, height, area, scale, occupied, protectedDots) {
  const gap = (point.radius + 7) / scale;
  const pad = 3 / scale;
  const left = point.x - width / 2, above = point.y - gap - height, below = point.y + gap;
  const placements = [[left, above], [left, below],
    [point.x + gap, point.y - height / 2], [point.x - width - gap, point.y - height / 2]];
  if (point.file.root) {
    placements.push([point.x, above], [point.x - width, above], [point.x, below], [point.x - width, below]);
  }
  for (const [x, y] of placements) {
    if (x < area.x + pad || x + width + pad > area.x + area.width ||
        y < area.y + pad || y + height + pad > area.y + area.height) continue;
    const box = {x: x - pad, y: y - pad, width: width + 2 * pad, height: height + 2 * pad};
    if (occupied.some(other => intersectsWindow(other, box))) continue;
    if (protectedDots.some(other => intersectsWindow(other, box))) continue;
    occupied.push(box);
    return {x, y};
  }
}

/** Add nearby file names after the overview's landmark-only stage. */
function paintLabels(content, points, area, scale, selectFile, focus, fileLabels) {
  const candidates = points.filter(point => point.anchor || point.chosen || (fileLabels && point.file.block.file));
  if (fileLabels) {
    for (const point of candidates) point.labelPriority = keyMapPointRadius(point, area);
  }
  candidates.sort((a, b) => {
    const proximity = fileLabels ? b.labelPriority - a.labelPriority : 0;
    const priority = focus ? b.reached - a.reached : 0;
    const root = fileLabels ? 0 : Number(b.file.root) - Number(a.file.root);
    return Number(b.chosen) - Number(a.chosen) || priority || root || proximity || b.file.block.degree - a.file.block.degree || a.index - b.index;
  });
  const protectedDots = points.filter(point => point.anchor || point.pinned).map(point => {
    const radius = (point.radius + 2) / scale;
    return {x: point.x - radius, y: point.y - radius, width: 2 * radius, height: 2 * radius};
  });
  const occupied = [];
  const seen = new Set();
  for (const point of candidates) {
    if (occupied.length >= (fileLabels ? 22 : 12)) break;
    const {block, project} = point.file;
    const name = point.file.root && !fileLabels && project.endsWith('/') ? project : block.label || project;
    if (!fileLabels && seen.has(name)) continue;
    const {label, width: pixels} = keyMapLandmarkCaption(name, measureLabel, 184);
    const width = pixels / scale, height = 20 / scale;
    const box = labelBox(point, width, height, area, scale, occupied, protectedDots);
    if (!box) continue;
    seen.add(name);
    const badge = svgElement('g', {class: 'key-map-pattern-label' + traceClass(focus, isReached(point, focus)),
      transform: `translate(${box.x} ${box.y}) scale(${1 / scale})`});
    badge.append(svgElement('rect', {rx: 5, width: pixels, height: 20}),
      svgElement('text', {x: 6, y: 14}, label));
    selectable(badge, name, () => selectFile(block, point));
    content.append(badge);
  }
}
