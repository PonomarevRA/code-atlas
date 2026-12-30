import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'

/** Capture Harness slot registration without external React packages. */
function views() {
  const handlers = new Map()
  const react = {
    useRef: () => ({ current: null }), useLayoutEffect() {},
    createElement: (type, props, ...children) => typeof type === 'function' ? type(props) : ({ type, props, children }),
  }
  const ctx = {
    slots: {
      inject: (_, register) => [...register()],
      register: ({ key }, handler) => handlers.set(key, handler),
    },
    locale: { register() {} }, effect: f => f(),
  }
  const loader = { load: ({ factory }) => factory(() => react).apply(ctx) }
  runInNewContext(readFileSync(new URL('../client.js', import.meta.url), 'utf8'), { window: { __ModuleLoader__: loader } })
  return handlers
}

/** Locate rendered controls in a minimal createElement tree. */
function* walk(tree) {
  if (Array.isArray(tree)) {
    for (const child of tree) yield* walk(child)
  } else if (tree?.type) {
    yield tree
    yield* walk(tree.children)
  }
}

const atlas = {
  title: 'A', snapshotId: 'a'.repeat(32), analysisStatus: 'complete', warnings: [],
  url: 'http://127.0.0.1:8765/?repo=' + 'a'.repeat(16),
  nodes: [{ id: 'a', label: 'A', file: 'src/order.cs', line: 2 }], edges: [],
}
const view = views().get('atlas_calls')
const show = (data, openFile) => view({
  phase: 'result', toolName: 'atlas_calls', openFile,
  block: { meta: { atlas: data }, content: [{ type: 'text', text: 'fallback' }] },
})

test('web slot for each tool with one-based host source navigation', () => {
  assert.equal(views().size, 5)
  let target
  const controls = [...walk(show(atlas, (file, pos) => { target = [file, pos.line] }))]
  controls.find(el => el.type === 'button').props.onClick()
  assert.deepEqual(target, ['src/order.cs', 2])
  assert.equal(controls.find(el => el.type === 'a').props.href, atlas.url)
})

test('ignore forged actions in replayed results', () => {
  for (const file of ['../a.cs', 'file:///etc/passwd', 'a/%2e%2e/evil', '\\evil', 'path#file']) {
    const nodes = [{ ...atlas.nodes[0], file }]
    const controls = [...walk(show({ ...atlas, nodes, url: 'https://example.org/' }, assert.fail))]
    assert.ok(!controls.some(el => ['a', 'button'].includes(el.type)))
  }
})

test('older or damaged records use plain text instead of crashing the transcript', () => {
  const edge = { label: 'calls', from: 'a', to: 'b' }
  for (const bad of [{ snapshotId: undefined }, { warnings: null }, { status: {} }, { nodeCount: {} },
    { edges: [{ ...edge, evidence: [{ confidence: {} }] }] },
    { edges: [{ ...edge, evidence: [{ confidence: 'INFERRED', locations: [null] }] }] }]) {
    const result = show({ ...atlas, ...bad })
    assert.equal(result.type, 'details')
    assert.match(JSON.stringify(result), /fallback/)
  }
})
