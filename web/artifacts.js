import { $, el } from './dom.js';
import { artifactClient, artifactScope, uploadPayload, watchArtifactJob } from './artifact-api.js';

const views = new Map(Object.entries({
  evidence: 'Подробные метаданные', il: 'IL', csharp: 'C# из сборки', listing: 'Листинг', pseudocode: 'Псевдокод',
  bytecode: 'Байткод JVM', pcode: 'P-code', blocks: 'Блоки', normalized: 'Нормализованный листинг', profile: 'Профиль',
}));
const params = new URLSearchParams(location.search);
const snapshotId = params.get('snapshotId'), nodeId = params.get('nodeId');
let scope, request, jobs, activeJob, pending;
let page = {}, versions = [], links = [], searchPage;
const json = value => JSON.stringify(value, null, 2);
const viewLabel = key => views.get(key) || key;
const currentVersion = () => versions.find(item => item.revision === page.revision);
const address = () => ({ revision: page.revision, symbolId: page.symbolId, representation: page.representation });

/** Repeated compilations and overloads need a discriminator even when their names are identical. */
function symbolLabel(item) {
  const { tier, ordinal, token, signature, descriptor } = item.metadata || {};
  const identity = ordinal ? '#' + ordinal : token || item.id.slice(-12);
  return [item.name, signature || descriptor, tier, identity].filter(Boolean).join(' · ');
}

/** Label revisions independently of the filename, which can be identical for two builds. */
function versionLabel(item) {
  return [item.fileName, item.runId || item.metadata?.runId, item.architecture, item.revision.slice(0, 10)].filter(Boolean).join(' · ');
}

/** Store only addresses and offsets. Navigation always reads text again in the pinned scope. */
function navigate(next, focus) {
  const saved = { ...page, top: window.scrollY, codeTop: $('code').scrollTop, codeLeft: $('code').scrollLeft,
    listTop: $('results').scrollTop, focus: document.activeElement?.id };
  history.replaceState(saved, '');
  history.pushState(next, '');
  openPage(next, focus);
}

/** Page boundaries are reversible using Back, without accumulating text or symbol pages. */
function selectSymbol(item, revision = page.revision) {
  const next = { revision, symbolId: item.id, base: page.base };
  if (revision === page.revision) Object.assign(next, { query: page.query, cursor: page.cursor });
  navigate(next, 'title');
}

/** A missing or ambiguous match is distinct from an absent method body. */
function bindingReason(reason) {
  const reasons = new Map([
    ['pdb-sequence-point', 'Совпали PDB, контрольная сумма исходника и строка метода.'],
    ['file-byte-hashes-differ', 'Файл изменился после построения карты. Обновите карту.'],
    ['captured-hash-missing', 'Снимок не содержит контрольную сумму исходника.'],
    ['captured-hash-conflict', 'Контрольные суммы исходника в снимке расходятся.'],
    ['missing-source-range', 'В снимке нет диапазона строк метода.'],
    ['source-unavailable', 'Исходный файл недоступен.'],
    ['overlapping-declarations', 'Диапазон пересекается с другими объявлениями.'],
    ['no-unique-matching-point', 'Не найдено однозначного соответствия в PDB.'],
  ]);
  return reasons.get(reason) || reason || 'Для этого снимка совпадений пока нет.';
}

/** Keep candidate bindings explicit. A user choice does not promote a candidate to a proven match. */
async function loadLinks(signal) {
  if (scope.catalogId || !snapshotId || !nodeId) return;
  $('links').hidden = false;
  $('matches').replaceChildren();
  links = [];
  try {
    const response = await request('node', { snapshotId, nodeId }, signal);
    if (signal.aborted) return;
    links = response.links;
    if (!links.length) $('matches').textContent = bindingReason(response.reason) + ' Можно выбрать символ вручную.';
    for (const link of links) {
      const file = versions.find(item => item.revision === link.revision);
      const source = link.file ? [link.file, link.line].filter(Boolean).join(':') : '';
      const label = [file?.fileName, link.name, bindingReason(link.reason), source].filter(Boolean).join(' · ');
      const button = el('button', label);
      button.disabled = !file || !link.symbolId;
      button.onclick = () => selectSymbol({ id: link.symbolId }, link.revision);
      $('matches').append(button);
    }
  } catch (error) {
    if (!signal.aborted) $('matches').textContent = 'Связи недоступны. ' + error.message;
  }
}

