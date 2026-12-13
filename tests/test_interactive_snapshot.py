"""Large-map reader contracts exercised on real manifests under a tiny admission threshold."""

from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from threading import Event

import pytest

from atlas import health_snapshot_overlay, interactive_snapshot, search_pages, store
from atlas.health_payload_codec import encode_health_payloads
from atlas.mod_analysis import active_semantic_rules
from atlas.semantic_overlay import overlay_path, semantic_stamp
from atlas.snapshot_objects import object_root, write_snapshot
from atlas.snapshot_object_store import checked_object_path
from test_grouping_cache import legacy_store


@pytest.fixture
def projected(tmp_path, monkeypatch):
    """Include interned fields, timestamps, unowned facts and an edge across two source chunks."""
    state, project, path, graph = legacy_store(tmp_path)
    monkeypatch.setattr(store, 'MAX_PUBLISHED_SOURCE_BYTES', 0)
    node = graph['nodes'][0]
    node.update(codeProjectFacts={'name': 'shared'}, complexity={'score': 15},
                health={'sourceHash': 'a' * 64, 'sourceKind': 'snapshot-captured-source',
                        'measuredAt': 'yesterday', 'organization': {'score': 90},
                        'componentCoverage': {'files': 2}}, healthCallFacts=['call'],
                documentationHealth={'comment': 'kept'})
    graph['nodes'].append(dict(deepcopy(node), id='second', file='other.py'))
    graph['edges'].append({'source': 'second', 'target': 'first', 'relation': 'calls'})
    manifest = write_snapshot(path, encode_health_payloads(graph))
    try:
        yield state, project, path, graph, manifest
    finally:
        state.close()


def describe(state, project, raw_id='first'):
    """Request a detached selected row through the same analysis path as the checkout route."""
    def read(root, graph):
        return next(node for node in graph['nodes'] if node['id'] == raw_id)

    return state._read_snapshot_analysis(project, 'first', read, description=('checkout', raw_id))


def test_selective_hydration_matches_full_snapshot_and_refreshes_overlay(projected, monkeypatch):
    """Search, descriptions and positions share topology without leaking mutations to the next read."""
    state, project, path, graph, _ = projected
    assert state.search_project_nodes(project, 'first', 'shared', compact=True)['total'] == 2
    cached = state._search_pages.interactive.entry[1]
    assert not state._published_graph
    for node in cached.graph['nodes']:
        assert 'healthCallFacts' not in node and 'documentationHealth' not in node
        assert node['health'] == {'sourceHash': 'a' * 64, 'sourceKind': 'snapshot-captured-source'}
    first = describe(state, project)
    assert first == graph['nodes'][0]
    first['health']['organization']['score'] = -1
    assert describe(state, project, 'second') == graph['nodes'][1]
    assert describe(state, project) == graph['nodes'][0]
    assert state._search_pages.interactive.entry[1] is cached
    overlay = dict.fromkeys(('jobId', 'snapshotId', 'policyVersion', 'analyzerVersion', 'sourceHash', 'measuredAt'), 'v')
    overlay.update(codeHealth={}, nodes={'first': {'health': {'score': 17}, 'documentationHealth': {'changed': True}}})
    monkeypatch.setattr(health_snapshot_overlay, 'read_overlay', lambda _: overlay)
    path.with_name('code-health-overlay.json').write_text('{}')
    assert describe(state, project)['health'] == {'score': 17}
    assert describe(state, project)['documentationHealth'] == {'changed': True}
    assert state._search_pages.interactive.entry[1] is not cached
    state._search_pages.clear()
    assert state._search_pages.interactive.entry is None


def test_corrupt_unselected_chunk_is_never_hidden_by_projection(projected):
    """A missing peer object must invalidate warm reads even if the anchor chunk is intact."""
    state, project, path, _, manifest = projected
    describe(state, project)
    peer = manifest['nodes']['chunks'][1]
    checked_object_path(object_root(path), peer['hash']).unlink()
    with pytest.raises(store.StoreError) as error:
        describe(state, project)
    assert error.value.status == 409


def test_concurrent_reads_join_even_when_retention_is_disabled(projected, monkeypatch):
    """Different node requests share one in-flight graph and release the registry during I/O."""
    state, project, _, graph, _ = projected
    monkeypatch.setattr(interactive_snapshot, 'MAX_RETAINED_SOURCE_BYTES', 0)
    original = state._read_graph
    joined, release = Event(), Event()
    reads = []

    class WatchedFuture(Future):
        """Signal only when a second caller has actually joined the unfinished flight."""

        def result(self, timeout=None):
            if not self.done():
                joined.set()
            return super().result(timeout)

    def decode(*args, **kwargs):
        reads.append(1)
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(search_pages, 'Future', WatchedFuture)
    monkeypatch.setattr(state, '_read_graph', decode)
    with ThreadPoolExecutor(2) as pool:
        jobs = [pool.submit(describe, state, project, name) for name in ('first', 'second')]
        try:
            assert joined.wait(5)
            state.assert_snapshot(project, 'first')
        finally:
            release.set()
        assert [job.result() for job in jobs] == graph['nodes']
    assert len(reads) == 1
    assert state._search_pages.interactive.entry is None


def test_changed_input_during_cold_load_rejects_then_retries(projected, monkeypatch):
    """An old decode cannot be published under a revision that changed mid-read."""
    state, project, path, graph, _ = projected
    original = state._read_graph

    def replace(*args, **kwargs):
        old = original(*args, **kwargs)
        graph['nodes'][0]['label'] = 'updated'
        write_snapshot(path, encode_health_payloads(graph))
        return old

    monkeypatch.setattr(state, '_read_graph', replace)
    with pytest.raises(store.StoreError) as error:
        describe(state, project)
    assert error.value.status == 409
    assert not state._search_pages.pending and state._search_pages.interactive.entry is None
    monkeypatch.setattr(state, '_read_graph', original)
    assert describe(state, project)['label'] == 'updated'


def test_catalog_warmup_preserves_semantic_revision(projected):
    """Reading an unchanged catalog must not invalidate the very first overlay request."""
    state, _, path, _, _ = projected
    overlay_path(path).write_text('{}')
    before = semantic_stamp(path, state.mods)
    active_semantic_rules(state.mods, inventory={'files': ['service.py'], 'truncated': False})
    assert semantic_stamp(path, state.mods) == before
