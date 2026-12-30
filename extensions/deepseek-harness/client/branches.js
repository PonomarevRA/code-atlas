/**
 * Lay out one row per directed edge. Scan breadth first so a shared symbol expands
 * on its closest occurrence. Emit incoming children above the parent, outgoing below.
 */
export function branches(data) {
  const byId = new Map(data.nodes.map(node => [node.id, node]))
  const root = { node: byId.get(data.rootId), index: 0, level: 0 }
  if (!root.node) return null
  const edges = []
  const used = new Set()
  let lanes = 6

  /** Project the reachable half of a graph, preserving recursion as a terminal occurrence. */
  function side(incoming) {
    const queue = [root]
    const expanded = new Set([root.node.id])
    const children = new Map()
    for (const parent of queue) {
      const items = []
      for (const edge of data.edges) {
        if (used.has(edge) || parent.node.id !== (incoming ? edge.to : edge.from)) continue
        // A cycle can return to the focus. Its direct reverse edge belongs on the opposite side.
        if (parent !== root && (edge.from === root.node.id || edge.to === root.node.id)) continue
        const node = byId.get(incoming ? edge.from : edge.to)
        if (!node) continue
        used.add(edge)
        const item = { node, edge, index: edges.length + 1, level: parent.level + 1, parent, incoming }
        items.push(item)
        edges.push(item)
        if (!expanded.has(node.id)) {
          expanded.add(node.id)
          queue.push(item)
        }
      }
      if (parent === root) lanes = Math.max(lanes, items.length)
      for (const [i, item] of items.entries()) item.lane = incoming ? items.length - 1 - i : i
      children.set(parent, items)
    }
    const ordered = []
    /** Keep each expanded subtree contiguous even when two paths share an endpoint. */
    function place(parent) {
      for (const item of children.get(parent) ?? []) {
        if (incoming) place(item)
        ordered.push(item)
        if (!incoming) place(item)
      }
    }
    place(root)
    return ordered
  }
  const incoming = side(true)
  const outgoing = side(false)
  return { root, incoming, outgoing, edges, lanes }
}
