const ru = {
  heading: 'Связи узла', direction: 'Направление подсветки', incoming: 'Входящие', outgoing: 'Исходящие',
  depth: 'Глубина обхода', all: 'Все уровни', rootOnly: '0 · Только узел', clear: 'Снять подсветку',
  counting: 'Считаем связи…', off: 'Подсветка выключена', path: 'Кратчайший путь',
  choose: 'Выберите конечный узел на карте или в прямых связях. Поиск охватывает до 119 переходов.',
  cancel: 'Отменить выбор', exit: 'Закрыть путь', searching: 'Ищем кратчайший путь…', steps: 'Переходов',
  'no-path': 'В этом направлении пути нет.',
  'depth-exhausted': 'Путь не найден в пределах выбранной глубины. Увеличьте глубину обхода.',
  depthLimit: 'За 119 переходов цель не достигнута. Выберите промежуточный узел.',
  'budget-exhausted': 'Поиск достиг лимита проверяемых связей. Выберите более близкие узлы.',
  stale: 'Карта обновилась. Откройте актуальный снимок.',
  neighborhood: 'Подсвеченные узлы', visited: 'Мои переходы', saveView: 'Сохранить представление',
  contents: 'Что сохранить', title: 'Название представления', save: 'Сохранить', saving: 'Сохраняем…',
  tooLarge: 'В представлении помещается до 120 узлов. Уменьшите глубину обхода.',
  tooLong: 'В цепочке больше 120 узлов. Выберите новое начало на карте.',
  open: 'Открыть представление', order: 'Порядок узлов', limit: 'До 119 переходов',
};

const en = {
  heading: 'Node dependencies', direction: 'Highlight direction', incoming: 'Incoming', outgoing: 'Outgoing',
  depth: 'Traversal depth', all: 'All levels', rootOnly: '0 · Node only', clear: 'Clear highlight',
  counting: 'Counting connections…', off: 'Highlight off', path: 'Shortest path',
  choose: 'Choose an end node on the map or in the direct connections. The search covers up to 119 steps.',
  cancel: 'Cancel selection', exit: 'Close path', searching: 'Finding the shortest path…', steps: 'Steps',
  'no-path': 'There is no path in this direction.',
  'depth-exhausted': 'No path found at this depth. Increase the traversal depth.',
  depthLimit: 'The target was not reached within 119 steps. Try an intermediate node.',
  'budget-exhausted': 'The search reached the edge scan limit. Choose closer nodes.',
  stale: 'The map has changed. Open the current snapshot.',
  neighborhood: 'Highlighted nodes', visited: 'My steps', saveView: 'Save view',
  contents: 'What to save', title: 'View title', save: 'Save', saving: 'Saving…',
  tooLarge: 'A view can contain up to 120 nodes. Reduce the traversal depth.',
  tooLong: 'Your chain exceeds 120 nodes. Choose a new starting node on the map.',
  open: 'Open view', order: 'Node order', limit: 'Up to 119 steps',
};

/**
 * Use the document locale for both the live inspector and reopened views.
 * @param {string} language Atlas page language, with Russian as the default.
 * @returns {object} Labels for one rendering of the controls.
 */
export function journeyLabels(language = document.documentElement.lang) {
  return language?.startsWith('en') ? en : ru;
}
