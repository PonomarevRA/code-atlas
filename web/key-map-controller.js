import { el } from './dom.js';
import { paintKeyMap, svgElement } from './key-map-scene.js';
import { closestPatternFile, paintPatternOverview } from './key-map-pattern-scene.js';
import { preparePatternOverview } from './key-map-pattern-progress.js';
import { cameraWindow } from './svg-viewport.js';

const LEVELS = ['projects', 'areas', 'files', 'symbols'];
const LEVEL_LABELS = ['Проекты', 'Группы', 'Файлы', 'Символы'];

/** Switch detail on zoom while retaining an overview even for a very small project. */
export function keyMapDetail(scale, overviewScale, chosen = 'auto') {
  const thresholds = [Math.max(.026, overviewScale * 1.08), Math.max(.095, overviewScale * 1.26),
    Math.max(.29, overviewScale * 1.50)];
  const index = chosen === 'auto' ? thresholds.filter(threshold => scale > threshold).length : LEVELS.indexOf(chosen);
  return {level: LEVELS[index], index, thresholds, cards: index === 3 && scale >= .63};
}

/** Fit a block, or open its ranked leading edge when the detail scale clips it. */
export function keyMapBlockCamera(block, width, height, minimum) {
  const fitted = Math.min((width - 80) / block.width, (height - 80) / block.height);
  const scale = Math.min(5, Math.max(minimum, fitted));
  // Project and group layouts place the strongest child first. Files place their center symbol in the middle.
  if (block.level < 2 && scale > fitted) {
    return {scale, x: 32 - block.x * scale, y: 32 - block.y * scale};
  }
  return {scale, x: width / 2 - (block.x + block.width / 2) * scale,
    y: height / 2 - (block.y + block.height / 2) * scale};
}

/** Check that the current screen can be rendered from the single buffered window. */
function contains(outer, inner) {
  return outer && outer.x <= inner.x && outer.y <= inner.y
    && outer.x + outer.width >= inner.x + inner.width && outer.y + outer.height >= inner.y + inner.height;
}

