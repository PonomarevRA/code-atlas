/** Detached architecture comparison. Both revisions share one set of map positions. */
const modes = {before:'До', changes:'Изменения', after:'После'};
const statuses = {added:'Добавлено', removed:'Удалено', modified:'Изменено',
  unchanged:'Без изменений', unknown:'Не удалось подтвердить'};
const columns = 3, strideX = 230, strideY = 78, cardWidth = 182, cardHeight = 52;
const svgNamespace = 'http://www.w3.org/2000/svg';

/** Lay out the union once so a mode switch never displaces a known component. */
export function reviewArchitectureLayout(nodes) {
  const positions = new Map();
  for (const [index, node] of nodes.entries()) {
    positions.set(node.id, {
      x: 20 + index % columns * strideX,
      y: 18 + Math.floor(index / columns) * strideY,
    });
  }
  return {positions, width: columns * strideX, height: Math.max(90, Math.ceil(nodes.length / columns) * strideY)};
}

/** Distinguish changes in the observed edge from changes in its source proof. */
export function visibleReviewArchitecture(model, mode) {
  if (mode !== 'changes') return {
    nodes: model.nodes.filter(node => node[mode]),
    edges: model.edges.filter(edge => edge[mode]),
  };
  const edges = model.edges.filter(edge => edge.status !== 'unchanged' || edge.evidenceChanged);
  const endpoints = new Set();
  for (const edge of edges) {
    endpoints.add(edge.source);
    endpoints.add(edge.target);
  }
  return {nodes:model.nodes.filter(node => node.status !== 'unchanged' || endpoints.has(node.id)),edges};
}

/** Build one text-only element without interpreting repository data as HTML. */
function element(tag, value, className) {
  const node = document.createElement(tag);
  if (value !== undefined) node.textContent = value;
  if (className) node.className = className;
  return node;
}

/** Place a directional SVG edge on the same coordinate plane as its endpoints. */
function connection(svg, edge, positions) {
  const source = positions.get(edge.source), target = positions.get(edge.target);
  if (!source || !target) return;
  const path = document.createElementNS(svgNamespace,'path');
  const isForward = source.x < target.x;
  const x1 = source.x + (isForward ? cardWidth : 0);
  const x2 = target.x + (isForward ? 0 : cardWidth);
  const y1 = source.y + cardHeight / 2, y2 = target.y + cardHeight / 2;
  const sign = isForward ? 1 : -1;
  path.setAttribute('d', `M ${x1} ${y1} C ${x1 + 28 * sign} ${y1}, ${x2 - 28 * sign} ${y2}, ${x2} ${y2}`);
  path.setAttribute('fill','none');
  path.setAttribute('marker-end','url(#review-architecture-arrow)');
  path.dataset.status = edge.status;
  svg.append(path);
}

/** Draw the map and a keyboard-operable node list using the once-calculated geometry. */
function drawMap(canvas, visible, layout, mode, selectedId, choose) {
  const svg = document.createElementNS(svgNamespace,'svg');
  svg.setAttribute('viewBox', `0 0 ${layout.width} ${layout.height}`);
  svg.setAttribute('aria-hidden','true');
  const defs = document.createElementNS(svgNamespace,'defs');
  const marker = document.createElementNS(svgNamespace,'marker');
  marker.id = 'review-architecture-arrow';
  for (const [name,value] of Object.entries({markerWidth:7,markerHeight:7,refX:6,refY:3,orient:'auto'})) {
    marker.setAttribute(name,String(value));
  }
  const arrow = document.createElementNS(svgNamespace,'path');
  arrow.setAttribute('d','M 0 0 L 7 3 L 0 6 z');
  arrow.setAttribute('fill','currentColor');
  marker.append(arrow);
  defs.append(marker);
  svg.append(defs);
  for (const edge of visible.edges) connection(svg,edge,layout.positions);
  canvas.replaceChildren(svg);
  for (const node of visible.nodes) {
    const fields = node[mode] ?? node.after ?? node.before;
    const button = element('button',fields.label || fields.kind,'review-architecture-node');
    const position = layout.positions.get(node.id);
    button.type = 'button';
    button.title = fields.label || fields.kind;
    button.dataset.nodeId = node.id;
    button.dataset.status = mode === 'changes' ? node.status : 'unchanged';
    button.style.setProperty('--node-x', `${position.x}px`);
    button.style.setProperty('--node-y', `${position.y}px`);
    button.setAttribute('aria-pressed', String(node.id === selectedId));
    button.addEventListener('click', () => choose(node.id));
    canvas.append(button);
  }
}

