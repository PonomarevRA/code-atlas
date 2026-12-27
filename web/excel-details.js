import { el } from './dom.js';
import { requestJson } from './bounded-request.js';

/** A paged map carries addresses only. Bind the detailed read to the selected revision. */
async function readCell(panel, node, {projectId, snapshotId}) {
  try {
    const result = await requestJson('/api/projects/' + encodeURIComponent(projectId) + '/graph-node', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({snapshotId, nodeId: node.id}),
    }, {activity: false});
    if (!panel.isConnected) return;
    if (result.node?.id !== node.id || !result.node.excel) throw new Error('Нет данных ячейки');
    panel.replaceWith(excelDetails(result.node));
  } catch {
    panel.textContent = 'Не удалось прочитать ячейку из снимка. Обновите карту.';
  }
}

/** Show captured Excel text without evaluating it or requesting the workbook as source code. */
export function excelDetails(node, scope) {
  const cell = node.excel;
  const panel = el('section', undefined, 'excel-details');
  if (!cell) {
    panel.textContent = 'Читаем данные Excel…';
    void readCell(panel, node, scope);
    return panel;
  }
  const heading = cell.address ? 'Ячейка Excel' : cell.sheet ? 'Лист Excel' : 'Книга Excel';
  panel.append(el('h3', node.kind === 'excel_range' ? 'Диапазон Excel' : heading));
  if (cell.formula) {
    panel.append(el('code', cell.formula), el('p', 'Формула из снимка, без вычисления.', 'small muted'));
  } else if (cell.formulaStatus) {
    panel.append(el('p', 'Текст формулы недоступен.'));
  } else if (cell.present === false) {
    panel.append(el('p', 'На этот адрес есть ссылка, сама ячейка в книге отсутствует.'));
  }
  if (cell.issues?.length) panel.append(el('p', 'Часть ссылок формулы не удалось определить.', 'small'));
  return panel;
}
