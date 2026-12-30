import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { branches } from '../client/branches.js'
import { drawLanes } from '../../../web/call-map-tree.js'

/** Small numeric fixtures also cover a valid zero ID in C# traces. */
function layout(pairs) {
  const edges = pairs.map(([from, to]) => ({ from: String(from), to: String(to) }))
  const nodes = Array.from({ length: 11 }, (_, i) => ({ id: String(i) }))
  return branches({ nodes, rootId: '0', edges })
}

test('the packed client uses the Atlas As Git renderer verbatim', () => {
  const client = readFileSync(new URL('../client.js', import.meta.url), 'utf8')
  assert.ok(client.includes(drawLanes.toString()))
})

test('registerTool layout has one caller, focus and five independent lanes', () => {
  const tree = layout([[1, 0], [0, 2], [0, 3], [0, 4], [0, 5], [0, 6]])
  assert.deepEqual(tree.incoming.map(row => row.node.id), ['1'])
  assert.deepEqual(tree.outgoing.map(row => row.lane), [0, 1, 2, 3, 4])
  assert.equal(tree.root.index, 0)
})

test('place incoming chains above the focus and keep both routes to a shared value', () => {
  const tree = layout([[2, 1], [1, 0], [0, 3], [0, 4], [3, 5], [4, 5], [5, 6]])
  assert.deepEqual(tree.incoming.map(item => item.node.id), ['2', '1'])
  assert.deepEqual(tree.outgoing.map(item => item.node.id), ['3', '5', '6', '4', '5'])
  assert.equal(tree.edges.length, 7)
  for (const row of tree.edges) assert.ok(row.parent.index < row.index)
})

test('draw recursion once, stop cycles and size wider method graphs to the actual branch count', () => {
  const cycle = layout([[0, 0], [1, 0], [2, 1], [1, 2]])
  assert.equal(cycle.edges.length, 4)
  assert.equal(new Set(cycle.edges.map(item => item.edge)).size, 4)
  const wide = layout(Array.from({ length: 10 }, (_, i) => [0, i + 1]))
  assert.equal(wide.lanes, 10)
})

test('mutual recursion keeps the other symbol on both sides of the focus', () => {
  const tree = layout([[1, 0], [0, 1]])
  assert.deepEqual(tree.incoming.map(row => row.node.id), ['1'])
  assert.deepEqual(tree.outgoing.map(row => row.node.id), ['1'])
  const cycle = layout([[0, 1], [1, 2], [2, 0]])
  assert.deepEqual(cycle.incoming.filter(row => row.level === 1).map(row => row.node.id), ['2'])
  assert.deepEqual(cycle.outgoing.filter(row => row.level === 1).map(row => row.node.id), ['1'])
})
