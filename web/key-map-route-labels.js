const ru = {
  toggle: 'Показывать переходы и места вызовов', legacy: 'В этом ответе нет совместимых данных о переходах. Показаны узлы.',
  partial: 'Анализ неполный. Часть связей могла не попасть в снимок.', omitted: 'Пропущено связей',
  coverage: 'Полнота анализа неизвестна.', limit: 'Достигнут предел проверки. Показаны не все основания.',
  none: 'В этом направлении путь в снимке не найден.', same: 'Начало и конец совпадают.',
  static: 'Связи в снимке кода. Порядок исполнения может отличаться.',
  candidate: 'кандидат', extracted: 'извлечено из кода', inferred: 'по косвенным признакам',
  confidence: 'уверенность неизвестна', unknown: 'В снимке нет основания для этого перехода.',
  noLine: 'Анализатор не указал проверяемую строку вызова.', ambiguous: 'Не удалось однозначно определить место вызова.',
  unverified: 'Часть мест вызова не удалось проверить.',
  changed: 'Исходник или снимок изменился. Обновите карту.', unavailable: 'Исходник недоступен.',
  excerptLimit: 'Фрагмент слишком велик или достигнут лимит проверки места вызова.',
  show: 'Показать вызов', check: 'Проверить кандидата', close: 'Свернуть фрагмент',
  loading: 'Проверяем исходник…', verified: 'Строка сверена со снимком.', retry: 'Повторить', declaration: 'Открыть объявление',
  from: 'Откуда', to: 'Куда', symbol: 'Показать узел', file: 'На карте выделены файлы. Перейдите к узлу, чтобы увидеть символ.',
  combined: 'Оба узла находятся в одном файле. На карте показан файл.',
  group: 'На этом уровне символы сгруппированы. Перейдите к узлу для подробностей.',
  offscreen: 'Часть перехода за пределами окна. Перейдите к нужному узлу.',
  hidden: 'Связь свёрнута в этом представлении. Попробуйте приблизить карту.',
  types: {calls: 'вызов', imports: 'импорт', 'python-import': 'импорт', uses: 'использование', reads: 'чтение',
    writes: 'запись', reads_field: 'чтение поля', writes_field: 'запись поля', dispatches_to: 'диспетчеризация',
    inherits: 'наследование', implements: 'реализация интерфейса', references: 'ссылка', documents: 'документация',
    uses_fixture: 'фикстура', formula_reference: 'ссылка из формулы', links: 'связь'},
};
const en = {
  toggle: 'Show steps and call sites', legacy: 'No compatible step data in this response. Showing nodes.',
  partial: 'Analysis is incomplete. Some edges may be missing from this snapshot.', omitted: 'Omitted edges',
  coverage: 'Analysis coverage is unknown.', limit: 'Evidence limit reached. Some details are missing.',
  none: 'No path found in this direction in the snapshot.', same: 'Start and end are the same node.',
  static: 'Static edges in this snapshot. Execution order may differ.',
  candidate: 'candidate', extracted: 'extracted from code', inferred: 'inferred',
  confidence: 'confidence unknown', unknown: 'No evidence for this step in the snapshot.',
  noLine: 'The analyzer supplied no verifiable call site.', ambiguous: 'The call site is ambiguous.',
  unverified: 'Some call sites could not be verified.',
  changed: 'The source or snapshot changed. Refresh the map.', unavailable: 'Source unavailable.',
  excerptLimit: 'The excerpt is too large or the call site verification limit was reached.',
  show: 'Show call', check: 'Check candidate', close: 'Collapse excerpt',
  loading: 'Verifying source…', verified: 'Line checked against this snapshot.', retry: 'Retry', declaration: 'Open declaration',
  from: 'From', to: 'To', symbol: 'Show node', file: 'Files highlighted. Open a node to see the symbol.',
  combined: 'Both nodes belong to one file. The map shows the file.',
  group: 'Symbols are grouped at this level. Open a node for details.',
  offscreen: 'Part of this step is outside the viewport. Open either node to see it.',
  hidden: 'This view omits the edge. Try zooming in.',
  types: {calls: 'call', imports: 'import', 'python-import': 'import', uses: 'use', reads: 'read',
    writes: 'write', reads_field: 'field read', writes_field: 'field write', dispatches_to: 'dispatch',
    inherits: 'inheritance', implements: 'implementation', references: 'reference', documents: 'documentation',
    uses_fixture: 'fixture', formula_reference: 'formula reference', links: 'link'},
};

/**
 * Use the same locale as the journey controls.
 * @param {string} language Document language tag.
 * @returns {object} Text and relation names for the inspector.
 */
export function routeLabels(language = document.documentElement.lang) {
  return language?.startsWith('en') ? en : ru;
}
