import { projectColor } from './colors.js';
import { keyMapEdgePath, keyMapPointRadius } from './key-map-geometry.js';
import { selectable, svgElement } from './key-map-scene.js';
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

/** Compute one group envelope from actual clustered files, choosing its strongest file as anchor. */
function clusterOutline(group, points) {
  const x = group.x * PATTERN_UNIT, y = group.y * PATTERN_UNIT;
  let left = x, right = x, top = y, bottom = y, anchor = group.members[0];
  for (const index of group.members) {
    const point = points[index];
    left = Math.min(left, point.x); right = Math.max(right, point.x);
    top = Math.min(top, point.y); bottom = Math.max(bottom, point.y);
    if (point.file.block.degree > points[anchor].file.block.degree) anchor = index;
  }
  const padding = .44 * PATTERN_UNIT;
  return {x: left - padding, y: top - padding, width: right - left + 2 * padding,
    height: bottom - top + 2 * padding, anchor};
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
 * @returns {number} Number of visible file dots.
 */
export function paintPatternOverview(layer, data, frame, area, scale, selectFile, focus, fileLabels = false) {
  const points = data.files.map((file, index) => ({file, index, x: frame.x[index] * PATTERN_UNIT,
    y: frame.y[index] * PATTERN_UNIT, width: 0, height: 0}));
  const visible = points.filter(point => intersectsWindow(point, area));
  const inView = new Set(visible.map(point => point.index));
  const content = document.createDocumentFragment(), anchors = new Set();
  for (const group of frame.groups) {
    const outline = clusterOutline(group, points);
    if (!intersectsWindow(outline, area)) continue;
    anchors.add(outline.anchor);
    const {x, y, width, height} = outline;
    const color = particleColor(points[outline.anchor].file);
    const reached = group.members.some(index => isReached(points[index], focus));
    content.append(svgElement('ellipse', {class: 'key-map-pattern-cluster' + traceClass(focus, reached), cx: x + width / 2,
      cy: y + height / 2, rx: width / 2, ry: height / 2, fill: color, stroke: color}));
  }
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
  let edges = 0;
  for (const [source, target, weight] of data.edges) {
    const sourceVisible = inView.has(source), targetVisible = inView.has(target);
    if (!sourceVisible && !targetVisible) continue;
    const from = points[source], to = points[target];
    // File edges in the pattern are undirected aggregates. A path may touch both ends of a shortcut.
    const reached = focus?.edges ? focus.edges.has(fileEdgeKey(from.file.block.id, to.file.block.id))
      : isReached(from, focus) && isReached(to, focus);
    const continuation = sourceVisible && targetVisible ? '' : ' key-map-continuation';
    drawConnection(content, from, to, weight, scale,
      'key-map-pattern-edge' + traceClass(focus, reached) + continuation);
    if (++edges === 360) break;
  }
  for (const point of visible) {
    const {block, project, root} = point.file;
    const anchor = root || anchors.has(point.index);
    const focused = traceClass(focus, isReached(point, focus));
    const active = focus?.rootFile === block.id ? ' key-map-pattern-selected' : '';
    const dot = svgElement('circle', {class: 'key-map-pattern-dot' + focused + active, cx: point.x, cy: point.y,
      r: keyMapPointRadius(point, area, anchor) / scale, fill: particleColor(point.file),
      'data-key-pattern-file': block.id});
    const name = block.file ? block.label : project;
    dot.append(svgElement('title', {}, block.file || project));
    selectable(dot, name, () => selectFile(block));
    content.append(dot);
  }
  paintLabels(content, visible, anchors, area, scale, selectFile, focus, fileLabels);
  layer.replaceChildren(content);
  return visible.length;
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

/** Add nearby file names after the overview's landmark-only stage. */
function paintLabels(content, points, anchors, area, scale, selectFile, focus, fileLabels) {
  const candidates = points.filter(point => point.file.root || anchors.has(point.index) || (fileLabels && point.file.block.file));
  if (fileLabels) {
    for (const point of candidates) point.labelPriority = keyMapPointRadius(point, area);
  }
  candidates.sort((a, b) => {
    const proximity = fileLabels ? b.labelPriority - a.labelPriority : 0;
    return proximity || b.file.block.degree - a.file.block.degree || a.index - b.index;
  });
  const occupied = [];
  for (const point of candidates) {
    if (occupied.length >= 22) break;
    const {block, project} = point.file;
    const name = block.file ? block.label : project;
    const label = name.length > 32 ? name.slice(0, 19) + '…' + name.slice(-12) : name;
    const width = (label.length * 6.6 + 14) / scale, height = 20 / scale;
    const radius = keyMapPointRadius(point, area, point.file.root || anchors.has(point.index));
    const x = point.x + (radius + 4) / scale, y = point.y - height / 2;
    const box = {x, y, width, height};
    if (x + width > area.x + area.width || y < area.y || y + height > area.y + area.height
        || occupied.some(other => intersectsWindow(other, box))) continue;
    occupied.push(box);
    const badge = svgElement('g', {class: 'key-map-pattern-label' + traceClass(focus, isReached(point, focus)),
      transform: `translate(${x} ${y}) scale(${1 / scale})`});
    badge.append(svgElement('rect', {rx: 5, width: width * scale, height: height * scale,
      stroke: particleColor(point.file)}), svgElement('text', {x: 7, y: 14}, label));
    selectable(badge, name, () => selectFile(block));
    content.append(badge);
  }
}
