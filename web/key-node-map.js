import { nodeColor } from './colors.js';
import { el } from './dom.js';
import { createFullKeyMap } from './key-map-controller.js';

/** Lay out each center and its own neighbors with room for labels and cross-center edges. */
export function layoutKeyNodes(scene, columns) {
  const positions = new Map();
  const nodes = new Map(scene.nodes.map(node => [node.id, node]));
  const projects = scene.projects || [];
  for (const [index, id] of scene.centerIds.entries()) {
    const x = (index % columns) * 840;
    const y = Math.floor(index / columns) * 474;
    const color = nodeColor(nodes.get(id) || {id}, projects);
    positions.set(id, { x, y, color, width: 246, height: 113, r: 16 });
    const neighbors = scene.nodes.filter(node => node.centerId === id && node.id !== id);
    neighbors.forEach((node, slot) => {
      const row = Math.floor(slot / 3);
      const count = Math.min(3, neighbors.length - row * 3);
      positions.set(node.id, {
        x: x + (slot % 3 - (count - 1) / 2) * 246, y: y + (row === 0 ? -152 : 152),
        color: nodeColor(node, projects), width: 214, height: 110, r: 16,
      });
    });
  }
  return positions;
}

/**
 * Own scope navigation and discard responses from inactive views or obsolete snapshots.
 * @param {object} options Workspace controls, graph API, camera and callbacks for shared panels.
 * @returns {object} Entry points for switching between scoped and full maps.
 */
