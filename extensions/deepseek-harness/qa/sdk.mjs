/** Реальный Cordis и SDK из DeepSeek Harness Desktop 0.4.0-rc.2. Запуск через verify.py. */
import assert from 'node:assert/strict'
import { appendFile, readFile, realpath } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'
import { rpcFixture } from './navigation.mjs'

const [, , sdkRoot, profile, project, port, projectId, snapshotId] = process.argv
const packageName = 'dsh-code-atlas'
const expected = ['atlas_status', 'atlas_search', 'atlas_dependencies', 'atlas_calls', 'atlas_path']

/** Импортировать тот же экземпляр SDK, с которым работает установленный CLI. */
function sdk(name) {
  return import(pathToFileURL(join(sdkRoot, name, 'lib/index.js')))
}

/** Поднять штатный реестр инструментов и сессию в памяти, без провайдера модели. */
async function createAgentFixture(ctx) {
  const services = [
    'dsh-session-data-persisted', 'dsh-session-projection', 'dsh-system-prompt',
    'dsh-tools', 'dsh-tool-registry-native', 'dsh-fs-local', 'dsh-working-directory',
  ]
  for (const name of services) {
    const service = await sdk(name)
    await ctx.plugin(service.default ?? service, {})
  }

  const { buildSessionHeader } = await sdk('dsh-session')
  const { Session } = await sdk('dsh-session-store')
  const header = buildSessionHeader('atlas-qa', { cwd: project })
  const data = await ctx.sessionData.create(header, {})
  ctx.effect(() => () => data.close())
  const session = Session.fromData(data, { mode: 'create' })
  // Только владелец вызова заменён. Сессию и её каталог читает штатный workingDirectory.
  return { id: 'atlas-qa', ctx, session }
}

/** Пропустить запрос и рендер ответа через штатный конвейер Harness. */
async function call(agent, name, args, errorPattern) {
  const batch = await agent.ctx.tools.execute({
    agent,
    signal: AbortSignal.timeout(15_000),
    calls: [{ type: 'tool-call', id: name, name, arguments: JSON.stringify(args) }],
  })
  const [{ result }] = batch.results
  assert.equal(result.isError, Boolean(errorPattern), JSON.stringify({ name, args, result }))
  assert.equal(result.content[0].type, 'text')
  assert.ok(result.content[0].text.trim())
  if (errorPattern) {
    assert.match(result.content[0].text, errorPattern)
    return
  }
  assert.equal(result.value.projectId, projectId, name)
  assert.equal(result.value.snapshotId, snapshotId, name)
  const { viewId, ...model } = result.value
  assert.deepEqual(JSON.parse(result.content[0].text), model)
  assert.deepEqual(result.meta.atlas, result.value)
  return result.value
}

/** Проверить объявление веб-карточек и наличие их поставщика в SDK. Браузер здесь не запускается. */
async function verifyClient(packageRoot) {
  const manifest = JSON.parse(await readFile(join(packageRoot, 'package.json'), 'utf8'))
  assert.equal(manifest.dsh.client.platform, 'web')
  assert.ok(manifest.dsh.client.inject.includes('@deepseek-ai/dsh-client-ui-tool'))
  const client = await readFile(join(packageRoot, manifest.exports['./client']), 'utf8')
  assert.match(client, /tool\.call\.toolview/)
  const provider = await readFile(join(sdkRoot, 'dsh-client-ui-tool/lib/client.js'), 'utf8')
  assert.match(provider, /tool\.call\.toolview/)
  assert.match(provider, /openFile/)
}

/** Проверить связь order_total → double_value по реальным координатам и номерам снимка. */
async function verifyGraph(agent) {
  const status = await call(agent, 'atlas_status', {})
  assert.equal(status.status, 'completed')
  const search = await call(agent, 'atlas_search', { query: 'order_total' })
  assert.ok(search.nodes.some(node => node.file === 'orders.py' && node.line === 5))

  const position = { file: 'orders.py', line: 5, mode: 'method', depth: 1 }
  const graph = await call(agent, 'atlas_dependencies', position)
  assert.ok(graph.nodes.some(node => node.label.includes('double_value')))

  const origin = await call(agent, 'atlas_calls', { query: 'order_total' })
  const caller = origin.nodes.find(node => node.line === 5)
  const source = caller.ord
  const calls = await call(agent, 'atlas_calls', { ordinal: source, snapshotId })
  const callee = calls.nodes.find(node => node.line === 1)
  const target = callee.ord
  const path = await call(agent, 'atlas_path', { source, target, snapshotId })
  assert.equal(path.edges.length, 1)
  const [edge] = path.edges
  assert.equal(edge.from, caller.id)
  assert.equal(edge.to, callee.id)
  assert.equal(edge.evidence[0].locations[0].line, 6)
  const reverse = await call(agent, 'atlas_path', { source: target, target: source, snapshotId, direction: 'incoming' })
  assert.deepEqual(reverse.nodes.map(node => node.ord), [target, source])
  assert.deepEqual(reverse.edges, path.edges)
  console.log(JSON.stringify({ projectId, snapshotId, source, target, edge }))
  return { source, target, view: calls.viewId }
}

/** Отделить ошибки аргументов, старый снимок, изменение файла и смену папки сессии. */
async function verifyFailures(agent, { source, target }) {
  const stale = '0'.repeat(32)
  await call(agent, 'atlas_search', { query: '' }, /query/i)
  await call(agent, 'atlas_dependencies', { file: '../orders.py', line: 5 }, /source|file/i)
  await call(agent, 'atlas_calls', { ordinal: source, snapshotId: stale }, /snapshot/i)
  await call(agent, 'atlas_path', { source, target, snapshotId: stale }, /snapshot/i)
  await appendFile(join(project, 'orders.py'), '\n# edited after indexing\n')
  await call(agent, 'atlas_dependencies', { file: 'orders.py', line: 5 }, /stale|snapshot|unverified/i)
  agent.session.append('workspace-root/change', { cwd: process.cwd() })
  await call(agent, 'atlas_status', {}, /folder|project|workspace/i)
}

/** Загрузить именно установленный пакет, проверить доступность инструментов и выгрузку. */
async function main() {
  const { Context } = await sdk('cordis')
  const ctx = new Context()
  try {
    const agent = await createAgentFixture(ctx)
    const rpc = await rpcFixture(ctx, sdk)
    const installed = createRequire(join(profile, 'package.json')).resolve(packageName)
    const packageRoot = await realpath(join(profile, 'node_modules', packageName))
    assert.equal(installed, join(packageRoot, 'index.js'))
    const plugin = await import(pathToFileURL(installed))
    const mounted = ctx.plugin(plugin, { port: Number(port) })
    await mounted
    const prompt = await ctx.systemPrompt.assemble()
    const names = prompt.tools.map(tool => tool.name)
    for (const name of expected) assert.ok(names.includes(name), name)
    const endpoints = await verifyGraph(agent)
    const { view, source } = endpoints
    assert.ok(view)
    const params = { ordinal: String(source) }
    const result = await rpc.read(view, params)
    assert.equal(result.value.node.ord, source)
    assert.equal((await rpc.read(view, { ...params, projectId })).ok, false)
    assert.equal((await rpc.read(view, params, { principal: { kind: 'guest' } })).ok, false)
    await verifyFailures(agent, endpoints)
    assert.equal((await rpc.read(view, params)).ok, false)
    await mounted.dispose()
    assert.equal(rpc.routes.has('/code-atlas'), false)
    assert.deepEqual(ctx.tools.getAll(), [])
    await verifyClient(packageRoot)
  } finally {
    await ctx.fiber.dispose()
  }
}

await main()
