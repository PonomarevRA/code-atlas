import {el} from './dom.js';
import {savedGuideEdges} from './architecture-saved-model.js';
import {savedArchitectureScenario, savedScenarioRelation} from './architecture-saved-scenario.js';

const styles = `
:root{color-scheme:light dark;font:100%/1.5 system-ui,sans-serif}
body{margin:0;color:CanvasText;background:Canvas}
main{max-width:70rem;margin:auto;padding:clamp(.65rem,3vw,2rem)}
header{border-bottom:1px solid GrayText;margin-bottom:1rem}
h1{font-size:1.5rem;margin:.2rem 0}h2{font-size:1.15rem}
p,summary,li{overflow-wrap:anywhere}summary{cursor:pointer}
details{border:1px solid GrayText;border-radius:.4rem;margin:.45rem 0;padding:.5rem}
.map{overflow:auto;border:1px solid GrayText;border-radius:.4rem}
svg{display:block;min-width:32rem;width:100%;height:auto;color:CanvasText}
.node rect{stroke:currentColor;fill:Canvas}.node.pinned rect{stroke:#407ca8;stroke-width:3}
.node text{fill:currentColor;font:13px system-ui,sans-serif}
.edge{stroke:currentColor;opacity:.54;stroke-width:2;fill:none}
.edge.active{stroke:#407ca8;stroke-width:4;opacity:1}
.current{padding:.15rem .4rem;border:1px solid GrayText;border-radius:.25rem}
.scenario{margin-block:1rem;padding:clamp(.45rem,1.6vw,1rem)}
.scenario>summary{font-weight:700}
.scenario-chapter{margin-block:.6rem;padding:.45rem}
.scenario-chapter p,.scenario-branches p{margin:.35rem 0}
.scenario-branches ul,.scenario-evidence{padding-inline-start:1.4em;margin-block:.35rem}
:focus-visible{outline:2px solid Highlight;outline-offset:2px}
`;

/** Escape all archive content before interpolating it into a static document. */
function escape(value = '') {
  return String(value).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;')
    .replaceAll('"','&quot;').replaceAll("'",'&#39;');
}

/** Use the exact saved projection; legacy files give a canonical layout only where positions exist. */
function sceneFor({scene, graph}) {
  if (scene) return scene;
  const nodes = graph.nodes.flatMap(node => graph.positions[node.id] ? [{...node,...graph.positions[node.id]}] : []);
  const present = new Set(nodes.map(node => node.id));
  return {nodes, edges:graph.edges.filter(edge => present.has(edge.source) && present.has(edge.target))
    .map(edge => [edge.source, edge.target])};
}

/** Resolve a canonical endpoint to its captured display node when folded into a repository or group. */
function projectedId(id, points, graph) {
  if (points.has(id)) return id;
  const node = graph.nodes.find(node => node.id === id);
  if (!node) return null;
  const block = node.ownerId ? 'architecture-block:' + encodeURIComponent(node.ownerId) + ':' + node.kind : null;
  if (points.has(block)) return block;
  const repository = node.repositoryId ? 'solution:' + node.repositoryId : null;
  return points.has(repository) ? repository : null;
}

/** Draw a self-contained diagram with finite bounds and no addressable external resources. */
function diagramHtml(view, current) {
  const {nodes, edges} = sceneFor(view);
  if (!nodes.length) return '<p>Узлы и связи доступны в списке. Координаты этой схемы не сохранены.</p>';
  const points = new Map(nodes.map(node => [node.id,node]));
  const names = new Map(view.graph.nodes.map(node => [node.id,node.label || node.id]));
  const pinned = new Set(view.graph.pinnedIds);
  const minimumX = Math.min(...nodes.map(node => node.x)) - 105;
  const minimumY = Math.min(...nodes.map(node => node.y)) - 55;
  const width = Math.max(...nodes.map(node => node.x)) + 105 - minimumX;
  const height = Math.max(...nodes.map(node => node.y)) + 55 - minimumY;
  const currentSource = current && projectedId(current.source, points, view.graph);
  const currentTarget = current && projectedId(current.target, points, view.graph);
  const lines = [];
  for (const [source, target] of edges) {
    const from = points.get(source), to = points.get(target);
    const vx = to.x - from.x, vy = to.y - from.y;
    if (!(vx || vy)) continue;
    const trim = Math.min(.45, 1 / Math.max(Math.abs(vx) / 85, Math.abs(vy) / 24));
    const active = source === currentSource && target === currentTarget;
    lines.push('<path class="edge' + (active ? ' active' : '') + '" marker-end="url(#arrow)" d="M'
      + (from.x + vx * trim) + ' ' + (from.y + vy * trim) + 'L'
      + (to.x - vx * trim) + ' ' + (to.y - vy * trim) + '"/>');
  }
  const cards = nodes.map(node => {
    const label = node.label || names.get(node.id) || 'Узел схемы';
    return `<g class="node${pinned.has(node.id) ? ' pinned' : ''}" transform="translate(${node.x} ${node.y})"><title>${escape(label)}</title><rect x="-85" y="-24" width="170" height="48" rx="7"/><text text-anchor="middle" y="5">${escape(label.length > 23 ? label.slice(0, 22) + '…' : label)}</text></g>`;
  });
  return `<div class="map"><svg xmlns="http://www.w3.org/2000/svg" viewBox="${minimumX} ${minimumY} ${width} ${height}" role="img" aria-label="Сохранённая архитектурная схема"><defs><marker id="arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto" markerUnits="userSpaceOnUse"><path d="M0 0L8 4L0 8Z" fill="currentColor"/></marker></defs>${lines.join('')}${cards.join('')}</svg></div>`;
}

