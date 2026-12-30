import { request } from 'node:http'
import { realpath } from 'node:fs/promises'
import { isAbsolute, relative } from 'node:path'

/** Read bounded JSON over loopback. Ignore proxy settings, redirects and server error bodies. */
function read(port, signal, path, body) {
  return new Promise((resolve, reject) => {
    const req = request({
      hostname: '127.0.0.1', port, path, signal, agent: false,
      method: body ? 'POST' : 'GET', headers: body ? { 'Content-Type': 'application/json' } : {},
    })
    req.on('error', () => reject(signal.reason ?? new Error('Start Code Atlas on this machine and check its port.')))
    req.on('response', async response => {
      try {
        const status = response.statusCode
        if (status === 409) throw new Error('Stale Atlas snapshot. Refresh the map and retry atlas_calls.')
        if (status !== 200) throw new Error('Atlas HTTP ' + status + '. Check the map and requested symbol.')
        const chunks = []
        let bytes = 0
        for await (const chunk of response) {
          bytes += chunk.length
          if (bytes > 2 * 1024 * 1024 + 1024) throw new Error('Atlas response too large.')
          chunks.push(chunk)
        }
        resolve(JSON.parse(Buffer.concat(chunks).toString('utf8')))
      } catch (error) {
        reject(error instanceof SyntaxError ? new Error('Invalid Atlas response.') : error)
      } finally {
        response.destroy()
      }
    })
    req.end(body && JSON.stringify(body))
  })
}

/** Bind to the exact session root, including a possible symlink to the registered workspace. */
export async function localMap(directory, port, signal) {
  if (typeof directory !== 'string' || !isAbsolute(directory)) throw new Error('Open a local workspace.')
  const root = await realpath(directory).catch(() => null)
  if (!root) throw new Error('Cannot access the local session directory.')
  const { projects } = await read(port, signal, '/api/projects')
  const matches = []
  for (const project of projects) {
    if (typeof project.path !== 'string' || !isAbsolute(project.path)) continue
    if (relative(root, project.path) === '' || relative(directory, project.path) === '') matches.push(project)
  }
  if (matches.length !== 1) throw new Error('Open this exact folder in Atlas and build one project map.')
  const project = matches[0]
  const { id, snapshotId } = project
  if (!/^[0-9a-f]{16}$/.test(id) || !/^[0-9a-f]{32}$/.test(snapshotId) || project.snapshotAvailable === false) {
    throw new Error('No published Atlas snapshot. Wait for indexing or rebuild this project.')
  }
  /** Keep all responses and ordinal lookups on the same immutable snapshot. */
  async function query(route, args, post = false) {
    const params = { ...args, snapshotId }
    const path = '/api/projects/' + id + '/' + route
    const data = post ? await read(port, signal, path, params)
      : await read(port, signal, path + '?' + new URLSearchParams(params))
    if (data.snapshotId !== snapshotId || (data.projectId !== undefined && data.projectId !== id)) {
      throw new Error('Atlas returned another project or snapshot. Retry with atlas_status.')
    }
    return data
  }
  return { project, root, query, signal, port }
}
