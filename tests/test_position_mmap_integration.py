"""Exercise both position layouts through the pinned ProjectStore reader."""

from copy import deepcopy
from hashlib import sha256

import pytest

from atlas import snapshot_objects
from atlas.position_context import PositionContextError, PositionContextInput
from atlas.position_context import graph as limits, paged, storage
from atlas.position_context_api import read_position_context
from atlas.store import StoreError
from test_grouping_cache import legacy_store
from test_position_cache import _facts, _sample


@pytest.fixture(params=['inline', 'ordinals'])
def published(request, tmp_path, monkeypatch):
    """Publish one real manifest and force the two layouts with identical small facts."""
    store, project, path, _ = legacy_store(tmp_path)
    graph = _sample(tmp_path)
    graph['snapshotId'] = graph['metadata']['snapshotId'] = path.parent.name
    graph['metadata']['sourceFileHashes'] = {'code.py': sha256((tmp_path / 'code.py').read_bytes()).hexdigest()}
    monkeypatch.setattr(storage, 'MIN_NODES', 1)
    name = storage.INDEX_NAME
    if request.param == 'ordinals':
        monkeypatch.setattr(snapshot_objects, 'PAGE_THRESHOLD', 0)
        monkeypatch.setattr(storage, 'MAX_SCAN_NODES', 2)
        name = storage.PAGED_NAME
    try:
        manifest = snapshot_objects.write_snapshot(path, graph)
        assert storage.publish_position_index(path, tmp_path, graph, manifest)
        yield store, project, path, graph, path.with_name(name)
    finally:
        store.close()


def _read(store, project, **options):
    """Use the application API with matching graph and on-disk checkout."""
    body = PositionContextInput(snapshotId='first', file='code.py', line=5, **options)
    return read_position_context(store, project, body)


@pytest.mark.parametrize('view', ['full', 'compact'])
def test_mapped_result_matches_canonical_reader(published, monkeypatch, view):
    """Check both traversals, graph provenance and retries after an editor change."""
    store, project, path, graph, index = published
    index.rename(index.with_suffix('.saved'))
    expected = [_facts(_read(store, project, view=view, direction=direction))
                for direction in ('incoming', 'outgoing', 'both')]
    index.with_suffix('.saved').rename(index)

    def fail(*args, **kwargs):
        """Even a cached full snapshot is forbidden on a position-index hit."""
        pytest.fail('unexpected full graph')

    monkeypatch.setattr(store, '_published_snapshot', fail)
    monkeypatch.setattr(store, '_interactive_view', fail)
    for i, direction in enumerate(('incoming', 'outgoing', 'both')):
        assert _facts(_read(store, project, view=view, direction=direction)) == expected[i]
    with pytest.raises(PositionContextError) as stale:
        _read(store, project, expectedSourceHash='1' * 64)
    assert stale.value.status == 409
    source = store.data_dir.parent / 'code.py'
    source.write_text(source.read_text().replace('    end()', '    pass'))
    assert _read(store, project)['status'] == 'unknown'


def test_revision_change_during_position_read(published):
    """A late overlay change blocks publication even when all index checks succeeded."""
    store, project, path, _, _ = published

    def race(root, graph):
        """Commit a new revision before the caller's exit check."""
        assert graph.lookup.root == root
        path.with_name('code-health-overlay.json').write_text('{}')
        return {'ok': True}

    with pytest.raises(StoreError) as caught:
        store._read_snapshot_analysis(project, 'first', race, position_key='race', position_index=True)
    assert caught.value.status == 409


def test_damage_and_replacement_do_not_return_stale_calls(published):
    """On a small map a broken or outdated sidecar always defers to the snapshot."""
    store, project, path, graph, index = published
    data = index.read_bytes()
    index.write_bytes(data[:-1])
    assert _read(store, project)['incoming']['nodes'] == ['top']
    index.write_bytes(data)
    new = deepcopy(graph)
    new['edges'] = []
    snapshot_objects.write_snapshot(path, new)
    assert not _read(store, project)['incoming']['nodes']


def test_large_map_miss_and_budget_do_not_fall_back_to_full_scan(published, monkeypatch):
    """Refuse requests before unbounded allocation, including when caching is unavailable."""
    store, project, path, graph, index = published
    if index.name == storage.PAGED_NAME:
        monkeypatch.setattr(paged, 'MAX_ROWS', 1)
        with pytest.raises(PositionContextError) as limited:
            _read(store, project)
        assert limited.value.status == 413
        monkeypatch.setattr(limits, 'MAX_SCAN_NODES', 2)
        index.unlink()
        with pytest.raises(PositionContextError) as absent:
            _read(store, project)
        assert absent.value.status == 413
    else:
        # A graph below the configured threshold stays on the legacy path.
        monkeypatch.setattr(storage, 'MIN_NODES', 5)
        assert not storage.publish_position_index(path, store.data_dir.parent, graph, {})
        assert _read(store, project)['anchorId'] == 'mid'


def test_existing_map_can_prepare_index_without_changing_snapshot(published, monkeypatch):
    """Backfill an older registered snapshot and reject a stale revision."""
    from scripts.prepare_position_index import prepare

    store, project, path, _, index = published
    original = path.read_bytes()
    index.unlink()
    assert prepare(store, project) == index
    assert path.read_bytes() == original
    assert _read(store, project)['incoming']['nodes'] == ['top']
    if index.name == storage.PAGED_NAME:
        monkeypatch.setattr(paged, 'MAX_SELECTED_BYTES', 10)
        with pytest.raises(PositionContextError) as limited:
            _read(store, project)
        assert limited.value.status == 413


def test_unsupported_inputs_are_not_published(published, monkeypatch):
    """A failed optional index cannot undo a valid map or leave a partial file."""
    store, project, path, graph, index = published
    manifest = snapshot_objects._manifest(snapshot_objects._read_document(path))
    previous = index.read_bytes()
    graph['nodes'][1]['id'] = graph['nodes'][0]['id']
    assert not storage.publish_position_index(path, store.data_dir.parent, graph, manifest)
    assert previous == index.read_bytes()
    assert _read(store, project)['anchorId'] == 'mid'


@pytest.mark.parametrize('pages', [False, True])
@pytest.mark.parametrize('view', ['compact', 'full'])
def test_first_publication_preserves_bounded_edge_fields(tmp_path, monkeypatch, pages, view):
    """Clipping must see the same first 30 fields as the canonical snapshot reader."""
    store, project, path, _ = legacy_store(tmp_path)
    graph = _sample(tmp_path)
    graph['snapshotId'] = graph['metadata']['snapshotId'] = 'first'
    for edge in graph['edges']:
        edge['aaAttributes'] = {f'nested_{i}': i for i in reversed(range(32))}
        edge.update({f'attr_{i}': i for i in range(31)})
    original = deepcopy(graph)
    monkeypatch.setattr(storage, 'MIN_NODES', 1)
    if pages:
        monkeypatch.setattr(snapshot_objects, 'PAGE_THRESHOLD', 0)
    try:
        manifest = snapshot_objects.write_snapshot(path, graph)
        options = dict(direction='incoming', view=view)
        expected = _facts(_read(store, project, **options))
        assert storage.publish_position_index(path, tmp_path, graph, manifest)
        assert graph == original
        assert _facts(_read(store, project, **options)) == expected
    finally:
        store.close()
