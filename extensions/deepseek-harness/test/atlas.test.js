import test from 'node:test'
import assert from 'node:assert/strict'
import { once } from 'node:events'
import { createServer } from 'node:http'
import { mkdtemp, writeFile, symlink, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { apply } from '../index.js'
import { safeFile } from '../src/position.js'

const snapshotId = 'a'.repeat(32)
const id = '8'.repeat(16)
const caller = { id: 'a', ord: 0, label: 'Order', file: 'order.cs', line: 2 }
const callee = { id: 'b', ord: 1, label: 'Store', file: 'order.cs', line: 5 }

/** Run the public plugin contract against a private ephemeral HTTP peer and temporary workspace. */
async function fixture(t, respond) {
  const root = await mkdtemp(join(tmpdir(), 'atlas-plugin-'))
  const cwd = { get: () => root, ensure: async () => root }
  const project = { id, path: root, name: 'store', status: 'completed', snapshotId, analysisStatus: 'partial' }
  const projects = [project, { ...project, id: '7'.repeat(16), name: 'outside', path: tmpdir() }]
  const requests = []
  const server = createServer(async (req, res) => {
    let text = ''
    for await (const chunk of req) text += chunk
    const url = new URL(req.url, 'http://localhost')
    const args = text ? JSON.parse(text) : Object.fromEntries(url.searchParams)
    requests.push({ path: url.pathname, args })
    const data = url.pathname === '/api/projects' ? { projects } : await respond(args, res)
    if (!res.writableEnded) res.end(JSON.stringify(data))
  })
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  t.after(async () => {
    server.close()
    server.closeAllConnections()
    await rm(root, { recursive: true, force: true })
  })
  const tools = new Map()
  apply({ workingDirectory: cwd, tools: { register: tool => tools.set(tool.name, tool) } }, { port: server.address().port })
  const call = (name, args, signal) => tools.get('atlas_' + name).execute(args, { agent: { session: {} }, signal })
  return { call, root, project, projects, requests, cwd }
}

test('never select outside, parent, ambiguous or remote workspaces', async t => {
  const { call, projects, cwd, requests } = await fixture(t)
  await assert.rejects(call('status', { projectId: id }), /Unexpected/)
  cwd.host = () => ({ id: 'remote' })
  await assert.rejects(call('status', {}), /local workspace/)
  assert.equal(requests.length, 0)
  delete cwd.host
  const result = await call('status', {})
  assert.ok(result.warnings.length)
  assert.ok(!JSON.stringify(result).includes('outside'))
  projects.push(projects[0])
  await assert.rejects(call('status', {}), /exact folder/)
  projects.pop()
  projects.shift()
  await assert.rejects(call('status', {}), /exact folder/)
})

test('search only returns metadata, no content or projects', async t => {
  const { call, requests } = await fixture(t, () => ({
    snapshotId, nodes: [{ ...caller, source: 'hidden-source' }], total: 6, truncated: true,
  }))
  const result = await call('search', { query: 'Order', limit: 1 })
  assert.deepEqual(requests[1].args, { query: 'Order', limit: 1, snapshotId, compact: true })
  assert.ok(!JSON.stringify(result).includes('hidden-source'))
  assert.equal(result.warnings.length, 2)
})

test('ord zero, incoming edge direction, static confidence and result pages', async t => {
  const { call } = await fixture(t, () => ({
    snapshotId, node: caller, incoming: { items: [{ ...callee, inferred: 1 }], offset: 0, total: 7 },
    outgoing: { items: [], offset: 0, total: 0 },
  }))
  const result = await call('calls', { ordinal: 0, snapshotId })
  assert.equal(result.pages.incoming.next, 1)
  assert.deepEqual(result.edges, [{ from: 'b', to: 'a', label: 'calls', inferred: 1 }])
})

test('reject missing or stale pins before interpreting any ordinal', async t => {
  const { call, requests } = await fixture(t)
  await assert.rejects(call('calls', { ordinal: 0 }), /snapshotId/)
  await assert.rejects(call('path', { source: 0, target: 1, snapshotId: 'b'.repeat(32) }), /Snapshot changed/)
  await assert.rejects(call('calls', { query: 'x', offset: 6 }), /snapshotId/)
  assert.equal(requests.length, 1)
})

test('reject a changing snapshot, redirected response or changing workspace', async t => {
  let mode = 1
  const { call, cwd } = await fixture(t, (_, res) => {
    if (mode === 1) return { snapshotId: 'b'.repeat(32) }
    if (mode === 2) return res.writeHead(302, { Location: '/api/projects' }).end()
    cwd.get = () => tmpdir()
    return { snapshotId, nodes: [] }
  })
  await assert.rejects(call('search', { query: 'foo' }), /another project/)
  mode++
  await assert.rejects(call('search', { query: 'foo' }), /HTTP 302/)
  mode++
  await assert.rejects(call('search', { query: 'foo' }), /Workspace changed/)
})

test('trace C# at the precise UTF-16 position and reject edits during the trace', async t => {
  let edit = false
  const { call, root } = await fixture(t, async args => {
    assert.deepEqual(args.points, ['order.cs:2:36'])
    if (edit) await writeFile(join(root, 'order.cs'), 'changed')
    return { snapshotId, projectId: id, trace: {
      scope: 'resolved-calls', status: 'partial', roots: [{ point: args.points[0], node: 0 }],
      nodes: [0, 1].map(index => ({ id: index, name: 'x', line: 2 + index, file: 'order.cs', column: 36 })),
      edges: [{ from: 1, to: 0, relation: 'assign' }],
    } }
  })
  await writeFile(join(root, 'order.cs'), 'saved')
  const args = { file: 'order.cs', line: 2, column: 36, mode: 'variable' }
  const graph = await call('dependencies', args)
  assert.equal(graph.rootId, '0')
  assert.equal(graph.edges[0].from, '1')
  assert.ok(graph.warnings.length >= 2)
  edit = true
  await assert.rejects(call('dependencies', args), /File changed/)
})

test('reject unsafe file names and links without querying dependencies', async t => {
  for (const file of ['../escape.cs', '/root/file', 'C:\\file', '.git/config', 'a/.env', 'f.key', 'AUX']) {
    assert.equal(safeFile(file), false)
  }
  const { call, root, requests } = await fixture(t)
  await writeFile(join(root, 'original.cs'), 'safe')
  await symlink('original.cs', join(root, 'link.cs'))
  await assert.rejects(call('dependencies', { file: 'link.cs', line: 4 }), /verify source/)
  assert.equal(requests.length, 1)
})

test('preserve traversal limits, do not conclude no dependency exists', async t => {
  const { call } = await fixture(t, () => ({ snapshotId, found: false, status: 'depth-limit' }))
  const result = await call('path', { source: 0, target: 1, snapshotId })
  assert.equal(result.status, 'depth-limit')
  assert.equal(result.found, false)
  assert.ok(result.warnings.some(text => text.includes('limits')))
})

test('reject huge and cancelled responses', async t => {
  const { call } = await fixture(t, () => ({ snapshotId, nodes: [], unused: 'x'.repeat(2200000) }))
  await assert.rejects(call('search', { query: 'foo' }), /too large/)
  await assert.rejects(call('status', {}, AbortSignal.abort()), { name: 'AbortError' })
})
