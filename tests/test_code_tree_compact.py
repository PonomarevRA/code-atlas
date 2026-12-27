"""Parity, revision isolation and fallback of Code Tree context reads."""

import os

import pytest

from atlas import code_tree_compact, store
from atlas.graph_context import GraphContextError, read_graph_neighbors, read_graph_node
from test_grouping_cache import legacy_store


@pytest.fixture
def published(tmp_path):
    """Use the real store and revision checks without requiring the native tool."""
    state, project, path, _ = legacy_store(tmp_path)
    graph = {
        'metadata': {'provider': 'Code Tree', 'snapshotId': 'first'},
        'nodes': [{'id': 'z', 'label': 'old'}, {'id': 'я'}, {'id': 'a'},
                  {'id': 'z', 'label': 'current'}, {'id': 'isolated'}],
        'edges': [{'source': left, 'target': right, 'column': column}
                  for column, (left, right) in enumerate([
                      ('z', 'я'), ('z', 'missing'), ('a', 'z'), ('z', 'z'),
                      ('z', 'я'), ('я', 'a'), ('missing', 'z')])],
    }
    store.write_json(path, graph)
    try:
        yield state, project, path, graph
    finally:
        state.close()


def test_compact_pages_and_nodes_match_scan(published):
    """Reproduce cursor bytes, duplicates, loops, missing endpoints and isolated nodes."""
    state, project, _, graph = published
    context = state._code_tree_context
    assert state.graph_context_snapshot(project, 'z', 'first') == read_graph_node(graph, 'z')
    assert context._region is None
    for node_id in ('z', 'я', 'a', 'isolated'):
        for direction in ('incoming', 'outgoing', 'both'):
            cursor = None
            while True:
                expected = read_graph_neighbors(graph, node_id, direction, 1, cursor)
                page = state.graph_context_snapshot(project, node_id, 'first', direction, 1, cursor)
                assert page == expected
                page['nodes'][0]['label'] = 'client mutation'
                cursor = expected['nextRef']
                if cursor is None:
                    break
        assert state.graph_context_snapshot(project, node_id, 'first') == read_graph_node(graph, node_id)
    assert isinstance(context._region, code_tree_compact.mmap)
    for missing, status in [('missing', 404), (123, 400)]:
        with pytest.raises(GraphContextError) as err:
            state.graph_context_snapshot(project, missing, 'first', 'both')
        assert err.value.status == status


def test_retained_mapping_tracks_file_and_semantic_revision(published, monkeypatch):
    """Never reuse stale row positions for a replaced file or a different overlay."""
    state, project, path, graph = published
    page = state.graph_context_snapshot(project, 'z', 'first', 'both', 1)
    context = state._code_tree_context
    initial = context._region
    state.graph_context_snapshot(project, 'a', 'first', 'incoming')
    assert initial is context._region
    graph['edges'].insert(0, {'source': 'isolated', 'target': 'z'})
    store.write_json(path, graph)
    with pytest.raises(GraphContextError) as stale:
        state.graph_context_snapshot(project, 'z', 'first', 'both', 1, page['nextRef'])
    assert stale.value.status == 409
    assert initial.closed
    assert state.graph_context_snapshot(project, 'z', 'first', 'both') == read_graph_neighbors(graph, 'z')
    for revision in ('first-delta', 'second-delta'):
        graph['metadata']['semanticEnrichment'] = {'revision': revision}
        graph['edges'].append({'source': 'a', 'target': 'isolated'})
        monkeypatch.setattr(state.semantic_overlay, 'project', lambda *_: graph)
        page = state.graph_context_snapshot(project, 'isolated', 'first', 'both')
        assert page == read_graph_neighbors(graph, 'isolated')
    final = context._region
    state.close()
    assert final.closed


def test_eviction_invalidates_even_with_same_file_stamp(published):
    """A fresh retention entry may not borrow ordinals from the old object layout."""
    state, project, path, graph = published
    state.graph_context_snapshot(project, 'z', 'first', 'both')
    initial = state._code_tree_context._region
    stamp = path.stat()
    graph['nodes'].reverse()
    graph['edges'].reverse()
    store.write_json(path, graph)
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    state._published_graph.pop(project)
    assert state.graph_context_snapshot(project, 'z', 'first', 'both') == read_graph_neighbors(graph, 'z')
    assert initial.closed


@pytest.mark.parametrize('reason', ['unsupported', 'oversize', 'graphify'])
def test_fallback_matches_exact_scan(published, monkeypatch, reason):
    """Preserve the original path for unrelated providers, over-budget graphs and mmap errors."""
    state, project, path, graph = published
    if reason == 'unsupported':
        def unavailable(*_):
            """Simulate an OS without sufficient mapping capacity."""
            raise OSError('cannot map')
        monkeypatch.setattr(code_tree_compact, 'mmap', unavailable)
    elif reason == 'oversize':
        monkeypatch.setattr(store, 'MAX_PUBLISHED_SOURCE_BYTES', 1)
    else:
        graph['metadata']['provider'] = 'Graphify'
        store.write_json(path, graph)
    assert state.graph_context_snapshot(project, 'z', 'first', 'both') == read_graph_neighbors(graph, 'z')
    assert state._code_tree_context._region is None


