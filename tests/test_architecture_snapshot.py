"""Architecture reads retain exact topology without copying large captured method descriptions."""
from copy import deepcopy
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