/** Present only source-backed alternatives at the branch; never graft them onto the route. */
function scenarioAlternatives({edges, omitted}, edgeLabel, heading) {
  if (!edges.length) return '';
  const rows = [];
  for (const edge of edges) {
    const reference = edge.evidence.find(item => item.file && item.line);
    const kind = savedScenarioRelation(edge.relation).label;
    const location = reference ? ` · ${escape(reference.file)}:${escape(reference.line)}` : '';
    rows.push(`<li>${escape(kind)} · ${escape(edgeLabel(edge))}${location}</li>`);
  }
  const more = omitted ? `<p>Скрыто вариантов: ${omitted}.</p>` : '';
  return `<div class="scenario-branches"><p><strong>${heading}</strong></p><ul>${rows.join('')}</ul>${more}</div>`;
}

/** Render a self-contained scenario with evidence and alternatives at the original chosen anchors. */
function scenarioHtml(view, steps, edgeLabel) {
  const scenario = savedArchitectureScenario(view, steps);
  if (!scenario) return '';
  const chapters = scenario.chapters.map(({edge, relation, other}, index) => {
    const selected = index === steps.length - 1;
    const references = edge.evidence.filter(item => item.file && item.line)
      .map(item => `<li>${escape(item.file)}:${escape(item.line)} · ${escape(item.confidence || 'статическое свидетельство')}</li>`);
    const marker = selected ? ' <span class="current">Текущий шаг</span>' : '';
    return `<details class="scenario-chapter"${selected ? ' open' : ''}><summary>Шаг ${index + 1}. ${escape(edgeLabel(edge))}${marker}</summary>
<p><strong>${relation.label}</strong>. ${relation.detail}</p><ul class="scenario-evidence" aria-label="Свидетельства из снимка">${references.join('')}</ul>
${scenarioAlternatives(other, edgeLabel, 'Другие связи в этой точке')}</details>`;
  });
  const exceptionNote = scenario.hasExceptionEvidence
    ? 'Сценарий содержит статические свидетельства об обработке исключений. Момент их возникновения неизвестен.'
    : 'В сохранённой области нет подтверждённой ветви обработки исключения для этого маршрута. Возможность исключения неизвестна.';
  return `<section aria-label="Пошаговый разбор связей"><details open class="scenario"><summary>Сохранённый сценарий</summary>
<p>Главы отражают порядок выбора связей в Atlas. Порядок выполнения неизвестен. Варианты и свидетельства относятся к снимку, указанному в архиве.</p>
<p>${exceptionNote}</p>${chapters.join('')}
${scenarioAlternatives(scenario.continuations, edgeLabel, 'Возможное продолжение после последнего шага')}
</details></section>`;
}

/** Build a bounded offline HTML reader without scripts, embedded source, or network dependencies. */
export function architectureSavedHtml(view) {
  const {graph, route, startKeys} = view;
  const names = new Map(graph.nodes.map(node => [node.id,node.label || node.id]));
  const title = graph.repositories.find(repository => repository.id === graph.projectId)?.name || 'Архитектура Atlas';
  const steps = savedGuideEdges(graph, route, startKeys);
  const edgeLabel = edge => `${names.get(edge.source)} → ${names.get(edge.target)} · ${edge.relation}`;
  const limitations = graph.coverage.limited || graph.coverage.complete === false || graph.exploration.limited
    ? 'Покрытие частичное. Отсутствие связи не подтверждено.' : 'Сохранена выбранная область схемы.';
  const csp = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'";
  return `<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="${csp}"><title>${escape(title)}</title><style>${styles}</style></head>
<body><main><header><h1>${escape(title)}</h1><p>Снимок ${escape(graph.snapshotId)} · ${graph.nodes.length} узлов · ${graph.edges.length} связей</p><p>${limitations} Геометрия отражает сохранённый вид и может объединять связи. Направленные связи и свидетельства перечислены отдельно. Ссылки на файлы приведены для справки.</p></header>
${scenarioHtml(view, steps, edgeLabel)}
${diagramHtml(view, steps.at(-1))}
<details><summary>Узлы схемы</summary><ul>${graph.nodes.map(node => '<li>' + escape(node.label || node.id) + ' · ' + escape(node.kind || 'узел') + '</li>').join('')}</ul></details>
<details><summary>Направленные связи</summary><ul>${graph.edges.map(edge => '<li>' + escape(edgeLabel(edge)) + '</li>').join('')}</ul></details>
</main></body></html>\n`;
}

/** Provide local source buttons only for references independently matched to the active graph. */
export function appendSavedSourceControls(host, view, openSource) {
  const current = savedGuideEdges(view.graph, view.route, view.startKeys).at(-1);
  host.replaceChildren();
  if (!current) return;
  host.append(el('p', 'Исходники текущего шага доступны при совпадении активного снимка и свидетельства.'));
  for (const item of current.evidence.filter(item => item.file && item.line).slice(0, 4)) {
    const target = openSource(current, item, view.graph);
    const caption = item.file + ':' + item.line;
    if (!target) {
      host.append(el('p', caption + ' · исходник недоступен в активном снимке'));
      continue;
    }
    const button = el('button', 'Открыть ' + caption);
    button.type = 'button';
    button.addEventListener('click', target);
    host.append(button);
  }
}
