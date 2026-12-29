/**
 * Remember the optional path inspector for this repository, including when persistent storage is blocked.
 * @param {string} repository Local project ID. Snapshot changes keep the preference only.
 * @returns {object} Mutable preference shared by inspectors for this map instance.
 */
export function routePreference(repository) {
  const key = 'atlas.keyMap.steps.' + repository;
  let enabled = false;
  try { enabled = localStorage.getItem(key) === 'true'; } catch { /* Private browsing may deny storage. */ }
  return {
    get enabled() { return enabled; },
    set enabled(value) {
      enabled = value;
      try { localStorage.setItem(key, String(value)); } catch { /* The current map retains the choice. */ }
    },
  };
}

/**
 * Bind evidence to the actual directed edges. Fall back to navigation by symbol on incompatible formats.
 * @param {object} result Ordered shortest path in one snapshot.
 * @param {object} pair Endpoints and requested direction, including ordinal zero.
 * @returns {Array|null} Validated pairs, an empty array for the root alone, or null for legacy data.
 */
export function routeSteps(result, pair) {
  const {steps, nodes, distance} = result;
  if (!Array.isArray(steps) || !Array.isArray(nodes) || steps.length !== distance || nodes.length !== distance + 1
      || nodes[0]?.ord !== pair.ord || nodes.at(-1)?.ord !== pair.target.ord) return null;
  const pairs = [];
  for (const [index, step] of steps.entries()) {
    const incoming = pair.direction === 'incoming';
    const source = nodes[incoming ? index + 1 : index];
    const target = nodes[incoming ? index : index + 1];
    if (!source?.id || !target?.id || step?.direction !== pair.direction || step.source !== source.id
        || step.target !== target.id || !Array.isArray(step.relations)) return null;
    for (const relation of step.relations) {
      if (typeof relation?.relation !== 'string' || typeof relation.candidate !== 'boolean') return null;
    }
    pairs.push({index, source, target, step});
  }
  return pairs;
}

/**
 * Keep only concrete call locations belonging to this edge's caller.
 * @param {object} relation One snapshot relation, possibly one of several for the same pair.
 * @param {object} source Actual caller, even on an incoming walk.
 * @returns {Array} Addresses which can be rechecked by the source endpoint.
 */
export function callLocations(relation, source) {
  if (relation.relation !== 'calls' || relation.status !== 'available' || !Array.isArray(relation.locations)) return [];
  return relation.locations.filter(item => item?.nodeId === source.id && item.file && item.file === source.file
    && Number.isSafeInteger(item.edgeOrdinal) && item.edgeOrdinal >= 0
    && Number.isSafeInteger(item.line) && item.line > 0 && /^[\da-f]{64}$/i.test(item.sourceHash));
}

/**
 * Verify every response anchor before allowing the excerpt into the inspector.
 * @param {object} data Bounded server excerpt.
 * @param {object} location Selected call site from this path.
 * @param {string} snapshotId Snapshot that owns the path.
 * @returns {string[]|null} Source lines in order, or null for stale or incomplete evidence.
 */
export function checkedLines(data, location, snapshotId) {
  if (data?.snapshotId !== snapshotId || data.nodeId !== location.nodeId || data.line !== location.line
      || data.file !== location.file || data.sourceHash !== location.sourceHash || data.edgeOrdinal !== location.edgeOrdinal
      || !Number.isSafeInteger(data.startLine) || data.startLine <= 0 || typeof data.text !== 'string') return null;
  const lines = data.text.split(/\r\n|\r|\n/);
  const index = data.line - data.startLine;
  return index >= 0 && index < lines.length ? lines : null;
}

/**
 * Bring both points into view with minimal pan, preferring the destination if the pair is too far apart.
 * @param {object} camera Current translation and zoom.
 * @param {object} svg Visible pixel dimensions.
 * @param {object} pair Directed pair on the symbol layer.
 * @returns {object} Camera with unchanged scale. A visible pair returns the original object.
 */
export function routeCamera(camera, svg, pair) {
  const next = {...camera};
  for (const [axis, size] of [['x', svg.clientWidth], ['y', svg.clientHeight]]) {
    const from = pair.source[axis] * camera.scale + camera[axis];
    const to = pair.target[axis] * camera.scale + camera[axis];
    if (!(size > 32) || !Number.isFinite(from) || !Number.isFinite(to)) continue;
    const start = Math.min(from, to), end = Math.max(from, to);
    if (end - start > size - 32) next[axis] += Math.max(16, Math.min(to, size - 16)) - to;
    else if (start < 16) next[axis] += 16 - start;
    else if (end > size - 16) next[axis] += size - 16 - end;
  }
  return next.x === camera.x && next.y === camera.y ? camera : next;
}

/**
 * Report the actual drawn markers. Project and group layers cannot prove an individual edge.
 * @param {object} pair Active step in directed order.
 * @param {SVGGElement} layer Just-painted visible scene.
 * @param {string} level Layer currently visible on the map.
 * @param {object} area World-space bounds of the viewport.
 * @returns {string} Localized message key or empty for a visible symbol pair and edge.
 */
export function stepVisibility(pair, layer, level, area) {
  if (level === 'files') {
    const markers = layer.querySelectorAll('.key-route-node').length;
    if (!markers) return 'group';
    if (pair.source.fileBlock === pair.target.fileBlock) return 'combined';
    if (markers < 2) return 'offscreen';
    return layer.querySelector('.key-route-edge') ? 'file' : 'hidden';
  }
  if (level !== 'symbols') return 'group';
  for (const node of [pair.source, pair.target]) {
    if (node.x < area.x || node.y < area.y || node.x > area.x + area.width || node.y > area.y + area.height) return 'offscreen';
  }
  return layer.querySelector('.key-route-edge') && layer.querySelectorAll('.key-route-node').length === 2 ? '' : 'hidden';
}
