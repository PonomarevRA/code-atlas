import {el} from './dom.js';
import {createButton} from './vendor/ag-design/index.js';

const HISTORY_LIMIT = 32;

/** Store only navigation landmarks for one snapshot, never graph windows or rendered controls. */
export function createKeyMapHistory(capture, restore) {
  const back = [], forward = [];

  /** Capture the camera at departure, including any pan or zoom after the last click. */
  function visit() {
    const previous = capture();
    if (!previous) return;
    back.push(previous);
    if (back.length > HISTORY_LIMIT) back.shift();
    forward.length = 0;
  }

  /** A return is reversible until the user starts a different branch. */
  function move(from, to) {
    if (!from.length) return;
    to.push(capture());
    restore(from.pop());
  }

  /** Announce destinations even if the two symbols share a name. */
  function controls() {
    const nav = el('nav', undefined, 'key-map-history');
    nav.setAttribute('aria-label', 'История узлов');
    for (const [from, to, label] of [[back, forward, 'Назад'], [forward, back, 'Вперёд']]) {
      const entry = from.at(-1);
      if (!entry) continue;
      const button = createButton({label, variant: 'quiet', onClick: () => move(from, to)});
      const {node} = entry;
      button.title = [node.label, node.file, node.line].filter(Boolean).join(' · ');
      button.setAttribute('aria-label', label + ' · ' + button.title);
      nav.append(button);
    }
    return nav;
  }

  /** Discard all references when the map closes or the snapshot changes. */
  function reset() {
    back.length = forward.length = 0;
  }
  return {visit, controls, reset};
}
