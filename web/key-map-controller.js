import { el } from './dom.js';
import { excelDetails } from './excel-details.js';
import { dependencyFocus, tracePanel, traceParameters } from './key-map-trace.js';
import { createKeyMapHistory } from './key-map-history.js';
import { extendTrail } from './key-map-journey.js';
import { journeyLabels } from './key-map-journey-labels.js';
import { routeCamera, routePreference, stepVisibility } from './key-map-route-model.js';
import { renderKeyNeighbors } from './key-map-neighbors.js';
import { paintKeyMap, svgElement } from './key-map-scene.js';
import { closestPatternFile, fileEdgeKey, paintPatternOverview } from './key-map-pattern-scene.js';
import { preparePatternOverview } from './key-map-pattern-progress.js';
import { createKeyMapWheelZoom, FULL_MAP_MAX_SCALE, keyMapZoomBand, keyMapZoomCamera,
  keyMapZoomStep, nextKeyMapZoomScale } from './key-map-zoom.js';
import { createKeyMapCard } from './key-map-card.js';
import { keyMapPointer } from './key-map-pointer.js';
import { cameraWindow } from './svg-viewport.js';

const LEVELS = ['projects', 'areas', 'files', 'symbols'];
const LEVEL_LABELS = ['Проекты', 'Группы', 'Файлы', 'Точки символов'];
const PATTERN_FILE_ZOOM = 1.55;
const PATTERN_INDEX_ZOOM = 7;

