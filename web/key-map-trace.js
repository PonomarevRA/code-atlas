import {el} from './dom.js';
import {createButton} from './vendor/ag-design/index.js';
import {journeySaveForm, MAX_VIEW_NODES} from './key-map-journey.js';
import {journeyLabels} from './key-map-journey-labels.js';
import {appendAnalysis, routeInspector} from './key-map-route.js';
import {routeLabels} from './key-map-route-labels.js';
import {routeSteps} from './key-map-route-model.js';

/**
 * Capture traversal settings independently of a mutable viewport or inspector.
 * @param {object} node Start symbol or pattern representative.
 * @param {string} direction Outgoing dependencies by default, or incoming dependents.
 * @param {number|null} depth Edge limit, zero for the root only, null for the server default.
 * @returns {object} Immutable focus suitable for the local navigation history.
 */
export function dependencyFocus(node, direction = 'outgoing', depth = null) {
  return {ord: node.ord, label: node.label, direction, depth};
}

/**
 * Use the same traversal on every projection and in the saved view.
 * @param {object|null} focus Optional anchor, target, direction and depth.
 * @returns {object} Query fields, retaining zero as a valid ordinal and depth.
 */
export function traceParameters(focus) {
  if (!focus) return {};
  const values = {dependencyRoot: focus.ord, dependencyDirection: focus.direction};
  if (focus.depth != null) values.dependencyDepth = focus.depth;
  if (focus.target) values.dependencyTarget = focus.target.ord;
  return values;
}

/**
 * Build step links in traversal order, including distinct locations for equal names.
 * @param {Array} nodes Server-ordered symbols including the two endpoints.
 * @param {Function} visitStep Navigate to a symbol without starting a new trace.
 * @returns {HTMLOListElement} Ordered list containing only text from the snapshot.
 */
function pathSteps(nodes, visitStep) {
  const list = el('ol', undefined, 'key-map-path-steps');
  for (const node of nodes) {
    const item = el('li');
    const button = createButton({label: node.label || node.id, variant: 'quiet', onClick: () => visitStep(node)});
    const location = node.file && node.line ? node.file + ':' + node.line : node.file;
    if (location) button.append(el('span', location, 'key-peer-location'));
    item.append(button);
    list.append(item);
  }
  return list;
}

/**
 * Manage one inspector's direction, depth, endpoint picker and save controls.
 * @param {object} options Current node and trail, immutable focus, traversal and persistence callbacks.
 * @returns {object} Inspector controls, selection mode, viewport feedback and pending path cancellation.
 */