/** Show only the current revision and query. Selection changes reuse the last bounded index page. */
async function listSymbols(signal) {
  const { revision, query, cursor } = page;
  const key = JSON.stringify([revision, query, cursor]);
  if (key !== searchPage?.key) {
    $('results').replaceChildren();
    $('more').hidden = true;
    const result = await request('search', { revision, query, cursor }, signal);
    if (signal.aborted) return;
    searchPage = { key, ...result };
    for (const item of result.symbols) {
      const button = el('button', symbolLabel(item));
      button.dataset.symbol = item.id;
      button.onclick = () => selectSymbol(item);
      $('results').append(button);
    }
    $('results').scrollTop = 0;
    $('more').hidden = !result.nextCursor;
    if (!result.symbols.length) $('results').textContent = 'Нет подходящих символов.';
  }
  for (const button of $('results').querySelectorAll('button')) {
    if (button.dataset.symbol === page.symbolId) button.setAttribute('aria-current', 'true');
    else button.removeAttribute('aria-current');
  }
}

/** Show recoverability and provenance before any explicit generation request. */
function showSymbol(symbol) {
  $('title').textContent = symbolLabel(symbol);
  $('reader').hidden = false;
  const match = links.find(item => item.revision === page.revision && item.symbolId === symbol.id);
  $('provenance').textContent = match ? bindingReason(match.reason) : 'Выбрано вручную';
  const info = symbol.metadata || {};
  const evidence = $('evidence');
  evidence.textContent = '';
  if (symbol.kind === 'profile') {
    evidence.textContent = [info.event, info.unit, 'Окно ' + (info.window || []).join('–'),
      'Сумма весов ' + info.totalWeight, 'Без привязки ' + info.unmapped,
      'Неоднозначно ' + info.ambiguous].join(' · ');
  } else if (symbol.kind === 'compilation') {
    evidence.textContent = [info.architecture, info.tier, info.codeBytes == null ? 'Размер неизвестен' : info.codeBytes + ' байт',
      'Листинг компиляции не подтверждает исполнение кода.'].join(' · ');
  }
  $('symbol').textContent = json({ id: symbol.id, kind: symbol.kind, ...symbol.metadata });
  $('view').replaceChildren();
  for (const key of symbol.representations) $('view').add(new Option(viewLabel(key), key));
  if (!page.representation) page.representation = symbol.representations[0];
  const available = symbol.representations.includes(page.representation);
  $('view').value = page.representation || '';
  $('representation').hidden = !symbol.representations.length;
  $('prepare').hidden = !symbol.preparable;
  $('pin').hidden = !available;
  $('compare').hidden = !available || !page.base;
  $('compare').disabled = JSON.stringify(address()) === JSON.stringify(page.base);
  const notes = [];
  if (['csharp', 'pseudocode'].includes(page.representation)) notes.push('Код восстановлен и может отличаться от оригинала.');
  if (info.diagnostics?.length) notes.push(info.diagnostics.join(' · '));
  if (!available) {
    notes.push(symbol.preparable ? 'Чтобы получить код, нажмите «Подготовить код».'
      : 'Тело символа недоступно. Проверьте сведения и диагностику.');
  }
  $('notice').textContent = notes.join(' ');
  return available;
}

/** Never execute, interpolate or turn output into navigable links, including diff and metadata. */
async function loadReading(signal) {
  let selected = searchPage.symbols.find(item => item.id === page.symbolId);
  if (!selected) {
    const response = await request('search', { revision: page.revision, symbolId: page.symbolId }, signal);
    if (signal.aborted) return;
    selected = response.symbols.find(item => item.id === page.symbolId);
  }
  if (!selected) throw Error('Символ отсутствует в этой версии.');
  if (!showSymbol(selected)) return;
  const range = await request('read', { ...address(), cursor: page.range }, signal);
  if (signal.aborted) return;
  $('code').textContent = range.text;
  $('next').hidden = !range.nextCursor;
  $('next').onclick = () => navigate({ ...page, range: range.nextCursor, compare: false }, 'code');
  if (page.compare && page.base) {
    const diff = await request('compare', { left: page.base, right: address() }, signal);
    if (signal.aborted) return;
    $('comparison').hidden = false;
    $('environment').textContent = json(diff.environment);
    $('warning').textContent = diff.truncated ? 'Показана только часть различий.' : '';
    $('diff').textContent = diff.text || (diff.truncated ? 'В показанной части нет различий.' : 'Различий в коде нет.');
  }
}

