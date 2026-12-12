import {architectureEdgeKey, architectureGuideChoices, architectureGuidePlan} from './architecture-guide.js';

const MAX_ALTERNATIVES = 8;
const exceptionRelations = new Set(['throws', 'catches', 'exception', 'exception-path']);
const messagingRelations = new Set(['publishes', 'consumes']);
const callRelations = new Set(['calls', 'invokes', 'requests']);

/** Describe a captured relationship without guessing timing, exceptions, or transport. */
export function savedScenarioRelation(relation) {
  if (exceptionRelations.has(relation)) return {
    kind:'exception', label:'Связь обработки исключения',
    detail:'Снимок содержит связь обработки исключения. Условие, момент и результат обработки неизвестны.',
  };
  if (messagingRelations.has(relation)) return {
    kind:'async', label:'Асинхронная передача',
    detail:'Связь отражает публикацию или подписку. Доставка, очередность обработки и число обработчиков неизвестны.',
  };
  if (callRelations.has(relation)) return {
    kind:'direct', label:'Прямой вызов',
    detail:'В исходниках найдена прямая связь вызова. Момент вызова и результат неизвестны.',
  };
  return {
    kind:'dependency', label:'Связь компонентов',
    detail:'Карта фиксирует направленную связь в сохранённой области.',
  };
}

/** Keep the list of other evidenced choices bounded and in the same order as the guide. */
function alternatives(plan, traversed, selected = null) {
  const selectedKey = selected && architectureEdgeKey(selected);
  const available = architectureGuideChoices(plan, traversed)
    .filter(edge => architectureEdgeKey(edge) !== selectedKey);
  return {
    edges:available.slice(0, MAX_ALTERNATIVES),
    omitted:Math.max(0, available.length - MAX_ALTERNATIVES),
    hasException:available.some(edge => exceptionRelations.has(edge.relation)),
  };
}

/** Derive chapters only from validated guide steps and canonical, source-backed branch candidates. */
export function savedArchitectureScenario(view, steps) {
  if (!steps.length) return null;
  const plan = architectureGuidePlan(view.graph, steps[0]);
  const byKey = new Map(plan.edges.map(edge => [architectureEdgeKey(edge), edge]));
  plan.startingEdges = view.startKeys.map(key => byKey.get(key)).filter(Boolean);
  const chapters = [];
  const traversed = [];
  let hasExceptionEvidence = false;
  for (const edge of steps) {
    const other = alternatives(plan, traversed, edge);
    const relation = savedScenarioRelation(edge.relation);
    if (relation.kind === 'exception' || other.hasException) {
      hasExceptionEvidence = true;
    }
    chapters.push({edge, relation, other});
    traversed.push(edge);
  }
  const continuations = alternatives(plan, traversed);
  if (continuations.hasException) hasExceptionEvidence = true;
  return {chapters, continuations, hasExceptionEvidence};
}
