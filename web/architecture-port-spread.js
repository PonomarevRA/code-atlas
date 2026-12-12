const PORT_SPACING = 10;
const PORT_MARGIN = 8;

/** Choose a rectangular side by the same normalized ray used by the topology renderer. */
function topologySide(point, toward) {
  const box = point.cardBounds;
  if (!box) return null;
  const centerX = (box.left + box.right) / 2, centerY = (box.top + box.bottom) / 2;
  const opposite = toward.cardBounds;
  const dx = (opposite ? (opposite.left + opposite.right) / 2 : toward.x) - centerX;
  const dy = (opposite ? (opposite.top + opposite.bottom) / 2 : toward.y) - centerY;
  const width = box.right - box.left, height = box.bottom - box.top;
  if (width <= 0 || height <= 0) return null;
  if (Math.abs(dx) / width >= Math.abs(dy) / height) return dx < 0 ? 'left' : 'right';
  return dy < 0 ? 'top' : 'bottom';
}

function horizontalPort(side) { return side === 'left' || side === 'right'; }

/** Spread shared card-side endpoints in neighboring-node order without touching node geometry. */
export function architecturePortOffsets(edges, positions, renderer) {
  const byPort = new Map();
  for (const edge of edges) {
    if (!edge.system) continue;
    const source = positions.get(String(edge.source)), target = positions.get(String(edge.target));
    if (!source || !target || edge.source === edge.target) continue;
    for (const [end, point, other] of [['source',source,target], ['target',target,source]]) {
      const side = renderer === 'flow' ? (end === 'source' ? 'right' : 'left') : topologySide(point, other);
      if (!side) continue;
      const box = point.cardBounds;
      const size = horizontalPort(side)
        ? (renderer === 'flow' ? point.h : box.bottom - box.top) : box.right - box.left;
      if (!Number.isFinite(size) || size <= PORT_MARGIN * 2) continue;
      const perpendicular = horizontalPort(side) ? other.y : other.x;
      const port = JSON.stringify([edge[end], side]);
      if (!byPort.has(port)) byPort.set(port, {size, ends: []});
      byPort.get(port).ends.push({edge, end, side, perpendicular,
        key: JSON.stringify([edge.source, edge.target, edge.relation || '', edge.guideKey || edge.id || ''])});
    }
  }
  const placements = new Map();
  for (const {size, ends} of byPort.values()) {
    if (ends.length < 2) continue;
    // Keep ports in the same order as their opposite endpoints. The relation key breaks ties.
    ends.sort((a,b) => a.perpendicular - b.perpendicular || (a.key < b.key ? -1 : a.key > b.key ? 1 : 0));
    const middle = (ends.length - 1) / 2;
    const spacing = Math.min(PORT_SPACING, (size - 2 * PORT_MARGIN) / (ends.length - 1));
    for (const [index, entry] of ends.entries()) {
      if (!placements.has(entry.edge)) placements.set(entry.edge, {});
      placements.get(entry.edge)[entry.end] = {side: entry.side, offset: (index - middle) * spacing};
    }
  }
  return placements;
}

/** Replace a shared topology port while keeping it on the original card boundary. */
export function spreadTopologyAnchor(point, placement) {
  const box = point.cardBounds;
  if (!box || !placement) return null;
  const {side, offset} = placement;
  if (horizontalPort(side)) return {...point, x: box[side], y: (box.top + box.bottom) / 2 + offset};
  return {...point, x: (box.left + box.right) / 2 + offset, y: box[side]};
}