/** Keep the first choice while browsing a different file or compilation. */
function showBase() {
  $('selection').hidden = !page.base;
  if (!page.base) return;
  const file = versions.find(item => item.revision === page.base.revision);
  $('baseline').textContent = 'Первый вариант · ' +
    [file?.fileName, page.base.revision.slice(0, 10), page.base.symbolId, viewLabel(page.base.representation)].join(' · ');
}

/** A deleted revision must not silently open the same symbol in a different build. */
async function loadCatalog(signal) {
  const response = await request('list', {}, signal);
  if (signal.aborted) return;
  versions = response.artifacts;
  searchPage = null;
  $('revision').replaceChildren();
  for (const item of versions) $('revision').add(new Option(versionLabel(item), item.revision));
  if (!versions.length) $('importer').open = true;
  await loadLinks(signal);
}

/** Abort superseded reads. Job polling stays independent so switching a symbol cannot cancel an import. */
async function openPage(next, focus, refresh = false) {
  pending?.abort();
  pending = new AbortController();
  const { signal } = pending;
  page = { ...next };
  $('error').textContent = '';
  $('status').textContent = 'Загрузка…';
  $('reader').hidden = $('next').hidden = $('comparison').hidden = true;
  $('code').textContent = $('diff').textContent = $('environment').textContent = '';
  $('title').textContent = 'Выберите символ в каталоге';
  try {
    if (refresh) await loadCatalog(signal);
    if (signal.aborted) return;
    $('workspace').hidden = !versions.length;
    if (!versions.length) {
      $('status').textContent = 'Каталог пуст. Добавьте первый файл.';
      return;
    }
    if (!page.revision) page.revision = versions[0].revision;
    const file = currentVersion();
    $('revision').value = page.revision;
    $('query').value = page.query || '';
    $('facts').textContent = file ? file.format + ' · Символов ' + file.symbolCount : 'Версия больше недоступна.';
    $('metadata').textContent = file ? json(file) : '';
    $('remove').disabled = !!activeJob || !file;
    if (page.base && !versions.some(item => item.revision === page.base.revision)) {
      delete page.base;
      $('error').textContent = 'Первый вариант больше недоступен. Выберите другую версию для сравнения.';
    }
    showBase();
    if (!file) {
      $('results').replaceChildren();
      $('more').hidden = true;
      searchPage = null;
      throw Error('Выберите другую версию файла.');
    }
    await listSymbols(signal);
    if (signal.aborted) return;
    if (page.symbolId) await loadReading(signal);
    if (signal.aborted) return;
    history.replaceState(page, '');
    $('status').textContent = '';
    if (focus) $(focus)?.focus();
    else {
      $('code').scrollTop = next.codeTop || 0;
      $('code').scrollLeft = next.codeLeft || 0;
      $('results').scrollTop = next.listTop || 0;
      $(next.focus)?.focus({ preventScroll: true });
      window.scrollTo(0, next.top || 0);
    }
  } catch (error) {
    if (signal.aborted) return;
    $('status').textContent = '';
    $('error').textContent = error.message;
  }
}

/** Only writes are mutually exclusive. Catalog navigation remains available during processing. */
function jobState(text, running = false, retry = false) {
  $('job-row').hidden = !text;
  $('job').textContent = text;
  for (const id of ['binary', 'pdb', 'run']) $(id).disabled = activeJob?.action === 'import';
  $('cancel').hidden = !running;
  $('resume').hidden = !retry;
  $('prepare').disabled = $('add').disabled = !!activeJob;
  $('remove').disabled = !!activeJob || !currentVersion();
}

/** Preserve a newer selection when a background task finishes. */
function finishJob(job) {
  const started = activeJob;
  activeJob = null;
  if (job.status !== 'completed') {
    jobState(job.status === 'cancelled' ? 'Задача отменена.' : 'Ошибка обработки. ' + (job.error || job.stage || ''));
    return;
  }
  const importing = started.action === 'import';
  if (importing) {
    $('upload').reset();
    $('importer').open = false;
  }
  if (started.page !== page) {
    jobState('Готово. Обновите список, чтобы увидеть результат.');
    return;
  }
  jobState(importing ? 'Файл добавлен.' : 'Код подготовлен.');
  const next = importing ? { revision: job.revision, base: page.base } : { ...page, revision: job.revision || page.revision };
  openPage(next, importing ? 'query' : 'title', true);
}

/** Retry a failed poll without repeating the write that created the job. */
function jobError(error, resumable) {
  if (!resumable) activeJob = null;
  else activeJob.cancelling = false;
  jobState(error.message, resumable, resumable);
}

