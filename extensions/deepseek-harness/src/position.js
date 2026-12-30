import { createHash } from 'node:crypto'
import { open, realpath } from 'node:fs/promises'
import { constants } from 'node:fs'
import { join, relative, sep } from 'node:path'
import { methodGraph, valueGraph, MAX_NODES, MAX_EDGES } from '../shared/atlas-graph.cjs'

/** Reject traversal, ambiguous Windows names and control files before any disk read. */
export function safeFile(file) {
  if (typeof file !== 'string' || !file || /[:\\\x00-\x1f]/.test(file)) return false
  for (const part of file.split('/')) {
    if (!part || part.startsWith('.') || /[ .]$/.test(part)) return false
    if (/^(?:con|prn|aux|nul|com\d|lpt\d)(?:\.|$)/i.test(part)) return false
  }
  return !/\.(?:key|pem|pfx|p12)$/i.test(file)
}

/** Hash a bounded regular file without sending its contents to Atlas or Harness. */
async function digest({ root, signal }, file) {
  if (!safeFile(file)) throw new Error('Use a relative, non-hidden source path in the current workspace.')
  const target = join(root, file)
  const resolved = await realpath(target)
  if (relative(root, resolved).split(sep).join('/') !== file) throw new Error('Use the original file, not a link.')
  const handle = await open(target, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK)
  try {
    if (!(await handle.stat()).isFile()) throw new Error('Expected a regular source file.')
    const hash = createHash('sha256')
    let bytes = 0
    for await (const chunk of handle.createReadStream({ signal, autoClose: false })) {
      bytes += chunk.length
      if (bytes > 16 * 1024 * 1024) throw new Error('Source exceeds 16 MiB.')
      hash.update(chunk)
    }
    return hash.digest('hex')
  } finally {
    await handle.close()
  }
}

/** The same provenance, freshness and lexical checks as in the VS Code extension. */
async function method(map, file, line, depth, expectedSourceHash) {
  const args = { file, line, direction: 'both', depth, view: 'compact', expectedSourceHash,
    maxNodes: MAX_NODES, maxEdges: MAX_EDGES }
  const data = await map.query('position-dependencies', args, true)
  if (data.status === 'unknown' && (depth === 1 || data.sourceProvenance?.status !== 'match')) {
    throw new Error('Unverified method or stale source. Refresh Atlas or use atlas_calls for snapshot candidates.')
  }
  const graph = methodGraph(data, args)
  if (graph) return graph
  const direct = await method(map, file, line, 1, expectedSourceHash)
  direct.warnings.unshift('Only direct calls were verified. Showing depth 1.')
  return direct
}

/** A value trace is only supported for a precise C# token on disk. */
export async function dependencies(map, { file, line, column, depth = 1, mode = 'method' }) {
  if (mode === 'variable' && (!column || !/\.cs$/i.test(file))) {
    throw new Error('A C# value requires a .cs file and a 1-based UTF-16 column.')
  }
  const fingerprint = () => digest(map, file).catch(() => {
    throw new Error('Cannot verify source. Use a regular, non-linked workspace file up to 16 MiB.')
  })
  const hash = await fingerprint()
  let graph
  if (mode === 'variable') {
    const point = [file, line, column].join(':')
    const data = await map.query('trace-value', { points: [point], direction: 'both', budget: 120 }, true)
    graph = valueGraph(data.trace, point, file, depth)
  } else {
    graph = await method(map, file, line, depth, hash)
  }
  if (hash !== await fingerprint()) throw new Error('File changed during analysis. Refresh Atlas and retry.')
  return graph
}
