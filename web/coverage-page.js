import { el } from './dom.js';
import { CoverageView, coverageMapUrl, coverageMapTargets, coverageReportPaths } from './coverage-view.js';

const ELEMENT_IDS = ['back', 'project', 'scope', 'clear-scope', 'reports', 'analyze', 'status', 'provenance',
  'results', 'summary', 'warnings', 'filters', 'search', 'kind', 'runtime', 'test-kind', 'count',
  'conditions', 'pagination', 'detail', 'tests', 'tests-count'];

/** Только вызываемые символы карты подходят для области метода; файлы и атрибуты исключены. */
function callable(node) {
  if (!node || ['attribute', 'attribute_scope', 'file', 'project', 'note'].includes(node.kind)) return false;
  return node._callable === true || ['method', 'constructor', 'local-function'].includes(node.kind)
    || (node.kind === 'symbol' && /\([^)]*\)/.test(String(node.label || '')));
}

/** Восстанавливает одинаковые фильтры при первом открытии и переходах по истории. */
function readFilters(url) {
  return {
    search: (url.searchParams.get('q') || '').slice(0, 500),
    kind: ['if', 'switch', 'loop'].includes(url.searchParams.get('kind')) ? url.searchParams.get('kind') : 'all',
    runtime: ['unknown', 'partial', 'uncovered', 'covered'].includes(url.searchParams.get('runtime')) ? url.searchParams.get('runtime') : 'all',
    testKind: ['unit', 'gherkin'].includes(url.searchParams.get('tests')) ? url.searchParams.get('tests') : 'all',
  };
}

/** Страница из URL является закладкой и может быть устаревшей. */
function pageNumber(value) {
  const number = Number(value);
  return Number.isInteger(number) && number >= 0 && number <= 100000 ? number : 0;
}

/** Отдельная страница чтения: закладки, фильтры и отмена устаревших запросов. */
export class CoveragePage {
  constructor(elements, options = {}) {
    this.elements = elements;
    this.fetcher = options.fetcher || ((...args) => fetch(...args));
    this.history = options.history || globalThis.history;
    this.url = new URL(options.href || globalThis.location.href);
    this.projects = [];
    this.nodes = new Map();
    this.mapTargets = new Map();
    this.context = { projectId: this.url.searchParams.get('repo'), snapshotId: this.url.searchParams.get('snapshot'), nodeId: this.url.searchParams.get('node') };
    this.revision = 0;
    this.filters = readFilters(this.url);
    this.view = new CoverageView({
      summary: elements.summary, warnings: elements.warnings, conditions: elements.conditions,
      count: elements.count, pagination: elements.pagination, detail: elements.detail,
      tests: elements.tests, testsCount: elements['tests-count'],
    }, {
      onSelect: id => this.replaceUrl({ condition: id }),
      onPage: page => this.paged ? this.navigate({ page, condition: null }) : this.replaceUrl({ page }),
      onTestPage: testPage => this.navigate({ testPage, testId: null }),
      onRuntimeFilter: status => {
        elements.runtime.value = status;
        this.filter();
      },
      onSource: (nodeId, line) => this.source(nodeId, line),
    });
    elements.search.value = this.filters.search;
    elements.kind.value = this.filters.kind;
    elements.runtime.value = this.filters.runtime;
    elements['test-kind'].value = this.filters.testKind;
    elements.reports.value = this.url.searchParams.getAll('report').join('\n');
    elements.filters.addEventListener('submit', event => event.preventDefault());
    elements.analyze.addEventListener('click', () => this.analyze());
    elements.project.addEventListener('change', () => {
      this.context = { projectId: elements.project.value, snapshotId: null, nodeId: null };
      this.replaceUrl({ repo: this.context.projectId, snapshot: null, node: null, condition: null, testId: null, page: null, testPage: null });
      this.loadProject(false);
    });
    elements['clear-scope'].addEventListener('click', () => {
      this.context.nodeId = null;
      this.replaceUrl({ node: null, condition: null, page: null });
      this.analyze();
    });
    elements.reports.addEventListener('input', () => {
      this.invalidate();
      elements.status.textContent = 'Пути отчётов изменены. Нажмите «Анализировать».';
      elements.analyze.textContent = 'Анализировать';
      elements.analyze.disabled = false;
    });
    for (const name of ['search', 'kind', 'runtime', 'test-kind']) {
      elements[name].addEventListener(name === 'search' ? 'input' : 'change', () => this.filter());
    }
    this.view.setFilters(this.filters);
    this.updateScope();
    globalThis.addEventListener?.('popstate', () => this.restore(globalThis.location.href));
  }

