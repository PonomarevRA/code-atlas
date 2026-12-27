import {$, el} from './dom.js';
import {requestJson} from './bounded-request.js';
import {action, locationText, showEvidence} from './report-evidence.js';

/** Панель не запрашивает отчёты до открытия и отбрасывает ответы старых снимков. */
export function createReportLayers({api, scope, navigate, view}) {
  const panel = $('report-layers'), picker = $('report-catalog'), content = $('report-content');
  const status = $('report-status'), upload = $('report-upload'), sourceRoot = $('report-source-root');
  let active, generation = 0, pageOffset = 0, filter = null, marker = null;

  /** Подсветка не меняет модель графа и не влияет на группировку. */
  function mark(id) {
    marker?.classList.remove('report-anchor');
    marker = id && view.nodeElements?.get(id)?.group;
    marker?.classList.add('report-anchor');
  }

  /** Одновременно отображается только последний ответ для текущей карты. */
  async function run(task) {
    const current = ++generation;
    const {projectId, snapshotId} = scope();
    const path = '/projects/' + encodeURIComponent(projectId) + '/reports/';
    const valid = () => current === generation && projectId === scope().projectId && snapshotId === scope().snapshotId;
    mark(null);
    status.textContent = 'Загрузка…';
    content.replaceChildren();
    try {
      const read = (action, extra = {}) => api(path + action, {snapshotId, ...extra});
      const result = await task(read, path, snapshotId);
      if (valid()) result();
    } catch (error) {
      if (valid()) status.textContent = error.message;
    }
  }

  /** Переходим к узлу с проверкой, что пользователь всё ещё смотрит тот же отчёт. */
  async function visit(id) {
    const current = generation;
    const selected = await navigate(id);
    if (current !== generation) return;
    if (selected === false) status.textContent = 'Узел недоступен в этом представлении.';
    else mark(id);
  }

  /** Шаги Graphify остаются внешними, даже при совпадении имени с локальным символом. */
  function pick(itemId, includeValue = false) {
    return run(async read => {
      const result = await read('explain', {reportId:picker.value, itemId, includeValue});
      return () => {
        status.textContent = 'Снимок ' + result.snapshotId.slice(0, 8);
        if (result.binding === 'exact') mark(result.anchorId);
        showEvidence(content, result, {pick, visit, back: () => page(pageOffset), trace: () => pick(itemId, true)});
      };
    });
  }

  /** Оставляем в DOM не больше одной страницы и ограниченного пояснения. */
  function page(offset = 0) {
    return run(async read => {
      const result = await read('list', {reportId:picker.value, offset, file:filter, limit:12});
      return () => {
        pageOffset = offset;
        const info = filter ? filter : 'Всего ' + result.count;
        status.textContent = result.items.length ? info + ' · ' + (offset + 1) + '–' + (offset + result.items.length) : 'Записей нет';
        if (result.failedRuns) status.textContent += ' · неуспешных проверок: ' + result.failedRuns;
        for (const item of result.items) {
          const label = [item.ruleId || item.label, item.message].filter(Boolean).join(' · ') || item.id;
          const button = action(label, () => pick(item.id), locationText(item));
          button.dataset.level = item.severity || '';
          content.append(button);
        }
        if (offset) content.append(action('Назад', () => page(Math.max(0, offset - 12))));
        if (result.nextOffset != null) content.append(action('Далее', () => page(result.nextOffset)));
      };
    });
  }

  /** После успешной записи можно снова открыть слой, не загружая файл повторно. */
  function refresh(change) {
    return run(async (read, path, snapshotId) => {
      const updated = await change?.(read, path, snapshotId);
      const {reports} = await read('catalog');
      return () => {
        picker.replaceChildren();
        picker.hidden = $('report-actions').hidden = !reports.length;
        $('report-source').open = !reports.length;
        for (const report of reports) {
          const tool = report.format === 'sarif' ? report.tools.join(', ') || 'SARIF' : 'Graphify';
          picker.add(new Option(tool + ' · ' + report.count + ' · ' + report.reportId.slice(0,6), report.reportId));
        }
        if (updated?.reportId) {
          picker.value = updated.reportId;
          upload.value = '';
        }
        filter = null;
        if (reports.length) page();
        else status.textContent = 'Выберите отчёт до 32 МиБ или узел для анализа истории Git.';
      };
    });
  }

  /** Передаём оригинальный файл без преобразования чисел, ключей и путей в браузере. */
  function importFile() {
    const file = upload.files[0];
    if (!file || file.size > 32 * 1024 * 1024) {
      status.textContent = 'Выберите файл до 32 МиБ.';
      return;
    }
    refresh((read, path, snapshotId) => {
      const params = new URLSearchParams({snapshotId, sourceRoot:sourceRoot.value.trim()});
      return requestJson('/api' + path + 'import?' + params,
        {method:'POST', headers:{'Content-Type':'application/json'}, body:file}, {timeoutMs:90000});
    });
  }

  /** Совместные изменения файлов не создают новых рёбер вызовов. */
  function history() {
    const file = scope().file;
    if (!file) return;
    run(async read => {
      const result = await read('history', {file});
      return () => {
        status.textContent = result.file + ' · Git ' + result.head.slice(0, 8);
        content.append(el('p', 'Проверено коммитов: ' + result.scanned + '. Совместные правки не подтверждают вызов.'));
        for (const row of result.items) {
          const hint = row.shared + ' из ' + result.touches + ' правок · ' + row.examples.map(id => id.slice(0, 8)).join(', ');
          content.append(action(row.file, () => visit(row.nodeId), hint));
        }
        if (!result.items.length) content.append(el('p', 'Повторяющихся совместных правок нет.'));
        if (result.skipped) content.append(el('p', 'Пропущено массовых правок: ' + result.skipped));
        content.append(action('К отчётам', () => refresh()));
      };
    });
  }

  /** Сброс устраняет перенос выбранного файла и поздних результатов между проектами. */
  function sync() {
    const {projectId, snapshotId, file} = scope();
    $('report-for-file').disabled = $('report-history').disabled = !file;
    const key = JSON.stringify([projectId, snapshotId]);
    if (key === active) return;
    active = key;
    generation++;
    mark(null);
    upload.value = sourceRoot.value = status.textContent = '';
    picker.replaceChildren();
    picker.hidden = $('report-actions').hidden = true;
    content.replaceChildren();
    panel.hidden = !projectId || !/^[a-f0-9]{32}$/.test(snapshotId);
    if (!panel.hidden && panel.open) refresh();
  }

  panel.addEventListener('toggle', () => {
    if (panel.open && !panel.hidden) refresh();
    else { generation++; mark(null); }
  });
  $('report-import').onclick = importFile;
  $('report-history').onclick = history;
  $('report-for-file').onclick = () => {filter = scope().file; page();};
  picker.onchange = $('report-all').onclick = () => {filter = null; page();};
  $('report-remove').onclick = () => {
    if (confirm('Убрать выбранный отчёт из снимка?')) refresh(read => read('remove', {reportId:picker.value}));
  };
  return {sync};
}