/** Control one snapshot, aborting stale reads and keeping at most one window of graph facts. */
export function createFullKeyMap({ view, request, level, status, caption, inspector, openSource, revealDetails }) {
  let context, layout, layer, page, preparation, viewportRequest, detailRequest, timer, frame, selected;
  let root, traceStatus;
  let pattern, patternPending, patternVisible, patternCamera, patternFitScale, patternFocus;
  let overviewScale = .000001;

  /** Build a snapshot-pinned endpoint for the currently displayed repository. */
  function endpoint(name, values = {}) {
    const params = new URLSearchParams({snapshotId: context.snapshotId, ...values});
    return `/projects/${encodeURIComponent(context.repository)}/map-key-${name}?${params}`;
  }

  /** Release the previous spatial scene before another graph view takes the shared camera. */
  function stop() {
    preparation?.abort();
    viewportRequest?.controller.abort();
    detailRequest?.abort();
    patternFocus?.controller.abort();
    clearTimeout(timer);
    if (frame) cancelAnimationFrame(frame);
    layer?.replaceChildren();
    layer?.remove();
    view.virtualMapBounds = null;
    context = layout = layer = page = preparation = viewportRequest = detailRequest = frame = selected = null;
    root = traceStatus = null;
    pattern = patternCamera = patternFocus = null;
    patternPending = patternVisible = false;
  }

  /** Prepare the layout once and fit the camera to the entire repository. */
  async function start(next) {
    stop();
    context = next;
    caption.textContent = '';
    view.render([], [], null, [], null, null, new Map());
    inspector.replaceChildren(el('h2', 'Вся карта'), el('p', 'Выберите область или символ на карте.', 'muted'));
    if (!context?.snapshotId) {
      status.textContent = 'Для полной карты нужен опубликованный снимок.';
      return;
    }
    const controller = preparation = new AbortController();
    status.textContent = 'Готовим полную карту из снимка…';
    try {
      const result = await request(endpoint('layout'), undefined, {signal: controller.signal});
      if (controller !== preparation || controller.signal.aborted) return;
      if (result.snapshotId !== next.snapshotId) throw new Error('Карта обновилась. Откройте актуальный снимок.');
      layout = result;
      layer = svgElement('g', {class: 'key-map-world', 'data-viewport-content': ''});
      view.viewport.append(layer);
      patternPending = true;
      try {
        const data = await request(endpoint('pattern'), undefined, {signal: controller.signal});
        if (controller.signal.aborted || controller !== preparation) return;
        if (data.snapshotId !== next.snapshotId) throw new Error('Карта обновилась. Откройте актуальный снимок.');
        if (data.files.length) {
          status.textContent = 'Узоры Тьюринга · расчёт до 1200 шага…';
          const result = await preparePatternOverview(data, layer, view, controller.signal, step => {
            status.textContent = `Узоры Тьюринга · шаг ${step} / 1200`;
            layer.setAttribute('data-key-pattern-progress', step);
          });
          if (controller.signal.aborted || controller !== preparation) return;
          pattern = {data, ...result};
        }
      } catch (error) {
        if (controller !== preparation || controller.signal.aborted) return;
        inspector.append(el('p', error.message, 'muted'));
      }
      if (controller === preparation) {
        patternPending = false;
        layer.removeAttribute('data-key-pattern-progress');
        fit();
      }
    } catch (error) {
      if (controller === preparation && !controller.signal.aborted) status.textContent = error.message;
    }
  }

  /** Return to the repository overview without rebuilding or downloading its index. */
  function fit() {
    if (!layout) return;
    level.value = 'auto';
    if (patternPending) return;
    if (pattern) {
      showPattern();
      return;
    }
    view.virtualMapBounds = layout.bounds;
    view.fit();
    overviewScale = view.camera.scale;
    viewportChanged();
  }

  /** Return to the stable simulation, leaving the previous indexed window behind. */
  function showPattern() {
    clearTimeout(timer);
    viewportRequest?.controller.abort();
    viewportRequest = page = null;
    patternVisible = true;
    patternCamera = null;
    layer.setAttribute('data-key-pattern-step', pattern.frame.step);
    view.virtualMapBounds = pattern.bounds;
    view.fit();
    patternFitScale = view.camera.scale;
    viewportChanged();
  }

  /** Switch the camera to the indexed coordinate system before positioning it explicitly. */
  function enterIndexedMap() {
    patternVisible = false;
    layer.removeAttribute('data-key-pattern-step');
    layer.replaceChildren();
    view.virtualMapBounds = layout.bounds;
    view.fit();
    overviewScale = view.camera.scale;
  }

  /** Move from a simulated particle to the corresponding file in the full snapshot. */
  function openPatternFile(block) {
    if (level.value === 'projects') level.value = 'auto';
    if (patternVisible) enterIndexedMap();
    const minimum = level.value === 'auto' || level.value === 'symbols' ? .68
      : level.value === 'files' ? .12 : .06;
    view.camera = keyMapBlockCamera(block, view.svg.clientWidth, view.svg.clientHeight, minimum);
    view.transform();
    viewportChanged();
  }

  /** Use the wheel's fixed point, or the viewport center for a manually chosen detail level. */
  function patternTarget(camera, area) {
    const previous = patternCamera;
    let x = area.x + area.width / 2, y = area.y + area.height / 2;
    if (previous && camera.scale !== previous.scale) {
      x = (previous.x - camera.x) / (camera.scale - previous.scale);
      y = (previous.y - camera.y) / (camera.scale - previous.scale);
    }
    return closestPatternFile(pattern.data, pattern.frame, x, y);
  }

  /** Enlarge a chosen block enough to enter its next level of detail. */
  function openBlock(block) {
    const { clientWidth: width, clientHeight: height } = view.svg;
    const detail = keyMapDetail(view.camera.scale, overviewScale, level.value);
    if (level.value !== 'auto') level.value = LEVELS[Math.min(3, block.level + 1)];
    const minimum = (detail.thresholds[block.level] || .29) * 1.02;
    view.camera = keyMapBlockCamera(block, width, height, minimum);
    view.transform();
  }

  /** Navigate directly to an offscreen neighbor at code-card scale. */
  function focusNode(node) {
    if (patternVisible) enterIndexedMap();
    const scale = Math.max(1, view.camera.scale);
    level.value = 'symbols';
    view.camera = {scale, x: view.svg.clientWidth / 2 - node.x * scale, y: view.svg.clientHeight / 2 - node.y * scale};
    view.transform();
    void selectNode(node, false);
  }

  /** Keep outgoing reachability anchored while the camera or inspector moves. */
  function setRoot(node) {
    patternFocus?.controller.abort();
    patternFocus = null;
    root = node;
    viewportChanged();
  }

  /** Select a file's key symbol while leaving all simulated coordinates and the camera in place. */
  function selectPatternFile(block) {
    const node = {ord: block.rootOrdinal, label: block.label, file: block.file, kind: 'Файл'};
    void selectNode(node, true, block);
  }

  /** Request a compact membership projection for this focus, once per selection. */
  async function readPatternFocus(ordinal) {
    const controller = new AbortController();
    const pending = patternFocus = {controller, ordinal};
    try {
      const data = await request(endpoint('pattern', {dependencyRoot: ordinal}), undefined, {signal: controller.signal});
      if (patternFocus !== pending || data.snapshotId !== context?.snapshotId) return;
      pending.files = new Set(data.focusedFiles);
      pending.rootFile = data.rootFile;
      pending.dependencyCount = data.dependencyCount;
    } catch (error) {
      if (patternFocus !== pending || controller.signal.aborted) return;
      pending.error = error.message;
    }
    viewportChanged();
  }

  /** Show identical trace status across the simulated overview and the full indexed view. */
  function reportTrace(count, error) {
    if (!traceStatus || !root) return;
    if (error) traceStatus.textContent = error;
    else if (count === undefined) traceStatus.textContent = `Считаем зависимости · ${root.label}`;
    else traceStatus.textContent = `Исходящие зависимости · ${root.label} · ${count.toLocaleString('ru-RU')}`;
  }

  /** Use the raw symbol's ID when opening the snapshot source reader. */
  function sourceButton(node) {
    const source = el('button', 'Открыть исходник');
    source.type = 'button';
    source.addEventListener('click', () => openSource(node));
    return source;
  }

  /** Show source and direct links, optionally starting an outgoing dependency trace. */
  async function selectNode(node, startTrace = true, block = null) {
    selected = node.id;
    if (startTrace) setRoot(node);
    detailRequest?.abort();
    const controller = detailRequest = new AbortController();
    const content = [el('h2', node.label), el('p', node.kind, 'muted')];
    if (node.file) {
      content.push(el('p', node.file + (node.line ? `:${node.line}` : ''), 'muted'));
      if (!block) content.push(sourceButton(node));
    }
    if (block) {
      const zoom = el('button', 'Приблизить к файлу');
      zoom.type = 'button';
      zoom.addEventListener('click', () => openPatternFile(block));
      content.push(zoom);
    }
    traceStatus = null;
    if (root) {
      const clear = el('button', 'Снять подсветку зависимостей');
      clear.type = 'button';
      traceStatus = el('p', '', 'muted');
      traceStatus.setAttribute('role', 'status');
      clear.addEventListener('click', () => {
        setRoot(null);
        traceStatus?.remove();
        traceStatus = null;
        clear.remove();
      });
      content.push(clear, traceStatus);
    }
    const links = el('div', 'Загружаем связи…');
    inspector.replaceChildren(...content, links);
    revealDetails();
    viewportChanged();
    try {
      const result = await request(endpoint('neighbors', {ordinal: node.ord}), undefined, {signal: controller.signal});
      if (controller !== detailRequest || result.snapshotId !== context?.snapshotId) return;
      if (block && result.node?.file) links.before(sourceButton(result.node));
      const list = el('ul');
      for (const peer of result.neighbors) {
        const item = el('li');
        const button = el('button', `${peer.direction === 'incoming' ? '←' : '→'} ${peer.node.label} · ${peer.relation}`);
        button.type = 'button';
        button.addEventListener('click', () => focusNode(peer.node));
        item.append(button);
        list.append(item);
      }
      links.replaceChildren(list.children.length ? list : el('p', 'У узла нет прямых связей.', 'muted'));
      if (result.truncated) links.append(el('p', 'Показана первая часть связей.', 'muted'));
    } catch (error) {
      if (controller === detailRequest && !controller.signal.aborted) links.textContent = error.message;
    }
  }

  /** Fetch a padded window once, and continue cropping its DOM to the exact screen. */
  async function readWindow(bounds, detail, ordinal) {
    const controller = new AbortController();
    const pending = viewportRequest = {controller, detail, bounds, ordinal};
    try {
      const parameters = {level: detail.level, cards: detail.cards, x: bounds.x, y: bounds.y,
        right: bounds.x + bounds.width, bottom: bounds.y + bounds.height};
      if (ordinal !== undefined) parameters.dependencyRoot = ordinal;
      const data = await request(endpoint('window', parameters), undefined, {signal: controller.signal});
      if (pending !== viewportRequest || data.snapshotId !== context?.snapshotId || ordinal !== root?.ord) return;
      const current = keyMapDetail(view.camera.scale, overviewScale, level.value);
      if (current.level !== detail.level || current.cards !== detail.cards) return;
      page = {bounds, detail, data, ordinal};
      const hint = data.truncated ? ' · Приблизьте для деталей' : '';
      status.textContent = `${LEVEL_LABELS[detail.index]} · в снимке ${layout.nodeCount.toLocaleString('ru-RU')} узлов${hint}`;
      viewportChanged();
    } catch (error) {
      if (pending === viewportRequest && !controller.signal.aborted) status.textContent = error.message;
    } finally {
      if (pending === viewportRequest) viewportRequest = null;
    }
  }

  /** Coalesce camera motion before rendering or replacing the buffered window. */
  function viewportChanged() {
    if (!layout || patternPending || frame) return;
    frame = requestAnimationFrame(() => {
      frame = null;
      const {camera, svg} = view;
      const area = cameraWindow(camera, svg.clientWidth, svg.clientHeight, 0);
      if (!area || !layer) return;
      const detail = keyMapDetail(camera.scale, overviewScale, level.value);
      if (patternVisible) {
        const enterDetails = level.value === 'auto' ? camera.scale >= patternFitScale * 2.5 : detail.index > 0;
        if (enterDetails) {
          openPatternFile(patternTarget(camera, area));
          return;
        }
        patternCamera = {...camera};
        if (root && patternFocus?.ordinal !== root.ord) void readPatternFocus(root.ord);
        reportTrace(patternFocus?.dependencyCount, patternFocus?.error);
        const focus = patternFocus?.files ? patternFocus : null;
        const count = paintPatternOverview(layer, pattern.data, pattern.frame, area, camera.scale, selectPatternFile, focus);
        const sampled = pattern.data.truncated ? ' · обзор по выбранным файлам' : '';
        status.textContent = `Узоры Тьюринга · шаг ${pattern.frame.step} · в снимке ${layout.nodeCount.toLocaleString('ru-RU')} узлов${sampled}`;
        caption.textContent = `В окне: ${count} файлов`;
        return;
      }
      if (pattern && detail.index === 0) {
        showPattern();
        return;
      }
      const sameLevel = page?.detail.level === detail.level && page.detail.cards === detail.cards;
      const ordinal = root?.ord;
      const matchingTrace = sameLevel && page.ordinal === ordinal;
      reportTrace(matchingTrace ? page.data.dependencyCount : undefined);
      if (sameLevel) {
        const count = paintKeyMap(layer, page.data, area, camera.scale, detail.cards, selected, openBlock, selectNode,
          matchingTrace && ordinal !== undefined && page.data.dependencyCount !== undefined);
        let hint = '';
        if (page.data.truncated) hint = ' · Часть элементов свёрнута';
        else if (page.data.edgesTruncated) hint = ' · Часть связей свёрнута';
        caption.textContent = `В окне: ${count}${hint}`;
      } else {
        caption.textContent = '';
        layer.replaceChildren();
      }
      clearTimeout(timer);
      if (matchingTrace && contains(page.bounds, area)) {
        viewportRequest?.controller.abort();
        viewportRequest = null;
        return;
      }
      if (viewportRequest?.detail.level === detail.level && viewportRequest.detail.cards === detail.cards
          && viewportRequest.ordinal === ordinal
          && contains(viewportRequest.bounds, area)) return;
      viewportRequest?.controller.abort();
      viewportRequest = null;
      timer = setTimeout(() => {
        const padded = cameraWindow(view.camera, svg.clientWidth, svg.clientHeight, 100);
        if (context && padded) void readWindow(padded, detail, ordinal);
      }, 85);
    });
  }

  level.addEventListener('change', viewportChanged);
  return {start, stop, fit, viewportChanged};
}