  /** Повторно проверяет проект и версию перед восстановлением закладки. */
  async restore(href) {
    this.url = new URL(href);
    const params = this.url.searchParams;
    this.context = { projectId: params.get('repo'), snapshotId: params.get('snapshot'), nodeId: params.get('node') };
    this.filters = readFilters(this.url);
    for (const field of ['search', 'kind', 'runtime']) this.elements[field].value = this.filters[field];
    this.elements['test-kind'].value = this.filters.testKind;
    this.elements.reports.value = params.getAll('report').join('\n');
    await this.start();
  }

  /** Передаёт версию только при продолжении уже загруженной выборки. */
  async navigate(changes, continuing = true) {
    this.replaceUrl(changes, true);
    const request = this.requestStart('Загружаем страницу…', true);
    try {
      const paths = coverageReportPaths(this.elements.reports.value);
      await this.analysis(request, paths, continuing ? this.view.data?.analysisId : null);
    } catch (error) {
      if (request.revision === this.revision) {
        this.invalidate();
        this.elements.analyze.disabled = false;
        this.elements.status.textContent = error.message + ' Нажмите «Анализировать», чтобы обновить данные.';
      }
    } finally {
      if (request.revision === this.revision) this.elements.analyze.disabled = false;
    }
  }

  /** При смене выборки можно вернуться к предыдущим фильтрам через историю браузера. */
  replaceUrl(values, push = false) {
    for (const [key, value] of Object.entries(values)) {
      const isDefault = value === 'all' && ['kind', 'runtime', 'tests'].includes(key);
      if (value == null || value === '' || isDefault || value === 0) this.url.searchParams.delete(key);
      else this.url.searchParams.set(key, String(value));
    }
    const method = push && this.history?.pushState ? 'pushState' : 'replaceState';
    this.history?.[method](this.history.state, '', this.url.pathname + this.url.search + this.url.hash);
  }

  /** Проверенные пути сохраняются при перезагрузке; черновой ввод не меняет применённые пути в URL. */
  replaceReports(paths) {
    this.url.searchParams.delete('report');
    for (const path of paths) this.url.searchParams.append('report', path);
    this.replaceUrl({});
  }

  /** Отбрасывает старые ответы, даже если транспорт не обработал AbortSignal. */
  invalidate(keepFilters = false) {
    clearTimeout(this.searchTimer);
    this.revision += 1;
    this.controller?.abort();
    this.elements.results.hidden = !keepFilters;
    this.elements.results.setAttribute('aria-busy', String(keepFilters));
    this.view.sourceRevision += 1;
    return this.revision;
  }

  /** Один controller отменяет карту и анализ вместе, сохраняя согласованность снимка. */
  requestStart(message, keepFilters = false) {
    const revision = this.invalidate(keepFilters);
    this.controller = new AbortController();
    this.elements.analyze.disabled = true;
    this.elements.status.textContent = message;
    return { revision, signal: this.controller.signal };
  }

  /** Читает JSON один раз; вызывающий код отображает ошибку обычным текстом. */
  async json(path, options = {}) {
    const response = await this.fetcher(path, options);
    const data = await response.json();
    if (!response.ok) {
      const message = data.error || (typeof data.detail === 'string' ? data.detail : `HTTP ${response.status}`);
      throw new Error(message);
    }
    return data;
  }

  /** Перечисляет локальные проекты; только валидная ссылка repo+snapshot запускает первый анализ. */
  async start() {
    const request = this.requestStart('Загружаем проекты…');
    try {
      const data = await this.json('/api/projects', { signal: request.signal });
      if (request.revision !== this.revision) return;
      this.paged = data.coverageView === 1;
      this.projects = (data.projects || []).filter(project => project.snapshotId);
      this.elements.project.replaceChildren();
      const placeholder = el('option', 'Выберите проект');
      placeholder.value = '';
      this.elements.project.append(placeholder);
      for (const project of this.projects) {
        const label = project.name || project.path?.split('/').filter(Boolean).at(-1) || project.id;
        const option = el('option', label);
        option.value = project.id;
        this.elements.project.append(option);
      }
      if (!this.projects.length) throw new Error('Нет опубликованных проектов. Добавьте репозиторий на карте Code Atlas.');
      const requested = this.context.projectId;
      if (requested && !this.projects.some(project => project.id === requested)) {
        this.elements.project.value = '';
        throw new Error('Проект из ссылки не найден. Выберите опубликованный проект.');
      }
      this.context.projectId ||= this.projects[0].id;
      this.elements.project.value = this.context.projectId;
      const auto = Boolean(requested && this.context.snapshotId);
      await this.loadProject(auto);
    } catch (error) {
      if (request.revision === this.revision) this.elements.status.textContent = error.message;
    } finally {
      if (request.revision === this.revision) this.elements.analyze.disabled = false;
    }
  }

