import { el } from './dom.js';

const STEP_LIMIT = 32;
const CHOICE_LIMIT = 12;

/** Identify a directed fact without using display labels or inferred runtime bindings. */
export function architectureEdgeKey(edge) {
  return JSON.stringify([edge.source, edge.target, edge.relation, edge.factId || edge.id || '']);
}

/** Aggregate edges retain canonical identities, including unkeyed federation relations. */
export function architectureFactIds(edge) {
  if (edge.factIds?.length) return edge.factIds;
  const id = edge.factId || edge.id;
  return [id || 'architecture-relation:' + architectureEdgeKey(edge)];
}

/** Use only evidence with an actual source position, preserving alternative matches. */
function sourceLocations(edge) {
  return (edge.evidence || []).filter(item => item.file && Number.isInteger(item.line) && item.line > 0);
}

/** Match only canonical identities, including each original member of a projected edge. */
export function matchingArchitectureEdges(edge, candidates) {
  if (edge.derived) return [];
  const expected = new Set(architectureFactIds(edge));
  return candidates.filter(item => {
    if (item.derived || item.relation !== edge.relation) return false;
    return architectureFactIds(item).some(id => expected.has(id));
  });
}

/** Build a guide only from source-backed canonical edges in the captured, filtered map. */
export function architectureGuidePlan(graph, selectedEdge) {
  const nodes = new Map(graph.nodes.map(node => [node.id, node]));
  const edges = graph.edges.filter(edge => !edge.derived && nodes.has(edge.source) &&
    nodes.has(edge.target) && sourceLocations(edge).length);
  const startingEdges = matchingArchitectureEdges(selectedEdge, edges);
  const repositories = new Map((graph.repositories || []).map(repository => [
    repository.id || repository.projectId, repository,
  ]));
  return { nodes, edges, repositories, startingEdges, snapshotId: graph.snapshotId };
}

/** Follow only the exact directed endpoint of the last step and stop repeated facts. */
export function architectureGuideChoices(plan, steps) {
  if (!steps.length) return plan.startingEdges;
  if (steps.length >= STEP_LIMIT) return [];
  const visited = new Set(steps.map(architectureEdgeKey));
  const endpoint = steps.at(-1).target;
  return plan.edges.filter(edge => edge.source === endpoint && !visited.has(architectureEdgeKey(edge)));
}

/** Render a bounded, keyboard-accessible walk through the user's choice of evidence. */
export function mountArchitectureGuide(plan, {
  revealEdge, openSource, canOpenSource, initialSteps = null, onChange = () => {},
}) {
  const root = el('section', undefined, 'architecture-guide');
  root.setAttribute('aria-label', 'Пошаговый разбор связей');
  const heading = el('h3', 'Пошаговый разбор связей');
  const content = el('div', undefined, 'architecture-guide-content');
  const announcement = el('p', undefined, 'small muted');
  announcement.setAttribute('role', 'status');
  root.append(heading, el('p', 'Связи из исходников. Порядок исполнения определяется во время работы системы.', 'small muted'), announcement, content);
  const steps = initialSteps ? [...initialSteps] : plan.startingEdges.length === 1 ? [plan.startingEdges[0]] : [];

  /** Compose one connection label from the canonical endpoints. */
  function label(edge) {
    return `${plan.nodes.get(edge.source).label} → ${plan.nodes.get(edge.target).label} · ${edge.relation}`;
  }

  /** Render one step and its source references before listing any outgoing alternatives. */
  function render(focus = false) {
    const edge = steps.at(-1);
    onChange([...steps]);
    content.replaceChildren();
    announcement.textContent = edge ? `Шаг ${steps.length} · снимок карты ${plan.snapshotId}` : 'Выберите первое свидетельство.';
    if (edge) {
      const current = el('h4', label(edge), 'architecture-guide-current');
      current.tabIndex = -1;
      const locations = el('ul', undefined, 'architecture-guide-sources');
      for (const evidence of sourceLocations(edge).slice(0, 4)) {
        const row = el('li');
        const caption = `${evidence.file}:${evidence.line}`;
        const repository = plan.repositories.get(evidence.repositoryId);
        const snapshotId = repository?.snapshotId;
        if (snapshotId && canOpenSource(evidence, snapshotId)) {
          const link = el('button', `Открыть ${caption}`);
          link.type = 'button';
          link.addEventListener('click', () => openSource(evidence, snapshotId, {edge, relation:label(edge), trigger:link}));
          row.append(link);
        } else {
          row.append(el('span', caption));
        }
        if (repository) row.append(el('small', [repository.name || repository.id, snapshotId].filter(Boolean).join(' · '), 'muted'));
        locations.append(row);
      }
      content.append(current, locations);
      if (focus) current.focus?.({preventScroll: true});
      const previous = el('button', 'Предыдущий шаг');
      previous.type = 'button';
      previous.disabled = steps.length === 1 && plan.startingEdges.length === 1;
      previous.addEventListener('click', () => { steps.pop(); render(true); });
      content.append(previous);
    }
    const visible = revealEdge(edge);
    if (edge && !visible) content.append(el('p', 'Текущий шаг доступен в карточке связи.', 'small muted'));
    const choices = architectureGuideChoices(plan, steps);
    if (!choices.length) {
      content.append(el('p', steps.length >= STEP_LIMIT ? 'Достигнут предел разбора.' :
        'Для следующих связей этого узла в текущей области нет исходных свидетельств.', 'small muted'));
      return;
    }
    const list = el('ul', undefined, 'architecture-guide-choices');
    for (const choice of choices.slice(0, CHOICE_LIMIT)) {
      const row = el('li');
      const [source] = sourceLocations(choice);
      const action = el('button', `${label(choice)} · ${source.file}:${source.line}`);
      action.type = 'button';
      action.addEventListener('click', () => { steps.push(choice); render(true); });
      row.append(action);
      list.append(row);
    }
    content.append(list);
    if (choices.length > CHOICE_LIMIT) content.append(el('p', `Показано ${CHOICE_LIMIT} из ${choices.length} связей.`, 'small muted'));
    if (focus && !edge) list.querySelector('button')?.focus?.({preventScroll: true});
  }

  render();
  return root;
}
