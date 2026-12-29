'use strict';

const MAX_NODES = 32;
const MAX_EDGES = 60;
const flowLabels = new Map([
  ['assign', 'присваивание'], ['read', 'чтение'], ['return', 'возврат'],
  ['argument', 'аргумент'], ['initialize', 'инициализация'], ['member-write', 'запись поля'],
  ['filter', 'фильтр'], ['project', 'проекция'], ['guard-call', 'проверка']
]);

/**
 * Приводит две схемы узлов к общим адресам, сохраняя нулевой номер в трассировке.
 */
function indexNodes(rows, variable) {
  const index = new Map();
  for (const row of rows) {
    const validId = variable ? Number.isSafeInteger(row.id) && row.id >= 0 : typeof row.id === 'string';
    const id = String(row.id);
    const label = variable ? row.name : row.label?.replace(/^\./, '');
    const file = row.file || row.source_file;
    if (!validId || !id || index.has(id) || typeof label !== 'string' || !label ||
        typeof file !== 'string' || !Number.isSafeInteger(row.line) || row.line < 1 ||
        (variable && (!Number.isSafeInteger(row.column) || row.column < 1))) {
      throw new Error('Некорректный узел в ответе Atlas.');
    }
    const node = {id, label, file, line: row.line};
    if (variable) node.column = row.column;
    if (typeof row.kind === 'string') node.kind = row.kind;
    index.set(id, node);
  }
  return index;
}

/**
 * Проверяет связность адресов. Обход в обратном направлении не меняет смысл стрелок.
 */
function graphOf(index, rootId, file, edges, warnings) {
  const root = index.get(rootId);
  if (!root || root.file !== file) throw new Error('Atlas не подтвердил выбранный символ в файле.');
  if (!edges.length) throw new Error('Atlas не нашёл связей для выбранной позиции.');
  const nodes = new Map([[rootId, root]]);
  for (const {from, to} of edges) {
    if (!index.has(from) || !index.has(to)) throw new Error('В графе Atlas отсутствует узел связи.');
    nodes.set(from, index.get(from));
    nodes.set(to, index.get(to));
  }
  return {source: 'Atlas', title: root.label, rootId, nodes: [...nodes.values()], edges, warnings};
}

/**
 * Принимает только компактный ответ с проверенными хешами и местами вызовов.
 * Возвращает null, когда проверен исходный файл, а неопределённость соседей
 * на глубине 2 или 3 допускает отдельную проверку прямых вызовов.
 */
function methodGraph(data, {file, line, depth, expectedSourceHash: hash}) {
  const {sourceProvenance: provenance, dependencyFreshness: freshness, coverage} = data;
  if (data.status === 'ambiguous') throw new Error('На этой строке несколько методов.');
  if (data.version !== 'atlas-position-dependencies/compact-v1' || data.view !== 'compact' ||
      data.depth !== depth || data.position?.file !== file || data.position.line !== line ||
      provenance?.status !== 'match' || provenance.file !== file || provenance.snapshotId !== data.snapshotId ||
      provenance.currentSourceHash !== hash || provenance.capturedSourceHash !== hash) {
    throw new Error('Atlas не подтвердил метод или актуальность исходников.');
  }
  if (depth > 1 && data.status === 'unknown' && ['unknown', 'changed'].includes(freshness?.status)) {
    return null;
  }
  if (data.status !== 'resolved' || freshness?.status !== 'match') {
    throw new Error('Atlas не подтвердил актуальность связей метода.');
  }
  if (data.nodes.length > MAX_NODES || data.edges.length > MAX_EDGES) {
    throw new Error('Граф вызовов превышает запрошенный лимит.');
  }
  const warnings = ['Вызовы определены статически. При выполнении цель может отличаться.'];
  if (data.truncated || freshness.neighborSourceLimitReached || coverage?.scanLimitReached) {
    warnings.push('Atlas ограничил размер графа вызовов.');
  }
  if (coverage?.calls?.status !== 'observed' || coverage?.missingEndpointEdges ||
      coverage?.graphAnalysisStatus === 'partial') {
    warnings.push('Часть вызовов могла остаться без найденной цели.');
  }
  const nodes = indexNodes(data.nodes, false);
  const edges = [];
  const pairs = new Set();
  for (const edge of data.edges) {
    if (edge.relation !== 'calls' || edge.callSiteStatus !== 'lexical-match') {
      throw new Error('Atlas не подтвердил место вызова.');
    }
    // Несколько мест вызова одной функции показываем как одну зависимость.
    const key = JSON.stringify([edge.source, edge.target]);
    if (pairs.has(key)) continue;
    pairs.add(key);
    edges.push({from: edge.source, to: edge.target, label: 'вызов'});
  }
  return graphOf(nodes, data.anchorId, file, edges, warnings);
}