  /** На старом сервере локаторы доступны только через полный граф. */
  async graph(request, expectedSnapshot = null, refresh = false) {
    if (this.paged) {
      if (refresh) {
        const data = await this.json('/api/projects', { signal: request.signal });
        if (request.revision !== this.revision) return null;
        this.projects = data.projects || [];
      }
      const current = this.projects.find(item => item.id === this.context.projectId);
      if (!current?.snapshotId) throw new Error('У проекта нет опубликованной карты.');
      if (expectedSnapshot && current.snapshotId !== expectedSnapshot) {
        throw new Error('Снимок из ссылки устарел. Нажмите «Анализировать», чтобы обновить карту.');
      }
      this.nodes.clear();
      this.mapTargets.clear();
      this.view.data = null;
      this.context.snapshotId = current.snapshotId;
      this.replaceUrl({ repo: current.id, snapshot: current.snapshotId, node: this.context.nodeId });
      this.updateScope();
      return current;
    }
    const graph = await this.json(`/api/projects/${encodeURIComponent(this.context.projectId)}/graph`, { signal: request.signal });
    if (request.revision !== this.revision) return null;
    const snapshot = graph.metadata?.snapshotId;
    if (!snapshot) throw new Error('У карты нет опубликованного snapshotId.');
    this.nodes = new Map((graph.nodes || []).map(node => [node.id, node]));
    this.mapTargets = coverageMapTargets(this.nodes.values());
    if (expectedSnapshot && expectedSnapshot !== snapshot) throw new Error('Снимок из ссылки устарел. Нажмите «Анализировать», чтобы использовать текущую карту.');
    this.context.snapshotId = snapshot;
    this.replaceUrl({ repo: this.context.projectId, snapshot, node: this.context.nodeId });
    this.updateScope();
    return graph;
  }

  /** Смена проекта загружает контекст; первоначальная валидная ссылка также запускает анализ. */
  async loadProject(auto) {
    const expectedSnapshot = auto ? this.context.snapshotId : null;
    const request = this.requestStart('Загружаем снимок карты…');
    try {
      if (!await this.graph(request, expectedSnapshot)) return;
      if (auto) await this.analysis(request, coverageReportPaths(this.elements.reports.value));
      else this.elements.status.textContent = 'Проект выбран. Нажмите «Анализировать».';
    } catch (error) {
      if (request.revision === this.revision) this.elements.status.textContent = error.message;
    } finally {
      if (request.revision === this.revision) this.elements.analyze.disabled = false;
    }
  }

  /** Явный анализ читает текущую карту и пути отчётов; тесты репозитория не запускаются. */
  async analyze() {
    let paths;
    try { paths = coverageReportPaths(this.elements.reports.value); }
    catch (error) { this.elements.status.textContent = error.message; return; }
    if (!this.projects.some(project => project.id === this.context.projectId)) {
      this.elements.status.textContent = 'Выберите опубликованный проект.';
      return;
    }
    const request = this.requestStart('Анализируем текущий снимок…');
    try {
      if (!await this.graph(request, null, true)) return;
      await this.analysis(request, paths);
    } catch (error) {
      if (request.revision === this.revision) this.elements.status.textContent = error.message;
    } finally {
      if (request.revision === this.revision) this.elements.analyze.disabled = false;
    }
  }

