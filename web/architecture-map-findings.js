import {requestJson} from './bounded-request.js';

const SVG_NS = 'http://www.w3.org/2000/svg';
const SVG_LINK_NS = 'http://www.w3.org/1999/xlink';
const KIND_LABEL = { cycles: 'Цикл', forbidden: 'Запрещённая связь' };

/** Link to the exact existing proof run rather than recomputing user-entered rules. */
export function architectureRunUrl(projectId, snapshotId, runId, findingId) {
  const query = new URLSearchParams({repo: projectId});
  if (runId) {
    query.set('snapshot', snapshotId);
    query.set('run', runId);
  }
  if (findingId) query.set('finding', findingId);
  return '/architecture.html?' + query + (findingId ? '#architecture-proof-heading' : '');
}

/** Intersect server-assigned owners with the current renderer page and repository. */
export function projectVisibleFindings(result, nodes) {
  const direct = new Map();
  const repositories = new Map();
  for (const node of nodes) {
    if (node.repositoryId !== result.projectId) continue;
    direct.set(node.id, node.id);
    if (!node.solution) continue;
    for (const project of node.memberProjects || []) {
      if (project.repositoryId === result.projectId) repositories.set(project.id, node.id);
    }
  }
  const visible = new Map();
  for (const finding of result.items) {
    const matches = new Set();
    for (const id of finding.nodeIds) if (direct.has(id)) matches.add(direct.get(id));
    for (const id of finding.codeProjectIds) if (repositories.has(id)) matches.add(repositories.get(id));
    for (const id of matches) {
      if (!visible.has(id)) visible.set(id, []);
      visible.get(id).push(finding);
    }
  }
  return visible;
}

/** Own the current snapshot's read-only architecture check overlay. */
export class ArchitectureMapFindings {
  constructor(anchor, viewport, fetcher = fetch) {
    this.anchor = anchor;
    this.viewport = viewport;
    this.fetcher = fetcher;
    this.document = anchor?.ownerDocument;
    // Small non-DOM render contract doubles have no place to mount the overlay.
    if (!this.document || typeof anchor.after !== 'function') return;
    this.host = this.document.createElement('details');
    this.host.className = 'architecture-map-findings';
    this.host.hidden = true;
    this.summary = this.document.createElement('summary');
    this.summary.textContent = 'Архитектурные проверки';
    this.body = this.document.createElement('div');
    this.body.className = 'architecture-map-findings-body';
    this.host.append(this.summary, this.body);
    anchor.after(this.host);
    this.document.defaultView?.addEventListener?.('focus', () => {
      if (this.scope) void this.refresh();
    });
  }

  /** Switch snapshots or reapply existing markers after SVG nodes are replaced. */
  update(projectId, snapshotId, nodes = [], positions = new Map()) {
    if (!this.host) return;
    if (!projectId || !snapshotId) return this.hide();
    this.nodes = nodes;
    this.positions = positions;
    this.host.hidden = false;
    if (this.scope?.projectId === projectId && this.scope?.snapshotId === snapshotId) {
      this.renderBadges();
      return;
    }
    this.scope = {projectId, snapshotId};
    void this.refresh();
  }

  /** Remove visual annotations and abort responses from a previous view or snapshot. */
  hide() {
    this.controller?.abort();
    this.scope = null;
    this.result = null;
    if (this.host) this.host.hidden = true;
    this.badges?.remove();
    this.badges = null;
  }

  /** Fetch retained checks only; latest reads do not renew server TTL or run the analyzer. */
  async refresh() {
    if (!this.scope) return;
    this.controller?.abort();
    const scope = this.scope;
    const controller = new AbortController();
    this.controller = controller;
    this.result = null;
    this.render('Загрузка сохранённой проверки…');
    const query = new URLSearchParams({snapshotId: scope.snapshotId});
    const base = '/api/projects/' + encodeURIComponent(scope.projectId) + '/architecture-checks/map-findings';
    try {
      const result = await requestJson(base + '?' + query, {signal: controller.signal}, {fetcher: this.fetcher});
      if (controller.signal.aborted || this.scope !== scope) return;
      if (result.projectId !== scope.projectId || result.snapshotId !== scope.snapshotId) {
        this.render('Результат относится к другому снимку. Повторите проверку.');
        return;
      }
      this.result = result;
      this.render();
    } catch (error) {
      if (controller.signal.aborted || this.scope !== scope) return;
      const message = error.status === 409
        ? 'Снимок обновился. Повторите проверку для текущей карты.'
        : 'Не удалось прочитать сохранённую проверку. Повторите загрузку.';
      this.render(message);
    }
  }

