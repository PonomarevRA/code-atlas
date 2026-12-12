/** Проверяет snapshot-only навигацию: raw membership сохраняется, путь не подменяет ownership. */
import assert from 'node:assert/strict';
import { performance } from 'node:perf_hooks';
import { folderProjection, isFolderMember, normalizedSourcePath } from '../web/folder-overview.js';

assert.equal(normalizedSourcePath('src\\forms\\input.js'), 'src/forms/input.js');
assert.equal(normalizedSourcePath('./src//forms/./input.js'), 'src/forms/input.js');
for (const path of ['', '.', '../file.js', 'src/../file.js', '/private/file.js', 'C:\\file.js', null, 42]) {
  assert.equal(normalizedSourcePath(path), null);
}

const nodes = [
  { id: 'a', codeProjectId: 'p', file: 'packages/components/forms/input.js' },
  { id: 'b', codeProjectId: 'p', file: 'packages/components/forms/input.js' },
  { id: 'c', codeProjectId: 'p', file: 'packages/components/forms/select.js' },
  { id: 'd', codeProjectId: 'p', file: 'packages/components/forms/other.js' },
  { id: 'root', codeProjectId: 'p', file: 'packages/components/index.js' },
  { id: 'other-owner', codeProjectId: 'q', file: 'packages/components/index.js' },
  { id: 'external', codeProjectId: 'p', file: '', origin_file: 'invented.js' },
];
const before = JSON.stringify(nodes);
const result = folderProjection(nodes, { projectId: 'p', projectPath: 'packages/components' });
assert.deepEqual(result.nodes, [nodes[0], nodes[1], nodes[2], nodes[3], nodes[4], nodes[6]]);
for (const node of result.nodes) assert.strictEqual(node, nodes.find(original => original.id === node.id));
assert.equal(result.membership.size, 6);
assert.equal(result.buckets.size, 3);
const folderId = JSON.stringify(['folder', 'p', 'packages/components/forms/']);
const folder = result.buckets.get(folderId);
assert.deepEqual({ nodes: folder.nodeCount, files: folder.fileCount, source: folder.sourceNodeCount, refs: folder.referenceNodeCount }, { nodes: 4, files: 3, source: 4, refs: 0 });
assert.equal(folder.architecture, true);
assert.equal(folder.architectureLevel, 'files');
assert.equal(folder.targetProjectId, 'p');
assert.equal(folder.targetFolder, 'packages/components/forms/');
assert.equal(folder.targetFile, null);
assert.equal(folder.isDirectory, true);
assert.equal(folder.displayLabel, 'forms');
assert.deepEqual(folder.sampleFiles, ['packages/components/forms/input.js', 'packages/components/forms/select.js']);
assert.equal(result.buckets.get(JSON.stringify(['file', 'p', null])).referenceNodeCount, 1);
assert.equal(result.buckets.get(JSON.stringify(['file', 'p', 'packages/components/index.js'])).targetFile, 'packages/components/index.js');
assert.equal(result.directory, null);
assert.equal(result.parentDirectory, null);
assert.equal(result.invalidDirectory, false);

const child = folderProjection(nodes, { projectId: 'p', projectPath: 'packages/components', directory: folder.targetFolder });
assert.deepEqual(child.nodes, nodes.slice(0, 4));
assert.equal(child.buckets.size, 3);
assert.equal(child.directory, 'packages/components/forms/');
assert.equal(child.parentDirectory, null);
const deep = folderProjection([{ id: 'deep', codeProjectId: 'p', file: 'src/a/b/c.js' }], { projectId: 'p', projectPath: 'src', directory: 'src/a/b' });
assert.equal(deep.parentDirectory, 'src/a/');
assert.equal(folderProjection(nodes, { projectId: 'p', projectPath: 'packages/components', directory: 'packages/components' }).directory, null);