  /** Область привязана к raw методу; результат отчёта не выводится из статических кандидатов тестов. */
  async analysis(request, reportPaths, analysisId = null) {
    const context = { ...this.context };
    if (!this.paged && context.nodeId && !callable(this.nodes.get(context.nodeId))) {
      throw new Error('Цепочка доступна для метода текущей карты. Нажмите «Весь репозиторий», чтобы изменить область.');
    }
    this.replaceReports(reportPaths);
    this.elements.status.textContent = 'Читаем условия, тесты и локальные отчёты…';
    const body = { snapshotId: context.snapshotId, reportPaths };
    if (context.nodeId) body.nodeId = context.nodeId;
    const params = this.url.searchParams;
    if (this.paged) {
      body.view = {
        query: this.filters.search, kind: this.filters.kind, runtimeStatus: this.filters.runtime,
        testKind: this.filters.testKind, conditionId: params.get('condition'), testId: params.get('testId'),
        conditionPage: pageNumber(params.get('page')), testPage: pageNumber(params.get('testPage')), analysisId,
      };
    }
    const data = await this.json(`/api/projects/${encodeURIComponent(context.projectId)}/test-coverage`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal: request.signal,
    });
    if (request.revision !== this.revision) return;
    if (data.snapshotId !== context.snapshotId || (data.projectId && data.projectId !== context.projectId)
        || (data.scope?.nodeId || null) !== (context.nodeId || null)) throw new Error('Ответ относится к другой области или снимку. Повторите анализ.');
    if (this.paged) {
      if (!data.selection || !data.analysisId) throw new Error('Сервер не вернул версию страницы. Обновите Atlas.');
      if (data.selection.filtersCleared) {
        this.replaceUrl({ q: null, kind: null, runtime: null, tests: null });
        this.filters = readFilters(this.url);
        this.elements.search.value = '';
        this.elements.kind.value = this.elements.runtime.value = this.elements['test-kind'].value = 'all';
      }
      const { nodes, orderKeys, orderOmitted } = data.selection;
      this.nodes = new Map(nodes.map(node => [node.id, node]));
      this.mapTargets = orderOmitted ? new Map() : coverageMapTargets([...nodes, ...orderKeys]);
      if (context.nodeId && !callable(this.nodes.get(context.nodeId))) {
        throw new Error('Для просмотра цепочки выберите метод текущей карты.');
      }
      this.updateScope();
    }
    this.view.setData(data, context, new Set(this.nodes.keys()), {
      conditionId: params.get('condition'), testId: params.get('testId'), page: params.get('page'),
      mapTargets: this.mapTargets,
    });
    this.view.setFilters(this.filters, { resetPage: false });
    this.replaceUrl({ condition: this.view.selectedId, page: this.view.page, testPage: this.view.testPage });
    this.elements.results.setAttribute('aria-busy', 'false');
    this.elements.results.hidden = false;
    if (params.get('testId')) this.elements.tests.querySelector?.('[aria-current]')?.scrollIntoView({ block: 'nearest' });
    this.elements.status.textContent = data.status === 'ready' ? 'Анализ завершён.' : 'Анализ завершён с ограничениями. Проверьте предупреждения.';
    if (data.selection?.filtersCleared) this.elements.status.textContent += ' Для точного перехода сняты несовместимые фильтры.';
    this.elements.provenance.textContent = `Снимок: ${data.snapshotId} · ${data.analyzerVersion} · источник: ${data.sourceKind}. Анализ не запускает тесты.`;
    this.elements.analyze.textContent = 'Повторить анализ';
  }

  /** Сбрасывает обе страницы и отбрасывает запоздалые ответы при быстром вводе. */
  filter() {
    this.filters = { search: this.elements.search.value.slice(0, 500), kind: this.elements.kind.value,
      runtime: this.elements.runtime.value, testKind: this.elements['test-kind'].value };
    if (this.paged && this.context.snapshotId && this.view.data) {
      this.invalidate(true);
      const changes = { q: this.filters.search, kind: this.filters.kind, runtime: this.filters.runtime,
        tests: this.filters.testKind, page: null, testPage: null, condition: null, testId: null };
      this.searchTimer = setTimeout(() => this.navigate(changes, false), 200);
      return;
    }
    this.view.setFilters(this.filters);
    this.replaceUrl({ q: this.filters.search, kind: this.filters.kind, runtime: this.filters.runtime, tests: this.filters.testKind, page: null });
  }

  /** Запрашивает исходник только существующего raw метода и проверяет контекст ответного снимка. */
  async source(nodeId) {
    if (!callable(this.nodes.get(nodeId))) throw new Error('Исходник доступен только для метода текущей карты.');
    const revision = this.revision;
    const context = { ...this.context };
    const result = await this.json(`/api/projects/${encodeURIComponent(context.projectId)}/source`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ nodeId, snapshotId: context.snapshotId }),
    });
    if (revision !== this.revision || result.snapshotId !== context.snapshotId) throw new Error('Контекст изменился. Откройте исходник заново.');
    return result;
  }

  /** Явный сброс области и ссылки на карту сохраняют текущий репозиторий и raw ID метода. */
  updateScope() {
    const node = this.nodes.get(this.context.nodeId);
    this.elements.scope.textContent = this.context.nodeId ? `Цепочка метода: ${node?.label || this.context.nodeId}` : 'Весь репозиторий';
    this.elements['clear-scope'].hidden = !this.context.nodeId;
    this.elements.back.href = coverageMapUrl(this.context, this.context.nodeId, this.mapTargets.get(this.context.nodeId));
    this.elements.back.textContent = '← Текущая карта кода';
    this.elements.back.title = 'Откроется текущая опубликованная карта. Символ мог измениться после анализа.';
  }
}

// DOM и транспорт внедряются для проверки отдельной страницы; состояние основной карты не импортируется.
if (globalThis.document?.getElementById?.('coverage-root')) {
  const elements = {};
  for (const id of ELEMENT_IDS) elements[id] = document.getElementById(`coverage-${id}`);
  new CoveragePage(elements).start();
}
