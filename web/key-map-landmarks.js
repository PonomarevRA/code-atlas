import { intersectsWindow } from './svg-viewport.js';

const MAX_VISIBLE_FILES = 8;
const MIN_MARKER_DISTANCE = 64;
const BADGE_HEIGHT = 19;
const DOT_GAP = 10;

/** Keep badges inside the viewport and away from higher-priority captions. */
function placeBadge(x, y, width, unit, viewport, occupied, markers, vertical = false) {
  const w = width * unit, h = BADGE_HEIGHT * unit, gap = DOT_GAP * unit;
  const origins = [[x + gap, y - h / 2], [x - w - gap, y - h / 2]];
  if (vertical) origins.push([x - w / 2, y - h - gap], [x - w / 2, y + gap]);
  for (const [left, top] of origins) {
    const badge = {x: left, y: top, width: w, height: h};
    if (badge.x < viewport.x || badge.y < viewport.y || badge.x + badge.width > viewport.x + viewport.width
        || badge.y + badge.height > viewport.y + viewport.height) continue;
    if (occupied.some(box => intersectsWindow(badge, box)) || markers.some(marker => intersectsWindow(badge, marker))) continue;
    return badge;
  }
  return null;
}

/** Use a key symbol to label blocks whose normal title cannot fit. */
export function placeBlockRoots(blocks, area, scale, captions, landmarks, measureName) {
  const unit = 1 / scale;
  const candidates = blocks.filter(({root}) => intersectsWindow({x: root.x, y: root.y, width: 0, height: 0}, area));
  const markers = [...candidates.map(block => block.root), ...landmarks]
    .map(({x, y}) => ({x: x - 5 * unit, y: y - 5 * unit, width: 10 * unit, height: 10 * unit}));
  const occupied = [...captions, ...landmarks.map(marker => marker.badge)];
  const placements = [];
  for (const block of candidates) {
    const {x, y} = block.root;
    let {label, width} = measureName(block.root.label);
    let badge = placeBadge(x, y, width, unit, area, occupied, markers, true);
    if (!badge && width > 80) {
      ({label, width} = measureName(block.root.label, 68));
      badge = placeBadge(x, y, width, unit, area, occupied, markers, true);
    }
    if (badge) occupied.push(badge);
    placements.push({block, label, x, y, badge});
  }
  return placements;
}

/** Place a small set of named, clickable file anchors at their real coordinates. */
export function placeFileLandmarks(files, area, scale, captions, measureName) {
  const unit = 1 / scale;
  const inset = 5 * unit;
  const viewport = {x: area.x + inset, y: area.y + inset, width: area.width - 2 * inset, height: area.height - 2 * inset};
  const landmarks = [], markers = [], occupied = [...captions];
  const paths = new Set();
  for (const file of files) {
    if (paths.has(file.file)) continue;
    const x = file.x + file.width / 2, y = file.y + file.height / 2;
    if (!intersectsWindow({x, y, width: 0, height: 0}, viewport)) continue;
    const dot = {x: x - 6 * unit, y: y - 6 * unit, width: 12 * unit, height: 12 * unit};
    if (occupied.some(box => intersectsWindow(dot, box))) continue;
    if (landmarks.some(marker => Math.hypot(x - marker.x, y - marker.y) < MIN_MARKER_DISTANCE * unit)) continue;
    const {label, width} = measureName(file.label);
    const badge = placeBadge(x, y, width, unit, viewport, occupied, markers);
    if (!badge) continue;
    landmarks.push({file, label, x, y, badge});
    markers.push(dot);
    occupied.push(badge);
    paths.add(file.file);
    if (landmarks.length === MAX_VISIBLE_FILES) break;
  }
  return landmarks;
}