const boundaries = [
  { id: 'nested', codeProjectId: 'p', file: 'a/one/file.js' },
  { id: 'sibling', codeProjectId: 'p', file: 'ab/file.js' },
  { id: 'win', codeProjectId: 'p', source_file: 'a\\one\\second.js' },
  { id: 'abs', codeProjectId: 'p', file: '/private/data.js' },
  { id: 'parent', codeProjectId: 'p', file: 'a/../secret.js' },
  { id: 'drive', codeProjectId: 'p', file: 'C:\\private\\data.js' },
  { id: 'origin-only', codeProjectId: 'p', origin_file: 'a/one/guess.js' },
];
const bounded = folderProjection(boundaries, { projectId: 'p', projectPath: 'a' });
assert.equal(bounded.nodes.length, boundaries.length);
assert.equal(bounded.buckets.get(JSON.stringify(['file', 'p', null])).referenceNodeCount, 1);
assert.equal(bounded.buckets.get(JSON.stringify(['file', 'p', null])).invalidPathCount, 3);
assert.ok(bounded.buckets.has(JSON.stringify(['file', 'p', 'ab/file.js'])));
const inside = folderProjection(boundaries, { projectId: 'p', projectPath: 'a', directory: 'a/one/' });
assert.deepEqual(inside.nodes, [boundaries[0], boundaries[2]]);
assert.equal(inside.membership.get('win'), JSON.stringify(['file', 'p', 'a/one/second.js']));
for (const directory of ['ab/', '../a/', '/a/', 'C:\\a\\']) {
  const invalid = folderProjection(boundaries, { projectId: 'p', projectPath: 'a', directory });
  assert.equal(invalid.directory, null);
  assert.equal(invalid.invalidDirectory, true);
}
assert.equal(isFolderMember(boundaries[0], { projectId: 'p', directory: 'a/' }), true);
assert.equal(isFolderMember(boundaries[1], { projectId: 'p', directory: 'a/' }), false);
assert.equal(isFolderMember(boundaries[2], { projectId: 'p', directory: 'a/one/' }), true);
assert.equal(isFolderMember(boundaries[6], { projectId: 'p', directory: 'a/' }), false);
assert.equal(isFolderMember(boundaries[0], { projectId: 'q', directory: 'a/' }), false);
assert.equal(isFolderMember(boundaries[0], { projectId: 'p', directory: '../a/' }), false);
assert.equal(isFolderMember(boundaries[6], { projectId: 'p', directory: null }), true);
assert.throws(() => folderProjection(boundaries, { projectId: 'p', projectPath: '../a' }), TypeError);
assert.equal(folderProjection([], { projectId: 'p' }).buckets.size, 0);
const foreign = folderProjection(nodes, { projectId: 'q', projectPath: 'packages/components' });
assert.equal(foreign.nodes.length, 1);
assert.notEqual(foreign.membership.get('other-owner'), result.membership.get('root'));
const repeated = folderProjection(nodes, { projectId: 'p', projectPath: 'packages/components' });
assert.deepEqual([...result.membership], [...repeated.membership]);
const reversed = folderProjection([...nodes].reverse(), { projectId: 'p', projectPath: 'packages/components' });
for (const [id, destination] of result.membership) assert.equal(reversed.membership.get(id), destination);
assert.deepEqual(reversed.nodes, [...result.nodes].reverse());
assert.equal(JSON.stringify(nodes), before);
for (const bucket of bounded.buckets.values()) assert.equal(bucket.nodeCount, bucket.sourceNodeCount + bucket.referenceNodeCount + bucket.invalidPathCount);

// Diagnostic timing only: all 30k raw nodes remain reachable; no machine-specific time assertion.
const many = Array.from({ length: 30000 }, (_, i) => ({ id: `n${i}`, codeProjectId: 'p', file: `src/area${i % 20}/file${i % 1000}.js` }));
const started = performance.now();
const large = folderProjection(many, { projectId: 'p', projectPath: 'src' });
assert.equal(large.nodes.length, many.length);
assert.equal(large.membership.size, many.length);
assert.equal(large.buckets.size, 20);
assert.equal([...large.buckets.values()].reduce((sum, bucket) => sum + bucket.nodeCount, 0), many.length);
console.log(`folder overview PASS; 30000 nodes in ${(performance.now() - started).toFixed(1)} ms`);
