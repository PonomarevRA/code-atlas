const GOLDEN_ANGLE = Math.PI * (3 - Math.sqrt(5));

/** A large folder needs separation only when its files also occupy a small area. */
export function densityFactor(count, rmsRadius) {
  const size = Math.min(1, Math.max(0, Math.log2(count / 24) / 3));
  const crowding = Math.min(1, Math.max(0, 1.6 - rmsRadius / Math.sqrt(count)));
  return size * crowding;
}

/** Grow bounded islands along strong file links, without crossing a folder boundary. */
function connectedIslands(members, links) {
  const limit = Math.max(8, Math.ceil(1.5 * Math.sqrt(members.length)));
  const owners = new Map(members.map(index => [index, [index]]));
  // Only links within this projection participate. A generic hub cannot absorb every peer.
  links.sort((a, b) => b[2] - a[2] || a[0] - b[0] || a[1] - b[1]);
  for (const [i, j] of links) {
    let a = owners.get(i), b = owners.get(j);
    if (a === b || a.length + b.length > limit) continue;
    if (a.length < b.length) [a, b] = [b, a];
    for (const index of b) {
      owners.set(index, a);
      a.push(index);
    }
  }
  return [...new Set(owners.values())].filter(group => group.length > 1)
    .sort((a, b) => b.length - a.length || a[0] - b[0]);
}

/** Measure the exact simulation coordinates before any presentation offsets. */
function center(frame, members) {
  let x = 0, y = 0;
  for (const i of members) {
    x += frame.x[i];
    y += frame.y[i];
  }
  return {x: x / members.length, y: y / members.length};
}

/** Find a nearby free disk. The sample is bounded and this runs once per completed simulation. */
function localSlot(origin, radius, placed) {
  for (let step = 0; step < 256; step++) {
    const r = 1.7 * Math.sqrt(step);
    const x = origin.x + r * Math.cos(step * GOLDEN_ANGLE);
    const y = origin.y + r * Math.sin(step * GOLDEN_ANGLE);
    if (placed.every(p => Math.hypot(p.x - x, p.y - y) >= p.radius + radius + 1.6)) return {x, y, radius};
  }
  return {...origin, radius};
}

/**
 * Project only crowded islands after the exact final Turing step. The integrator,
 * captured group identities and edge lists remain intact. Camera and hit testing
 * consume the same projected coordinates, including the handoff to the file index.
 */
export function separateDenseFiles(data, frame) {
  const groups = new Map();
  for (const [i, file] of data.files.entries()) {
    if (!groups.has(file.g)) groups.set(file.g, {members: [], links: []});
    groups.get(file.g).members.push(i);
  }
  for (const link of data.edges) {
    const file = data.files[link[0]];
    if (file.g === data.files[link[1]].g && data.groups[file.g].id !== '0') groups.get(file.g).links.push(link);
  }

  const x = frame.x.slice(), y = frame.y.slice(), islands = [], moved = new Set();
  for (const {members, links} of groups.values()) {
    if (members.length <= 24 || !links.length) continue;
    const origin = center(frame, members);
    let variance = 0;
    for (const i of members) variance += (x[i] - origin.x) ** 2 + (y[i] - origin.y) ** 2;
    const strength = densityFactor(members.length, Math.sqrt(variance / members.length));
    if (!strength) continue;
    const placed = [];
    for (const group of connectedIslands(members, links)) {
      group.sort((a, b) => data.files[b].block.degree - data.files[a].block.degree || a - b);
      const slot = localSlot(center(frame, group), .8 * Math.sqrt(group.length), placed);
      placed.push(slot);
      islands.push({members: group});
      for (const [rank, index] of group.entries()) {
        const r = rank === 0 ? 0 : .9 + .66 * Math.sqrt(rank);
        const angle = rank * GOLDEN_ANGLE;
        x[index] += strength * (slot.x + r * Math.cos(angle) - x[index]);
        y[index] += strength * (slot.y + r * Math.sin(angle) - y[index]);
        moved.add(index);
      }
    }
  }
  if (!moved.size) return frame;
  for (const group of frame.groups) {
    const members = group.members.filter(index => !moved.has(index));
    if (members.length > 1) islands.push({members});
  }
  return {...frame, x, y, groups: islands};
}