/** Switch detail on zoom while retaining an overview even for a very small project. */
export function keyMapDetail(scale, overviewScale, chosen = 'auto') {
  const groups = Math.max(.026, overviewScale * 1.08);
  const files = Math.max(.095, groups * 1.4);
  const symbols = Math.max(.29, files * 1.4);
  const labelThreshold = Math.max(.63, symbols * 1.4);
  const thresholds = [groups, files, symbols];
  const index = chosen === 'auto' ? thresholds.filter(threshold => scale >= threshold).length : LEVELS.indexOf(chosen);
  return {level: LEVELS[index], index, thresholds, labelThreshold, labels: index === 3 && scale >= labelThreshold};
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
  let context, layout, scene, layer, page, preparation, viewportRequest, detailRequest, timer, frame, selected;
  let root, trace, current, pointer, preference;
  const history = createKeyMapHistory(captureSelection, restoreSelection);
  let pattern, patternPending, patternVisible, patternCamera, patternBands, patternFocus;
  let indexedBands;
  let overviewScale = .000001;
  const wheelZoom = createKeyMapWheelZoom();
  const card = createKeyMapCard(view, () => { current.cardOpen = false; });

  /** Keyboard selection moves focus into the inspector, so listen on both map surfaces. */
  function onEscape(event) {
    if (event.key !== 'Escape' || event.defaultPrevented || event.target.closest('input, textarea, select')) return;
    if (trace?.escape()) {
      event.preventDefault();
      return;
    }
    if (current?.cardOpen && view.viewport.querySelector('.key-map-card')) card.close();
    else clearSelection();
  }

  /** Leave the camera, map and history intact while retiring the current traversal. */
  function clearSelection() {
    if (!current) return;
    history.visit();
    detailRequest?.abort();
    trace?.dispose();
    card.hide();
    detailRequest = current = selected = trace = null;
    setRoot(null);
    showHint();
    view.svg.focus({preventScroll: true});
  }

  /** Explain the two independent actions without adding permanent map controls. */
  function showHint() {
    inspector.replaceChildren(el('h2', 'Вся карта'), el('p',
      'Нажмите на точку, чтобы увидеть связи. Нажмите на пустое место, чтобы снять выбор.', 'muted'));
  }

  /** Build a snapshot-pinned endpoint for the currently displayed repository. */
  function endpoint(name, values = {}) {
    const params = new URLSearchParams({snapshotId: context.snapshotId, ...values});
    return `/projects/${encodeURIComponent(context.repository)}/map-key-${name}?${params}`;
  }

  /**
   * Cancel active reads and release the spatial scene before another view takes the shared camera.
   */
  function stop() {
    pointer?.dispose();
    pointer = null;
    card.hide();
    view.svg.removeEventListener('keydown', onEscape);
    inspector.removeEventListener('keydown', onEscape);
    trace?.dispose();
    preparation?.abort();
    viewportRequest?.controller.abort();
    detailRequest?.abort();
    patternFocus?.controller.abort();
    clearTimeout(timer);
    if (frame) cancelAnimationFrame(frame);
    scene?.replaceChildren();
    scene?.remove();
    view.virtualMapBounds = null;
    if (view.onZoomRequest === zoom) view.onZoomRequest = null;
    wheelZoom.reset();
    context = layout = scene = layer = page = preparation = viewportRequest = detailRequest = frame = selected = null;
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
    preference = routePreference(next?.repository);
    caption.textContent = '';
    view.render([], [], null, [], null, null, new Map());
    showHint();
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
      pointer = keyMapPointer(view.svg, viewportChanged, clearSelection);
      view.onZoomRequest = zoom;
      view.svg.addEventListener('keydown', onEscape);
      inspector.addEventListener('keydown', onEscape);
      // SvgViewport can remount any direct child. Register one stable scene for the
      // snapshot and keep both the replaceable geometry and transient preview inside.
      scene = svgElement('g', {'data-viewport-content': ''});
      layer = svgElement('g', {class: 'key-map-world'});
      scene.append(layer);
      view.viewport.append(scene);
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
      patternBands = [keyMapZoomBand(fitScale, labelScale), keyMapZoomBand(labelScale, fitScale * PATTERN_INDEX_ZOOM, true)];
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
    card.hide();
    view.virtualMapBounds = layout.bounds;
    view.fit();
    overviewScale = view.camera.scale;
    const {thresholds, labelThreshold} = keyMapDetail(overviewScale, overviewScale);
    const starts = [overviewScale, ...thresholds, labelThreshold];
    indexedBands = starts.map((start, index) => keyMapZoomBand(start,
      starts[index + 1] ?? FULL_MAP_MAX_SCALE, start === labelThreshold));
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
    const {labelThreshold} = keyMapDetail(view.camera.scale, overviewScale);
    const minimum = Math.min(FULL_MAP_MAX_SCALE, labelThreshold * 1.04);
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
    return detail.labels ? 4 : detail.index;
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
    const maximum = (detail.thresholds[next] ?? detail.labelThreshold) * .95;
    view.camera = keyMapBlockCamera(block, width, height, minimum, maximum);
    view.transform();
  }

  /**
   * Navigate to a card unless this click only specifies a path endpoint.
   * @param {object} node Symbol in the current snapshot, with indexed world coordinates.
   * @param {boolean} direct Only direct neighbor visits extend the manual chain.
   */
  function focusNode(node, direct = true, landmark = false) {
    if (!landmark && trace?.picking) {
      selectNode(node);
      return;
    }
    history.visit();
    if (landmark) setRoot(null);
    wheelZoom.reset();
    if (patternVisible) enterIndexedMap();
    const {labelThreshold} = keyMapDetail(view.camera.scale, overviewScale);
    const scale = Math.min(FULL_MAP_MAX_SCALE, Math.max(1, labelThreshold * 1.04, view.camera.scale));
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

  /** Select a real representative in place. Older window responses only support drill-down. */
  function selectRepresentative(block, {x, y}) {
    if (!Number.isSafeInteger(block.rootOrdinal)) return openBlock(block);
    const node = {x, y, ord: block.rootOrdinal, label: block.label, file: block.file,
      kind: ['Проект', 'Группа', 'Файл'][block.level] || 'Файл'};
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
    const {step, ...selection} = current;
    return {...selection, stepIndex: step?.index, root, level: level.value, patternVisible, camera: {...view.camera},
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
    void inspectNode(entry.node, entry.block, entry.query, entry.trail, entry.cardOpen, entry);
  }

  /**
   * A map click normally starts a new traversal. While picking it completes a pinned pair.
   * @param {object} node Symbol or representative from the active snapshot.
   * @param {object|null} block Selected project, group or file, absent for a symbol.
   */
  function selectNode(node, block = null) {
    const picking = trace?.picking;
    if (!picking && current?.cardOpen && node.ord === selected && current.block?.id === block?.id) {
      clearSelection();
      return;
    }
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
   * @param {boolean} includeSteps Request optional evidence only when enabled for this project.
   * @returns {Promise<object>} Ordered path or a bounded search outcome.
   * @throws {Error} When the server cannot read this snapshot or sends another revision.
   */
  async function readPath(focus, signal, includeSteps) {
    const parameters = traceParameters(focus);
    if (includeSteps) parameters.includeSteps = true;
    const data = await request(endpoint('path', parameters), undefined, {signal});
    if (data.snapshotId !== context?.snapshotId) throw new Error(journeyLabels().stale);
    return data;
  }

  /**
   * Keep project files out of the request. The server checks the edge against its own snapshot.
   * @param {object} site Captured call in the current path.
   * @param {AbortSignal} signal Cancelled on collapse or inspector replacement.
   * @returns {Promise<object>} Bounded excerpt and its exact anchors.
   * @throws {Error} When the snapshot or source cannot be checked.
   */
  function readCall({edgeOrdinal, nodeId, line, sourceHash}, signal) {
    const url = '/projects/' + encodeURIComponent(context.repository) + '/map-key-source';
    return request(url, {snapshotId: context.snapshotId, edgeOrdinal, nodeId, line, sourceHash}, {signal});
  }

  /**
   * Move only when necessary on the symbol layer. Never apply symbol coordinates to the file pattern.
   * @param {object|null} pair Current directed step, or null when leaving the disclosure.
   * @param {boolean} restore A history navigation already set the exact camera.
   */
  function highlight(pair, restore = false) {
    if (!current || (!pair && !current.step)) return;
    current.step = pair;
    const detail = keyMapDetail(view.camera.scale, overviewScale, level.value);
    const symbols = !patternVisible && detail.level === 'symbols';
    let camera = view.camera;
    if (!pair) {
      if (symbols && current.beforeStep && current.beforeStep.scale === camera.scale) camera = current.beforeStep;
      current.beforeStep = null;
    } else if (symbols && !restore) {
      camera = routeCamera(view.camera, view.svg, pair);
      if (camera !== view.camera) current.beforeStep ??= {...view.camera};
    }
    if (camera !== view.camera) {
      view.camera = camera;
      view.transform();
    }
    viewportChanged();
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
   * Opening Details can cover the clicked point on the right. Move only the clipped
   * point inside the new viewport, leaving scale, ordinary pan and visible clicks alone.
   * @param {object} node Coordinates in the active projection, not the representative's file layout.
   */
  function revealSelection(node) {
    const {svg, camera} = view;
    const width = svg.clientWidth;
    const x = node.x * camera.scale + camera.x;
    revealDetails();
    const available = svg.clientWidth;
    if (!Number.isFinite(x) || !available || available >= width || x < available || x > width) return;
    // Leave room for the focus ring. This adjustment runs only once per selection.
    view.camera = {...camera, x: camera.x + available - x - 16};
    view.transform();
  }

  /**
   * Read the selected node's direct neighbors, ignoring responses for a past visit.
   * @param {object} node Symbol in the active snapshot.
   * @param {object|null} block Source block when a representative dot was clicked.
   * @param {string} query Filter restored from the local navigation history.
   * @param {Array} trail Compact sequence of direct visits ending at this selection.
   * @param {boolean} cardOpen Restore preview visibility along with the camera on history navigation.
   * @param {object|null} entry History destination for a previously expanded step.
   */
  async function inspectNode(node, block = null, query = '', trail = extendTrail(node), cardOpen = true, entry = null) {
    current = {node, block, query, trail, cardOpen, beforeStep: entry?.beforeStep};
    selected = node.ord;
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
      const names = ['Открыть проект', 'Открыть группу', 'Приблизить к файлу'];
      const zoom = el('button', names[block.level] || names[2]);
      zoom.type = 'button';
      zoom.addEventListener('click', () => {
        if (block.level < 2) openBlock(block);
        else openPatternFile(block);
      });
      content.push(zoom);
    }
    trace = tracePanel({node, initial: root, trail, change: focus => {
      selected = focus ? node.ord : null;
      if (!focus) current.cardOpen = false;
      setRoot(focus);
    }, readPath, saveView, evidence: {snapshotId: context.snapshotId, preference, readCall, highlight, title,
      restore: entry?.stepIndex, openDeclaration: declaration => openSource(declaration, context)},
      visitStep: step => focusNode(step, false)});
    content.push(trace.element);
    const links = el('div', 'Загружаем связи…');
    inspector.replaceChildren(...content, links);
    revealSelection(node);
    title.focus({preventScroll: true});
    (navigation.childElementCount ? navigation : title).scrollIntoView({block: 'nearest'});
    viewportChanged();
    try {
      const result = await request(endpoint('neighbors', {ordinal: node.ord}), undefined, {signal: controller.signal});
      if (controller !== detailRequest || result.snapshotId !== context?.snapshotId) return;
      if (block && result.node) {
        current.representative = result.node;
        viewportChanged();
      }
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
      const parameters = {level: detail.level, x: bounds.x, y: bounds.y,
        right: bounds.x + bounds.width, bottom: bounds.y + bounds.height};
      Object.assign(parameters, traceParameters(focus));
      const data = await request(endpoint('window', parameters), undefined, {signal: controller.signal});
      if (pending !== viewportRequest || data.snapshotId !== context?.snapshotId || focus !== root) return;
      const current = keyMapDetail(view.camera.scale, overviewScale, level.value);
      if (current.level !== detail.level) return;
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
      if (pointer?.held()) return;
      const {camera, svg} = view;
      const area = cameraWindow(camera, svg.clientWidth, svg.clientHeight, 0);
      if (!area || !layer) return;
      // A preview must not obscure a potential path endpoint while the user is picking it.
      const step = current?.step;
      const anchor = step ? null : selected;
      const preview = current?.cardOpen && !trace?.picking && !step ? current.representative || current.node : null;
      if (patternVisible) {
        const index = zoomBand();
        if (root && patternFocus?.focus !== root) void readPatternFocus(root);
        trace?.report(patternFocus?.dependencyCount, patternFocus?.error);
        const focus = patternFocus?.files ? {...patternFocus, step} : null;
        const fileLabels = index === 1;
        const {shown, total} = paintPatternOverview(layer, pattern.data, pattern.frame, area, camera.scale,
          selectRepresentative, focus, fileLabels, anchor, camera.scale / patternBands[0][0]);
        if (step) trace.visibility(stepVisibility(step, layer, 'files', area));
        card.paint(layer, preview, area, camera.scale, current?.block?.id);
        const sampled = pattern.data.truncated ? ' · обзор по выбранным файлам' : '';
        const stage = fileLabels ? 'Узоры Тьюринга · имена файлов' : 'Узоры Тьюринга';
        setZoomStatus(stage, patternBands[index], ` · шаг ${pattern.frame.step}${sampled}`);
        caption.textContent = shown === total ? `В окне: ${total} файлов`
          : `Показано ${shown} из ${total} файлов в окне · приближайте для деталей`;
        return;
      }
      const detail = keyMapDetail(camera.scale, overviewScale, level.value);
      const sameLevel = page?.detail.level === detail.level;
      const stage = detail.labels ? 'Имена символов' : LEVEL_LABELS[detail.index];
      setZoomStatus(stage, indexedBands[detail.labels ? 4 : detail.index],
        sameLevel && page.data.truncated ? ' · Приблизьте для деталей' : '');
      const focus = root;
      const matchingTrace = sameLevel && page.focus === focus;
      trace?.report(matchingTrace ? page.data.dependencyCount : undefined);
      if (page) {
        const count = paintKeyMap(layer, page.data, area, camera.scale, detail.labels, anchor, openBlock, selectNode, selectRepresentative,
          page.focus === focus && focus != null && page.data.dependencyCount !== undefined, matchingTrace ? step : null);
        if (step) trace.visibility(stepVisibility(step, layer, detail.level, area));
        card.paint(layer, preview, area, camera.scale, current?.block?.id);
        let hint = '';
        if (!sameLevel) hint = ' · Загружаем слой';
        else if (page.data.truncated) hint = ' · Часть элементов свёрнута';
        else if (page.data.edgesTruncated) hint = ' · Часть связей свёрнута';
        caption.textContent = `В окне: ${count}${hint}`;
      } else {
        caption.textContent = '';
        layer.replaceChildren();
        card.hide();
      }
      clearTimeout(timer);
      if (matchingTrace && contains(page.bounds, area)) {
        viewportRequest?.controller.abort();
        viewportRequest = null;
        return;
      }
      if (viewportRequest?.detail.level === detail.level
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
  /** Jump only after checking the indexed coordinates against the selected snapshot and raw symbol. */
  async function focusLandmark(item, isCurrent, closeOverview) {
    const owner = context;
    if (!owner || item.snapshotId !== owner.snapshotId || !Number.isSafeInteger(item.ordinal)) return false;
    const data = await request(endpoint('neighbors', {ordinal: item.ordinal}));
    if (owner !== context || !isCurrent()) return false;
    const node = data.node;
    if (data.snapshotId !== owner.snapshotId || node?.id !== item.nodeId ||
        node.file !== item.file || node.line !== item.line) {
      throw new Error('Ориентир не совпал с узлом карты. Обновите обзор проекта.');
    }
    if (!layout || !layer || patternPending) {
      throw new Error('Полная карта ещё готовится. Повторите переход после её загрузки.');
    }
    closeOverview();
    focusNode(node, false, true);
    return true;
  }

  return {start, stop, fit, viewportChanged, focusLandmark};
}
