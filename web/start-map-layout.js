import { FLOW_CARD } from './flow-card.js';
import { PATH_SPACING } from './path-spacing.js';

export const START_ENTRY_CARD = Object.freeze({ width: FLOW_CARD.width, height: 184 });

/** Reserve the entry lane before asynchronous discovery, so project cards do not jump. */
export function startMapFrame({ width = 1024, textScale = 1 } = {}) {
  const scale = Math.max(1, Math.min(3, Number(textScale) || 1));
  const horizontal = width >= (START_ENTRY_CARD.width + PATH_SPACING.horizontal + 300 + 32) * scale;
  const projectWidth = horizontal ? 300 * scale : Math.min(300 * scale, Math.max(168 * scale, width - 32));
  return { scale, horizontal, left: horizontal ? (START_ENTRY_CARD.width + PATH_SPACING.horizontal) * scale : 0,
    top: horizontal ? 0 : (START_ENTRY_CARD.height + PATH_SPACING.vertical) * scale,
    projectWidth, entryWidth: Math.min(START_ENTRY_CARD.width * scale, projectWidth) };
}
