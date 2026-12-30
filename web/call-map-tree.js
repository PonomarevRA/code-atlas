/** Draw static call edges in Git-style lanes. Text and source coordinates always come from Atlas. */
import {el} from './dom.js';
import {createButton} from './vendor/ag-design/index.js';

/** Use a native button with a descriptive accessible name even for a single glyph. */
export function action(label, title, onClick) {
  const button = createButton({label, variant: 'quiet', onClick});
  button.title = title;
  button.setAttribute('aria-label', title);
  return button;
}

/** Keep same-name methods identifiable by file and declaration line. */
export function locationOf(node) {
  return node.file ? node.file + (node.line ? ':' + node.line : '') : node.kind;
}

/** Allow wrapping at a directory boundary while keeping a short file and line together. */
export function fileCaption(node) {
  const text = locationOf(node);
  const split = Math.max(text.lastIndexOf('/'), text.lastIndexOf('\\')) + 1;
  const caption = el('bdi', text.slice(0, split), 'cm-file');
  if (split) caption.append(el('wbr'));
  caption.append(el('span', text.slice(split)));
  return caption;
}

/** Navigation controls for a bounded page, with optional exact count. */
export function pager(offset, size, more, move, total) {
  const bar = el('div', '', 'cm-pager');
  const back = action('←', 'Предыдущая страница', () => move(offset - size));
  const next = action('→', 'Следующая страница', () => move(offset + size));
  back.disabled = offset === 0;
  next.disabled = !more;
  const range = total == null ? 'Стр. ' + (1 + offset / size) :
    (offset + 1) + '–' + Math.min(offset + size, total) + ' из ' + total.toLocaleString('ru-RU');
  bar.append(back, el('span', range), next);
  return bar;
}

/** Render the focus and its directed neighbors. Expansion adds just one generation. */
export function renderTree(rows, state, actions) {
  const {page, branch, filter} = state;
  const center = el('div', '', 'cm-row cm-center');
  const edges = [];

  /** Store the identity in closures. Never put untrusted IDs into selectors or SVG. */
  function rowFor(node, parent, side, child) {
    const row = el('div', '', 'cm-row' + (child ? ' cm-child' : ''));
    const info = node.label + ' · ' + locationOf(node);
    const jump = action('Перейти', 'Перейти к ' + info, () => actions.visit(node));
    jump.classList.add('cm-jump');
    jump.title = info + ' · ' + node.count + ' calls · ' + node.inferred + ' INFERRED · ' + node.extracted + ' EXTRACTED';
    const name = el('bdi', node.label);
    if (parent.ord === node.ord) name.append(el('small', 'Рекурсия'));
    if (node.count > 1) name.append(el('small', '×' + node.count));
    if (node.extracted) name.append(el('small', 'Извлечено ' + node.extracted));
    if (child) name.append(el('small', 'через ' + parent.label));
    jump.replaceChildren(name, fileCaption(node));
    // Include the branch parent and repeated-call count in the screen reader's row name.
    const caption = Array.from(name.childNodes, part => part.textContent).join(' · ');
    jump.setAttribute('aria-label', 'Перейти к ' + caption + ' · ' + locationOf(node));
    row.append(jump);
    if (node.expandable && !child) {
      const opened = branch?.side === side && branch.node.ord === node.ord;
      const toggle = action(opened ? '−' : '+', (opened ? 'Свернуть ' : 'Раскрыть ') + info,
        () => actions.toggle(side, node, toggle));
      toggle.dataset.toggle = side + node.ord;
      toggle.setAttribute('aria-expanded', String(opened));
      row.append(toggle);
    }
    return row;
  }

  /** A nested incoming row is above its parent even though its parent is measured first. */
  function neighbors(parent, anchor, side, group, child = false) {
    const fragment = document.createDocumentFragment();
    const {items, total, offset} = group;
    if (!total) fragment.append(el('div', 'В снимке нет вызовов в этом направлении.', 'cm-none'));
    for (const [i, node] of items.entries()) {
      const row = rowFor(node, parent, side, child);
      const lane = side === 'incoming' ? items.length - 1 - i : i;
      edges.push({anchor, row, lane, child});
      const expanded = !child && branch?.side === side && branch.node.ord === node.ord;
      if (expanded && side === 'incoming') fragment.append(neighbors(node, row, side, branch.group, true));
      fragment.append(row);
      if (expanded && side === 'outgoing') fragment.append(neighbors(node, row, side, branch.group, true));
    }
    if (total > page.pageSize) {
      const bar = pager(offset, page.pageSize, offset + items.length < total,
        start => actions.move(side, start, child, bar), total);
      bar.dataset.page = child ? 'child' : side;
      fragment.append(bar);
    }
    return fragment;
  }

  /** Count distinct symbols, independent of paging or parallel call records. */
  function group(side, title) {
    if (filter !== 'both' && filter !== side) return;
    const header = el('div', '', 'cm-group');
    header.append(el('strong', '↓  ' + title), el('span', page[side].total.toLocaleString('ru-RU')));
    rows.append(header, neighbors(page.node, center, side, page[side]));
  }

  const details = el('div', '', 'cm-current');
  details.tabIndex = -1;
  details.append(el('small', 'В центре'), el('bdi', page.node.label), fileCaption(page.node));
  center.append(details);
  if (page.node.file) center.append(action('Код', 'Код · Открыть исходник ' + page.node.label, () => actions.source(page.node)));
  rows.replaceChildren();
  group('incoming', 'Кто вызывает');
  rows.append(center);
  group('outgoing', 'Что вызывает');
  return () => drawLanes(rows, center, edges);
}

/** Remeasure after text wraps or the workspace panels resize. All coordinates are scroll-local. */
export function drawLanes(rows, center, edges, lanes = 6) {
  /** Create SVG primitives from measured coordinates and a fixed lane palette only. */
  function shape(tag, attrs) {
    const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, String(value));
    return node;
  }

  const svg = rows.previousElementSibling;
  const rect = svg.getBoundingClientRect();
  if (!rect.width) return;
  const step = rect.width / (lanes + 4);
  const middle = row => row.getBoundingClientRect().top - rect.top + row.offsetHeight / 2;
  const points = new Map([[center, {x: step * 1.4, y: middle(center), color: 'var(--ag-accent)'}]]);
  const lines = document.createDocumentFragment();
  for (const {anchor, row, lane, child} of edges) {
    const p = points.get(anchor);
    const x = step * (child ? lanes + 2.5 : 2.5 + lane);
    const y = middle(row);
    const color = child ? p.color : 'var(--cm-lane-' + lane % 6 + ')';
    points.set(row, {x, y, color});
    const bend = Math.sign(y - p.y) * Math.min(Math.abs(y - p.y) * .8, 16 + Math.abs(x - p.x) * .75);
    const d = ['M',p.x,p.y,'C',p.x,p.y + bend * .54,x,p.y + bend * .44,x,p.y + bend,'V',y].join(' ');
    lines.append(shape('path', {d, stroke: color, fill: 'none', 'stroke-width': 2}));
  }
  for (const [row, {x: cx, y: cy, color}] of points) {
    const r = row === center ? 7 : Math.min(4.7, step * .46);
    lines.append(shape('circle', {cx, cy, r, stroke: color, 'stroke-width': 2, fill: 'var(--ag-surface)'}));
    if (row === center) lines.append(shape('circle', {cx, cy, r: 3, fill: color}));
  }
  svg.replaceChildren(lines);
}