/** Present each exact snapshot and its static coverage without reading live files. */
function snapshotLine(snapshot, title) {
  if (!snapshot) return element('p',`${title}: ещё не сохранён.`,'muted');
  const coverage = snapshot.coverage;
  let note = 'Архитектурное основание не сохранено.';
  if (coverage) {
    note = coverage.complete ? 'Область проверена.' : 'Покрытие частичное. Пропуск связи может означать неизвестность.';
    if (coverage.truncated) note += ` Показано связей: ${coverage.edges} из ${coverage.totalEdges}.`;
    if (coverage.unverifiedEdges) note += ` Связей с непроверенным источником: ${coverage.unverifiedEdges}.`;
  }
  return element('p',`${title} · снимок ${snapshot.snapshotId}. ${note}`,'muted review-meta');
}

/** Reveal only the excerpt verified against this revision when the review was saved. */
function appendEvidence(list, captured, snapshot, title) {
  if (!captured) return;
  const details = element('details');
  details.append(element('summary',`Открыть свидетельство · ${title} · снимок ${snapshot.snapshotId}`));
  if (!captured.evidence.length) details.append(element('p','Отдельные позиции источников недоступны.','muted'));
  for (const proof of captured.evidence) {
    const position = proof.line ? `${proof.file}:${proof.line}` : proof.file;
    const note = proof.verified ? 'совпадает со снимком' : 'снимок не подтверждает позицию';
    details.append(element('p',`${position} · ${note}`,'review-location'));
    if (proof.sourceHash) details.append(element('p','SHA-256 ' + proof.sourceHash,'muted review-meta'));
    if (proof.verified && proof.excerpt) {
      details.append(element('pre',proof.excerpt.text,'review-architecture-excerpt'));
      if (proof.excerpt.redacted) details.append(element('p','Аргументы вызова скрыты.','muted'));
    } else if (proof.excerptStatus === 'omitted') {
      details.append(element('p','Из этой строки нельзя выделить безопасный фрагмент.','muted'));
    } else if (proof.verified) {
      details.append(element('p','Фрагмент этой строки не сохранён.','muted'));
    }
  }
  list.append(details);
}

/** Render visible changes and source references as an accessible alternative to SVG. */
function drawEvidence(list, edges, model, mode) {
  const labels = new Map();
  for (const node of model.nodes) {
    const fields = node[mode] ?? node.after ?? node.before;
    labels.set(node.id,fields.label || fields.kind);
  }
  list.replaceChildren();
  for (const edge of edges) {
    const item = element('li');
    const title = `${labels.get(edge.source)} → ${labels.get(edge.target)} · ${edge.relation}`;
    item.append(element('strong',title));
    if (mode === 'changes') {
      const note = edge.evidenceChanged ? ' · Основание изменилось' : '';
      item.append(element('p',statuses[edge.status] + note,'muted'));
    }
    if (mode !== 'after') appendEvidence(item,edge.before,model.before,modes.before);
    if (mode !== 'before') appendEvidence(item,edge.after,model.after,modes.after);
    list.append(item);
  }
  if (!edges.length) list.append(element('li','В этом представлении нет связей для показа.','muted'));
}

/** Serialize the captured revisions as a self-contained, script-free HTML document. */
function serializeReviewArchitecture(model) {
  const report = document.implementation.createHTMLDocument('Архитектура до и после');
  report.documentElement.lang = 'ru';
  const charset = element('meta');
  charset.setAttribute('charset','utf-8');
  const viewport = element('meta');
  viewport.name = 'viewport';
  viewport.content = 'width=device-width, initial-scale=1';
  const policy = element('meta');
  policy.httpEquiv = 'Content-Security-Policy';
  policy.content = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'";
  report.head.prepend(charset,viewport,policy);
  const style = element('style',`
    :root { color-scheme: light dark; }
    body { margin: 2rem auto; max-width: 68rem; padding: 0 1rem; font: 1rem/1.5 system-ui; overflow-wrap: anywhere; }
    section { margin-block: 2rem; }
    li + li { margin-block-start: .6rem; }
    nav { display: flex; flex-wrap: wrap; gap: 1rem; }
    summary { cursor: pointer; }
    pre { white-space: pre-wrap; border-inline-start: .2rem solid; padding-inline-start: .75rem; }
    .review-meta { font-size: .875rem; }
  `);
  report.head.append(style);
  report.body.append(element('h1','Архитектура до и после'),
    snapshotLine(model.before,modes.before),snapshotLine(model.after,modes.after));
  const navigation = element('nav');
  navigation.setAttribute('aria-label','Версия архитектуры');
  report.body.append(navigation);
  for (const mode of model.after ? Object.keys(modes) : ['before']) {
    const link = element('a',modes[mode]);
    link.setAttribute('href','#' + mode);
    navigation.append(link);
    const section = element('section');
    section.id = mode;
    section.append(element('h2',modes[mode]));
    const visible = visibleReviewArchitecture(model,mode);
    if (visible.nodes.length) {
      const nodes = element('ul');
      nodes.setAttribute('aria-label','Компоненты');
      for (const node of visible.nodes) {
        const fields = node[mode] ?? node.after ?? node.before;
        const status = mode === 'changes' ? ` · ${statuses[node.status]}` : '';
        nodes.append(element('li',(fields.label || fields.kind) + status));
      }
      section.append(nodes);
    }
    const evidence = element('ul');
    evidence.setAttribute('aria-label','Связи и источники');
    drawEvidence(evidence,visible.edges,model,mode);
    section.append(evidence);
    report.body.append(section);
  }
  return '<!doctype html>\n' + report.documentElement.outerHTML;
}

