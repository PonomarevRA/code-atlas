import { connectionCurve } from './edge-curves.js';

// Match the caption fonts in styles.css so measured text fits in the rendered badges.
const BLOCK_LABEL_FONT = '600 12px system-ui';
const BLOCK_COUNT_FONT = '500 10px system-ui';
const FILE_LANDMARK_FONT = '600 11px system-ui';

/** Leave room for rounded corners and keep different destinations on distinct ports. */
function portOffset(distance, sideLength) {
  const limit = sideLength * .32;
  return limit ? limit * distance / (Math.abs(distance) + 3 * limit) : 0;
}

/** Put the endpoint on the facing side, moving it toward the other block. */
function facingPort(box, other, axis, direction) {
  const x = box.x + box.width / 2, y = box.y + box.height / 2;
  const dx = other.x + other.width / 2 - x, dy = other.y + other.height / 2 - y;
  if (axis === 'horizontal') return {x: x + direction * box.width / 2, y: y + portOffset(dy, box.height)};
  return {x: x + portOffset(dx, box.width), y: y + direction * box.height / 2};
}

/** Keep a visible stub when the true port is on the far side of a screen-filling box. */
function visiblePort(port, box, area, scale) {
  const right = area.x + area.width, bottom = area.y + area.height;
  if (port.x >= area.x && port.x <= right && port.y >= area.y && port.y <= bottom) return port;
  const x = Math.max(area.x, box.x), y = Math.max(area.y, box.y);
  const endX = Math.min(right, box.x + box.width), endY = Math.min(bottom, box.y + box.height);
  if (x >= endX || y >= endY) return port;
  const inset = 28 / scale;
  const padX = Math.min(inset, (endX - x) / 2), padY = Math.min(inset, (endY - y) / 2);
  return {x: Math.max(x + padX, Math.min(port.x, endX - padX)),
    y: Math.max(y + padY, Math.min(port.y, endY - padY))};
}

/** Route a cubic between facing sides. Zero-size boxes represent points. */
export function keyMapEdgePath(source, target, scale, continuation) {
  const dx = target.x + target.width / 2 - source.x - source.width / 2;
  const dy = target.y + target.height / 2 - source.y - source.height / 2;
  if (!dx && !dy) return null;
  const gapX = Math.abs(dx) - (source.width + target.width) / 2;
  const gapY = Math.abs(dy) - (source.height + target.height) / 2;
  const axis = dx && (!dy || gapX >= gapY) ? 'horizontal' : 'vertical';
  const direction = Math.sign(axis === 'horizontal' ? dx : dy);
  let from = facingPort(source, target, axis, direction);
  let to = facingPort(target, source, axis, -direction);
  if (continuation?.fromVisible) from = visiblePort(from, source, continuation.area, scale);
  if (continuation?.toVisible) to = visiblePort(to, target, continuation.area, scale);
  // Bound the bend in screen pixels so long links stay clear of nearby labels.
  const distance = Math.hypot(to.x - from.x, to.y - from.y);
  const bend = Math.min(26 / scale, distance * .14) * direction;
  const offset = axis === 'horizontal' ? {x: 0, y: bend} : {x: -bend, y: 0};
  return connectionCurve(from, to, {axis, offset});
}

/** Fit a name by measured width, preserving the suffix in qualified names and filenames. */
export function fitName(name, width, measure, font = BLOCK_LABEL_FONT) {
  if (measure(name, font) <= width) return name;
  const characters = Array.from(name);
  let left = 2, right = characters.length - 1, fitted = '';
  while (left <= right) {
    const size = Math.floor((left + right) / 2), prefix = Math.ceil(size / 3);
    const candidate = `${characters.slice(0, prefix).join('')}…${characters.slice(prefix - size).join('')}`;
    if (measure(candidate, font) <= width) {
      fitted = candidate;
      left = size + 1;
    } else {
      right = size - 1;
    }
  }
  return fitted;
}

/** On the project overview, prefer a recognizable tail over repeating a shared namespace. */
function captionName(block, width, measure) {
  let name = block.label;
  if (block.level === 0 && measure(name, BLOCK_LABEL_FONT) > width) {
    name = name.split(' · ', 1)[0];
    let separator = name.indexOf('.');
    while (separator !== -1 && measure(name, BLOCK_LABEL_FONT) > width) {
      name = name.slice(separator + 1);
      separator = name.indexOf('.');
    }
  }
  return fitName(name, width, measure);
}

/** Keep the block caption at a readable pixel size and inside its own frame. */
export function keyMapBlockCaption(block, scale, measure) {
  const width = block.width * scale - 20;
  const height = block.height * scale;
  if (width < 21 || height < 27) return null;
  const name = captionName(block, width, measure);
  if (!name) return null;
  const count = `${block.total.toLocaleString('ru-RU')} узлов`;
  const countWidth = height >= 45 ? measure(count, BLOCK_COUNT_FONT) : Infinity;
  const showCount = countWidth <= width;
  return {name, count: showCount ? count : '', height: showCount ? 34 : 21, width: Math.ceil(Math.max(
    measure(name, BLOCK_LABEL_FONT), showCount ? countWidth : 0)) + 12};
}

/** Keep the marker compact while preserving the name and extension where space allows. */
export function keyMapLandmarkCaption(name, measure, maxWidth = 134) {
  const label = fitName(name, maxWidth, measure, FILE_LANDMARK_FONT);
  return {label, width: Math.ceil(measure(label, FILE_LANDMARK_FONT)) + 12};
}

/** Fade the screen radius from the viewport center to all four edges. */
export function keyMapPointRadius(point, area, landmark = false) {
  const x = Math.abs(2 * (point.x - area.x) / area.width - 1);
  const y = Math.abs(2 * (point.y - area.y) / area.height - 1);
  const distance = Math.min(1, Math.max(x, y));
  const proximity = 1 - distance * distance * (3 - 2 * distance);
  return (landmark ? 3 : 2) + proximity * (landmark ? 7 : 6);
}
