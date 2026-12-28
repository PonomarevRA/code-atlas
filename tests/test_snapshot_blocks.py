"""Restartable compressed pages retain the canonical gzip and manifest contract."""

import gzip
import json
import os
from random import Random
from threading import get_ident
from unittest.mock import patch
import zlib

import pytest

from atlas import snapshot_blocks as blocks, snapshot_objects as store, snapshot_pages
from atlas.code_tree_context_pages import PageDirectory
from atlas.snapshot_object_store import (
    VerifiedSnapshotObjects, canonical_bytes, checked_object_path, write_encoded_object,
)


@pytest.fixture
def sample(tmp_path, monkeypatch):
    """Use literal, escaped and multibyte input across variable-sized boundaries."""
    monkeypatch.setattr(store, 'PAGE_THRESHOLD', 0)
    monkeypatch.setattr(blocks, '_TARGET', 4096)
    rng = Random(118)
    rows = [{'id': str(i), 'values': [''.join(rng.choices('Aé字,"\x00[]💡', k=i % 40 + 8)), i * 1.7]}
            for i in range(700)]
    path = tmp_path / 'project' / 'snapshot' / 'atlas-graph.json'
    return path, {'nodes': rows, 'edges': [], 'metadata': {'name': '𐍈', 'empty': []}}


def _first(path, manifest):
    """Resolve the immutable gzip by content key, never by a path in the page."""
    ref = manifest['nodes'][0]
    return checked_object_path(store.object_root(path), ref['hash']), ref


def test_one_member_and_sparse_read(sample, monkeypatch):
    """The first, middle and last rows require exactly three compressed ranges."""
    path, payload = sample
    manifest = store.write_snapshot(path, payload)
    leaf, ref = _first(path, manifest)
    assert manifest['logicalBytes'] == len(canonical_bytes(payload))
    decoder = zlib.decompressobj(31)
    assert decoder.decompress(leaf.read_bytes()) == canonical_bytes(payload['nodes'])
    assert decoder.eof and not decoder.unused_data
    assert store.read_snapshot(path) == payload
    wanted = [699, 0, 320, 0, 699]
    expected = [payload['nodes'][i] for i in wanted]
    directory = PageDirectory(path, manifest=manifest, pinned=True)
    monkeypatch.setattr(directory._row_index, 'select', lambda *_: pytest.fail('read whole page'))
    with patch.object(blocks, '_inflate', wraps=blocks._inflate) as inflate:
        assert directory.rows('nodes', wanted) == expected
        assert len(inflate.call_args_list) == 3
        assert sum(args.args[1][4] for args in inflate.call_args_list) < ref['bytes'] // 2
        assert sum(args.args[1][3] for args in inflate.call_args_list) < leaf.stat().st_size // 2
    assert directory.rows('nodes', range(len(payload['nodes']))) == payload['nodes']


@pytest.mark.parametrize('old', [True, False])
def test_canonical_reader_without_index_or_pin(sample, monkeypatch, old):
    """Legacy objects may win the publication race. Never seek without a validated revision."""
    path, graph = sample
    if old:
        write_encoded_object(store.object_root(path), canonical_bytes(graph['nodes']))
    manifest = store.write_snapshot(path, graph)
    monkeypatch.setattr(blocks, '_inflate', lambda *_: pytest.fail('used unverified block'))
    reader = PageDirectory(path, manifest=manifest, pinned=old)
    assert reader.rows('nodes', [17]) == [graph['nodes'][17]]


def test_damaged_restart_directory_uses_the_authenticated_full_page(sample, monkeypatch):
    """Bad optional metadata cannot make a valid gzip unreadable or change the selected row."""
    path, graph = sample
    manifest = store.write_snapshot(path, graph)
    file, _ = _first(path, manifest)
    data = bytearray(file.read_bytes())
    data[len(blocks._GZIP) + blocks._PREFIX.size + 2] ^= 1
    file.write_bytes(data)
    monkeypatch.setattr(blocks, '_inflate', lambda *_: pytest.fail('trusted invalid table'))
    reader = PageDirectory(path, manifest=manifest, pinned=True)
    assert reader.rows('nodes', [13]) == [graph['nodes'][13]]


def test_invalid_compressed_ranges_and_untrusted_lengths(sample):
    """Bound expansion even on a syntactically plausible truncated block."""
    path, graph = sample
    manifest = store.write_snapshot(path, graph)
    file, ref = _first(path, manifest)
    with file.open('rb') as source:
        first = blocks._directory(source, ref, ref['count'])[0]
        row, count, offset, size, expanded, digest = first
        with pytest.raises(ValueError):
            blocks._inflate(source, (row, count, offset, size, expanded - 1, digest), False)
        with pytest.raises(ValueError):
            blocks._inflate(source, first, True)
    damaged = bytearray(file.read_bytes())
    damaged[offset] ^= 1
    file.write_bytes(damaged)
    with pytest.raises(ValueError):
        PageDirectory(path, manifest=manifest, pinned=True).rows('nodes', [0])
    with pytest.raises(ValueError):
        store.read_snapshot(path)


