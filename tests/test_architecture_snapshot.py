"""Architecture reads retain exact topology without copying large captured method descriptions."""
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from threading import Event

import pytest

from atlas import architecture_snapshot, search_pages, snapshot_objects
from atlas.health_payload_codec import encode_health_payloads
from atlas.semantic_overlay import make_overlay, write_overlay
from atlas.store import StoreError, write_json
from test_semantic_overlay import semantic_project
from atlas.architecture_snapshot import project_architecture_source
from test_grouping_cache import legacy_store


def test_projection_omits_heavy_facts_and_preserves_ownership():
    """Only the fields consumed by architecture/infrastructure survive the read-only projection."""
    original = {'nodes': [{'id': 'm', 'file': 'a.cs', 'label': 'Run', 'kind': 'method', 'line': 3,
                           'codeProjectFacts': {'id': 'p'}, 'dataFacts': {'initializer': 'PRIVATE_HEAVY_VALUE'}}],
                'edges': [{'source': 'm', 'target': 'm', 'relation': 'calls', 'source_file': 'a.cs', 'payload': 'PRIVATE_HEAVY_VALUE'}],
                'metadata': {'snapshotId': 's'}}
    before = deepcopy(original)
    compact = project_architecture_source(original)
    assert original == before
    assert compact['nodes'][0]['codeProjectFacts'] == {'id': 'p'}
    assert 'dataFacts' not in compact['nodes'][0] and 'payload' not in compact['edges'][0]


def test_store_architecture_reuses_small_projection_without_full_copy(tmp_path, monkeypatch):
    """Warm architecture reads cannot call the legacy whole-graph copier under the store lock."""
    state, project_id, _, _ = legacy_store(tmp_path)
    try:
        def forbidden(*args):
            """Fail if a trusted architecture read allocates the full snapshot copy."""
            raise AssertionError('Full graph copy forbidden for architecture')
        monkeypatch.setattr(state, '_remember_graph', forbidden)
        first = state.federation_snapshots(project_id, 'first', [], architecture_only=True)
        second = state.federation_snapshots(project_id, 'first', [], architecture_only=True)
        assert first[0]['graph'] is second[0]['graph']
        assert len(state._architecture_snapshots.entries) == 1
    finally:
        state.close()


def test_cold_architecture_read_shares_work_without_holding_registry(tmp_path, monkeypatch):
    """
    While a projection is blocked, unrelated registry reads proceed and a follower joins.
    """
    state, project_id, _, _ = legacy_store(tmp_path)
    reading, joined, release = Event(), Event(), Event()
    calls = []
    original = state._read_graph

    class ObservedFuture(Future):
        """Detect a follower waiting on the pending projection rather than on the registry."""

        def result(self, *args, **kwargs):
            """
            Record only waits on an incomplete job.
            """
            if not self.done():
                joined.set()
            return super().result(*args, **kwargs)

    def hold_decode(path, **options):
        """
        Stop the first decoder with a validated projection request.
        """
        assert options.get('projection') is not None
        calls.append(path)
        reading.set()
        assert release.wait(10)
        return original(path, **options)

    monkeypatch.setattr(search_pages, 'Future', ObservedFuture)
    monkeypatch.setattr(state, '_read_graph', hold_decode)
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            try:
                first = pool.submit(state.federation_snapshots, project_id, 'first', [], architecture_only=True)
                assert reading.wait(5)
                pool.submit(state.assert_snapshot, project_id, 'first').result(timeout=2)
                second = pool.submit(state.federation_snapshots, project_id, 'first', [], architecture_only=True)
                assert joined.wait(5)
            finally:
                release.set()
            assert first.result()[0]['graph'] is second.result()[0]['graph']
        assert len(calls) == 1
        assert not state._published_graph
    finally:
        state.close()


@pytest.mark.parametrize('change', ['source', 'health', 'registration'])
def test_architecture_rejects_mixed_revisions(tmp_path, monkeypatch, change):
    """
    Reject a source, overlay or registry change while loading a pinned graph.
    """
    state, project_id, path, graph = legacy_store(tmp_path)
    original = state._read_graph

    def replace_after_read(source, **options):
        """
        Mutate the fixture after decoding while preserving the original graph result.
        """
        result = original(source, **options)
        if change == 'source':
            write_json(path, graph)
        elif change == 'health':
            path.with_name('code-health-overlay.json').write_text('{}')
        else:
            newer = path.parent.parent / 'next' / path.name
            write_json(newer, graph)
            state.projects[project_id]['_graph'] = str(newer)
        return result

    monkeypatch.setattr(state, '_read_graph', replace_after_read)
    try:
        with pytest.raises(StoreError) as changed:
            state.federation_snapshots(project_id, 'first', [], architecture_only=True)
        assert changed.value.status == 409
    finally:
        state.close()