export function createKeyNodeMap({ panel, settingsToggle, inspector, caption, view, request, openSource, revealDetails, onViewSaved }) {
  const project = panel.querySelector('[data-centers="project"]');
  const folder = panel.querySelector('[data-centers="folder"]');
  const data = panel.querySelector('[data-centers="data"]');
  const full = panel.querySelector('[data-centers="full"]');
  const settingsLabel = settingsToggle.closest('label');
  const level = panel.querySelector('[data-centers="level"]');
  const status = panel.querySelector('[data-centers="status"]');
  const complete = createFullKeyMap({view, request, level, status, caption, inspector, openSource, revealDetails, onViewSaved});
  let preparation;
  const exportButton = document.getElementById('export-map-image');
  const exportTitle = exportButton?.title;
  let context = null;
  let projectId = '';
  let folderPath = '';
  let active = null;
  let scene = null;

  /** Draw the bounded projection using the regular camera and graph controls. */
  function paint(fit = true) {
    const projection = scene || { nodes: [], edges: [], centerIds: [] };
    const columns = view.svg.clientWidth < 690 ? 1 : 2;
    const selected = fit ? null : view.selectedId;
    view.render(projection.nodes, projection.edges, selected, [], null, null, layoutKeyNodes(projection, columns));
    caption.textContent = projection.nodes.length ? `Узлов в области: ${projection.nodes.length}` : '';
    if (fit) view.fit();
  }

  /** Keep all ancestors selectable while replacing the immediate descendants. */
  function updateFolders(items) {
    const choices = [new Option('Все папки', '')];
    const path = folderPath.split('/');
    for (let length = 1; folderPath && length <= path.length; length++) {
      const ancestor = path.slice(0, length).join('/');
      choices.push(new Option(ancestor, ancestor));
    }
    for (const item of items) choices.push(new Option('↳ ' + item.split('/').at(-1), item));
    folder.replaceChildren(...choices);
    folder.value = folderPath;
  }

  /** Request the exact scope and revision; an obsolete reply cannot replace the current scene. */
  async function load() {
    active?.abort();
    scene = null;
    paint();
    if (!context?.snapshotId) {
      status.textContent = 'Для поиска ключевых узлов нужен опубликованный снимок.';
      return;
    }
    const controller = new AbortController();
    active = controller;
    const { repository, snapshotId } = context;
    const params = new URLSearchParams({snapshotId, projectScope: projectId, folder: folderPath, dataOnly: String(data.checked)});
    project.disabled = folder.disabled = true;
    status.textContent = 'Ищем ключевые узлы в выбранной области…';
    inspector.replaceChildren(el('h2', 'Ключевые узлы'), el('p', 'Выберите карточку, чтобы посмотреть её связи и исходник.', 'muted'));
    try {
      const result = await request(`/projects/${encodeURIComponent(repository)}/map-centers?${params}`, undefined, {signal: controller.signal});
      if (active !== controller || controller.signal.aborted) return;
      if (result.snapshotId !== snapshotId) throw new Error('Получен другой снимок. Откройте актуальную карту.');
      project.replaceChildren(new Option('Весь репозиторий', ''),
        ...result.projects.map(item => new Option(
          item.path && item.path !== '.' ? `${item.label || item.id} · ${item.path}` : item.label || item.id, item.id)));
      project.value = projectId;
      updateFolders(result.folders);
      scene = result;
      paint();
      status.textContent = result.centerIds.length
        ? `Центров: ${result.centerIds.length} · связей на карте: ${result.edges.length}. Рейтинг учитывает разных соседей внутри выбранной области.`
        : 'В этой области нет сущностей выбранного типа со связями.';
    } catch (error) {
      if (active === controller && !controller.signal.aborted) status.textContent = error.message;
    } finally {
      if (active === controller) {
        active = null;
        project.disabled = folder.disabled = false;
      }
    }
  }

  /** Redraw only on a repository or revision change while the view remains open. */
  function show(repository, snapshotId, fit) {
    panel.hidden = false;
    settingsLabel.hidden = false;
    full.disabled = settingsToggle.disabled = !snapshotId;
    if (context?.repository === repository && context?.snapshotId === snapshotId) {
      if (fit && full.checked) complete.fit();
      else if (fit && scene) view.fit();
      return;
    }
    context = {repository, snapshotId};
    projectId = folderPath = '';
    project.replaceChildren(new Option('Весь репозиторий', ''));
    updateFolders([]);
    refreshMode();
  }

  /** Cancel the request before the shared canvas is used by another view. */
  function hide() {
    settingsLabel.hidden = true;
    if (panel.hidden) return;
    panel.hidden = true;
    context = scene = null;
    active?.abort();
    active = null;
    complete.stop();
    if (exportButton) exportButton.title = exportTitle;
  }

  /** Return to the complete repository with the default entity filter. */
  function reset() {
    if (fitFullMap()) return;
    projectId = folderPath = '';
    data.checked = false;
    void load();
  }

  /** Give the full map's two coordinate systems a single Fit action. */
  function fitFullMap() {
    if (panel.hidden || !full.checked) return false;
    complete.fit();
    return true;
  }

  /** Show the rendered incoming and outgoing links and the raw source anchor. */
  function select(id) {
    const node = scene?.nodes.find(item => item.id === id);
    if (!node) return;
    view.setSelected(id);
    const file = node.file || node.source_file;
    const visibleEdges = scene.edges.filter(edge => edge.source === id || edge.target === id);
    const content = [el('h2', node.label || id), el('p', node.kind || 'Узел', 'muted')];
    if (Number.isInteger(node.degree)) content.push(el('p', `Разных соседей в области: ${node.degree}`));
    if (file) {
      content.push(el('p', node.line ? `${file}:${node.line}` : file, 'muted'));
      const source = el('button', 'Открыть исходник');
      source.type = 'button';
      source.addEventListener('click', () => openSource(node));
      content.push(source);
    }
    const byId = new Map(scene.nodes.map(item => [item.id, item]));
    const links = el('ul');
    for (const edge of visibleEdges) {
      const outgoing = edge.source === id;
      const peer = byId.get(outgoing ? edge.target : edge.source);
      const item = el('li');
      const button = el('button', `${outgoing ? '→' : '←'} ${peer.label || peer.id} · ${edge.relation}`);
      button.type = 'button';
      button.addEventListener('click', () => select(peer.id));
      item.append(button);
      links.append(item);
    }
    if (visibleEdges.length) content.push(links);
    inspector.replaceChildren(...content);
    revealDetails();
  }

  /** Switch between scoped centers and the complete spatial map without mixing requests. */
  function refreshMode() {
    active?.abort();
    active = null;
    scene = null;
    settingsToggle.checked = full.checked;
    level.closest('label').hidden = !full.checked;
    for (const field of [project, folder, data]) field.closest('label').hidden = full.checked;
    if (exportButton) exportButton.title = full.checked
      ? 'Скачать видимую область полной карты' : exportTitle;
    if (full.checked) {
      level.value = 'auto';
      preparation = complete.start(context);
    } else {
      complete.stop();
      void load();
    }
  }

  project.addEventListener('change', () => { projectId = project.value; folderPath = ''; void load(); });
  folder.addEventListener('change', () => { folderPath = folder.value; void load(); });
  data.addEventListener('change', () => { void load(); });
  full.addEventListener('change', refreshMode);
  settingsToggle.addEventListener('change', () => {
    full.checked = settingsToggle.checked;
    refreshMode();
  });
  /** Refresh accents on the active map while retaining the camera and selection. */
  function refreshPalette() {
    if (panel.hidden) return;
    if (full.checked) complete.viewportChanged();
    else if (scene) paint(false);
  }

  /** Wait for the first fit, which would otherwise overwrite the user's chosen symbol. */
  async function focusLandmark(item, isCurrent, closeOverview) {
    const pending = preparation;
    await pending;
    if (!isCurrent() || pending !== preparation || panel.hidden || !full.checked) return false;
    return complete.focusLandmark(item, isCurrent, closeOverview);
  }

  return { show, hide, reset, fitFullMap, select, refreshPalette, focusLandmark, viewportChanged: complete.viewportChanged };
}
