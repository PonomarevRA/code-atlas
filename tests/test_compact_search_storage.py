"""Disk projection parity, restart isolation and recovery on real, private CAS manifests."""

from dataclasses import replace
from pathlib import Path
import os
import zlib

import pytest

from atlas import compact_search_storage as cache
from atlas import compact_search_index as compact
from atlas import store
from atlas.map_cleanup_inventory import CleanupError
from atlas.snapshot_objects import read_snapshot, write_snapshot
from test_map_cleanup import fixture, PROJECT, SNAPSHOT, wait_done


@pytest.fixture
def indexed(fixture, monkeypatch):
    """Use a tiny real graph while exercising the normal large-snapshot pipeline."""
    monkeypatch.setattr(cache, 'MIN_SOURCE_BYTES', 0)
    state, _, _, _, directory = fixture
    source = directory / 'atlas-graph.json'
    graph = read_snapshot(source)
    graph['nodes'].extend({'id': str(i), 'label': 'symbol', 'kind': 'function'} for i in range(520))
    graph['nodes'][-1].update(label='Last', memberFacts={'name': 'nestedText'})
    write_snapshot(source, graph)
    assert state.search_project_nodes(PROJECT, SNAPSHOT, 'symbol', 5, compact=True)['total'] == 519
    path = directory / cache.FILENAME
    assert path.is_file()
    return state, source, path


def test_restart_answers_distinct_query_without_graph_or_source(indexed, monkeypatch):
    """An independent process-local store only needs the snapshot identity and the compact index."""
    state, _, path = indexed
    before = path.read_bytes()
    if os.name == 'posix':
        assert path.stat().st_mode & 0o077 == 0
    reopened = store.ProjectStore(state.data_dir)
    try:
        monkeypatch.setattr(reopened, '_read_graph', lambda *a, **k: pytest.fail('full decode'))
        assert reopened.search_project_nodes(PROJECT, SNAPSHOT, 'nestedText', compact=True)['nodes'][0]['id'] == '519'
        assert reopened.search_project_nodes(PROJECT, SNAPSHOT, 'symbol', 3, ['function'], True)['total'] == 0
        assert not reopened._published_graph
        assert reopened._search_pages.interactive.entry is None
        assert path.read_bytes() == before
    finally:
        reopened.close()


@pytest.mark.parametrize('change', ['truncated', 'corrupt', 'overlay', 'semantic', 'revision', 'version', 'oversize'])
def test_invalid_cache_never_hides_graph(indexed, change, monkeypatch):
    """A missing revision, invalid stream or provider change requires a fresh complete projection."""
    state, source, path = indexed
    original = path.read_bytes()
    expected = 1
    if change == 'truncated':
        path.write_bytes(original[:90])
    elif change == 'corrupt':
        path.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    elif change == 'overlay':
        path.with_name('code-health-overlay.json').write_text('{}')
    elif change == 'semantic':
        monkeypatch.setattr(store, 'semantic_stamp', lambda *_: ((1, 2), (('provider', (3, 4)),)))
    elif change == 'revision':
        graph = read_snapshot(source)
        graph['nodes'][-1].pop('memberFacts')
        write_snapshot(source, graph)
        expected = 0
    elif change == 'version':
        monkeypatch.setattr(cache, '_MAGIC', b'ATLAS-CS-2')
    else:
        with path.open('wb') as stream:
            stream.truncate(24 * 1024 * 1024)
    reopened = store.ProjectStore(state.data_dir)
    try:
        result = reopened.search_project_nodes(PROJECT, SNAPSHOT, 'nestedText', compact=True)
        assert result['total'] == expected
        assert reopened._published_graph
        assert cache.load_index(state.data_dir, reopened._search_pages.compact_index.identity) is not None
    finally:
        reopened.close()


def test_expansion_bomb_falls_back_to_real_snapshot(indexed, monkeypatch):
    """Even a correctly checksummed malformed frame has a strict expansion ceiling."""
    state, _, _ = indexed
    index = state._search_pages.compact_index
    damaged = replace(index.blocks[0], terms=zlib.compress(b'A' * (compact.MAX_BLOCK_TERMS + 1)))
    cache.save_index(state.data_dir, replace(index, blocks=(damaged, *index.blocks[1:])))
    state._search_pages.clear()
    assert state.search_project_nodes(PROJECT, SNAPSHOT, 'symbol', compact=True)['total'] == 519
    assert cache.load_index(state.data_dir, index.identity).blocks[0].terms == index.blocks[0].terms


def test_write_failure_does_not_replace_previous_cache(indexed, monkeypatch):
    """An interrupted update leaves neither a half-written final file nor a new staging file."""
    state, _, path = indexed
    before = path.read_bytes()

    def fail_replace(self, target):
        """Simulate a read-only filesystem at the atomic publication boundary."""
        raise OSError('read only')

    monkeypatch.setattr(Path, 'replace', fail_replace)
    cache.save_index(state.data_dir, state._search_pages.compact_index)
    assert path.read_bytes() == before
    assert not list(path.parent.glob('.atlas-search.idx.*'))


@pytest.mark.parametrize('link', ['symlink', 'hardlink'])
def test_cache_refuses_redirected_files(indexed, tmp_path, link):
    """A link in the cache slot cannot become a read or a write destination."""
    state, _, path = indexed
    outside = tmp_path / 'outside'
    path.rename(outside)
    if link == 'symlink':
        path.symlink_to(outside)
    else:
        os.link(outside, path)
    index = state._search_pages.compact_index
    assert cache.load_index(state.data_dir, index.identity) is None
    cache.save_index(state.data_dir, index)
    assert path.samefile(outside)


def test_cleanup_accepts_only_named_cache_and_private_staging_files(indexed, fixture):
    """Canonical code cleanup includes the cache and still blocks unknown authored files."""
    _, _, path = indexed
    _, _, cleanup, source, directory = fixture
    unknown = directory / 'personal-search.idx'
    unknown.write_text('user data')
    with pytest.raises(CleanupError):
        cleanup.preview([{'kind': 'code', 'id': PROJECT}])
    unknown.unlink()
    path.with_name('.atlas-search.idx.' + 'a' * 32 + '.tmp').write_bytes(b'partial')
    plan = cleanup.preview([{'kind': 'code', 'id': PROJECT}])
    cleanup.execute(plan['planId'])
    assert wait_done(cleanup, plan['planId'])['status'] == 'completed'
    assert not directory.exists() and (source / 'a.py').is_file()
