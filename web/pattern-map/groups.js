/** Deterministic local pattern experiment, promoted from the validated CALC prototype. */
/**
 * DBSCAN with a world-unit radius and a minimum including the node itself; noise stays -1.
 */
function analyze(x, y, epsilon = .8, minimum = 3) {
  const count = x.length, buckets = new Map(), labels = new Int32Array(count);
  labels.fill(-2); // Unvisited; -1 is noise, nonnegative labels identify groups.
  for (let i = 0; i < count; i++) {
    const key = Math.floor(x[i] / epsilon) + ':' + Math.floor(y[i] / epsilon);
    if (!buckets.has(key)) buckets.set(key, []);
    buckets.get(key).push(i);
  }

  /**

   * Search only nine nearby physical cells, never graph neighbors or project identities.

   */
  function neighbors(index) {
    const found = [], column = Math.floor(x[index] / epsilon), row = Math.floor(y[index] / epsilon);
    for (let dy = -1; dy <= 1; dy++) for (let dx = -1; dx <= 1; dx++) {
      const candidates = buckets.get((column + dx) + ':' + (row + dy));
      if (!candidates) continue;
      for (const other of candidates) {
        const distanceSquared = (x[index] - x[other]) ** 2 + (y[index] - y[other]) ** 2;
        if (distanceSquared <= epsilon * epsilon) found.push(other);
      }
    }
    return found;
  }

  let clusterCount = 0;
  for (let i = 0; i < count; i++) {
    if (labels[i] !== -2) continue;
    const first = neighbors(i);
    if (first.length < minimum) { labels[i] = -1; continue; }
    const id = clusterCount++;
    labels[i] = id;
    const queue = first.slice(), queued = new Set(queue);
    for (let cursor = 0; cursor < queue.length; cursor++) {
      const other = queue[cursor];
      // An isolated border node may join a dense group without merging existing groups.
      if (labels[other] === -1) labels[other] = id;
      if (labels[other] !== -2) continue;
      labels[other] = id;
      const adjacent = neighbors(other);
      if (adjacent.length < minimum) continue;
      for (const next of adjacent) {
        if (queued.has(next)) continue;
        queued.add(next); queue.push(next);
      }
    }
  }
  const groups = Array.from({length: clusterCount}, () => ({members: [], x: 0, y: 0}));
  for (let i = 0; i < count; i++) {
    if (labels[i] < 0) continue;
    const group = groups[labels[i]];
    group.members.push(i); group.x += x[i]; group.y += y[i];
  }
  for (const group of groups) { group.x /= group.members.length; group.y /= group.members.length; }
  return {groups, membership: labels, epsilon, minimum};
}

/** Keep broad spots and finer islands from the same exact coordinates, independently of camera scale. */
function analyzeHierarchy(x,y){
  const result=analyze(x,y);
  // Keep this above the typical .7 contact spacing so mature islands do not become all singletons.
  result.small=analyze(x,y,.72,2);
  return result;
}

export {analyze,analyzeHierarchy};
