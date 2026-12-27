import { el } from './dom.js';
import { excelDetails } from './excel-details.js';
import { dependencyFocus, tracePanel, traceParameters } from './key-map-trace.js';
import { createKeyMapHistory } from './key-map-history.js';
import { extendTrail } from './key-map-journey.js';
import { journeyLabels } from './key-map-journey-labels.js';
import { renderKeyNeighbors } from './key-map-neighbors.js';
import { paintKeyMap, svgElement } from './key-map-scene.js';
import { closestPatternFile, fileEdgeKey, paintPatternOverview } from './key-map-pattern-scene.js';
import { preparePatternOverview } from './key-map-pattern-progress.js';
import { createKeyMapWheelZoom, FULL_MAP_MAX_SCALE, keyMapZoomBand, keyMapZoomCamera,
  keyMapZoomStep, nextKeyMapZoomScale } from './key-map-zoom.js';
import { cameraWindow } from './svg-viewport.js';

const LEVELS = ['projects', 'areas', 'files', 'symbols'];
const LEVEL_LABELS = ['Проекты', 'Группы', 'Файлы', 'Точки символов'];
const PATTERN_FILE_ZOOM = 1.55;
const PATTERN_INDEX_ZOOM = 2.5;

/** Switch detail on zoom while retaining an overview even for a very small project. */
export function keyMapDetail(scale, overviewScale, chosen = 'auto') {
  const groups = Math.max(.026, overviewScale * 1.08);
  const files = Math.max(.095, groups * 1.4);
  const symbols = Math.max(.29, files * 1.4);
  const cardThreshold = Math.max(.63, symbols * 1.4);
  const thresholds = [groups, files, symbols];
  const index = chosen === 'auto' ? thresholds.filter(threshold => scale >= threshold).length : LEVELS.indexOf(chosen);
  return {level: LEVELS[index], index, thresholds, cardThreshold, cards: index === 3 && scale >= cardThreshold};
}

