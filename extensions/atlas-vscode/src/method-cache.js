'use strict';

const {createHash} = require('node:crypto');
const {createReadStream} = require('node:fs');
const {stat} = require('node:fs/promises');
const {checkedPath} = require('./location');

const LIMIT_BYTES = 8 * 1024 * 1024;
const LIMIT_ENTRIES = 16;
const TTL_MS = 60000;

/** Храним только хеши. Большие зависимости и файлы, изменившиеся за время запроса, пропускают кэш. */
async function fingerprint(folder, files, started, signal) {
  const hashes = [];
  let remaining = LIMIT_BYTES;
  for (const file of files) {
    signal?.throwIfAborted();
    const filename = await checkedPath(folder, file);
    const before = await stat(filename);
    if (before.size > remaining || before.ctimeMs >= started || before.mtimeMs >= started) return;
    const digest = createHash('sha256');
    for await (const bytes of createReadStream(filename, {signal})) {
      remaining -= bytes.length;
      if (remaining < 0) return;
      digest.update(bytes);
    }
    const after = await stat(filename);
    if (before.ctimeMs !== after.ctimeMs || before.ino !== after.ino || before.size !== after.size) return;
    hashes.push(digest.digest('hex'));
  }
  return hashes;
}

/** Ключ относится только к подтверждённой карте. При смене снимка нельзя вернуть старые связи. */
function keyFor({port, hash, line, depth}, {folder, project, file}) {
  return JSON.stringify([port, folder, project.id, project.snapshotId, file, hash, line, depth]);
}

/** Отдельный кэш вызовов на панель. Никогда не обслуживает трассировку или незаписанные буферы. */
class MethodCache {
  constructor() {
    this.entries = new Map();
  }

  /** Путь, файл и хеши перепроверяются и после нажатия «Назад». */
  async get(options, selection) {
    const key = keyFor(options, selection);
    const entry = this.entries.get(key);
    if (!entry) return;
    this.entries.delete(key);
    if (performance.now() - entry.time >= TTL_MS) return;
    const actual = await fingerprint(selection.folder, entry.files, entry.started, options.signal);
    if (!actual || !entry.hashes.every((hash, i) => hash === actual[i])) return;
    this.entries.set(key, entry);
    return structuredClone(entry.graph);
  }

  /** Кэш допустим только для результатов, где известен весь проверенный набор файлов. */
  async put(options, selection, started, graph, freshness) {
    const files = [...new Set(graph.nodes.map(node => node.file))];
    if (freshness?.status !== 'match' || freshness.neighborSourceLimitReached ||
        files.length !== freshness.verifiedFiles) return;
    const hashes = await fingerprint(selection.folder, files, started, options.signal);
    if (!hashes || hashes[files.indexOf(selection.file)] !== options.hash.toLowerCase()) return;
    if (this.entries.size >= LIMIT_ENTRIES) this.entries.delete(this.entries.keys().next().value);
    this.entries.set(keyFor(options, selection),
      {started, time: performance.now(), files, hashes, graph: structuredClone(graph)});
  }
}

module.exports = {MethodCache};