@pytest.fixture
def paged(published, monkeypatch):
    """Force real short object pages and the over-budget path using a tiny graph."""
    from atlas import snapshot_objects, snapshot_pages
    from atlas.health_payload_codec import encode_health_payloads

    state, project, path, graph = published
    state.projects[project]['_rawGraph'] = str(path.parent / 'code-tree' / 'graph.ctg')
    monkeypatch.setattr(store, 'MAX_PUBLISHED_SOURCE_BYTES', 1)
    monkeypatch.setattr(snapshot_objects, 'PAGE_THRESHOLD', 1)
    monkeypatch.setattr(snapshot_pages, 'PAGE_ROWS', 2)
    monkeypatch.setattr(snapshot_pages, 'HEADER_CHARS', 32)
    graph['nodes'][3]['health'] = {'organization': {'provider': 'captured'}}
    manifest = snapshot_objects.write_snapshot(path, encode_health_payloads(graph))
    return state, project, path, graph, manifest


def test_large_pages_read_only_selected_rows_after_validation(paged, monkeypatch):
    """Force hash collisions and check exact IDs, restored health, cursors and bounded page reads."""
    from atlas import code_tree_context_pages as pages
    state, project, _, graph, manifest = paged
    monkeypatch.setattr(code_tree_compact, '_tag', lambda key: 7)
    assert state.graph_context_snapshot(project, 'z', 'first') == read_graph_node(graph, 'z')
    assert project not in state._published_graph
    assert state._code_tree_context._pages is not None
    monkeypatch.setattr(pages, 'read_snapshot', lambda *a, **kw: pytest.fail('revalidated unchanged graph'))
    seen = []
    read = pages.read_object

    def track(root, ref):
        """Capture exactly which objects are loaded on a single warm read."""
        seen.append(ref['hash'])
        return read(root, ref)
    monkeypatch.setattr(pages, 'read_object', track)
    assert state.graph_context_snapshot(project, 'z', 'first') == read_graph_node(graph, 'z')
    assert set(seen) == {manifest['nodes'][1]['hash'], *(part['hash'] for part in manifest['parts'])}
    page = state.graph_context_snapshot(project, 'z', 'first', 'both', 2)
    assert page == read_graph_neighbors(graph, 'z', 'both', 2)
    cursor = page['nextRef']
    assert state.graph_context_snapshot(project, 'z', 'first', 'both', 2, cursor) == read_graph_neighbors(
        graph, 'z', 'both', 2, cursor)
    with pytest.raises(GraphContextError) as missing:
        state.graph_context_snapshot(project, 'missing', 'first')
    assert missing.value.status == 404


def test_pages_reject_stale_and_unrelated_damaged_objects(paged):
    """Replacing a manifest under the same ID or losing an unrelated edge invalidates a warm hit."""
    from atlas.snapshot_object_store import checked_object_path
    from atlas.snapshot_objects import object_root, write_snapshot
    state, project, path, graph, _ = paged
    old = state.graph_context_snapshot(project, 'z', 'first', 'both', 1)
    graph['edges'].reverse()
    manifest = write_snapshot(path, graph)
    with pytest.raises(GraphContextError) as stale:
        state.graph_context_snapshot(project, 'z', 'first', 'both', 1, old['nextRef'])
    assert stale.value.status == 409
    checked_object_path(object_root(path), manifest['edges'][-1]['hash']).write_bytes(b'corrupt')
    with pytest.raises(store.StoreError) as bad:
        state.graph_context_snapshot(project, 'isolated', 'first')
    assert bad.value.status == 409


def test_pages_validate_unselected_health_references(paged):
    """A broken codec reference on a different page must block the first lookup."""
    from atlas.snapshot_objects import read_snapshot, write_snapshot

    state, project, path, _, _ = paged
    payload = read_snapshot(path)
    payload['nodes'][3]['health']['organization']['index'] = -1
    write_snapshot(path, payload)
    with pytest.raises(store.StoreError) as bad:
        state.graph_context_snapshot(project, 'isolated', 'first')
    assert bad.value.status == 409
    assert state._code_tree_context._region is None


def test_pages_refuse_a_revision_change_during_read(paged, monkeypatch):
    """Do not publish an index or payload that crossed a health overlay revision."""
    state, project, path, _, _ = paged
    original = state._search_stamp

    def turn_over(snapshot, **options):
        """Publish a derivative between the first revision check and page restoration."""
        value = original(snapshot, **options)
        path.with_name('code-health-overlay.json').write_text('{}')
        return value

    monkeypatch.setattr(state, '_search_stamp', turn_over)
    with pytest.raises(store.StoreError) as stale:
        state.graph_context_snapshot(project, 'isolated', 'first')
    assert stale.value.status == 409
    assert state._code_tree_context._region is None


