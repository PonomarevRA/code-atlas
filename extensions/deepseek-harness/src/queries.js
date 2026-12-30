/** Return only symbol metadata. Do not forward source text or the server's project list. */
function symbol({ id, label, file, line, kind, ord }) {
  if (!id || typeof label !== 'string') throw new Error('Invalid Atlas symbol.')
  return { id, label, file, line, kind, ord }
}

/** Literal symbol search also finds declarations without any known calls. */
export async function search(map, { query, limit = 8 }) {
  const data = await map.query('search-nodes', { query, limit, compact: true }, true)
  const warnings = []
  if (data.truncated || data.total > data.nodes.length) warnings.push('More matches exist. Narrow the query.')
  return { title: query, nodes: data.nodes.map(symbol), total: data.total, warnings }
}

/** Distinguish a search page from a focused call graph, keeping zero as a valid ordinal. */
export async function calls(map, args) {
  const data = await map.query('map-calls', args)
  const warnings = ['Static candidates only. Inferred edges are not verified runtime calls.']
  if (data.omittedEdges) warnings.push('Some call edges were omitted.')
  if (args.ordinal === undefined) {
    const nodes = (data.matches ?? data.starts).map(symbol)
    const nextOffset = data.more ? (args.offset ?? 0) + nodes.length : undefined
    return { title: args.query ?? 'Entry points', nodes, nextOffset, warnings }
  }
  if (data.node?.ord !== args.ordinal) throw new Error('Atlas did not confirm the requested ordinal.')
  const root = symbol(data.node)
  const nodes = new Map([[root.id, root]])
  const edges = []
  const pages = {}
  const seen = new Set()
  for (const side of ['incoming', 'outgoing']) {
    const { items, offset, total } = data[side]
    const next = offset + items.length
    pages[side] = { total, offset, next: next < total ? next : undefined }
    if (offset || next < total) warnings.push('Partial page of ' + side + ' calls.')
    for (const item of items) {
      nodes.set(item.id, symbol(item))
      const from = side === 'incoming' ? item.id : root.id
      const to = side === 'incoming' ? root.id : item.id
      if (from === to && seen.has(from)) continue
      if (from === to) seen.add(from)
      edges.push({ from, to, label: 'calls', count: item.count, inferred: item.inferred,
        extracted: item.extracted, expandable: item.expandable })
    }
  }
  return { title: root.label, rootId: root.id, nodes: [...nodes.values()], edges, pages, warnings }
}

/** Use the source and target of each recorded edge, even when walking towards callers. */
export async function path(map, { source, target, direction = 'outgoing', depth = 8 }) {
  const data = await map.query('map-key-path', {
    dependencyRoot: source, dependencyTarget: target, dependencyDirection: direction,
    dependencyDepth: depth, includeSteps: true,
  })
  const warnings = ['Static dependency path. Check relation type and confidence before inferring a call.']
  if (!data.found) {
    warnings.push('No confirmed path within these limits. This does not prove independence.')
    return { title: 'Path', status: data.status, found: false, warnings }
  }
  const nodes = data.nodes.map(symbol)
  if (nodes[0]?.ord !== source || nodes.at(-1)?.ord !== target || data.steps?.length !== nodes.length - 1) {
    throw new Error('Incomplete Atlas path response.')
  }
  const edges = []
  for (const [index, step] of data.steps.entries()) {
    const a = nodes[index].id
    const b = nodes[index + 1].id
    if (step.source !== (direction === 'incoming' ? b : a) || step.target !== (direction === 'incoming' ? a : b)) {
      throw new Error('Atlas path direction mismatch.')
    }
    const labels = []
    const evidence = []
    for (const rel of step.relations) {
      labels.push(rel.relation)
      evidence.push({ type: rel.relation, confidence: rel.confidence, candidate: rel.candidate,
        status: rel.status, locations: rel.locations?.slice(0, 2) })
      if (rel.candidate || rel.confidence === 'INFERRED') warnings.push('Path includes inferred candidates.')
      if (rel.truncated || rel.locations?.length > 2) warnings.push('Some evidence omitted.')
    }
    if (step.truncated || !labels.length) warnings.push('Incomplete path evidence.')
    edges.push({ from: step.source, to: step.target, label: labels.join(', ') || 'unknown', evidence })
  }
  if (data.analysis?.omittedEdges || data.analysis?.truncated) warnings.push('Limited path coverage.')
  return { title: 'Path', found: true, distance: data.distance, rootId: nodes[0].id, nodes, edges, warnings }
}
