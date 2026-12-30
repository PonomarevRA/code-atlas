import { randomUUID } from 'node:crypto'
import { localMap } from './local.js'

/** Accept only the parameters of map-calls. Project, path and snapshot always come from the host. */
function checked(params) {
  const result = Object.create(null)
  for (const [key, value] of Object.entries(params)) {
    if (typeof value !== 'string') throw new Error('Invalid parameter')
    if (key === 'query' && value.length <= 160 && value.trim()) result.query = value
    else if (key === 'direction' && ['incoming', 'outgoing'].includes(value)) result.direction = value
    else if (['ordinal', 'offset', 'incoming', 'outgoing'].includes(key) &&
      /^\d{1,10}$/.test(value) && Number(value) <= 2147483647) result[key] = value
    else throw new Error('Invalid parameter')
  }
  return result
}

/** Keep an expiring handle to the original local session. A transcript is never a project selector. */
export function navigation(ctx, port) {
  const views = new Map()
  let connected = false
  const expired = { ok: false, error: { code: 'atlas/unavailable', message: 'Repeat atlas_calls.', details: {} } }

  /** Serve only authenticated host owners through Harness's own transport. */
  async function read(endpoint, payload, signal, peer) {
    if (peer?.principal?.kind !== 'owner' || endpoint !== 'calls') return expired
    const view = views.get(payload?.view)
    const session = view?.session.deref()
    if (!session || Date.now() >= view.until || view.busy) return expired
    const current = () => !ctx.workingDirectory.host?.(session) && ctx.workingDirectory.get(session) === view.directory
    view.busy = true
    try {
      const args = checked(payload.params)
      if (!current()) return expired
      const deadline = AbortSignal.any([signal, AbortSignal.timeout(30000)])
      const map = await localMap(view.directory, port, deadline)
      if (map.project.id !== view.projectId || map.project.snapshotId !== view.snapshotId) return expired
      const page = await map.query('map-calls', args)
      return current() && !deadline.aborted ? { ok: true, value: page } : expired
    } catch {
      return expired
    } finally {
      view.busy = false
    }
  }

  // A CLI-only profile has no WebServer. It still gets the same five read-only tools.
  ctx.inject?.(['connection', 'webServer'], scope => {
    scope.connection.rpc.handle('/code-atlas', read)
    connected = true
    scope.effect(() => () => { connected = false; views.clear() })
  })

  /** Pin only a bounded number of open views, without retaining entire conversations. */
  return (session, directory, project) => {
    if (!connected) return undefined
    if (views.size >= 64) views.delete(views.keys().next().value)
    const view = randomUUID()
    views.set(view, { directory, session: new WeakRef(session), projectId: project.id,
      snapshotId: project.snapshotId, until: Date.now() + 30 * 60000 })
    return view
  }
}
