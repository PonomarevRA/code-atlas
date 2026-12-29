import {el} from './dom.js';
import {createButton} from './vendor/ag-design/index.js';
import {routeLabels} from './key-map-route-labels.js';
import {callLocations, checkedLines} from './key-map-route-model.js';

/**
 * Keep search bounds separate from the completeness of the underlying graph.
 * @param {HTMLElement} parent Host of the result or negative search message.
 * @param {object} result Pinned path response with optional analysis metadata.
 */
export function appendAnalysis(parent, result) {
  const labels = routeLabels();
  const analysis = result.analysis;
  if (result.found && result.distance > 0) parent.append(el('p', labels.static));
  if (analysis?.status === 'partial' || analysis?.omittedEdges > 0) {
    const count = analysis.omittedEdges > 0 ? ' ' + labels.omitted + ' · ' + analysis.omittedEdges : '';
    parent.append(el('p', labels.partial + count));
  } else if (analysis?.status !== 'complete') parent.append(el('p', labels.coverage));
  if (analysis?.truncated) parent.append(el('p', labels.limit));
}

/**
 * Give one location a reversible, independent read. The path itself never retains source text.
 * @param {object} options Address, scope, labels and the snapshot-bound request callback.
 * @returns {object} Controls with an explicit close operation for Escape and step changes.
 */
function callDisclosure({location, candidate, snapshotId, readCall, labels}) {
  const title = (candidate ? labels.check : labels.show) + ' · ' + location.file + ':' + location.line;
  const button = createButton({label: title, onClick: toggle});
  button.setAttribute('aria-expanded', 'false');
  const excerpt = el('div', undefined, 'key-route-excerpt');
  excerpt.hidden = true;
  let request;

  /**
   * Discard sensitive text on collapse, even if the underlying transport ignores cancellation.
   * @param {boolean} restore Return focus to the exact call site for a keyboard close.
   * @returns {boolean} Whether a disclosure was open.
   */
  function close(restore = false) {
    if (!request) return false;
    request.abort();
    request = null;
    button.setAttribute('aria-expanded', 'false');
    excerpt.hidden = true;
    excerpt.replaceChildren();
    if (restore) button.focus();
    return true;
  }

  /**
   * Recheck all anchors on every reveal, including retries after a changed file.
   */
  async function toggle() {
    if (close(true)) return;
    const owner = request = new AbortController();
    const status = el('p', labels.loading);
    status.setAttribute('role', 'status');
    const content = el('div');
    const hide = createButton({label: labels.close, variant: 'quiet', onClick: () => close(true)});
    excerpt.replaceChildren(status, content, hide);
    excerpt.hidden = false;
    button.setAttribute('aria-expanded', 'true');
    try {
      const result = await readCall(location, owner.signal);
      if (owner !== request) return;
      const lines = checkedLines(result, location, snapshotId);
      if (!lines) {
        status.textContent = labels.changed;
        return;
      }
      status.textContent = labels.verified;
      const code = el('code');
      for (const [offset, text] of lines.entries()) {
        const number = result.startLine + offset;
        code.append(el(number === location.line ? 'mark' : 'span', number + '  ' + text));
      }
      content.append(code);
    } catch (error) {
      if (owner !== request) return;
      if (error.status === 409 || error.status === 413) {
        status.textContent = error.status === 409 ? labels.changed : labels.excerptLimit;
        return;
      }
      status.textContent = labels.unavailable;
      content.append(createButton({label: labels.retry, onClick: () => {
        close(true);
        void toggle();
      }}));
    }
  }
  return {button, excerpt, close};
}

/**
 * Keep a tentative edge distinct from an extracted one, including when both connect the same symbols.
 * @param {object} relation One relation on the directed pair.
 * @param {object} labels Locale of the current inspector.
 * @returns {string} Type and confidence without assuming a runtime call.
 */
function relationText(relation, labels) {
  const name = Object.hasOwn(labels.types, relation.relation) ? labels.types[relation.relation] : relation.relation;
  const parts = [name || labels.unknown];
  if (relation.candidate) parts.push(labels.candidate);
  if (relation.confidence === 'INFERRED') parts.push(labels.inferred);
  else if (relation.confidence === 'EXTRACTED') parts.push(labels.extracted);
  else parts.push(relation.confidence || labels.confidence);
  return parts.join(' · ');
}

/**
 * Render all kinds and all call sites in their original relation groups.
 * @param {HTMLElement} host Expanded step content.
 * @param {object} pair Actual source and target independent of the walk direction.
 * @param {object} options Snapshot, labels and callbacks.
 * @returns {Array} Active disclosures, for per-step cleanup.
 */
function renderRelations(host, pair, options) {
  const {labels} = options;
  const reasons = new Map([['ambiguous', labels.ambiguous], ['source-changed', labels.changed],
    ['source-unavailable', labels.unavailable], ['limit', labels.limit]]);
  const calls = [];
  for (const relation of pair.step.relations) {
    const group = el('div', undefined, 'key-route-relation');
    group.append(el('strong', relationText(relation, labels)));
    const locations = callLocations(relation, pair.source);
    for (const location of locations) {
      const control = callDisclosure({...options, location, candidate: relation.candidate});
      group.append(control.button, control.excerpt);
      calls.push(control);
    }
    if (!locations.length && relation.relation === 'calls') {
      group.append(el('p', reasons.get(relation.status) || labels.noLine));
    }
    if (locations.length && relation.unverified?.length) group.append(el('p', labels.unverified));
    host.append(group);
  }
  if (pair.step.truncated || pair.step.status === 'limit') host.append(el('p', labels.limit));
  else if (!pair.step.relations.length) host.append(el('p', labels.unknown));
  return calls;
}