def test_paged_context_applies_health_overlay_to_selected_rows(paged, monkeypatch):
    """Health updates do not require decoding the rest of the graph."""
    from atlas import health_snapshot_overlay as health
    from copy import deepcopy

    state, project, path, graph, _ = paged
    path.with_name('code-health-overlay.json').write_text('{}')
    overlay = {key: key for key in ('jobId', 'snapshotId', 'policyVersion', 'analyzerVersion', 'sourceHash', 'measuredAt')}
    overlay.update(nodes={'z': {'health': {'organization': {'provider': 'derived'}}}}, codeHealth={})
    monkeypatch.setattr(health, 'read_overlay', lambda _: overlay)
    monkeypatch.setattr(state, '_published_snapshot',
                        lambda *_: pytest.fail('health-only overlay required a full graph'))
    expected = health.apply_overlay(deepcopy(graph), path)
    assert state.graph_context_snapshot(project, 'z', 'first') == read_graph_node(expected, 'z')
    assert state.graph_context_snapshot(project, 'z', 'first', 'both') == read_graph_neighbors(expected, 'z')


def test_paged_context_defers_to_canonical_reader_on_semantic_overlay(paged, monkeypatch):
    """A new topology overlay forces the full overlay-aware reader even on a warm hit."""
    state, project, path, graph, _ = paged
    state.graph_context_snapshot(project, 'z', 'first')
    path.with_name('semantic-overlay.json').write_text('{}')
    calls = []
    original = state._published_snapshot

    def capture(*args):
        """Record the fallback without changing canonical overlay behavior."""
        calls.append(args)
        return original(*args)
    monkeypatch.setattr(state, '_published_snapshot', capture)
    assert state.graph_context_snapshot(project, 'z', 'first') == read_graph_node(graph, 'z')
    assert calls == [(project, path)]


def test_saved_index_uses_only_selected_pages_on_cold_read(paged, monkeypatch):
    """A fresh mmap can read the verified revision without reconstructing its topology."""
    from atlas import code_tree_context_pages as pages
    from atlas.code_tree_topology_storage import FILENAME, publish_topology

    state, project, path, graph, manifest = paged
    assert publish_topology(path, graph, manifest, budget=1)
    assert path.with_name(FILENAME).stat().st_size > 0
    monkeypatch.setattr(pages, 'read_snapshot', lambda *a, **kw: pytest.fail('cold graph reload'))
    assert state.graph_context_snapshot(project, 'z', 'first', 'both', 2) == read_graph_neighbors(graph, 'z', 'both', 2)
    region = state._code_tree_context._region
    with memoryview(region) as view:
        assert view.readonly
    # A fresh context can recover the on-disk index after closing the original mapping.
    state._code_tree_context.clear()
    assert region.closed
    assert state.graph_context_snapshot(project, 'z', 'first') == read_graph_node(graph, 'z')


@pytest.mark.parametrize('change', ['checksum', 'stale'])
def test_saved_index_treats_corrupt_or_stale_cache_as_miss(paged, change):
    """No damaged derivative can hide a missing edge or change its order."""
    from atlas.code_tree_topology_storage import FILENAME, publish_topology
    from atlas.snapshot_objects import write_snapshot

    state, project, path, graph, manifest = paged
    assert publish_topology(path, graph, manifest, budget=1)
    if change == 'checksum':
        with path.with_name(FILENAME).open('r+b') as index:
            index.seek(-1, os.SEEK_END)
            byte = index.read(1)[0]
            index.seek(-1, os.SEEK_END)
            index.write(bytes([byte ^ 1]))
    else:
        graph['edges'].reverse()
        write_snapshot(path, graph)
    assert state.graph_context_snapshot(project, 'z', 'first', 'both') == read_graph_neighbors(graph, 'z')
    assert state._code_tree_context._offset == 0


def test_saved_index_refuses_a_damaged_unselected_page(paged):
    """A changed canonical page invalidates the saved index even for a different node."""
    from atlas.code_tree_topology_storage import publish_topology
    from atlas.snapshot_object_store import checked_object_path
    from atlas.snapshot_objects import object_root

    state, project, path, _, manifest = paged
    payload = state._read_graph(path)
    assert publish_topology(path, payload, manifest, budget=1)
    damaged = checked_object_path(object_root(path), manifest['edges'][-1]['hash'])
    original = damaged.stat()
    damaged.write_bytes(b'x' * original.st_size)
    os.utime(damaged, ns=(original.st_atime_ns, original.st_mtime_ns))
    with pytest.raises(store.StoreError) as invalid:
        state.graph_context_snapshot(project, 'isolated', 'first')
    assert invalid.value.status == 409
