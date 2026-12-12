import { $, el } from './dom.js';
import { markChangedNodes, markChangedCommunities } from './changes.js';
import { summaryPageCapacity } from './group-overview-model.js';
import { summaryViewport } from './summary-viewport.js';
import { codeBlockSummary } from './code-block-summary.js';
import { codeFolderTrail, parentCodeNavigation } from './code-folder-navigation.js';
import { normalizedSourcePath } from './folder-overview.js';
/** Навигация по коду владеет переходами, страницами и breadcrumb; состояние остаётся у app. */
export function createCodeNavigation({ state, view, model, filteredNodes, renderIngress, renderContextExpansion, refreshRegexSearch, selectNode, selectBlock, resetBlocks, draw, controls, onDocumentation }) {
  /** Folder cards are bounded by the canvas; raw symbol pagination keeps its existing limits. */
  function projectionOptions(navigation) {
    const folders = view.displayProvider === 'flow';
    return { ...navigation, folderMode: folders, summaryCards: folders,
      ...(folders && navigation.level !== 'symbols' ? { pageSize: summaryPageCapacity(summaryViewport(view)) } : {}),
      preset: $('architecture-preset').value, relation: $('relation').value };
  }
  /** Returns the current project's saved path without reading the working tree. */
  function projectPath() {
    return state.graph.codeProjects?.find(item => String(item.id) === state.architecture.projectId)?.path || '.';
  }
  /** Uses the same parent rule for the toolbar and browser-addressable folder trail. */
  function back() { navigateArchitecture(parentCodeNavigation(state.architecture, projectPath())); }
  /** Use the same filtered projection and pagination for direct symbol navigation. */
  function pageForNode(navigation, nodeId) {
    return model.architecture(filteredNodes(false), { ...projectionOptions(navigation), targetNodeId: nodeId }).page;
  }
  /** Переходит по иерархии и сбрасывает только локальный выбор, сохраняя фильтры. */
  function navigateArchitecture(next, nodeId = null) {
    const trigger = document.activeElement;
    resetBlocks?.();
    onDocumentation(null);
    state.expandedId = null;
    state.ingress.page = 0;
    state.architecture = nodeId === null ? next : { ...next, page: pageForNode(next, nodeId) };
    state.selected = null;
    state.focused = false;
    state.answerRevision++;
    $('selection').replaceChildren(el('h2', 'Код'), el('p', 'Выберите проект, файл и символ для просмотра исходника.', 'muted'));
    $('answer').replaceChildren();
    draw(true);
    controls();
    // A folder's SVG/button may have been replaced. Keep keyboard navigation
    // in the new level instead of leaving focus on the document body.
    if (trigger && trigger.isConnected === false) focusFirstCard();
  }
  /** Focuses a real rendered entry after an explicit transition; background redraws never call it. */
  function focusFirstCard() {
    const first = view.communityElements?.values().next().value?.group || view.nodeElements?.values().next().value?.group;
    first?.focus?.({ preventScroll: true });
  }
  /** Раскрывает синтетический агрегат; его id никогда не становится выбранным символом. */
  function openArchitectureGroup(id) {
    const group = state.architectureGroups.find(item => item.id === id);
    if (!group) return;
    navigateArchitecture({ level: state.architecture.level === 'projects' || group.isDirectory ? 'files' : 'symbols',
      projectId: group.targetProjectId, file: group.targetFolder ?? group.targetFile, page: 0 });
    onDocumentation(group);
  }
  /** Рисует проекты/файлы целиком на уровне страницы; исходные символы остаются доступны постранично. */
  function drawArchitecture(fit) {
    view.colorProjects = state.graph.codeProjects || [];
    $('architecture-navigation').dataset.folderNavigation = String(view.displayProvider === 'flow');
    const matches = filteredNodes(false);
    const architecture = model.architecture(matches, projectionOptions(state.architecture));
    state.architecture.page = architecture.page;
    if (view.displayProvider === 'flow' && state.architecture.level === 'files') state.architecture.file = architecture.directory;
    state.architectureMembership = architecture.membership;
    state.architectureGroups = architecture.groups;
    const changedIds = state.comparison?.changedNodeIds || [];
    let groups = architecture.groups;
    if (changedIds.length) {
      const annotatedNodes = architecture.scopedNodes.map(node => ({ ...node, community: architecture.membership.get(node.id) }));
      groups = markChangedCommunities(groups, annotatedNodes, changedIds);
    }
    const symbols = state.architecture.level === 'symbols';
    const limit = symbols ? 1200 : 1500;
    const edges = architecture.edges.slice(0, limit);
    if (symbols) view.render(markChangedNodes(architecture.nodes, changedIds), edges, state.selected, state.graph.communities || [], $('project-blocks').checked ? state.graph.codeProjects || [] : null, { nodes: architecture.nodes, edges: architecture.edges, scope: 'между символами текущей страницы' });
    else view.renderOverview(groups, edges, null, null);
    renderIngress(architecture);
    if (fit && state.expandedId) view.fit();
    renderContextExpansion();
    if (fit) {
      if (state.expandedId) view.expansion?.focus();
      else if (!symbols && view.displayProvider === 'flow') view.fit({ minimumScale: 1 });
      else if (view.codeReading) view.fitCodeInitial();
      else view.fit();
    }
    const noun = symbols ? 'символов' : state.architecture.level === 'files' ? 'папок и файлов' : 'проектов и областей';
    updateSummary({ architecture, matches, groups, edges, symbols, noun });
    renderBreadcrumbs(state.architecture, state.graph.codeProjects || []);
    updatePage(architecture);
    renderResults({ architecture, matches, groups, symbols, noun });
    $('focus').textContent = state.expandedId === state.selected ? 'Показаны связи узла' : 'Связи узла';
    refreshRegexSearch(matches);
  }
  /** Отделяет числа исходных фактов, элементов страницы и ограниченного SVG. */
  function updateSummary({ architecture, matches, groups, edges, symbols, noun }) {
    const scopeName = $('architecture-preset').value === 'all' ? 'Все связи' : 'Зависимости';
    $('view-title').textContent = `Код · ${symbols ? 'символы' : state.architecture.level === 'files' ? 'файлы' : 'проекты'}`;
    if (symbols && architecture.nodes.some(node => node.readingStructure?.kind === 'html')) {
      $('view-instruction').textContent = 'HTML5-дерево · отступ показывает вложенность. Выберите элемент для статического эскиза.';
    } else if (state.architecture.level === 'files') {
      $('view-instruction').textContent = 'Откройте папку, затем файл и его символы. Линии показывают зависимости между блоками.';
    } else if (!symbols) {
      $('view-instruction').textContent = 'Выберите проект или область, затем откройте папки и файлы. Числа файлов и узлов показаны отдельно.';
    } else if (symbols && architecture.nodes.some(node => node.readingStructure?.kind === 'source')) {
      $('view-instruction').textContent = 'Символы идут в порядке строк. Для просмотра выберите карточку.';
    }
    $('back-overview').hidden = state.architecture.level === 'projects';
    $('back-overview').textContent = state.architecture.level === 'symbols' ? '← К папке файла'
      : state.architecture.file ? '← На папку выше' : '← Все проекты';
    $('empty').hidden = Boolean(state.graph.nodes.length);
    $('node-count').textContent = `${matches.length} / ${state.graph.nodes.length}`;
    $('graph-stats').textContent = `${scopeName} · ${architecture.scopedNodes.length} узлов · ${architecture.rawEdges.length} фактов в выбранной области`;
    $('visible-count').textContent = `${symbols ? architecture.nodes.length : groups.length} из ${architecture.total} ${noun} · ${edges.length} из ${architecture.edges.length} связей между показанными элементами · всего ${architecture.allEdges.length} на этом уровне`;
    if (symbols && architecture.inheritanceContextCount) {
      const own = architecture.nodes.length - architecture.inheritanceContextCount;
      $('visible-count').textContent = `${own} из ${architecture.total} символов · ${architecture.inheritanceContextCount} родительских типов из других файлов · ${edges.length} связей${architecture.inheritanceContextTruncated ? ' · контекст наследования ограничен' : ''}`;
    }
    if (view.inlineSceneActive && state.inlineScene) {
      const scene = state.inlineScene;
      $('visible-count').textContent = `${scene.items.length} карточек · ${architecture.scopedNodes.length} символов в области · ${scene.edges.length} из ${scene.counts.totalProjectedEdges} связей между видимыми владельцами${scene.truncated ? ' · достигнут предел раскрытия' : ''}`;
    }
  }
  /** Показывает путь к текущему файлу и явные переходы на родительские уровни. */
  function renderBreadcrumbs(navigation, projects) {
    const crumbs = $('architecture-breadcrumbs');
    crumbs.replaceChildren();
    const root = el('button', 'Все проекты');
    root.addEventListener('click', () => navigateArchitecture({ level: 'projects', projectId: null, file: null, page: 0 }));
    crumbs.append(root);
    if (navigation.level !== 'projects') {
      const project = projects.find(item => String(item.id) === navigation.projectId);
      const button = el('button', project?.label || 'Без проекта');
      button.addEventListener('click', () => navigateArchitecture({ ...navigation, level: 'files', file: null, page: 0 }));
      crumbs.append(button);
    }
    for (const folder of codeFolderTrail(navigation, projectPath())) {
      const button = el('button', folder.label);
      button.addEventListener('click', () => navigateArchitecture({ ...navigation, level: 'files', file: folder.file, page: 0 }));
      crumbs.append(button);
    }
    if (navigation.level === 'symbols') crumbs.append(el('span', navigation.file?.split('/').pop() || 'Без исходного файла'));
  }
  /** Обновляет границы страницы из результата проекции, не вычисляя их повторно. */
  function updatePage(architecture) {
    $('architecture-page').textContent = `${architecture.page + 1} / ${architecture.pageCount}`;
    $('architecture-previous').disabled = architecture.page === 0;
    $('architecture-next').disabled = architecture.page + 1 === architecture.pageCount;
  }
  /** Список выбирает raw-символы либо раскрывает агрегаты; эти действия не смешиваются. */
  function renderResults({ architecture, matches, groups, symbols, noun }) {
    const search = Boolean($('search').value.trim());
    const list = search ? matches : symbols ? architecture.nodes : groups;
    $('results-count').textContent = search ? `${matches.length} совпадений во всём фильтре` : `${architecture.total} ${noun} · страница ${architecture.page + 1}`;
    $('results').replaceChildren();
    $('results').dataset.folderNavigation = String(view.displayProvider === 'flow');
    for (const item of list.slice(0, search ? state.listLimit : 240)) {
      const button = el('button', undefined, `result${item.id === state.selected ? ' selected' : ''}`);
      button.dataset.nodeId = item.id;
      let subtitle = search || symbols ? normalizedSourcePath(item.file || item.source_file) || 'Без исходного файла'
        : codeBlockSummary(item)?.countLine || `${item.fileCount} файлов · ${item.nodeCount} узлов`;
      if (!search && item.readingStructure?.kind === 'html') {
        const {depth, parentLabel} = item.readingStructure;
        const location = item.line ? `строка ${item.line}` : 'добавлен HTML5';
        subtitle = parentLabel ? `Внутри ${parentLabel} · ${location}` : location;
        button.style.setProperty('--html-result-indent', `${Math.min(6, depth) * 8}px`);
        button.classList.add('html-tree-result');
        button.setAttribute('aria-label', `${item.label}. Уровень ${depth + 1}. ${subtitle}`);
      }
      button.append(el('strong', item.label || item.id), el('small', subtitle));
      button.addEventListener('click', () => search || symbols ? selectNode(item.id) : selectBlock(item.id));
      $('results').append(button);
    }
    $('more').hidden = !search || matches.length <= state.listLimit;
  }
  $('architecture-preset').addEventListener('change', () => { state.architecture.page = 0; draw(true); });
  $('architecture-previous').addEventListener('click', () => { state.expandedId = null; state.architecture.page--; draw(true); });
  $('architecture-next').addEventListener('click', () => { state.expandedId = null; state.architecture.page++; draw(true); });
  return { navigate: navigateArchitecture, open: openArchitectureGroup, render: drawArchitecture, pageForNode, back, focusFirstCard };
}