def test_idempotent_republication_and_cancelled_write(sample, monkeypatch):
    """Unchanged objects are not rewritten. An I/O failure never replaces the old manifest."""
    path, graph = sample
    verified = VerifiedSnapshotObjects()
    manifest = store.write_snapshot(path, graph, verified=verified)
    before = path.read_bytes()
    leaf, _ = _first(path, manifest)
    identity = leaf.stat().st_ino
    verified.start()
    assert store.write_snapshot(path, graph, verified=verified) == manifest
    assert not verified.written and leaf.stat().st_ino == identity

    def fail(stream, *_):
        """Interrupt the private write before it can be linked."""
        stream.write(b'partial')
        raise OSError('interrupted')

    monkeypatch.setattr(blocks, '_emit', fail)
    with pytest.raises(OSError, match='interrupted'):
        store.write_snapshot(path, {**graph, 'nodes': list(reversed(graph['nodes']))})
    assert path.read_bytes() == before and store.read_snapshot(path) == graph
    assert not list(store.object_root(path).rglob('*.tmp'))


def test_width_jump_never_serializes_a_speculative_batch(monkeypatch):
    """A tiny prefix must not cause 20 MiB of temporary JSON or repeated encodings."""
    rows = [{'id': 0}] + [{'text': 'x' * (40 * 1024)}] * 511
    encode = json.JSONEncoder.encode
    sizes = []

    def observe(encoder, value):
        """Measure every temporary JSON string, including those discarded before yield."""
        result = encode(encoder, value)
        sizes.append(len(result))
        return result

    monkeypatch.setattr(json.JSONEncoder, 'encode', observe)
    offset = 0
    for count, raw in blocks._parts(rows, 16 * 1024 * 1024):
        assert len(raw) <= blocks._TARGET
        assert json.loads(raw) == rows[offset:offset + count]
        offset += count
    assert offset == len(rows) == len(sizes)
    assert max(sizes) <= blocks._TARGET


def test_indivisible_row_obeys_byte_budget(monkeypatch):
    """An oversized row may occupy its own block but must fit the page with brackets."""
    monkeypatch.setattr(blocks, '_TARGET', 8)
    rows = ['é' * 10]
    size = len(canonical_bytes(rows))
    assert list(blocks._parts(rows, size)) == [(1, canonical_bytes(rows))]
    with pytest.raises(ValueError, match='expanded budget'):
        list(blocks._parts(rows, size - 1))


def test_wide_rows_split_before_publication(sample, monkeypatch):
    """One page can become several objects without losing ordering or logical size."""
    path, graph = sample
    monkeypatch.setattr(snapshot_pages, 'MAX_OBJECT_BYTES', 1300)
    manifest = store.write_snapshot(path, graph)
    assert len(manifest['nodes']) > 1 and max(r['bytes'] for r in manifest['nodes']) <= 1300
    assert store.read_snapshot(path) == graph
    for ref in manifest['nodes']:
        file = checked_object_path(store.object_root(path), ref['hash'])
        assert len(gzip.decompress(file.read_bytes())) == ref['bytes']


@pytest.mark.parametrize('failure', ['worker', 'progress'])
def test_pipeline_failure_does_not_publish_or_leave_queued_writes(sample, monkeypatch, failure):
    """A cancelled producer or a failed writer joins before returning to the caller."""
    path, graph = sample
    store.write_snapshot(path, graph)
    initial = path.read_bytes()
    main = get_ident()
    started = []
    publish = snapshot_pages.publish_group

    def writer(*args):
        """Record actual publication attempts on the single compression worker."""
        started.append(get_ident())
        if failure == 'worker':
            raise OSError('worker')
        return publish(*args)

    def cancel(phase, done, total):
        """Progress is synchronous on the caller, before the next group is submitted."""
        assert get_ident() == main and phase == 'paged-nodes'
        assert 0 < done < total
        raise OSError('progress')

    monkeypatch.setattr(snapshot_pages, 'publish_group', writer)
    monkeypatch.setattr(snapshot_pages, 'publication_rows', cancel)
    with pytest.raises(OSError, match=failure):
        store.write_snapshot(path, {**graph, 'nodes': graph['nodes'] * 12})
    assert len(started) == 1 and started[0] != main
    assert path.read_bytes() == initial
    assert store.read_snapshot(path) == graph


@pytest.mark.skipif(os.name != 'posix', reason='strong saved index needs POSIX file revisions')
def test_changed_skipped_block_invalidates_saved_index(sample):
    """A saved topology ceases to authorize seeks when another block changes in place."""
    from atlas.code_tree_compact import CompactContext
    from atlas.code_tree_topology_storage import publish_topology

    path, graph = sample
    graph['metadata']['provider'] = 'Code Tree'
    manifest = store.write_snapshot(path, graph)
    assert publish_topology(path, graph, manifest, budget=0)
    context = CompactContext()
    try:
        def first():
            """Ask only for the first block via the public revision-checked path."""
            return context.paged(path, '0', neighbors=False, stamp=lambda p: [*store.snapshot_source_stamp(p), 0, 0, (0, 0)], budget=0)
        assert first()['nodes'] == graph['nodes'][:1]
        leaf, ref = _first(path, manifest)
        with leaf.open('rb') as source:
            offset = blocks._directory(source, ref, ref['count'])[-1][2]
        saved = leaf.stat()
        contents = bytearray(leaf.read_bytes())
        contents[offset] ^= 0x80
        leaf.write_bytes(contents)
        os.utime(leaf, ns=(saved.st_atime_ns, saved.st_mtime_ns))
        with pytest.raises(ValueError):
            first()
    finally:
        context.clear()
