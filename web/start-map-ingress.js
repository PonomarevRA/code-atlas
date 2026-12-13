import { appendFlowCard } from './flow-card.js';
import { sequenceSurfaceOptions } from './sequence-card-layout.js';
import { inlineFlowEdgeRouter } from './inline-flow-edges.js';
import { START_ENTRY_CARD, startMapFrame } from './start-map-layout.js';
import { summaryViewport } from './summary-viewport.js';
import { ingressKindLabel } from './ingress.js';

const NS = 'http://www.w3.org/2000/svg';

/** Build literal SVG only; labels captured from a repository never become markup. */
function svg(tag, attributes, text) {
  const node = document.createElementNS(NS, tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  if (text !== undefined) node.textContent = text;
  return node;
}

/** Keep discovery states explicit without implying that an incomplete index is exhaustive. */
function entryContext(entries, status, pending, counts) {
  if (status === 'loading' || status === 'idle') return 'Ищем API, сообщения и инструменты…';
  if (status === 'deferred') return 'Большая карта. Откройте каталог, чтобы найти точки входа.';
  if (status === 'error') return 'Индекс пока недоступен. Откройте каталог, чтобы повторить поиск.';
  if (!entries.length) return 'Входы не обнаружены этим анализом. Проекты и папки доступны справа или ниже.';
  const kinds = [];
  for (const [kind, count] of counts) kinds.push(`${kind} · ${count}`);
  return `${entries.length} входов в репозитории\n${kinds.join(' / ')}${pending ? '\nПроверка продолжается…' : ''}`;
}

/** One path-style starting action replaces the unbounded wall of protocol labels. */
export function renderStartMapIngress(view, { entries = [], status = 'idle', pending = false, targets = [], openCatalog = () => {} } = {}) {
  const frame = startMapFrame(summaryViewport(view)), scale = frame.scale;
  const width = frame.entryWidth, height = START_ENTRY_CARD.height * scale;
  const point = { id: 'start:entry-catalog', x: (frame.horizontal ? width : frame.projectWidth) / 2,
    y: height / 2, width, height, color: '#376f94' };
  while (view.positions.has(point.id)) point.id += ':';
  const counts = new Map();
  for (const entry of entries) {
    const kind = ingressKindLabel(entry);
    counts.set(kind, (counts.get(kind) || 0) + 1);
  }
  const loading = status === 'loading' || status === 'idle';
  const context = entryContext(entries, status, pending, counts);
  const action = status === 'deferred' ? 'Найти входы →' : 'Выбрать вход →';
  const group = svg('g', { class: 'flow-card start-entry-card', 'data-entry-start': 'catalog',
    transform: `translate(${point.x},${point.y})`, role: 'button', tabindex: 0,
    'aria-label': `Каталог точек входа. ${context}. Открыть каталог.` });
  const style = sequenceSurfaceOptions({ h: START_ENTRY_CARD.height, canExpand: true });
  for (const key of ['titleFontSize', 'titleLineHeight', 'headerHeight', 'contextY', 'contextFontSize', 'footerHeight']) style[key] *= scale;
  appendFlowCard(group, { ...style, width, height, title: 'Начните с точки входа',
    palette: { fill: '#e8eef4' }, color: point.color, showSemantics: false, showCounts: false,
    inPort: false, context, contextLines: 4, contextLineHeight: 17 * scale,
    titleY: 18 * scale, note: loading ? 'Открыть каталог · поиск идёт →' : action,
    noteY: height - 14 * scale, noteFontSize: 12 * scale });
  group.append(svg('title', {}, 'Каталог всего репозитория. Пунктир показывает только найденную принадлежность входов видимым проектам, а не порядок выполнения.'));
  group.addEventListener('click', openCatalog);
  group.addEventListener('keydown', event => {
    if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); openCatalog(); }
  });
  const layer = svg('g', { class: 'ingress-layer start-map-ingress' });
  const cards = new Map();
  for (const [id, card] of view.positions) cards.set(id, { ...card, w: card.width || 0, h: card.height || 0 });
  cards.set(point.id, { ...point, w: width, h: height });
  const route = inlineFlowEdgeRouter(cards);
  for (const [index, target] of targets.entries()) {
    if (!cards.has(target.id)) continue;
    const edge = svg('path', { class: 'ingress-edge', d: route(cards.get(point.id), cards.get(target.id), index).d,
      fill: 'none', stroke: point.color, 'marker-end': view.sourceMarker(point.color, -2), 'data-target': target.id });
    edge.append(svg('title', {}, `${target.count} входов сопоставлены с обработчиками этого проекта. Принадлежность по статическим свидетельствам.`));
    layer.append(edge);
  }
  layer.append(group);
  view.viewport.append(layer);
  point.cardBounds = { left: point.x - width / 2, right: point.x + width / 2, top: 0, bottom: height };
  view.ingressPositions = [point];
}
