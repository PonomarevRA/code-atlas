import {el} from './dom.js';
import {createButton, createField} from './vendor/ag-design/index.js';

const GROUPS = [['incoming', 'Входящие'], ['outgoing', 'Исходящие']];

/** Disambiguate symbols with equal names through the snapshot's file and line. */
function peerRow({node, relation}, focusNode) {
  const item = el('li');
  const button = createButton({label: node.label || node.id, variant: 'quiet', onClick: () => focusNode(node)});
  button.classList.add('key-peer');
  const location = node.file && node.line ? node.file + ':' + node.line : node.file;
  const label = relation === 'formula_reference' ? 'Ссылка из формулы' : relation;
  const caption = [label, location].filter(Boolean).join(' · ');
  if (caption) button.append(el('span', caption, 'key-peer-location'));
  item.append(button);
  return {item, text: [node.label || node.id, caption].join(' ').toLowerCase()};
}

/** Filter the bounded response locally. Counts never imply that every edge was returned. */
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
  for (const [direction, label] of GROUPS) {
    const peers = result.neighbors.filter(peer => peer.direction === direction);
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