/** Start an explicit local download without a request or external publication. */
function downloadReviewArchitecture(model) {
  const blob = new Blob([serializeReviewArchitecture(model)],{type:'text/html;charset=utf-8'});
  const address = URL.createObjectURL(blob);
  const link = element('a');
  try {
    link.href = address;
    link.download = 'code-atlas-change-review.html';
    document.body.append(link);
    link.click();
  } finally {
    link.remove();
    setTimeout(() => URL.revokeObjectURL(address),30_000);
  }
}

/** Load and render the detached comparison; links retain the selected revision. */
export async function loadReviewArchitecture(root, reviewId) {
  const status = root.querySelector('[data-architecture-status]');
  const canvas = root.querySelector('[data-architecture-canvas]');
  const evidence = root.querySelector('[data-architecture-evidence]');
  const actions = root.querySelector('[data-architecture-modes]');
  const revisions = root.querySelector('[data-architecture-revisions]');
  root.hidden = false;
  try {
    const response = await fetch(`/api/change-reviews/${encodeURIComponent(reviewId)}/architecture`);
    if (!response.ok) throw new Error('Не удалось прочитать архитектурное сравнение.');
    const model = await response.json();
    if (model.status === 'unavailable') {
      status.textContent = 'Для этого обзора архитектурное сравнение недоступно.';
      return;
    }
    revisions.append(snapshotLine(model.before,modes.before),snapshotLine(model.after,modes.after));
    const layout = reviewArchitectureLayout(model.nodes);
    canvas.style.setProperty('--map-width', `${layout.width}px`);
    canvas.style.setProperty('--map-height', `${layout.height}px`);
    const buttons = [...actions.querySelectorAll('button')];
    let selected = null;
    const requested = new URL(location.href).searchParams.get('architecture');
    let mode = model.after ? (Object.hasOwn(modes,requested) ? requested : 'changes') : 'before';

    /** Preserve the stable viewport while switching facts or filtering their evidence. */
    function render(focusId = null) {
      const visible = visibleReviewArchitecture(model,mode);
      canvas.parentElement.hidden = visible.nodes.length === 0;
      for (const button of buttons) {
        button.disabled = !model.after && button.dataset.mode !== 'before';
        button.setAttribute('aria-pressed', String(button.dataset.mode === mode));
      }
      if (!visible.nodes.some(node => node.id === selected)) selected = null;
      const edges = selected ? visible.edges.filter(edge => edge.source === selected || edge.target === selected) : visible.edges;
      drawMap(canvas,visible,layout,mode,selected,id => {
        selected = selected === id ? null : id;
        render(id);
      });
      drawEvidence(evidence,edges,model,mode);
      status.textContent = mode === 'changes' && !visible.nodes.length
        ? 'Изменений в сохранённой архитектурной области не найдено.' : `Показано связей: ${edges.length}.`;
      if (focusId) [...canvas.querySelectorAll('button')].find(button => button.dataset.nodeId === focusId)?.focus();
    }
    for (const button of buttons) {
      button.addEventListener('click', () => {
        mode = button.dataset.mode;
        selected = null;
        const url = new URL(location.href);
        url.searchParams.set('architecture',mode);
        history.replaceState(history.state,'',url);
        render();
      });
    }
    const download = root.querySelector('[data-architecture-download]');
    download.addEventListener('click',() => downloadReviewArchitecture(model));
    download.hidden = false;
    actions.hidden = false;
    render();
  } catch (error) {
    status.textContent = error.message;
  }
}