export function tracePanel({node, initial, trail, change, readPath, saveView, visitStep, evidence}) {
  const labels = journeyLabels();
  const messages = routeLabels();
  const element = el('section', undefined, 'key-map-trace');
  const buttons = el('div', undefined, 'key-map-directions');
  buttons.setAttribute('role', 'group');
  buttons.setAttribute('aria-label', labels.direction);
  const depthLabel = el('label', labels.depth, 'key-map-depth');
  const depth = el('select');
  depth.add(new Option(labels.all, ''));
  depth.add(new Option(labels.rootOnly, '0'));
  for (let n = 1; n < MAX_VIEW_NODES; n++) depth.add(new Option(String(n), String(n)));
  depthLabel.append(depth);
  const status = el('p');
  status.setAttribute('role', 'status');
  const actions = el('div', undefined, 'key-map-trace-actions');
  const clear = createButton({label: labels.clear, variant: 'quiet', onClick: () => select(null)});
  const togglePath = createButton({label: labels.path, onClick: togglePicker});
  const route = el('div', undefined, 'key-map-path');
  route.setAttribute('aria-live', 'polite');
  const option = el('label', undefined, 'key-route-option');
  const enabled = el('input');
  enabled.type = 'checkbox';
  enabled.checked = evidence.preference.enabled;
  option.append(enabled, el('span', messages.toggle));
  enabled.addEventListener('change', () => {
    evidence.preference.enabled = enabled.checked;
    evidence.highlight(null);
    refresh();
  });
  const controls = new Map();
  let inspection;
  let restore = evidence.restore;
  let focus = initial;
  let picking = false;
  let failed = false;
  let request;
  const form = journeySaveForm(trail, (title, ordinals) => {
    const selection = ordinals ? {ordinals} : traceParameters(focus);
    return saveView({title, ...selection});
  });
  for (const direction of ['incoming', 'outgoing']) {
    const button = createButton({label: labels[direction], onClick: () => chooseDirection(direction)});
    controls.set(direction, button);
    buttons.append(button);
  }
  depth.addEventListener('change', () => {
    const limit = depth.value === '' ? null : Number(depth.value);
    select({...focus, depth: limit}, picking);
  });
  actions.append(togglePath, clear);
  element.append(el('h3', labels.heading), buttons, depthLabel, status, actions, option, route, form.element);

  /**
   * Re-anchor a normal traversal on the visited peer, but keep both endpoints while adjusting a path.
   * @param {string} direction Traversal direction selected in the inspector.
   */
  function chooseDirection(direction) {
    if (focus?.direction === direction && (focus.ord === node.ord || focus.target) && !failed) return;
    const next = focus?.target ? {...focus, direction} : dependencyFocus(node, direction, focus?.depth);
    select(next, picking);
  }

  /**
   * Pin the currently inspected symbol as the start. Closing a path restores its neighborhood.
   */
  function togglePicker() {
    if (focus?.target || picking) {
      select(dependencyFocus(focus, focus.direction, focus.depth));
    } else {
      select(dependencyFocus(node, focus?.direction, focus?.depth), true);
    }
  }

  /**
   * Update local controls before requesting a projection. A hidden clear button cannot keep focus.
   * @param {object|null} next New traversal, or null to remove highlighting.
   * @param {boolean} chooseTarget Whether the next map or direct-neighbor click will finish a pair.
   */
  function select(next, chooseTarget = false) {
    const previous = focus;
    restore = null;
    evidence.highlight(null);
    focus = next;
    picking = chooseTarget;
    failed = false;
    refresh();
    change(next);
    if (!focus) controls.get(previous.direction).focus();
  }

  /**
   * Keep the chosen anchor visible when the inspector has moved to another symbol.
   */
  function refresh() {
    dispose();
    for (const [direction, button] of controls) {
      const active = focus?.direction === direction && (focus.ord === node.ord || !!focus.target);
      button.setAttribute('aria-pressed', String(active));
    }
    clear.hidden = !focus;
    option.hidden = !picking && !focus?.target;
    depth.disabled = !focus;
    depth.value = focus?.depth ?? '';
    depth.options[0].text = focus?.target || picking ? labels.limit : labels.all;
    const action = focus?.target ? labels.exit : labels.path;
    togglePath.querySelector('.ag-nav__label').textContent = picking ? labels.cancel : action;
    togglePath.setAttribute('aria-pressed', String(picking || !!focus?.target));
    status.textContent = focus ? labels.counting : labels.off;
    route.replaceChildren();
    form.reset(focus);
    if (picking) {
      route.append(el('p', labels.choose));
      form.element.hidden = true;
    }
    if (focus?.target) {
      const arrow = focus.direction === 'incoming' ? ' ← ' : ' → ';
      status.textContent = labels[focus.direction] + ' · ' + focus.label + arrow + focus.target.label;
      void showPath(focus);
    }
  }

  /**
   * Ignore late paths, including completions after an aborted request.
   * @param {object} pair Pinned traversal settings and target.
   */
  async function showPath(pair) {
    const controller = request = new AbortController();
    route.textContent = labels.searching;
    try {
      const result = await readPath(pair, controller.signal, enabled.checked);
      if (controller.signal.aborted) return;
      // Only advance focus from the freshly selected endpoint. A slow response must not steal it.
      const opening = enabled.checked && document.activeElement === evidence.title;
      if (opening && restore == null) {
        enabled.focus({preventScroll: true});
        togglePath.scrollIntoView({block: 'start'});
      }
      if (!result.found) {
        const atLimit = pair.depth == null || pair.depth === MAX_VIEW_NODES - 1;
        const none = enabled.checked ? messages.none : labels['no-path'];
        let message = none;
        if (result.status === 'depth-exhausted') message = atLimit ? labels.depthLimit : labels[result.status];
        if (result.status === 'budget-exhausted') message = labels[result.status];
        route.replaceChildren(el('p', message));
        if (enabled.checked) appendAnalysis(route, result);
        return;
      }
      route.replaceChildren(el('p', labels.path + ' · ' + labels.steps + ' ' + result.distance));
      const pairs = enabled.checked && routeSteps(result, pair);
      if (enabled.checked) appendAnalysis(route, result);
      if (pairs?.length) {
        inspection = routeInspector(pairs, {...evidence, visitStep, restore});
        route.append(inspection.element);
        if (opening && restore != null) inspection.focus();
      } else {
        if (enabled.checked) route.append(el('p', pairs ? messages.same : messages.legacy));
        route.append(pathSteps(result.nodes, visitStep));
      }
      restore = null;
      form.setCount(result.nodes.length);
    } catch (error) {
      if (!controller.signal.aborted) {
        failed = true;
        route.textContent = error.message;
      }
    }
  }

  /**
   * Show the server's unique reachability count. The save limit includes the anchor.
   * @param {number|undefined} count Unique reached nodes excluding the root, if known.
   * @param {string} error Current projection error, if one occurred.
   */
  function report(count, error) {
    if (!focus) return;
    if (error) failed = true;
    if (focus.target) {
      if (error) status.textContent = error;
      return;
    }
    const total = count === undefined ? '…' : count.toLocaleString(document.documentElement.lang || 'ru-RU');
    const message = error || [labels[focus.direction], focus.label, total].join(' · ');
    if (status.textContent !== message) status.textContent = message;
    if (count !== undefined) form.setCount(count + 1);
  }

  /**
   * Stop pending path reads when leaving the selection or changing the traversal.
   */
  function dispose() {
    request?.abort();
    request = null;
    inspection?.dispose();
    inspection = null;
  }
  refresh();
  return {element, report, dispose, get picking() { return picking; },
    escape: () => inspection?.escape(), visibility: reason => inspection?.report(reason)};
}
