import { selectedRoute, copyRoute } from './agent-route.js';
import { cardDocumentation } from './card-documentation.js';
import { pathNodeName } from './path-relations.js';
import { sequencePresentation } from './sequence-presentation.js';
import { createButton } from './vendor/ag-design/index.js';

/** Read reachable blocks once, in depth-first order with sibling calls ordered by their source lines. */
export function pathReadingSteps(rootId, nodes, edges) {
  const byId = new Map(nodes.filter(node => !String(node.id).startsWith('path-entry:')).map(node => [node.id, node]));
  if (!byId.has(rootId)) return [];
  const outgoing = new Map();
  for (const edge of edges) {
    if (!byId.has(edge.source) || !byId.has(edge.target)) continue;
    if (!outgoing.has(edge.source)) outgoing.set(edge.source, []);
    outgoing.get(edge.source).push(edge);
  }
  for (const calls of outgoing.values()) {
    calls.sort((left, right) => (left.sourceLine ?? Infinity) - (right.sourceLine ?? Infinity));
  }
  const steps = [];
  const seen = new Set();
  const pending = [{ id: rootId, via: null }];
  while (pending.length) {
    const { id, via } = pending.pop();
    if (seen.has(id)) continue;
    seen.add(id);
    const node = byId.get(id);
    steps.push({ id, nodeId: id, node, via, from: via ? byId.get(via.source) : null });
    const calls = outgoing.get(id) ?? [];
    for (let index = calls.length - 1; index >= 0; index--) {
      const edge = calls[index];
      if (!seen.has(edge.target)) pending.push({ id: edge.target, via: edge });
    }
  }
  return steps;
}

/** Keep distinct visible source occurrences, including repeated calls to the same raw symbol. */
export function sequenceReadingSteps(scene, elements) {
  const steps = [];
  for (const node of scene.visuals) {
    const item = elements.get(node.id);
    if (!item?.interactive || !item.inspectionId) continue;
    const { title, context, summary } = sequencePresentation(node);
    const file = String(node.file || '').split(/[\\/]/).pop();
    const line = file ? `${file}${node.line ? `:${node.line}` : ''}` : '';
    const detail = summary || node.sourceStatement || node.sourceExpression || node.condition || '';
    const kind = ['call', 'source-call'].includes(node.kind) ? 'Вызов' : '';
    const evidence = [kind, context, line].filter(value => value && value !== detail && value !== title).join(' · ');
    steps.push({ id: node.id, occurrenceId: node.id, nodeId: item.inspectionId,
      description: { title, evidence, summary: detail === title ? '' : compactSummary(detail) } });
  }
  return steps;
}

/** Keep the preview compact; complete text stays with the declaration or source. */
function compactSummary(summary) {
  return summary.length > 280 ? `${summary.slice(0, 279).trimEnd()}…` : summary;
}

/** Explain a captured transition and show declaration documentation, if it exists. */
export function describeReadingStep({ node, via, from }) {
  const candidate = via?.relation === 'dispatches_to' || /candidate|inferred/i.test(via?.confidence || '');
  const relation = via?.relation === 'calls' ? 'Вызов из' : 'Связь с';
  const transition = via ? `${candidate ? 'Возможный переход от' : relation} ${pathNodeName(from)}` : 'Начальный блок пути';
  const parts = [transition];
  if (via?.caption) parts.push(via.caption);
  if (via?.sourceLine) parts.push(`строка связи ${via.sourceLine}`);
  const file = String(node.file || '').split(/[\\/]/).pop();
  if (file) parts.push(`${file}${node.line ? `:${node.line}` : ''}`);
  return { title: pathNodeName(node), evidence: parts.join(' · '), summary: compactSummary(cardDocumentation(node).summary) };
}