/**
 * У trace-value есть бюджет переходов, но нет глубины. Обходит источники и потребителей
 * раздельно, чтобы в граф не попадали другие получатели общего источника.
 */
function nearbyFlow(rows, rootId, depth, warnings) {
  const incoming = new Map();
  const outgoing = new Map();
  for (const row of rows) {
    if (!Number.isSafeInteger(row.from) || !Number.isSafeInteger(row.to) ||
        typeof row.relation !== 'string' || !row.relation) {
      throw new Error('Некорректное ребро в трассировке Atlas.');
    }
    const edge = {from: String(row.from), to: String(row.to), label: flowLabels.get(row.relation) || row.relation};
    if (!incoming.has(edge.to)) incoming.set(edge.to, []);
    if (!outgoing.has(edge.from)) outgoing.set(edge.from, []);
    incoming.get(edge.to).push(edge);
    outgoing.get(edge.from).push(edge);
  }
  const nodes = new Set([rootId]);
  const edges = new Set();
  const queue = [
    {id: rootId, level: 0, links: incoming, next: 'from', seen: new Set([rootId])},
    {id: rootId, level: 0, links: outgoing, next: 'to', seen: new Set([rootId])}
  ];
  for (const step of queue) {
    if (step.level >= depth) continue;
    for (const edge of step.links.get(step.id) || []) {
      const peer = edge[step.next];
      if (edges.size >= MAX_EDGES || (nodes.size >= MAX_NODES && !nodes.has(peer))) {
        warnings.push('Показана только ближайшая часть графа значений.');
        return [...edges];
      }
      edges.add(edge);
      nodes.add(peer);
      if (!step.seen.has(peer)) {
        step.seen.add(peer);
        queue.push({...step, id: peer, level: step.level + 1});
      }
    }
  }
  return [...edges];
}

/**
 * Проверяет привязку к одной точке UTF-16 и передаёт ограничения статической трассировки.
 */
function valueGraph(trace, point, file, depth) {
  if (!['complete', 'partial', 'budget-exhausted'].includes(trace?.status) ||
      trace.scope !== 'resolved-calls' || trace.roots?.length !== 1 ||
      trace.roots[0].point !== point || !Number.isSafeInteger(trace.roots[0].node)) {
    throw new Error('Atlas не подтвердил позицию значения C#.');
  }
  const rootId = String(trace.roots[0].node);
  const warnings = ['Трассировка учитывает только вызовы с известной целью.'];
  if (trace.status === 'budget-exhausted') warnings.push('Atlas исчерпал лимит переходов.');
  if (trace.status === 'partial' || trace.roots[0].coverage === 'unknown') {
    warnings.push('Поток значения прослежен частично.');
  }
  const nodes = indexNodes(trace.nodes, true);
  const edges = nearbyFlow(trace.edges, rootId, depth, warnings);
  return graphOf(nodes, rootId, file, edges, warnings);
}

module.exports = {methodGraph, valueGraph, MAX_NODES, MAX_EDGES};