@pytest.mark.parametrize('paged', [False, True])
@pytest.mark.parametrize('existing', [False, True])
def test_architecture_projection_preserves_semantic_merge_and_codec(semantic_project, monkeypatch, paged, existing):
    """
    Validate interned health while preserving confirmed calls and their original multiplicity.
    """
    state, project_id, path, root, graph, result, rules, contents, bindings = semantic_project
    if paged:
        monkeypatch.setattr(snapshot_objects, 'PAGE_THRESHOLD', 1)
    graph['nodes'][0]['health'] = {'organization': {'score': 17}}
    graph['nodes'][0]['codeProjectFacts'] = {'id': 'owner'}
    graph['nodes'][0]['dataFacts'] = {'heavy': 'ignore'}
    delta = make_overlay(path, graph, root, [result], bindings, contents, rules)
    site = delta['edges'][0]['callSite']
    if existing:
        graph['edges'] = [{'source': 'run', 'target': 'work', 'relation': 'calls', 'callSite': site}]
    snapshot_objects.write_snapshot(path, encode_health_payloads(graph))
    first = state.federation_snapshots(project_id, 'first', [], architecture_only=True)[0]['graph']
    delta = make_overlay(path, graph, root, [result], bindings, contents, rules)
    write_overlay(path, delta)
    actual = state.federation_snapshots(project_id, 'first', [], architecture_only=True)[0]['graph']
    full = state.federation_snapshots(project_id, 'first', [])[0]['graph']
    assert len(first['edges']) == int(existing)
    assert len(full['edges']) == 1 and full['edges'][0]['semanticEvidence']
    assert actual['edges'] == [{'source': 'run', 'target': 'work', 'relation': 'calls'}]
    assert actual['metadata']['architectureSourceRevision'] != first['metadata']['architectureSourceRevision']
    assert actual['nodes'] == project_architecture_source(full)['nodes']
    assert actual['edges'] == project_architecture_source(full)['edges']
    assert 'health' not in actual['nodes'][0] and full['nodes'][0]['health']['organization']['score'] == 17


def test_architecture_cache_declines_large_graph_without_serializing_it(tmp_path, monkeypatch):
    """
    Exclude a graph beyond the row budget before counting bytes of nested facts.
    """
    state, project_id, _, _ = legacy_store(tmp_path)
    monkeypatch.setattr(architecture_snapshot, 'MAX_BYTES', 1)

    class NoEncoding:
        """Any whole-graph encoding would exceed the deliberately tiny budget."""

        @staticmethod
        def dumps(*args, **kwargs):
            """
            Fail if admission tries to serialize the rejected graph.
            """
            pytest.fail('oversized graph serialization')

    monkeypatch.setattr(architecture_snapshot, 'json', NoEncoding)
    try:
        graph = state.federation_snapshots(project_id, 'first', [], architecture_only=True)[0]['graph']
        assert graph['nodes']
        assert not state._architecture_snapshots.entries
    finally:
        state.close()


@pytest.mark.parametrize('paged', [False, True])
def test_architecture_rejects_bad_health_reference(tmp_path, monkeypatch, paged):
    """
    Invalid health references fail the same way as they do during an unprojected read.
    """
    state, project_id, path, graph = legacy_store(tmp_path)
    if paged:
        monkeypatch.setattr(snapshot_objects, 'PAGE_THRESHOLD', 1)
    graph['nodes'][0]['health'] = {'organization': {'score': 17}}
    packed = encode_health_payloads(graph)
    packed['nodes'][0]['health']['organization']['index'] = 9999
    snapshot_objects.write_snapshot(path, packed)
    try:
        for compact in (True, False):
            with pytest.raises(StoreError) as failed:
                state.federation_snapshots(project_id, 'first', [], architecture_only=compact)
            assert failed.value.status == 409
        assert not state._architecture_snapshots.entries
    finally:
        state.close()
