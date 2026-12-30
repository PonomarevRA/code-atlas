import { localMap } from './src/local.js'
import { calls, search, path } from './src/queries.js'
import { dependencies } from './src/position.js'
import { navigation } from './src/navigation.js'

export const name = 'code-atlas'
export const inject = ['tools', 'workingDirectory']

const number = (minimum = 0, maximum = 2147483647) => ({ type: 'integer', minimum, maximum })
const literal = { type: 'string', minLength: 1, maxLength: 160 }
const snapshotId = { type: 'string', pattern: '^[0-9a-f]{32}$' }
const ordinal = number(0, Number.MAX_SAFE_INTEGER)

const definitions = [
  {
    name: 'atlas_status', description: 'Check the local Code Atlas snapshot and coverage for this session folder.',
    properties: {},
    run: ({ project }) => ({
      title: project.name, status: project.status, nodeCount: project.nodeCount, edgeCount: project.edgeCount,
      failedFileCount: project.failedFileCount, processedFileCount: project.processedFileCount,
      sourceFileCount: project.sourceFileCount,
    }),
  },
  {
    name: 'atlas_search', description: 'Find symbol declarations by name or path. For call ordinals use atlas_calls.',
    properties: { query: literal, limit: number(1, 20) }, required: ['query'], run: search,
  },
  {
    name: 'atlas_calls', description: 'No args for entry points. Search by query. Then pass ord as ordinal with snapshotId for callers and callees. Use offset for search, incoming/outgoing for call pages.',
    properties: { query: literal, offset: number(), ordinal, snapshotId, incoming: number(), outgoing: number() },
    run: calls,
  },
  {
    name: 'atlas_path', description: 'Shortest static dependency path using two ord values from atlas_calls in the same snapshot. Default outgoing, depth 8.',
    properties: { source: ordinal, target: ordinal, snapshotId, depth: number(1, 24),
      direction: { type: 'string', enum: ['outgoing', 'incoming'] } },
    required: ['source', 'target', 'snapshotId'], run: path,
  },
  {
    name: 'atlas_dependencies', description: 'Verified method graph at a saved declaration, or C# variable flow with mode variable and UTF-16 column. Use a relative file path and 1-based positions.',
    properties: { file: { type: 'string', minLength: 1, maxLength: 512 }, line: number(1), column: number(1),
      mode: { type: 'string', enum: ['method', 'variable'] }, depth: number(1, 3) },
    required: ['file', 'line'], run: dependencies,
  },
]

/** Native tool definitions are callable directly. Validate again at the execution boundary. */
function validate({ properties, required = [], name }, args) {
  if (!args || typeof args !== 'object' || Array.isArray(args)) throw new Error('Expected an argument object.')
  for (const key of required) if (!Object.hasOwn(args, key)) throw new Error('Missing ' + key)
  for (const [key, value] of Object.entries(args)) {
    if (!Object.hasOwn(properties, key)) throw new Error('Unexpected tool argument.')
    const spec = properties[key]
    if (spec.type === 'integer') {
      if (!Number.isSafeInteger(value) || value < spec.minimum || value > spec.maximum) throw new Error('Invalid ' + key)
    } else if (typeof value !== 'string' || !value.trim() || value.length > spec.maxLength ||
      (spec.pattern && !new RegExp(spec.pattern).test(value)) || (spec.enum && !spec.enum.includes(value))) {
      throw new Error('Invalid ' + key)
    }
  }
  if (name === 'atlas_calls') {
    if (args.ordinal !== undefined && (!args.snapshotId || args.query !== undefined || args.offset !== undefined)) {
      throw new Error('Pass ordinal and snapshotId without query or offset.')
    }
    if (args.ordinal === undefined && (args.incoming !== undefined || args.outgoing !== undefined)) {
      throw new Error('Call pages require an ordinal and snapshotId.')
    }
    if (args.offset !== undefined && (!args.query || !args.snapshotId)) throw new Error('Search pages require query and snapshotId.')
  }
}

/** Keep warnings visible in CLI, agent messages, and the optional web card. */
async function execute(ctx, port, tool, args, exec, pin) {
  validate(tool, args)
  const deadline = AbortSignal.timeout(90000)
  const signal = exec.signal ? AbortSignal.any([exec.signal, deadline]) : deadline
  signal.throwIfAborted()
  const session = exec.agent.session
  if (ctx.workingDirectory.host?.(session)) throw new Error('Atlas requires a local workspace.')
  const before = ctx.workingDirectory.get(session)
  const directory = await ctx.workingDirectory.ensure(exec.agent, signal)
  if (directory !== before) throw new Error('Workspace changed. Reopen the project and retry.')
  const map = await localMap(directory, port, signal)
  const { id, snapshotId, analysisStatus, failedFileCount, status } = map.project
  if (args.snapshotId && args.snapshotId !== snapshotId) throw new Error('Snapshot changed. Repeat atlas_calls search.')
  const result = await tool.run(map, args)
  signal.throwIfAborted()
  if (ctx.workingDirectory.host?.(session) || ctx.workingDirectory.get(session) !== directory) {
    throw new Error('Workspace changed. Reopen the project and retry.')
  }
  const warnings = new Set(result.warnings)
  if (analysisStatus !== 'complete' || failedFileCount) warnings.add('Coverage incomplete or unknown. Failed files: ' + (failedFileCount ?? '?'))
  if (status !== 'completed') warnings.add('Using last published snapshot. Project state: ' + status)
  return JSON.parse(JSON.stringify({
    viewId: tool.name === 'atlas_calls' && result.rootId ? pin(session, directory, map.project) : undefined,
    projectId: id, snapshotId, analysisStatus, url: 'http://127.0.0.1:' + port + '/?repo=' + id,
    nodes: [], edges: [], ...result, warnings: [...warnings],
  }))
}

/** Harness owns tool lifetime, working directory and cancellation. No model or MCP token is required here. */
export function apply(ctx, { port = 8765 } = {}) {
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error('Invalid Atlas port.')
  const pin = navigation(ctx, port)
  for (const tool of definitions) {
    ctx.tools.register({
      name: tool.name, description: tool.description,
      parameters: { type: 'object', properties: tool.properties, required: tool.required ?? [], additionalProperties: false },
      output: {
        schema: { type: 'object', properties: {}, additionalProperties: true },
        render: (_, { viewId, ...value }) => [{ type: 'text', text: JSON.stringify(value) }],
        presentationMeta: (_, value) => ({ atlas: value }),
      },
      execute: (args, exec) => execute(ctx, port, tool, args, exec, pin),
    })
  }
}
