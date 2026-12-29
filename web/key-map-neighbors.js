import {el} from './dom.js';
import {createButton, createField} from './vendor/ag-design/index.js';

const GROUPS = [['incoming', 'Входящие'], ['outgoing', 'Исходящие']];

/**
 * Merge identical directed neighbors in the loaded slice only, preserving first-seen order.
 * @param {Array} edges Bounded server rows, including parallel edges.
 * @returns {Array} Visible peer groups and their edge counts, independent of call-site availability.
 */
export function groupNeighbors(edges) {
  const groups = new Map();
  for (const edge of edges) {
    const key = JSON.stringify([edge.direction, edge.node.id, edge.relation]);
    const previous = groups.get(key);
    if (previous) previous.count++;
    else groups.set(key, {...edge, count: 1});
  }
  return Array.from(groups.values());
}

/**
 * Disambiguate symbols with equal names through the snapshot's file and line.
 * @param {object} group One directed relation to a specific peer.
 * @param {Function} focusNode Select this peer without changing its raw identity.
 * @returns {object} Rendered row and its filter text.
 */
function peerRow({node, relation, count}, focusNode) {
  const item = el('li');
  const button = createButton({label: node.label || node.id, variant: 'quiet', onClick: () => focusNode(node)});
  button.classList.add('key-peer');
  const location = node.file && node.line ? node.file + ':' + node.line : node.file;
  const label = relation === 'formula_reference' ? 'Ссылка из формулы' : relation;
  const repeated = count > 1 ? 'Рёбер в выборке · ' + count : '';
  const caption = [label, location, repeated].filter(Boolean).join(' · ');
  if (caption) button.append(el('span', caption, 'key-peer-location'));
  item.append(button);
  return {item, text: [node.label || node.id, caption].join(' ').toLowerCase()};
}

/**
 * Filter the bounded response locally. Heading counts describe visible peer rows.
 * @param {HTMLElement} container Inspector section.
 * @param {object} result Neighbor slice and per-direction truncation flags.
 * @param {Function} focusNode Visit a peer by its raw identity.
 * @param {string} query Previously applied search phrase.
 */
export function renderKeyNeighbors(container, result, focusNode, query = '') {
  container.className = 'key-neighbors';
  container.replaceChildren();
  if (!result.neighbors.length && !result.truncated) {
    container.append(el('p', 'У узла нет прямых связей.'));
    return;
  }
  const field = createField({id: 'key-neighbor-search', type: 'search', label: 'Поиск по прямым связям',
    placeholder: 'Имя, файл или связь'});
  const input = field.querySelector('input');
  input.value = query;
  const status = el('p', '', 'key-neighbor-status');
  status.setAttribute('role', 'status');
  container.append(field, status);
  const groups = [];
  const neighbors = groupNeighbors(result.neighbors);
  for (const [direction, label] of GROUPS) {
    const peers = neighbors.filter(peer => peer.direction === direction);
    const more = result.truncatedDirections?.includes(direction);
    if (!peers.length && !more) continue;
    const section = el('details');
    section.open = true;
    const summary = el('summary');
    const list = el('ul');
    const entries = [];
    for (const peer of peers) {
      const entry = peerRow(peer, focusNode);
      list.append(entry.item);
      entries.push(entry);
    }
    section.append(summary, list);
    container.append(section);
    groups.push({summary, label, entries, more});
  }

  /** Keep focus and disclosure state stable while the user edits the query. */
  function filter() {
    const query = input.value.trim().toLowerCase();
    let matches = 0;
    for (const {summary, label, entries, more} of groups) {
      let visible = 0;
      for (const {item, text} of entries) {
        item.hidden = !text.includes(query);
        if (!item.hidden) visible++;
      }
      matches += visible;
      const count = entries.length + (more ? '+' : '');
      summary.textContent = label + ' · ' + (query ? visible + ' из ' : '') + count;
    }
    const notice = result.truncated ? 'Поиск только в загруженной части связей.' : '';
    status.textContent = [query && (matches ? 'Найдено ' + matches : 'Совпадений нет.'), notice].filter(Boolean).join(' ');
  }
  input.addEventListener('input', filter);
  filter();
}
