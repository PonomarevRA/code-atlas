import {el} from './dom.js';
import {createButton, createField} from './vendor/ag-design/index.js';
import {journeyLabels} from './key-map-journey-labels.js';

export const MAX_VIEW_NODES = 120;

/**
 * Capture a direct connection without retaining the scene or the surrounding graph.
 * @param {object} node Selected symbol, including the ordinal in this snapshot.
 * @param {Array} previous Ordered direct visits, empty when selecting a fresh start.
 * @returns {Array} Immutable trail with repeated visits and one extra entry to detect overflow.
 */
export function extendTrail(node, previous = []) {
  if (previous.length > MAX_VIEW_NODES) return previous;
  return [...previous, {ord: node.ord, label: node.label}];
}

/**
 * Keep the selection explicit when a direct visit and the highlighted subgraph differ.
 * @param {Array} trail Direct visits in order, including repeated ordinals.
 * @param {Function} save Persists a title and either a manual ordinal list or the active focus.
 * @returns {object} Disclosure and methods to refresh the focus and snapshot-derived node count.
 */
export function journeySaveForm(trail, save) {
  const labels = journeyLabels();
  const element = el('details', undefined, 'key-map-save');
  const mode = el('select');
  const modeLabel = el('label', labels.contents);
  modeLabel.append(mode);
  const title = createField({id: 'key-map-view-title', label: labels.title});
  const input = title.querySelector('input');
  input.maxLength = 200;
  const submit = createButton({label: labels.save, variant: 'primary', onClick: persist});
  const feedback = el('p');
  feedback.setAttribute('aria-live', 'polite');
  const hint = el('p', '', 'muted');
  const preview = el('ol');
  element.append(el('summary', labels.saveView), modeLabel, hint, preview, title, submit, feedback);
  let focus, count, pending = false, revision = 0;
  mode.addEventListener('change', updateSelection);

  /**
   * A path takes precedence over the trail. A manual walk takes precedence over its wider neighborhood.
   * @param {object|null} next Current immutable focus, or null after clearing the highlight.
   */
  function reset(next) {
    focus = next;
    count = undefined;
    mode.replaceChildren();
    if (trail.length > 1) mode.add(new Option(labels.visited, 'visited'));
    if (focus) {
      const kind = focus.target ? 'path' : 'neighborhood';
      mode.add(new Option(labels[kind], kind));
      if (focus.target) mode.value = kind;
    }
    modeLabel.hidden = mode.length < 2;
    element.hidden = !mode.length;
    updateSelection();
  }

  /**
   * Associate the form and any result link with one concrete selection.
   */
  function updateSelection() {
    revision++;
    feedback.replaceChildren();
    const manual = mode.value === 'visited';
    preview.hidden = !manual || trail.length > MAX_VIEW_NODES;
    if (!preview.hidden && !preview.childElementCount) {
      for (const step of trail) preview.append(el('li', step.label));
    }
    const start = manual ? trail[0].label : focus?.label;
    const end = manual ? trail.at(-1).label : focus?.target?.label;
    const names = [start, end].filter(Boolean).join(' · ');
    input.placeholder = names.slice(0, input.maxLength);
    updateAvailability();
  }

  /**
   * Disable saving while the path is unknown or a complete view exceeds the server limit.
   */
  function updateAvailability() {
    const manual = mode.value === 'visited';
    const size = manual ? trail.length : count;
    const tooLarge = size > MAX_VIEW_NODES;
    submit.disabled = pending || !size || tooLarge;
    let message = labels[mode.value] || '';
    if (size) message += ' · ' + size;
    if (tooLarge) message = manual ? labels.tooLong : labels.tooLarge;
    if (hint.textContent !== message) hint.textContent = message;
  }

  /**
   * Apply counts only for the current traversal, with the root included.
   * @param {number|undefined} total Visible and offscreen members, undefined until known.
   */
  function setCount(total) {
    if (total === count) return;
    count = total;
    updateAvailability();
  }

  /**
   * A completed save may refresh the global list even after the user changes focus.
   * Only the original selection may show its own result link or error.
   */
  async function persist() {
    if (submit.disabled) return;
    const owner = revision;
    pending = true;
    updateAvailability();
    feedback.textContent = labels.saving;
    try {
      const ordinals = mode.value === 'visited' ? trail.map(step => step.ord) : null;
      const id = await save(input.value.trim() || input.placeholder, ordinals);
      if (owner !== revision) return;
      const link = el('a', labels.open);
      link.href = '/view.html?id=' + encodeURIComponent(id);
      link.target = '_blank';
      link.rel = 'noopener';
      feedback.replaceChildren(link);
    } catch (error) {
      if (owner === revision) feedback.textContent = error.message;
    } finally {
      pending = false;
      updateAvailability();
    }
  }
  return {element, reset, setCount};
}

/**
 * Show direction and depth for saved journeys without treating a BFS neighborhood as an ordered path.
 * @param {object} journey Saved selection with an optional depth limit and ordered raw node IDs.
 * @param {Array} nodes Immutable cards stored in this view.
 * @returns {HTMLElement} A localized description with a collapsible list of path visits when applicable.
 */
export function savedJourney(journey, nodes) {
  const labels = journeyLabels();
  const summary = [labels[journey.kind]];
  if (journey.direction) {
    const fallback = journey.kind === 'path' ? labels.limit : labels.all;
    summary.push(labels[journey.direction], labels.depth + ' · ' + (journey.depth ?? fallback));
  }
  const section = el('section', undefined, 'key-map-saved-journey');
  section.append(el('p', summary.join(' · ')));
  if (journey.kind === 'neighborhood') return section;
  const details = el('details');
  const list = el('ol');
  const byId = new Map(nodes.map(node => [node.id, node]));
  for (const id of journey.nodeIds) {
    const node = byId.get(id);
    const file = node?.file || node?.source_file;
    const location = file && node.line ? file + ':' + node.line : file;
    list.append(el('li', [node?.label || id, location].filter(Boolean).join(' · ')));
  }
  details.append(el('summary', labels.order + ' · ' + journey.nodeIds.length), list);
  section.append(details);
  return section;
}
