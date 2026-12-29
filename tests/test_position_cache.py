"""Position cache equivalence, publication boundaries and source freshness."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest

from atlas import interactive_snapshot, store
from atlas.interactive_snapshot import InteractiveSnapshot
from atlas.position_context import PositionContextError, PositionContextInput
from atlas.position_context import cache
from atlas.position_context_api import read_position_context
from atlas.search_pages import SearchPages
from atlas.snapshot_object_store import checked_object_path
from atlas.snapshot_objects import object_root, write_snapshot
from test_grouping_cache import legacy_store
from test_position_context import fixture, query


def _sample(root):
    """Include a duplicate edge, dispatch and a missing target to compare coverage."""
    graph, _ = fixture(root, 'def top():\n    mid(None)\n\ndef mid(x):\n    end()\n\ndef end():\n    pass\n',
                       [('top', 'top', 1), ('mid', 'mid', 4), ('end', 'end', 7)],
                       edges=[('top', 'mid', 'calls', 2), ('top', 'mid', 'calls', 2),
                              ('mid', 'end', 'dispatches_to', 5), ('end', 'missing', 'calls', 8)])
    graph['nodes'][1]['file'] = './code.py'
    return graph


def _facts(value):
    """Ignore read timestamps only. Hashes, edge order and all binding claims must agree."""
    if isinstance(value, dict):
        return {k: _facts(v) for k, v in value.items() if k not in ('sourceReadAt', 'currentReadAt')}
    if isinstance(value, list):
        return [_facts(v) for v in value]
    return value


@pytest.mark.parametrize('mode', ['full', 'compact'])
@pytest.mark.parametrize('direction', ['both', 'incoming', 'outgoing'])
def test_lookup_preserves_evidence_and_reads_current_sources(tmp_path, mode, direction):
    """Reusing lookup tables must preserve traversal, caller evidence and file freshness."""
    graph = _sample(tmp_path)
    view = InteractiveSnapshot(tmp_path)
    indexed = cache.indexed_graph(tmp_path, graph, view, SearchPages().share)
    for depth in (1, 2):
        options = dict(direction=direction, view=mode, depth=depth)
        expected = query(tmp_path, graph, 5, **options)
        if mode == 'compact' and direction != 'incoming':
            assert expected['dependencyFreshness']['reason'] == 'edge-binding-unverified'
        else:
            assert expected['status'] == 'resolved'
        assert _facts(query(tmp_path, indexed, 5, **options)) == _facts(expected)
    path = tmp_path / 'code.py'
    path.write_text(path.read_text().replace('    end()', '    pass'))
    stale = query(tmp_path, indexed, 5, **options)
    assert stale['status'] == 'unknown'
    assert _facts(stale) == _facts(query(tmp_path, graph, 5, **options))


def test_position_index_singleflight_and_eviction(tmp_path, monkeypatch):
    """Different positions share one lookup while a changed topology gets a new one."""
    state, project, path, _ = legacy_store(tmp_path)
    graph = _sample(tmp_path)
    graph['snapshotId'] = graph['metadata']['snapshotId'] = 'first'
    monkeypatch.setattr(store, 'MAX_PUBLISHED_SOURCE_BYTES', 0)
    builds = []
    original = cache.index

    def counted(raw):
        """Count real index construction on the API path."""
        builds.append(len(raw['nodes']))
        return original(raw)

    barrier = Barrier(8)

    def read(line):
        """Read distinct lines to bypass whole-response singleflight."""
        barrier.wait(timeout=10)
        body = PositionContextInput(snapshotId='first', file='code.py', line=line)
        return read_position_context(state, project, body)

    monkeypatch.setattr(cache, 'index', counted)
    try:
        write_snapshot(path, graph)
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(read, range(1, 9)))
        assert builds == [3]
        assert results[4]['anchorId'] == 'mid'
        assert results[4]['incoming']['nodes'] == ['top']
        graph['edges'] = []
        write_snapshot(path, graph)
        body = PositionContextInput(snapshotId='first', file='code.py', line=5)
        assert not read_position_context(state, project, body)['incoming']['nodes']
        assert builds == [3, 3]
        assert not state._search_pages.pending
    finally:
        state.close()


def test_follower_verifies_after_its_own_read():
    """An exit check already sampling old data cannot vouch for a later reader."""
    pages = SearchPages()
    started, joined = Event(), Event()

    def first_stamp():
        """Simulate a slow revision scan about to return its original value."""
        started.set()
        assert joined.wait(5)
        return 'original'

    def follower_share(key, read):
        """Signal only when the follower actually waits on an in-progress scan."""
        if key == ('exit', 'project'):
            with pages.pending_lock:
                pending = pages.pending[key]
            joined.set()
            return pending.result(timeout=5)
        return pages.share(key, read)

    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(cache.verified_revision, 'project', pages.share, first_stamp)
        assert started.wait(5)
        assert cache.verified_revision('project', follower_share, lambda: 'new') == 'new'
        assert first.result(timeout=5) == 'original'
    assert not pages.pending


@pytest.mark.parametrize('mode', ['full', 'compact'])
def test_oversized_position_projection_preserves_order_hashes_and_limits(tmp_path, mode):
    """Require equivalent complete responses even with conflicting captured evidence."""
    graph = _sample(tmp_path)
    anchor = graph['nodes'][1]
    anchor['attributeFacts'] = {**anchor.pop('complexity'), 'attributes': ['a' * 10000]}
    graph['edges'][0]['evidence'] = {'signature': 'mid(x)'}
    for conflicting in (False, True):
        if conflicting:
            anchor['commentSource'] = {'sourceHash': 'a' * 64, 'sourceKind': 'snapshot-captured-source'}
        projected = cache.position_projection(graph, 4096)
        assert projected is not None
        assert 'attributes' not in projected.graph['nodes'][1]['attributeFacts']
        indexed = cache.indexed_graph(tmp_path, projected.graph, projected, SearchPages().share)
        for direction in ('both', 'incoming', 'outgoing'):
            options = dict(view=mode, direction=direction, maxNodes=2)
            expected = query(tmp_path, graph, 5, **options)
            actual = query(tmp_path, indexed, 5, **options)
            assert _facts(actual) == _facts(expected)
            if conflicting:
                assert actual['sourceProvenance']['reason'] == 'captured-hash-conflict'
    assert cache.position_projection(graph, 100) is None
    assert anchor['attributeFacts']['attributes'] == ['a' * 10000]


def test_oversized_positions_reuse_only_verified_rows(tmp_path, monkeypatch):
    """Switch depths, sources, readers and snapshot revisions on one retained manifest."""
    state, project, path, _ = legacy_store(tmp_path)
    graph = _sample(tmp_path)
    graph['snapshotId'] = graph['metadata']['snapshotId'] = 'first'
    graph['nodes'][0]['description'] = 'display only' * 1024
    monkeypatch.setattr(store, 'MAX_PUBLISHED_SOURCE_BYTES', 0)
    monkeypatch.setattr(store, 'MAX_RETAINED_SOURCE_BYTES', 4096)
    monkeypatch.setattr(interactive_snapshot, 'MAX_RETAINED_SOURCE_BYTES', 4096)
    original = state._read_graph
    reads = []

    def counted(snapshot, **kwargs):
        """Record full decodes while leaving object integrity checks enabled."""
        reads.append(snapshot)
        return original(snapshot, **kwargs)

    def read(depth=1, **options):
        """Read the real endpoint service with explicit, distinct query budgets."""
        body = PositionContextInput(snapshotId='first', file='code.py', line=5, depth=depth, **options)
        return read_position_context(state, project, body)

    monkeypatch.setattr(state, '_read_graph', counted)
    try:
        write_snapshot(path, graph)
        assert read()['incoming']['nodes'] == ['top']
        assert read(2)['outgoing']['nodes'] == ['end']
        assert reads == [path]
        # A different endpoint must still receive all of the display metadata.
        described = state._read_snapshot_analysis(
            project, 'first', lambda root, data: data['nodes'][0], description=('checkout', 'top'))
        assert described['description'] == graph['nodes'][0]['description']
        assert reads == [path, path]
        source = tmp_path / 'code.py'
        text = source.read_text()
        source.write_text(text.replace('end()', 'alt()'))
        assert read(view='compact')['sourceProvenance']['status'] == 'changed'
        with pytest.raises(PositionContextError) as changed:
            read(expectedSourceHash=graph['nodes'][1]['complexity']['sourceHash'])
        assert changed.value.status == 409
        assert reads == [path, path]
        source.write_text(text)
        graph['edges'] = []
        manifest = write_snapshot(path, graph)
        assert read()['incoming']['nodes'] == []
        assert reads == [path, path, path]
        ref = manifest['nodes']['chunks'][0]
        checked_object_path(object_root(path), ref['hash']).unlink()
        with pytest.raises(store.StoreError) as corrupt:
            read()
        assert corrupt.value.status == 409
    finally:
        state.close()