/** Fit a block, or open its ranked leading edge when the detail scale clips it. */
export function keyMapBlockCamera(block, width, height, minimum, maximum = 5) {
  const fitted = Math.min((width - 80) / block.width, (height - 80) / block.height);
  const scale = Math.min(maximum, Math.max(minimum, fitted));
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

/**
 * Control one snapshot, abort stale reads and keep at most one window of graph facts.
 * @param {object} options Camera, inspector, API and optional notification after creating a view.
 * @returns {object} Full map lifecycle and viewport handlers for the shared workspace.
 */
export function createFullKeyMap({ view, request, level, status, caption, inspector, openSource, revealDetails, onViewSaved }) {
  let context, layout, layer, page, preparation, viewportRequest, detailRequest, timer, frame, selected;
  let root, trace, current;
  const history = createKeyMapHistory(captureSelection, restoreSelection);
  let pattern, patternPending, patternVisible, patternCamera, patternBands, patternFocus;
  let indexedBands;
  let overviewScale = .000001;
  const wheelZoom = createKeyMapWheelZoom();

  /** Build a snapshot-pinned endpoint for the currently displayed repository. */
  function endpoint(name, values = {}) {
    const params = new URLSearchParams({snapshotId: context.snapshotId, ...values});
    return `/projects/${encodeURIComponent(context.repository)}/map-key-${name}?${params}`;
  }

  /**
   * Cancel active reads and release the spatial scene before another view takes the shared camera.
   */
  function stop() {
    trace?.dispose();
    preparation?.abort();
    viewportRequest?.controller.abort();
    detailRequest?.abort();
    patternFocus?.controller.abort();
    clearTimeout(timer);
    if (frame) cancelAnimationFrame(frame);
    layer?.replaceChildren();
    layer?.remove();
    view.virtualMapBounds = null;
    if (view.onZoomRequest === zoom) view.onZoomRequest = null;
    wheelZoom.reset();
    context = layout = layer = page = preparation = viewportRequest = detailRequest = frame = selected = null;
    if (trace && inspector.contains(trace.element)) inspector.replaceChildren();
    history.reset();
    current = root = trace = null;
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
      view.onZoomRequest = zoom;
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
    wheelZoom.reset();
    level.value = 'auto';
    if (patternPending) return;
    if (pattern) {
      showPattern();
      return;
    }
    enterIndexedMap();
    viewportChanged();
  }

  /** Use the last overview camera when rolling back from indexed detail. */
  function showPattern(anchor) {
    clearTimeout(timer);
    viewportRequest?.controller.abort();
    viewportRequest = page = null;
    patternVisible = true;
    layer.setAttribute('data-key-pattern-step', pattern.frame.step);
    view.virtualMapBounds = pattern.bounds;
    if (anchor && patternCamera) {
      const scale = patternBands[1].at(-1);
      view.camera = keyMapZoomCamera(patternCamera, scale, anchor);
      view.transform();
    } else {
      view.fit();
      const fitScale = view.camera.scale;
      const labelScale = fitScale * PATTERN_FILE_ZOOM;
      patternBands = [keyMapZoomBand(fitScale, labelScale), keyMapZoomBand(labelScale, fitScale * PATTERN_INDEX_ZOOM)];
      patternCamera = {...view.camera};
    }
    viewportChanged();
  }

  /** Switch the camera to the indexed coordinate system before positioning it explicitly. */
  function enterIndexedMap() {
    if (patternVisible) patternCamera = {...view.camera};
    patternVisible = false;
    layer.removeAttribute('data-key-pattern-step');
    layer.replaceChildren();
    view.virtualMapBounds = layout.bounds;
    view.fit();
    overviewScale = view.camera.scale;
    const {thresholds, cardThreshold} = keyMapDetail(overviewScale, overviewScale);
    const starts = [overviewScale, ...thresholds, cardThreshold];
    indexedBands = starts.map((start, index) => keyMapZoomBand(start,
      starts[index + 1] ?? FULL_MAP_MAX_SCALE, start === cardThreshold));
  }

  /** Move from a simulated particle to the corresponding file in the full snapshot. */
  function openPatternFile(block) {
    if (patternVisible) {
      history.visit();
      inspector.querySelector('.key-map-history')?.replaceWith(history.controls());
    }
    wheelZoom.reset();
    level.value = 'auto';
    if (patternVisible) enterIndexedMap();
    const {cardThreshold} = keyMapDetail(view.camera.scale, overviewScale);
    const minimum = Math.min(FULL_MAP_MAX_SCALE, cardThreshold * 1.04);
    view.camera = keyMapBlockCamera(block, view.svg.clientWidth, view.svg.clientHeight, minimum);
    view.transform();
    viewportChanged();
  }

  /** Transfer the point under the zoom gesture to the corresponding indexed file. */
  function zoomIntoIndexedMap([screenX, screenY], index) {
    const camera = view.camera;
    const block = closestPatternFile(pattern.data, pattern.frame,
      (screenX - camera.x) / camera.scale, (screenY - camera.y) / camera.scale);
    enterIndexedMap();
    const scale = indexedBands[index][0];
    view.camera = {scale, x: screenX - (block.x + block.width / 2) * scale,
      y: screenY - (block.y + block.height / 2) * scale};
    view.transform();
  }

  /** Identify the current camera band in either coordinate system. */
  function zoomBand() {
    if (patternVisible) return Number(view.camera.scale >= patternBands[1][0]);
    const detail = keyMapDetail(view.camera.scale, overviewScale, level.value);
    return detail.cards ? 4 : detail.index;
  }

  /** Step through one layer at a time and preserve the cursor anchor across the scene handoff. */
  function zoom(factor, anchor, event) {
    if (patternPending) return true;
    const direction = Math.sign(factor - 1);
    if (!direction) return true;
    const bands = patternVisible ? patternBands : indexedBands;
    const index = zoomBand();
    const scale = nextKeyMapZoomScale(bands[index], view.camera.scale, direction);
    if (event && !wheelZoom.step(event, direction, scale === null)) return true;
    if (!event) wheelZoom.reset();
    if (scale !== null) {
      view.camera = keyMapZoomCamera(view.camera, scale, anchor);
      view.transform();
      return true;
    }

    const next = index + direction;
    if (level.value === 'auto') {
      if (patternVisible && next === bands.length) {
        zoomIntoIndexedMap(anchor, 1);
        return true;
      }
      if (!patternVisible && pattern && next === 0) {
        showPattern(anchor);
        return true;
      }
    } else if (!patternVisible && (next < 3 || index < 3)) {
      return true;
    }
    if (bands[next]) {
      const target = direction > 0 ? bands[next][0] : bands[next].at(-1);
      view.camera = keyMapZoomCamera(view.camera, target, anchor);
      view.transform();
    }
    return true;
  }

  /** Move to the selected detail layer and keep it fixed until Auto is chosen. */
  function chooseLevel() {
    if (!layout || patternPending) return;
    wheelZoom.reset();
    const index = LEVELS.indexOf(level.value);
    const anchor = [view.svg.clientWidth / 2, view.svg.clientHeight / 2];
    if (pattern && index === 0 && !patternVisible) showPattern();
    else if (patternVisible && index > 0) zoomIntoIndexedMap(anchor, index);
    else if (!patternVisible && index >= 0) {
      view.camera = keyMapZoomCamera(view.camera, indexedBands[index][0], anchor);
      view.transform();
    }
    viewportChanged();
  }

  /** Enlarge a chosen block enough to enter its next level of detail. */
  function openBlock(block) {
    wheelZoom.reset();
    const {clientWidth: width, clientHeight: height} = view.svg;
    const detail = keyMapDetail(view.camera.scale, overviewScale);
    const next = Math.min(block.level + 1, 3);
    if (level.value !== 'auto') level.value = LEVELS[next];
    const minimum = detail.thresholds[next - 1] * 1.04;
    const maximum = (detail.thresholds[next] ?? detail.cardThreshold) * .95;
    view.camera = keyMapBlockCamera(block, width, height, minimum, maximum);
    view.transform();
  }

  /**
   * Navigate to a card unless this click only specifies a path endpoint.
   * @param {object} node Symbol in the current snapshot, with indexed world coordinates.
   * @param {boolean} direct Only direct neighbor visits extend the manual chain.
   */
  function focusNode(node, direct = true) {
    if (trace?.picking) {
      selectNode(node);
      return;
    }
    history.visit();
    wheelZoom.reset();
    if (patternVisible) enterIndexedMap();
    const {cardThreshold} = keyMapDetail(view.camera.scale, overviewScale);
    const scale = Math.min(FULL_MAP_MAX_SCALE, Math.max(1, cardThreshold * 1.04, view.camera.scale));
    level.value = 'auto';
    view.camera = {scale, x: view.svg.clientWidth / 2 - node.x * scale, y: view.svg.clientHeight / 2 - node.y * scale};
    view.transform();
    void inspectNode(node, null, '', extendTrail(node, direct ? current?.trail : []));
  }

  /** Keep reachability anchored while the camera or inspector moves. */
  function setRoot(focus) {
    clearTimeout(timer);
    viewportRequest?.controller.abort();
    viewportRequest = null;
    patternFocus?.controller.abort();
    patternFocus = null;
    root = focus;
    viewportChanged();
  }

  /** Select a file's key symbol while leaving all simulated coordinates and the camera in place. */
  function selectPatternFile(block) {
    const node = {ord: block.rootOrdinal, label: block.label, file: block.file, kind: 'Файл'};
    selectNode(node, block);
  }

  /**
   * Request the matching file IDs and, for a path, its exact file edges without replacing the pattern.
   * @param {object} focus Immutable traversal for the current snapshot.
   */
  async function readPatternFocus(focus) {
    const controller = new AbortController();
    const pending = patternFocus = {controller, focus};
    try {
      const data = await request(endpoint('pattern', traceParameters(focus)), undefined, {signal: controller.signal});
      if (patternFocus !== pending || data.snapshotId !== context?.snapshotId) return;
      pending.files = new Set(data.focusedFiles);
      if (data.focusedFileEdges) {
        pending.edges = new Set();
        for (const [from, to] of data.focusedFileEdges) {
          pending.edges.add(fileEdgeKey(from, to));
        }
      }
      pending.rootFile = data.rootFile;
      pending.dependencyCount = data.dependencyCount;
    } catch (error) {
      if (patternFocus !== pending || controller.signal.aborted) return;
      pending.error = error.message;
    }
    viewportChanged();
  }

  /** Use the raw symbol's ID when opening the snapshot source reader. */
  function sourceButton(node) {
    const source = el('button', 'Открыть исходник');
    source.type = 'button';
    source.addEventListener('click', () => openSource(node));
    return source;
  }

  /** Record view state without retaining the inspector or a spatial page. */
  function captureSelection() {
    if (!current) return null;
    return {...current, root, level: level.value, patternVisible, camera: {...view.camera},
      // While neighbors load the input is absent. A cleared input is a real edit.
      query: inspector.querySelector('#key-neighbor-search')?.value ?? current.query};
  }

  /**
   * Restore the selection and direct walk without running the pattern worker again.
   * @param {object} entry Local history entry for the current snapshot and camera.
   */
  function restoreSelection(entry) {
    wheelZoom.reset();
    if (entry.patternVisible !== patternVisible) {
      if (entry.patternVisible) showPattern();
      else enterIndexedMap();
    }
    level.value = entry.level;
    view.camera = entry.camera;
    view.transform();
    if (entry.root !== root) setRoot(entry.root);
    void inspectNode(entry.node, entry.block, entry.query, entry.trail);
  }

  /**
   * A map click normally starts a new traversal. While picking it completes a pinned pair.
   * @param {object} node Symbol or representative from the active snapshot.
   * @param {object|null} block Pattern file for an overview selection, otherwise null.
   */
  function selectNode(node, block = null) {
    const picking = trace?.picking;
    if (current && (picking || node.ord !== current.node.ord || block !== current.block)) history.visit();
    const next = picking ? {...root, target: {ord: node.ord, label: node.label}}
      : dependencyFocus(node, 'outgoing', root?.depth);
    setRoot(next);
    void inspectNode(node, block);
  }

  /**
   * Read a shortest path separately from the cropped viewport, including offscreen steps.
   * @param {object} focus Pinned endpoints and traversal settings.
   * @param {AbortSignal} signal Cancelled whenever the selection changes.
   * @returns {Promise<object>} Ordered path or a bounded search outcome.
   * @throws {Error} When the server cannot read this snapshot or sends another revision.
   */
  async function readPath(focus, signal) {
    const data = await request(endpoint('path', traceParameters(focus)), undefined, {signal});
    if (data.snapshotId !== context?.snapshotId) throw new Error(journeyLabels().stale);
    return data;
  }

  /**
   * Save a full selection on the server even when the current viewport contains few of its members.
   * @param {object} selection Title and either trace parameters or ordered manual ordinals.
   * @returns {Promise<string>} Local view ID for the immutable viewer.
   * @throws {Error} When the server rejects the selection or snapshot.
   */
  async function saveView(selection) {
    const url = '/projects/' + encodeURIComponent(context.repository) + '/map-key-view';
    const {view} = await request(url, {snapshotId: context.snapshotId, ...selection});
    onViewSaved?.();
    return view.id;
  }

  /**
   * Read the selected node's direct neighbors, ignoring responses for a past visit.
   * @param {object} node Symbol in the active snapshot.
   * @param {object|null} block File context for a pattern click.
   * @param {string} query Filter restored from the local navigation history.
   * @param {Array} trail Compact sequence of direct visits ending at this selection.
   */
  async function inspectNode(node, block = null, query = '', trail = extendTrail(node)) {
    current = {node, block, query, trail};
    selected = node.id;
    trace?.dispose();
    detailRequest?.abort();
    const controller = detailRequest = new AbortController();
    const title = el('h2', node.label);
    title.tabIndex = -1;
    const navigation = history.controls();
    const content = [navigation, title, el('p', node.kind, 'muted')];
    if (node.file) {
      content.push(el('p', node.file + (node.line ? `:${node.line}` : ''), 'muted'));
      if (!block && !node.id.startsWith('xlsx:')) content.push(sourceButton(node));
    }
    if (block) {
      const zoom = el('button', 'Приблизить к файлу');
      zoom.type = 'button';
      zoom.addEventListener('click', () => openPatternFile(block));
      content.push(zoom);
    }
    trace = tracePanel({node, initial: root, trail, change: setRoot, readPath, saveView,
      visitStep: step => focusNode(step, false)});
    content.push(trace.element);
    const links = el('div', 'Загружаем связи…');
    inspector.replaceChildren(...content, links);
    revealDetails();
    title.focus({preventScroll: true});
    (navigation.childElementCount ? navigation : title).scrollIntoView({block: 'nearest'});
    viewportChanged();
    try {
      const result = await request(endpoint('neighbors', {ordinal: node.ord}), undefined, {signal: controller.signal});
      if (controller !== detailRequest || result.snapshotId !== context?.snapshotId) return;
      if (block && result.node?.file) {
        const symbol = el('p', 'Ключевой узел · ' + result.node.label, 'key-map-representative');
        trace.element.before(symbol);
        if (!result.node.excel) trace.element.before(sourceButton(result.node));
      }
      if (result.node?.excel) trace.element.before(excelDetails(result.node));
      renderKeyNeighbors(links, result, focusNode, query);
    } catch (error) {
      if (controller === detailRequest && !controller.signal.aborted) links.textContent = error.message;
    }
  }

  /** Fetch a padded window once, and continue cropping its DOM to the exact screen. */
  async function readWindow(bounds, detail, focus) {
    const controller = new AbortController();
    const pending = viewportRequest = {controller, detail, bounds, focus};
    try {
      const parameters = {level: detail.level, cards: detail.cards, x: bounds.x, y: bounds.y,
        right: bounds.x + bounds.width, bottom: bounds.y + bounds.height};
      Object.assign(parameters, traceParameters(focus));
      const data = await request(endpoint('window', parameters), undefined, {signal: controller.signal});
      if (pending !== viewportRequest || data.snapshotId !== context?.snapshotId || focus !== root) return;
      const current = keyMapDetail(view.camera.scale, overviewScale, level.value);
      if (current.level !== detail.level || current.cards !== detail.cards) return;
      page = {bounds, detail, data, focus};
      viewportChanged();
    } catch (error) {
      if (pending === viewportRequest && !controller.signal.aborted) {
        status.textContent = error.message;
        trace?.report(undefined, error.message);
      }
    } finally {
      if (pending === viewportRequest) viewportRequest = null;
    }
  }

  /** Announce camera stops independently of the asynchronous window request. */
  function setZoomStatus(stage, band, suffix = '') {
    const step = keyMapZoomStep(band, view.camera.scale) + 1;
    const text = `${stage} · Масштаб ${step}/${band.length} · в снимке ${layout.nodeCount.toLocaleString('ru-RU')} узлов${suffix}`;
    if (status.textContent !== text) status.textContent = text;
  }

  /** Coalesce camera motion before rendering or replacing the buffered window. */
  function viewportChanged() {
    if (!layout || patternPending || frame) return;
    frame = requestAnimationFrame(() => {
      frame = null;
      const {camera, svg} = view;
      const area = cameraWindow(camera, svg.clientWidth, svg.clientHeight, 0);
      if (!area || !layer) return;
      if (patternVisible) {
        const index = zoomBand();
        if (root && patternFocus?.focus !== root) void readPatternFocus(root);
        trace?.report(patternFocus?.dependencyCount, patternFocus?.error);
        const focus = patternFocus?.files ? patternFocus : null;
        const fileLabels = index === 1;
        const count = paintPatternOverview(layer, pattern.data, pattern.frame, area, camera.scale,
          selectPatternFile, focus, fileLabels);
        const sampled = pattern.data.truncated ? ' · обзор по выбранным файлам' : '';
        const stage = fileLabels ? 'Узоры Тьюринга · имена файлов' : 'Узоры Тьюринга';
        setZoomStatus(stage, patternBands[index], ` · шаг ${pattern.frame.step}${sampled}`);
        caption.textContent = `В окне: ${count} файлов`;
        return;
      }
      const detail = keyMapDetail(camera.scale, overviewScale, level.value);
      const sameLevel = page?.detail.level === detail.level && page.detail.cards === detail.cards;
      const stage = detail.cards ? 'Карточки кода' : LEVEL_LABELS[detail.index];
      setZoomStatus(stage, indexedBands[detail.cards ? 4 : detail.index],
        sameLevel && page.data.truncated ? ' · Приблизьте для деталей' : '');
      const focus = root;
      const matchingTrace = sameLevel && page.focus === focus;
      trace?.report(matchingTrace ? page.data.dependencyCount : undefined);
      if (page) {
        const count = paintKeyMap(layer, page.data, area, camera.scale, page.detail.cards, selected, openBlock, selectNode,
          page.focus === focus && focus != null && page.data.dependencyCount !== undefined);
        let hint = '';
        if (!sameLevel) hint = ' · Загружаем слой';
        else if (page.data.truncated) hint = ' · Часть элементов свёрнута';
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
          && viewportRequest.focus === focus
          && contains(viewportRequest.bounds, area)) return;
      viewportRequest?.controller.abort();
      viewportRequest = null;
      timer = setTimeout(() => {
        const padded = cameraWindow(view.camera, svg.clientWidth, svg.clientHeight, 100);
        if (context && padded && focus === root) void readWindow(padded, detail, focus);
      }, 85);
    });
  }

  level.addEventListener('change', chooseLevel);
  return {start, stop, fit, viewportChanged};
}