  /** Keep checked-empty, missing, stale and partial findings distinct in the UI. */
  render(message) {
    const result = this.result;
    const {projectId, snapshotId} = this.scope;
    const ready = result?.state === 'ready';
    const status = this.document.createElement('p');
    status.setAttribute('role', 'status');
    let text = message;
    if (!text && result?.state === 'missing') text = 'Для проекта нет сохранённой проверки. Запустите её на странице проверок.';
    if (!text && result?.state === 'stale') text = 'Сохранённая проверка устарела. Запустите её для этого снимка.';
    if (ready) {
      const resultText = result.total
        ? 'Сохранённых выводов: ' + result.total + '.'
        : 'В сохранённой проверке нет подтверждённых нарушений.';
      const unknown = result.counts.unknown ? ' Недостаточно данных для части правил.' : '';
      text = resultText + unknown;
    }
    const wasRefresh = this.document.activeElement === this.refreshButton;
    this.summary.textContent = ready ? 'Архитектурные проверки · ' + result.total : 'Архитектурные проверки';
    status.textContent = text || 'Результат проверки недоступен.';
    const controls = this.document.createElement('div');
    controls.className = 'architecture-map-findings-actions';
    controls.append(this.link(projectId, snapshotId, result?.runId));
    this.refreshButton = this.document.createElement('button');
    this.refreshButton.type = 'button';
    this.refreshButton.textContent = 'Обновить результаты проверки';
    this.refreshButton.addEventListener('click', () => void this.refresh());
    controls.append(this.refreshButton);
    this.body.replaceChildren(status, controls);
    if (wasRefresh) this.refreshButton.focus({preventScroll: true});
    if (ready) this.appendFindings(result);
    this.renderBadges();
  }

  /** The retained page includes links for findings without correspondences on the visible map. */
  appendFindings(result) {
    if (!result.items.length) return;
    const list = this.document.createElement('ul');
    for (const finding of result.items) {
      const item = this.document.createElement('li');
      item.append(this.link(result.projectId, result.snapshotId, result.runId, finding));
      list.append(item);
    }
    this.body.append(list);
    if (result.nextOffset != null || result.findingsTruncated || result.items.some(item => item.scopeTruncated)) {
      const note = this.document.createElement('p');
      note.textContent = 'Показана часть результата. Остальные данные доступны на странице проверки.';
      this.body.append(note);
    }
  }

  /** A visible text link and its SVG counterpart open the same run and finding. */
  link(projectId, snapshotId, runId, finding) {
    const link = this.document.createElement('a');
    link.href = architectureRunUrl(projectId, snapshotId, runId, finding?.id);
    link.textContent = finding
      ? `${KIND_LABEL[finding.kind] || 'Нарушение'} · ${finding.ruleId} · связей ${finding.edgeCount}`
      : 'Открыть архитектурные проверки';
    return link;
  }

  /** Attach badges to renderer coordinates without changing positions, bounds or camera. */
  renderBadges() {
    this.badges?.remove();
    this.badges = null;
    const result = this.result;
    if (result?.state !== 'ready' || !result.items.length || !this.viewport) return;
    const byNode = projectVisibleFindings(result, this.nodes);
    if (!byNode.size) return;
    const layer = this.document.createElementNS(SVG_NS, 'g');
    layer.classList.add('architecture-finding-badges');
    for (const [id, findings] of byNode) {
      const position = this.positions.get(String(id));
      if (position && Number.isFinite(position.x) && Number.isFinite(position.y)) {
        layer.append(this.badge(result, position, findings));
      }
    }
    if (!layer.childNodes.length) return;
    this.viewport.append(layer);
    this.badges = layer;
  }

  /** Add one keyboard-focusable result marker per visible architecture component. */
  badge(result, position, findings) {
    const badge = this.document.createElementNS(SVG_NS, 'a');
    const box = position.cardBounds;
    const radius = position.r || 25;
    const x = (box?.right ?? position.x + (position.width || radius * 2) / 2) - 12;
    const y = (box?.top ?? position.y - (position.height || radius * 2) / 2) + 13;
    const href = architectureRunUrl(result.projectId, result.snapshotId, result.runId, findings[0].id);
    badge.setAttribute('href', href);
    badge.setAttributeNS(SVG_LINK_NS, 'xlink:href', href);
    badge.setAttribute('tabindex', '0');
    badge.setAttribute('aria-label', `Архитектурных выводов на компоненте: ${findings.length}. Открыть ${findings[0].ruleId}.`);
    badge.setAttribute('transform', `translate(${x},${y})`);
    const outline = this.document.createElementNS(SVG_NS, 'circle');
    outline.setAttribute('r', '11');
    const label = this.document.createElementNS(SVG_NS, 'text');
    label.setAttribute('text-anchor', 'middle');
    label.setAttribute('dominant-baseline', 'central');
    label.textContent = findings.length > 9 ? '9+' : String(findings.length);
    badge.append(outline, label);
    return badge;
  }
}
