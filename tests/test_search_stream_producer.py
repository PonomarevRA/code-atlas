"""Verify pull-driven previews against the canonical compact snapshot search."""
from threading import Event

import pytest

from atlas import compact_search_storage, search_stream_producer as producer, snapshot_objects
from atlas.store import StoreError
from test_grouping_cache import legacy_store
from test_map_cleanup import fixture, PROJECT, SNAPSHOT


def _publish(fixture):
    """Place each candidate in its own checksummed source object."""
    state, _, _, _, directory = fixture
    path = directory / 'atlas-graph.json'
    graph = snapshot_objects.read_snapshot(path)
    graph['nodes'] = [dict(id=str(n), file=f'src/{n}.py', kind='function', line=n,
                           label=f'Welcome{n}', comment='private note') for n in range(1, 8)]
    snapshot_objects.write_snapshot(path, graph)
    return state, path


def test_pull_and_cancel_before_full_search(fixture, monkeypatch):
    """One demand reads one matching block and releases the cleanup gate before the next demand."""
    state, _ = _publish(fixture)
    reads = []
    original = producer.read_object

    def counted(*args):
        """Detect unwanted scans after an early hit."""
        reads.append(1)
        return original(*args)

    monkeypatch.setattr(producer, 'read_object', counted)
    monkeypatch.setattr(state, 'search_project_nodes', lambda *a, **k: pytest.fail('full search'))
    stop = Event()
    frames = producer.stream_nodes(state, PROJECT, SNAPSHOT, 'welcome', 5, stop)
    first = next(frames)
    assert first['stage'] == 'preview' and first['provisional']
    assert first['nodes'] == [dict(id='1', label='Welcome1', kind='function', file='src/1.py',
                                   line=1, matchReason='label')]
    with state.maintenance.exclusive():
        stop.set()
    assert list(frames) == []
    assert len(reads) == 1


@pytest.mark.parametrize('limit', [2, 8])
def test_preview_bounds_and_final_parity(fixture, limit):
    """Keep the definitive ranked result complete, even when previews stop at three objects."""
    state, _ = _publish(fixture)
    frames = list(producer.stream_nodes(state, PROJECT, SNAPSHOT, 'WELCOME', limit, Event()))
    previews = frames[:-1]
    assert len(previews) == min(limit, producer.MAX_PREVIEWS)
    assert sum(len(frame['nodes']) for frame in previews) <= limit
    assert frames[-1] == dict(stage='final', result=state.search_project_nodes(
        PROJECT, SNAPSHOT, 'WELCOME', limit, compact=True))


def test_page_format(fixture, monkeypatch):
    """The paged format stores node dictionaries without the file-owner wrapper."""
    monkeypatch.setattr(snapshot_objects, 'PAGE_THRESHOLD', 0)
    state, _ = _publish(fixture)
    frames = list(producer.preview_nodes(state, PROJECT, SNAPSHOT, 'welcome', 2, Event()))
    assert [row['id'] for row in frames[0]['nodes']] == ['1', '2']


def test_one_task_batch_still_detects_overlay_change(fixture):
    """A single-preview task cannot resume into a different revision of the same snapshot."""
    state, path = _publish(fixture)
    frames = producer.preview_nodes(state, PROJECT, SNAPSHOT, 'welcome', 5, Event(), max_previews=1)
    assert next(frames)['stage'] == 'preview'
    path.with_name('code-health-overlay.json').write_text('{}')
    with pytest.raises(StoreError) as error:
        next(frames)
    assert error.value.status == 409


def test_cancel_between_nonmatching_blocks(fixture, monkeypatch):
    """A cancelled miss must not finish scanning the prefix or invoke canonical ranking."""
    state, _ = _publish(fixture)
    stop = Event()
    original = producer.read_object

    def cancel(*args):
        """Simulate cancellation in a worker currently decoding one object."""
        assert not stop.is_set()
        stop.set()
        return original(*args)

    monkeypatch.setattr(producer, 'read_object', cancel)
    assert not list(producer.stream_nodes(state, PROJECT, SNAPSHOT, 'absent', 5, stop))
    assert stop.is_set()


def test_index_reuse_then_corruption_fallback(fixture, monkeypatch):
    """A valid disk index needs no CAS payload reads, a damaged one falls back to the snapshot."""
    state, path = _publish(fixture)
    monkeypatch.setattr(compact_search_storage, 'MIN_SOURCE_BYTES', 0)
    expected = state.search_project_nodes(PROJECT, SNAPSHOT, 'Welcome3', 5, compact=True)
    state._search_pages.clear()
    with monkeypatch.context() as patch:
        patch.setattr(producer, 'read_object', lambda *a: pytest.fail('cold decode'))
        frames = list(producer.stream_nodes(state, PROJECT, SNAPSHOT, 'Welcome3', 5, Event()))
        assert frames[0]['nodes'][0]['id'] == '3'
        assert frames[-1]['result'] == expected
    state._search_pages.clear()
    path.with_name(compact_search_storage.FILENAME).write_bytes(b'broken')
    frames = list(producer.stream_nodes(state, PROJECT, SNAPSHOT, 'Welcome3', 5, Event()))
    assert frames[0]['nodes'][0]['id'] == '3'
    assert frames[-1]['result'] == expected


def test_corrupt_chunk_never_published(fixture):
    """Checksum failure must not emit a preview from unverified bytes."""
    state, path = _publish(fixture)
    manifest = snapshot_objects._manifest(snapshot_objects._read_document(path))
    digest = manifest['nodes']['chunks'][0]['hash']
    root = snapshot_objects.object_root(path)
    (root / digest[:2] / (digest + '.json.gz')).write_bytes(b'broken')
    assert not list(producer.preview_nodes(state, PROJECT, SNAPSHOT, 'welcome', 3, Event()))


def test_large_legacy_skip_and_stale_pin(tmp_path, monkeypatch):
    """Flat graphs over budget go directly to the standard reader, preserving the stale error."""
    state, project, _, _ = legacy_store(tmp_path)
    try:
        monkeypatch.setattr(producer, 'MAX_LEGACY_BYTES', 1)
        frames = list(producer.stream_nodes(state, project, 'first', 'First', 5, Event()))
        assert len(frames) == 1 and frames[0]['stage'] == 'final'
        with pytest.raises(StoreError) as error:
            next(producer.stream_nodes(state, project, 'old', 'First', 5, Event()))
        assert error.value.status == 409
    finally:
        state.close()


def test_unreferenced_rows_never_previewed(fixture):
    """A malformed physical-to-logical mapping must not reveal unreferenced records."""
    import json
    state, path = _publish(fixture)
    manifest = json.loads(path.read_bytes())
    order = manifest[snapshot_objects.MARKER]['nodes']['order']
    order[0] = order[1]
    path.write_text(json.dumps(manifest))
    assert not list(producer.preview_nodes(state, PROJECT, SNAPSHOT, 'welcome', 3, Event()))
