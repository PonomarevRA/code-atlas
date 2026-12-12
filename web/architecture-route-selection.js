// Local alternatives are optional. Larger overviews keep the established renderer paths.
export const MAX_LOCAL_ARCHITECTURE_ROUTES = 40;
const SEGMENTS_PER_CURVE = 14;
const MAX_COMPARISON_SEGMENTS = 1200;
const EPSILON = 1e-6;

/** Record short paths in a bounded segment form for the crossing comparison. */
function routeGeometry(d) {
  const points = [];
  for (const command of d.match(/[MLC][^MLC]*/g) || []) {
    const values = command.slice(1).match(/-?\d+(?:\.\d+)?(?:e[+-]?\d+)?/gi).map(Number);
    const end = {x:values.at(-2), y:values.at(-1)};
    if (command[0] === 'C') {
      const from = points.at(-1);
      for (let step = 1; step < SEGMENTS_PER_CURVE; step++) {
        const t = step / SEGMENTS_PER_CURVE, u = 1 - t;
        const fromWeight = u ** 3, firstWeight = 3*t*u*u, secondWeight = 3*t*t*u, endWeight = t ** 3;
        points.push({x:fromWeight*from.x + firstWeight*values[0] + secondWeight*values[2] + endWeight*end.x,
          y:fromWeight*from.y + firstWeight*values[1] + secondWeight*values[3] + endWeight*end.y});
      }
    }
    points.push(end);
  }
  const segments = [];
  const bounds = {left:Infinity,right:-Infinity,top:Infinity,bottom:-Infinity};
  let length = 0;
  for (let index = 1; index < points.length; index++) {
    const from = points[index-1], to = points[index];
    const x = to.x-from.x, y = to.y-from.y;
    length += Math.hypot(x,y);
    const segment = {from,x,y,left:Math.min(from.x,to.x),right:Math.max(from.x,to.x),
      top:Math.min(from.y,to.y),bottom:Math.max(from.y,to.y)};
    segments.push(segment);
    bounds.left=Math.min(bounds.left,segment.left); bounds.right=Math.max(bounds.right,segment.right);
    bounds.top=Math.min(bounds.top,segment.top); bounds.bottom=Math.max(bounds.bottom,segment.bottom);
  }
  return {segments,length,bounds,endpoints:[points[0],points.at(-1)]};
}

function determinant(x1,y1,x2,y2) { return x1*y2-y1*x2; }

function disjoint(a,b) {
  return a.left > b.right || b.left > a.right || a.top > b.bottom || b.top > a.bottom;
}

/** Detect an interior crossing; contacts at a shared port do not count as route crossings. */
function crosses(a, b) {
  if (disjoint(a.bounds,b.bounds)) return false;
  const shared = a.endpoints.filter(point => b.endpoints.some(peer => Math.hypot(point.x-peer.x,point.y-peer.y) < 1));
  for (const first of a.segments) for (const second of b.segments) {
    if (disjoint(first,second)) continue;
    const delta = determinant(first.x,first.y,second.x,second.y);
    if (Math.abs(delta) < EPSILON) continue;
    const x = second.from.x-first.from.x, y = second.from.y-first.from.y;
    const leftPosition = determinant(x,y,second.x,second.y)/delta;
    const rightPosition = determinant(x,y,first.x,first.y)/delta;
    if (leftPosition < -EPSILON || leftPosition > 1+EPSILON || rightPosition < -EPSILON || rightPosition > 1+EPSILON) continue;
    const hitX = first.from.x+leftPosition*first.x, hitY = first.from.y+leftPosition*first.y;
    if (shared.every(point => Math.hypot(hitX-point.x,hitY-point.y) > 1)) return true;
  }
  return false;
}

/** Check the same peers before and after a local port adjustment. */
function preservesCrossings(routes, index, candidate) {
  const previous = routes[index];
  if (candidate.length > previous.length * 1.15) return false;
  for (const [peerIndex, peer] of routes.entries()) {
    if (peerIndex === index) continue;
    if (crosses(candidate,peer) && !crosses(previous,peer)) return false;
  }
  return true;
}

/** Neighboring port assignments can be clearer together than one endpoint change at a time. */
function tryAllSpread(before, after) {
  for (const [index, candidate] of after.entries()) {
    if (candidate.length > before[index].length * 1.15) return false;
    for (let peer = index+1; peer < after.length; peer++) {
      if (candidate === before[index] && after[peer] === before[peer]) continue;
      if (crosses(candidate,after[peer]) && !crosses(before[index],before[peer])) return false;
    }
  }
  return true;
}

/** Cap the pairwise search by segments as well as edges; a long existing detour can be expensive. */
function overSegmentBudget(routes) {
  let total = 0;
  for (const {base,spread} of routes) {
    let longest = 0;
    for (const option of [base,spread]) {
      let count = 0;
      for (const command of option?.d?.match(/[CL]/g) || []) count += command === 'C' ? SEGMENTS_PER_CURVE : 1;
      longest = Math.max(longest,count);
    }
    total += longest;
    if (total > MAX_COMPARISON_SEGMENTS) return true;
  }
  return false;
}

/** Select local alternatives on the unchanged renderer coordinates, retaining any rejected route. */
export function selectArchitectureRoutes(routes) {
  const selected = routes.map(route => route.base);
  if (routes.length > MAX_LOCAL_ARCHITECTURE_ROUTES || !routes.some(route => route.spread) || overSegmentBudget(routes)) return selected;
  const shapes = selected.map(route => routeGeometry(route.d));
  const spreadShapes = routes.map(({base,spread},index) => spread?.d && spread.d !== base.d ? routeGeometry(spread.d) : shapes[index]);
  const spreadTogether = spreadShapes.some((shape,index) => shape !== shapes[index]) && tryAllSpread(shapes,spreadShapes);
  for (const [index, {spread}] of routes.entries()) {
    const candidate = spreadShapes[index];
    if (candidate === shapes[index] || !spreadTogether && !preservesCrossings(shapes,index,candidate)) continue;
    selected[index] = spread;
    shapes[index] = candidate;
  }
  return selected;
}