/** Project the graph's selection into step controls without owning a second navigation cursor. */
export class PathWalkthrough {
  /** Bind controls to the existing map navigation callback. */
  constructor(root, navigate, routeContext = null) {
    this.root = root;
    const find = part => root.querySelector(`[data-path-walkthrough="${part}"]`);
    this.counter = find('counter');
    this.title = find('title');
    this.evidence = find('evidence');
    this.summary = find('summary');
    this.buttons = [
      createButton({ document: root.ownerDocument, label: 'Предыдущий шаг чтения', icon: '←', iconOnly: true, variant: 'quiet', onClick: () => this.move(-1) }),
      createButton({ document: root.ownerDocument, label: 'Следующий шаг чтения', icon: '→', iconOnly: true, variant: 'quiet', onClick: () => this.move(1) }),
    ];
    const controls = find('controls');
    controls.append(...this.buttons);
    controls.addEventListener('keydown', event => {
      if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
      event.preventDefault();
      this.move(event.key === 'ArrowLeft' ? -1 : 1);
    });
    this.routeContext = routeContext;
    this.routeBox = root.ownerDocument.createElement('div');
    this.routeBox.className = 'path-agent-route';
    controls.append(this.routeBox);
    this.navigate = navigate;
    this.clear();
  }

  /** Only offer a handoff for a visible occurrence with verified source identity. */
  updateRoute(nodeId) {
    const next = nodeId && this.routeContext ? selectedRoute(this.route, this.routeContext(), nodeId) : null;
    if (this.route === next) return;
    this.routeBox.replaceChildren();
    this.routeBox.hidden = !next;
    this.route = next;
    if (!next) return;
    const document = this.root.ownerDocument;
    const content = document.createElement('div'), hint = document.createElement('small');
    hint.setAttribute('role', 'status');
    const count = next.payload.steps.length;
    const button = createButton({document, label: 'Агенту · ' + count, variant: 'quiet', onClick: async () => {
      if (this.route !== next) return;
      const checked = selectedRoute(next, this.routeContext(), nodeId);
      if (checked !== next) {
        hint.textContent = 'Путь изменился. Выберите шаг снова.';
        return;
      }
      await copyRoute(JSON.stringify(next.payload), content, hint);
    }});
    button.title = 'Копировать маршрут для агента. До 8 выбранных связанных шагов, только координаты и хеши.';
    button.setAttribute('aria-label', button.title + ' Шагов — ' + count);
    content.append(button, hint);
    this.routeBox.append(content);
  }

  /** Drop the previous scope while the next path is loading or the map is closed. */
  clear() {
    this.setSteps([]);
    this.update();
  }

  /** Replace the visible reading order without changing selection or moving the camera. */
  setSteps(steps) {
    this.steps = steps;
    this.indices = new Map(steps.map(({ id }, index) => [id, index]));
    this.root.hidden = !steps.length;
  }

  /** Keep explanation, count and navigation boundaries aligned with the current raw node. */
  update(selection) {
    this.index = this.indices.get(selection?.id) ?? -1;
    const step = this.steps[this.index];
    this.updateRoute(selection?.visible ? step?.nodeId : null);
    this.buttons[0].setAttribute('aria-disabled', String(this.index <= 0));
    this.buttons[1].setAttribute('aria-disabled', String(this.index + 1 >= this.steps.length));
    const detail = step?.description || (step && describeReadingStep(step));
    this.counter.textContent = step ? `Шаг ${this.index + 1} из ${this.steps.length}` : `Блоков: ${this.steps.length}`;
    this.title.textContent = detail?.title || 'Выберите блок на схеме';
    this.evidence.textContent = detail ? `${detail.evidence}${selection.visible ? '' : ' · блок свёрнут'}` : '';
    this.summary.hidden = !detail?.summary;
    this.summary.textContent = detail?.summary || '';
  }

  /** Ask the map to move; only its resulting selection updates this panel. */
  move(delta) {
    const step = this.steps[this.index + delta];
    if (!step || this.root.hidden) return;
    this.navigate(step);
  }
}
