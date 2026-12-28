import {fitName} from './key-map-geometry.js';
import {measureLabel, selectable, svgElement} from './key-map-scene.js';

const WIDTH = 236;
const HEIGHT = 86;
const GAP = 17;
const INSET = 6;

/** Place the card in screen pixels, leaving its dot free even near a viewport edge. */
export function keyCardPosition(x, y, width, height) {
  if (x < 0 || y < 0 || x > width || y > height || width < 132 || height < HEIGHT + 2 * INSET) return null;
  const w = Math.min(WIDTH, width - 2 * INSET);
  const left = Math.max(INSET, Math.min(width - INSET - w, x - w / 2));
  if (y >= INSET + GAP + HEIGHT) return {x: left, y: y - GAP - HEIGHT, width: w};
  if (y + GAP + HEIGHT <= height - INSET) return {x: left, y: y + GAP, width: w};
  const top = Math.max(INSET, Math.min(height - INSET - HEIGHT, y - HEIGHT / 2));
  if (x + GAP + w <= width - INSET) return {x: x + GAP, y: top, width: w};
  if (x - GAP - w >= INSET) return {x: x - GAP - w, y: top, width: w};
  return null;
}

/** Keep long generated names and source paths inside the preview at every zoom. */
function cardText(value, x, y, width, style) {
  const font = style === 'key-card-title' ? '650 14px system-ui' : '500 12px system-ui';
  return svgElement('text', {x, y, class: style}, fitName(value, width, measureLabel, font));
}

/** Build a single preview. The inspector remains the owner of navigation and source actions. */
function buildCard(node, width, color, close) {
  const card = svgElement('g', {class: 'key-map-card', 'data-key-symbol': 'card', role: 'group',
    'aria-label': node.label});
  const filename = node.file?.split('/').at(-1) || 'Без файла';
  const location = node.line ? filename + ':' + node.line : filename;
  card.append(
    svgElement('rect', {class: 'key-card-surface', width, height: HEIGHT, rx: 11}),
    svgElement('circle', {cx: 17, cy: 18, r: 4, fill: color}),
    cardText(node.kind || 'Символ', 28, 22, width - 64, 'key-card-kind'),
    cardText(node.label, 13, 46, width - 26, 'key-card-title'),
    cardText(location, 13, 68, width - 26, 'key-card-location'),
    svgElement('title', {}, [node.label, node.file, node.line].filter(Boolean).join(' · ')));
  const button = svgElement('g', {class: 'key-card-close', transform: 'translate(' + (width - 18) + ' 18)'});
  button.append(svgElement('rect', {x: -14, y: -14, width: 28, height: 28, rx: 8}),
    svgElement('path', {d: 'M-4 -4L4 4M4 -4L-4 4'}));
  selectable(button, 'Закрыть карточку', close);
  card.append(button);
  return card;
}

/**
 * Follow the rendered dot in either coordinate system without traversing the graph.
 * Keep the overlay outside the replaceable scene so a pan only updates its transform.
 */
export function createKeyMapCard(view, dismiss) {
  let card, displayed, lastWidth, lastColor;

  /** Drop the DOM when the selected point leaves the screen or its snapshot closes. */
  function hide() {
    card?.remove();
    card = displayed = null;
  }

  /** Dismiss only the preview, preserving the highlighted traversal and inspector. */
  function close() {
    if (!card) return;
    const restoreFocus = card.contains(document.activeElement);
    hide();
    dismiss();
    if (restoreFocus) view.svg.focus({preventScroll: true});
  }

  /** Convert the anchor from map coordinates to CSS pixels without a layout read per node. */
  function paint(layer, node, area, scale, blockId) {
    if (!node) return hide();
    // A project and a file landmark may share the same root. Prefer the actual click target.
    let dot;
    if (Number.isSafeInteger(blockId)) dot = layer.querySelector(`[data-key-card-anchor="${blockId}"]`);
    dot ||= layer.querySelector('[data-key-card-anchor]');
    if (!dot) return hide();
    const x = (Number(dot.dataset.worldX ?? dot.getAttribute('cx')) - area.x) * scale;
    const y = (Number(dot.dataset.worldY ?? dot.getAttribute('cy')) - area.y) * scale;
    const box = keyCardPosition(x, y, area.width * scale, area.height * scale);
    if (!box) return hide();
    const color = dot.getAttribute('fill');
    if (node !== displayed || box.width !== lastWidth || color !== lastColor) {
      hide();
      card = buildCard(node, box.width, color, close);
      displayed = node;
      lastWidth = box.width;
      lastColor = color;
      layer.after(card);
    }
    card.setAttribute('transform', `translate(${area.x + box.x / scale} ${area.y + box.y / scale}) scale(${1 / scale})`);
  }

  return {paint, close, hide};
}
