import {el} from './dom.js';

const bindingNames = {exact:'Хеш файла подтверждён', candidate:'Кандидат · версия не подтверждена',
  ambiguous:'Несколько возможных целей', stale:'Код изменился', unmapped:'Нет точной позиции'};

/** Внешние подписи остаются текстом. */
export function action(label, run, hint) {
  const button = el('button', label, hint ? 'report-row' : '');
  button.type = 'button';
  if (hint) button.append(el('small', hint));
  button.addEventListener('click', run);
  return button;
}

/** Позиции могут отсутствовать в отчёте, особенно у внешних узлов Graphify. */
export function locationText(item) {
  if (!item.file) return 'Файл не определён';
  return [item.file, item.line, item.column].filter(Boolean).join(':');
}

/** Сохраняет порядок потоков анализатора, не включая связанные места в его путь. */
function analyzerPaths(root, item) {
  for (const flow of item.codeFlows || []) {
    for (const thread of flow.threadFlows || []) {
      const list = el('ol');
      for (const step of thread.locations || []) {
        list.append(el('li', [locationText(step), step.message].filter(Boolean).join(' · ')));
      }
      root.append(el('h4', 'Путь анализатора'), list);
    }
  }
  if (item.relatedLocations?.length) {
    root.append(el('h4', 'Связанные места'));
    for (const loc of item.relatedLocations) root.append(el('p', locationText(loc)));
  }
}

/** Выводит исходный результат, его происхождение и отдельное объяснение по снимку. */
export function showEvidence(root, detail, {back, pick, visit, trace}) {
  const item = detail.item;
  root.replaceChildren(action('← К списку', back));
  root.append(el('h4', item.ruleId || item.label || item.id),
    el('p', [item.tool || 'Graphify', detail.producer?.version, item.severity || item.confidence].filter(Boolean).join(' · ')),
    el('p', locationText(item), 'small'), el('p', bindingNames[detail.binding]));
  if (item.message) root.append(el('p', item.message));
  if (detail.producer?.successful === false) root.append(el('p', 'Проверка завершилась с ошибкой.'));
  if (item.suppressions?.length) root.append(el('p', 'Отмечено подавление в отчёте'));
  if (detail.anchorId) root.append(action('Выбрать на карте', () => visit(detail.anchorId)));
  analyzerPaths(root, item);
  if (detail.links?.length) {
    root.append(el('h4','Связи Graphify'));
    for (const link of detail.links) {
      const outgoing = link.source === item.id;
      const peer = outgoing ? link.target : link.source;
      root.append(action((outgoing ? '→ ' : '← ') + peer, () => pick(peer),
        [link.relation,link.confidence].filter(Boolean).join(' · ')));
    }
  }
  if (detail.binding === 'exact' && item.file?.toLowerCase().endsWith('.cs') && item.column) {
    if (!detail.valueTrace) root.append(action('Проследить значение C#', trace));
    else {
      const result = detail.valueTrace;
      root.append(el('h4','Путь значения C#'), el('p', result.status || 'Результат трассировки'));
      for (const node of result.nodes || []) {
        root.append(el('p', [node.name || node.label, locationText(node)].filter(Boolean).join(' · ')));
      }
    }
  }
  root.append(el('h4', 'Переходы Atlas'));
  if (!detail.steps.length) root.append(el('p','Путь не найден. Это не исключает зависимостей.'));
  for (const step of detail.steps) {
    const direction = step.direction === 'incoming' ? 'Вход' : 'Выход';
    const target = step.label || step.nodeId;
    const parent = step.parentLabel || step.parentId;
    const route = step.direction === 'incoming' ? target + ' → ' + parent : parent + ' → ' + target;
    const label = direction + ' ' + step.depth + ' · ' + route;
    const hints = [locationText(step), step.relation, step.callSite, step.confidence];
    if (step.testCandidate) hints.push('возможный тест');
    root.append(action(label, () => visit(step.nodeId), hints.filter(Boolean).join(' · ')));
  }
  if (detail.truncated || detail.graphStatus === 'partial') root.append(el('p', 'Данные неполные', 'small'));
}