/** Read the explicit file selection only once and never retain its bytes in history. */
async function upload(event) {
  event.preventDefault();
  if (activeJob) return;
  activeJob = { action: 'import', page };
  jobState('Чтение файла…');
  try {
    const payload = await uploadPayload($('binary').files[0], $('pdb').files[0], $('run').value);
    jobState('Добавление файла…');
    jobs.start('import', payload);
  } catch (error) {
    jobError(error, false);
  }
}

/** Confirm removal of the exact selected revision, even if the user navigates while the dialog is open. */
function removeVersion() {
  const file = currentVersion();
  const dialog = $('confirmation');
  dialog.returnValue = '';
  $('target').textContent = versionLabel(file);
  dialog.onclose = async () => {
    if (dialog.returnValue !== 'delete' || activeJob || currentVersion() !== file) return;
    activeJob = { action: 'delete' };
    jobState('Удаление…');
    try {
      const result = await request('delete', { revision: file.revision });
      activeJob = null;
      jobState(result.deleted ? 'Версия удалена.' : 'Версии уже нет в каталоге.');
      const next = page.revision === file.revision ? {} : { ...page };
      if (next.base?.revision === file.revision) delete next.base;
      openPage(next, 'revision', true);
    } catch (error) {
      jobError(error, false);
    }
  };
  dialog.showModal();
}

/** Use native controls for Tab/Enter, with slash to search and Escape to return to the symbol. */
function shortcuts(event) {
  if (event.ctrlKey || event.metaKey || event.altKey || $('confirmation').open || $('workspace').hidden) return;
  if (event.target.closest('input, select, [contenteditable]')) return;
  if (event.key === '/') {
    event.preventDefault();
    $('query').focus();
  } else if (event.key === 'Escape' && event.target.closest('#viewer')) {
    ($('results').querySelector('[aria-current]') || $('query')).focus();
  }
}

/** The cancel request is cooperative and can race successful publication. */
function showStage(job) {
  const stages = new Map([['import', 'Добавление файла'], ['prepare', 'Подготовка кода'], ['publishing', 'Сохранение результата']]);
  let label = stages.get(job.stage) || 'Обработка';
  if (job.status === 'queued') label = 'В очереди';
  if (activeJob.cancelling) label = 'Ожидание отмены';
  jobState(label + '…', !activeJob.cancelling);
}

/** A bookmarked page is read-only until the user explicitly submits a write. */
function start() {
  scope = artifactScope(params);
  request = artifactClient(scope);
  jobs = watchArtifactJob(request, showStage, finishJob, jobError);
  $('scope').textContent = scope.catalogId ? 'Отдельный каталог' :
    (scope.projectId ? 'Проект · ' + scope.projectId : 'Временная карта · ' + scope.sessionId);
  $('standalone').hidden = !!scope.catalogId;
  $('upload').onsubmit = upload;
  $('cancel').onclick = () => { activeJob.cancelling = true; jobState('Отмена…'); jobs.cancel(); };
  $('resume').onclick = () => { jobState('Проверка…'); jobs.resume(); };
  $('refresh').onclick = () => openPage(page, 'revision', true);
  $('remove').onclick = removeVersion;
  $('revision').onchange = () => navigate({ revision: $('revision').value, base: page.base }, 'query');
  $('search').onsubmit = event => {
    event.preventDefault();
    navigate({ revision: page.revision, query: $('query').value.trim(), base: page.base }, 'query');
  };
  $('more').onclick = () => navigate({ revision: page.revision, query: page.query, base: page.base,
    cursor: searchPage.nextCursor }, 'query');
  $('view').onchange = () => navigate({ ...page, range: null, representation: $('view').value, compare: false }, 'view');
  $('prepare').onclick = () => {
    if (activeJob) return;
    activeJob = { action: 'prepare', page };
    jobState('Подготовка кода…');
    jobs.start('prepare', { revision: page.revision, symbolId: page.symbolId });
  };
  $('pin').onclick = () => navigate({ ...page, base: address(), compare: false }, 'revision');
  $('clear').onclick = () => navigate({ ...page, base: null, compare: false }, 'revision');
  $('compare').onclick = () => navigate({ ...page, compare: true }, 'diff-title');
  window.addEventListener('keydown', shortcuts);
  history.scrollRestoration = 'manual';
  window.addEventListener('popstate', event => openPage(event.state || {}, null, true));
  openPage(history.state || {}, null, true);
}

try { start(); }
catch (error) { $('error').textContent = error.message; }