/**
 * Use raw IDs to open the declaration. Map jumps keep their own history and camera return point.
 * @param {object} node The source or target declaration.
 * @param {string} role Localized direction label.
 * @param {object} options Existing map and source callbacks.
 * @returns {HTMLElement} A fully qualified endpoint even for same-name methods.
 */
function endpoint(node, role, {labels, visitStep, openDeclaration}) {
  const row = el('div', undefined, 'key-route-endpoint');
  const name = node.label || node.id;
  const address = node.line && node.file ? node.file + ':' + node.line : node.file || node.id;
  row.append(el('strong', role + ' · ' + name), el('span', address));
  const actions = el('div', undefined, 'key-route-actions');
  const jump = createButton({label: labels.symbol, variant: 'quiet', onClick: () => visitStep(node)});
  jump.setAttribute('aria-label', [labels.symbol, name, address].join(' · '));
  actions.append(jump);
  if (node.file && Number.isSafeInteger(node.line) && node.line > 0 && !node.id.startsWith('xlsx:')) {
    const open = createButton({label: labels.declaration, onClick: () => {
      open.focus({preventScroll: true});
      openDeclaration(node);
    }});
    open.setAttribute('aria-label', [labels.declaration, name, address].join(' · '));
    actions.append(open);
  }
  row.append(actions);
  return row;
}

/**
 * Expand only the chosen step. Build locations on demand and invalidate late reads when leaving it.
 * @param {Array} pairs Validated steps in traversal order.
 * @param {object} options Snapshot, highlight, navigation callbacks and optional history return.
 * @returns {object} Ordered step list with map visibility feedback and focus restoration.
 */
export function routeInspector(pairs, options) {
  const labels = routeLabels();
  const controls = {...options, labels};
  const element = el('ol', undefined, 'key-route');
  const visibility = el('p', '', 'key-route-visibility');
  let active;
  for (const pair of pairs) {
    const {source, target, step, index} = pair;
    const item = el('li');
    const name = (index + 1) + ' · ' + (source.label || source.id) + ' → ' + (target.label || target.id);
    const button = createButton({label: name, variant: 'quiet', onClick: () => select(pair, button)});
    button.classList.add('key-route-step');
    button.setAttribute('aria-expanded', 'false');
    const kinds = [];
    for (const relation of step.relations) kinds.push(relationText(relation, labels));
    button.append(el('span', kinds.join(' / ') || labels.unknown, 'key-route-summary'));
    if (source.label === target.label && source.file && target.file) {
      button.append(el('span', source.file + ' → ' + target.file, 'key-route-address'));
    }
    item.append(button);
    element.append(item);
    if (options.restore === index) select(pair, button, true);
  }

  /**
   * Stop reads when the parent panel is being replaced. Never move a different map's camera.
   */
  function dispose() {
    if (!active) return;
    for (const call of active.calls) call.close();
    active.button.setAttribute('aria-expanded', 'false');
    active.button.removeAttribute('aria-current');
    active.detail.remove();
    active = null;
  }

  /**
   * Preserve the trigger so Space, Enter, Escape and pointer selection have the same return target.
   * @param {object} pair Pair to expand or collapse.
   * @param {HTMLButtonElement} button Persistent disclosure trigger.
   * @param {boolean} restore True on a history visit, to retain the restored camera.
   */
  function select(pair, button, restore = false) {
    const collapse = active?.button === button;
    dispose();
    options.highlight(collapse ? null : pair, restore);
    if (collapse) return;
    button.setAttribute('aria-expanded', 'true');
    button.setAttribute('aria-current', 'step');
    const detail = el('div', undefined, 'key-route-detail');
    visibility.textContent = '';
    detail.append(visibility);
    const calls = renderRelations(detail, pair, controls);
    detail.append(endpoint(pair.target, labels.to, controls), endpoint(pair.source, labels.from, controls));
    button.after(detail);
    active = {button, detail, calls};
    if (!restore) button.scrollIntoView({block: 'start'});
  }

  /**
   * Close the focused excerpt before collapsing the current step.
   * @returns {boolean} Whether the route handled Escape.
   */
  function escape() {
    if (!active) return false;
    const focused = document.activeElement;
    for (const call of active.calls) {
      if ((call.button === focused || call.excerpt.contains(focused)) && call.close(true)) return true;
    }
    const {button} = active;
    dispose();
    options.highlight(null);
    button.focus();
    return true;
  }

  /**
   * Explain why a selected pair or link is absent in the current viewport.
   * @param {string} reason Localized message key, empty when all three shapes are visible.
   */
  function report(reason) {
    const text = labels[reason] || '';
    if (visibility.textContent !== text) visibility.textContent = text;
  }
  return {element, dispose, escape, report, focus: () => active?.button.focus()};
}
