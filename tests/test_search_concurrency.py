"""Deterministic barriers for cross-project search isolation and revision-bound page reuse."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock

import pytest

from atlas import compact_search_index, compact_search_storage, semantic_overlay, store
from atlas.snapshot_objects import read_snapshot, write_snapshot
from atlas.store import StoreError
from test_map_cleanup import OTHER, PROJECT, SNAPSHOT, fixture, publish_code


@pytest.mark.parametrize('pause', [
    '_search_stamp', '_read_graph', 'resolve', 'resolve_unpinned',
    'semantic', 'semantic_warm', 'semantic_full', 'semantic_interactive',
])
def test_warm_project_finishes_while_another_project_is_paused(fixture, monkeypatch, pause):
    """
    Project B must finish while A is still paused on disk, even for a cold small graph.
    """
    state, _, _, source, directory = fixture
    publish_code(state, source, OTHER)
    snapshot = None if pause == 'resolve_unpinned' else SNAPSHOT
    reference = state.search_project_nodes(OTHER, snapshot, 'f')
    if pause == '_search_stamp':
        state.search_project_nodes(PROJECT, SNAPSHOT, 'f')
    elif pause == 'semantic_warm':
        state.search_project_nodes(PROJECT, SNAPSHOT, 'other')
    elif pause in ('semantic_full', 'semantic_interactive'):
        monkeypatch.setattr(store, 'MAX_PUBLISHED_SOURCE_BYTES', 1)
    owner, method = state, pause
    if pause.startswith('semantic'):
        owner, method = semantic_overlay, 'semantic_stamp'
    elif pause.startswith('resolve'):
        owner, method = Path, 'resolve'
    original = getattr(owner, method)
    entered, release = Event(), Event()

    def paused(path, *args, **kwargs):
        """Block only the first operation on A, keeping B free to exercise the same reader."""
        if path == directory / 'atlas-graph.json' and not entered.is_set():
            entered.set()
            assert release.wait(5)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(owner, method, paused)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(state.search_project_nodes, PROJECT, snapshot, 'f', compact=pause == 'semantic_interactive')
        try:
            assert entered.wait(3)
            second = pool.submit(state.search_project_nodes, OTHER, snapshot, 'f')
            assert second.result(timeout=1) == reference
            assert not first.done()
        finally:
            release.set()
        assert first.result(timeout=3)['total'] == 1


@pytest.mark.parametrize('case', ['outside', 'foreign_missing', 'pinned_missing', 'pinned_mismatch', 'unknown'])
def test_search_rejects_invalid_pointers_without_starting_repair(fixture, tmp_path, monkeypatch, case):
    """
    Neither foreign storage nor a pinned request may authorize a recovery job.
    """
    state, _, _, _, directory = fixture
    snapshot = None
    project = PROJECT
    graph = directory / 'atlas-graph.json'
    if case == 'outside':
        outside = tmp_path / graph.name
        outside.write_bytes(graph.read_bytes())
        state.projects[PROJECT]['_graph'] = str(outside)
    elif case == 'foreign_missing':
        foreign = directory.parent.parent / OTHER / SNAPSHOT / graph.name
        state.projects[PROJECT]['_graph'] = str(foreign)
    elif case == 'pinned_missing':
        graph.unlink()
        snapshot = SNAPSHOT
    elif case == 'pinned_mismatch':
        snapshot = 'b' * 32
    else:
        project = OTHER

    def reject_repair(project_id):
        """Fail before any unexpected background build can start."""
        pytest.fail(f'Unexpected recovery for {project_id}')

    monkeypatch.setattr(state, '_submit', reject_repair)
    with pytest.raises(StoreError) as error:
        state.search_project_nodes(project, snapshot, 'f')
    assert error.value.status == (404 if case == 'unknown' else 409)
    assert '_missingSnapshotRepair' not in state.projects[PROJECT]


def test_publication_during_final_path_resolution_is_rejected(fixture, monkeypatch):
    """
    A pointer swap during final file validation must invalidate an otherwise valid warm page.
    """
    state, _, _, source, directory = fixture
    original = state.projects[PROJECT]
    publish_code(state, source, snapshot='b' * 32)
    replacement = state.projects[PROJECT]
    state.projects[PROJECT] = original
    state.search_project_nodes(PROJECT, SNAPSHOT, 'f')
    entered, release = Event(), Event()
    resolves = 0
    resolve = Path.resolve

    def pause_final(path, *args, **kwargs):
        """Hold the final validation after the request has selected the old pointer."""
        nonlocal resolves
        if path == directory / 'atlas-graph.json':
            resolves += 1
            if resolves == 2:
                entered.set()
                assert release.wait(5)
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'resolve', pause_final)
    with ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(state.search_project_nodes, PROJECT, SNAPSHOT, 'f')
        try:
            assert entered.wait(3)
            assert state.lock.acquire(timeout=1)
            try:
                state.projects[PROJECT] = replacement
            finally:
                state.lock.release()
        finally:
            release.set()
        with pytest.raises(StoreError) as error:
            request.result(timeout=3)
        assert error.value.status == 409


def test_page_hit_rechecks_revision_before_delivery(fixture, monkeypatch):
    """
    Rewrite a manifest under its old revision label just after extracting a cached page.
    """
    state, _, _, _, directory = fixture
    assert state.search_project_nodes(PROJECT, SNAPSHOT, 'f', compact=True)['total'] == 1
    read = state._search_pages.read
    path = directory / 'atlas-graph.json'

    def rewrite_on_hit(key):
        """Return old cached bytes while moving the bound graph to a different revision."""
        page = read(key)
        assert page is not None
        if not rewritten.is_set():
            graph = read_snapshot(path)
            graph['nodes'][0]['label'] = 'changed'
            write_snapshot(path, graph)
            rewritten.set()
        return page

    rewritten = Event()
    with monkeypatch.context() as scope:
        scope.setattr(state._search_pages, 'read', rewrite_on_hit)
        result = state.search_project_nodes(PROJECT, SNAPSHOT, 'f', compact=True)
        assert rewritten.is_set()
        assert all(node['label'] != 'f' for node in result['nodes'])
    assert state.search_project_nodes(PROJECT, SNAPSHOT, 'changed', compact=True)['total'] == 1


def test_same_query_does_not_join_a_previous_revision(fixture, monkeypatch):
    """
    A second request must see the rewritten graph while the stale owner is still decoding.
    """
    state, _, _, _, directory = fixture
    path = directory / 'atlas-graph.json'
    original = state._read_graph
    decoded, release = Event(), Event()

    def pause_first_read(source):
        """Hold a decoded graph before publication to force overlapping revision identities."""
        graph = original(source)
        if not decoded.is_set():
            decoded.set()
            assert release.wait(5)
        return graph

    monkeypatch.setattr(state, '_read_graph', pause_first_read)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(state.search_project_nodes, PROJECT, SNAPSHOT, 'changed')
        try:
            assert decoded.wait(3)
            graph = read_snapshot(path)
            graph['nodes'][0]['label'] = 'changed'
            write_snapshot(path, graph)
            second = pool.submit(state.search_project_nodes, PROJECT, SNAPSHOT, 'changed')
            assert second.result(timeout=2)['total'] == 1
        finally:
            release.set()
        with pytest.raises(StoreError) as error:
            first.result(timeout=3)
        assert error.value.status == 409
    assert state.search_project_nodes(PROJECT, SNAPSHOT, 'changed')['total'] == 1


def test_cold_search_admission_is_bounded_and_warm_pages_bypass_it(fixture, monkeypatch):
    """
    Two cold graph readers can progress together. Further misses wait while a warm page completes.
    """
    state, _, _, source, _ = fixture
    cold = [PROJECT, OTHER, '3' * 16, '4' * 16]
    warm = '5' * 16
    for project in [*cold[1:], warm]:
        publish_code(state, source, project)
    expected = state.search_project_nodes(warm, SNAPSHOT, 'f')
    original = state._read_graph
    lock = Lock()
    pair, release = Event(), Event()
    active = peak = 0
    paths = []

    def hold_cold_read(path, **kwargs):
        """Count live decodes until the independent warm request finishes."""
        nonlocal active, peak
        with lock:
            paths.append(path)
            active += 1
            peak = max(peak, active)
            if active == 2:
                pair.set()
        try:
            assert release.wait(5)
            return original(path, **kwargs)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(state, '_read_graph', hold_cold_read)
    with ThreadPoolExecutor(max_workers=6) as pool:
        reads = [pool.submit(state.search_project_nodes, project, SNAPSHOT, 'f') for project in cold]
        duplicate = pool.submit(state.search_project_nodes, cold[0], SNAPSHOT, 'f')
        try:
            assert pair.wait(3)
            hit = pool.submit(state.search_project_nodes, warm, SNAPSHOT, 'f')
            assert hit.result(timeout=2) == expected
        finally:
            release.set()
        assert all(item.result(timeout=3)['total'] == 1 for item in reads)
        assert duplicate.result(timeout=3) == reads[0].result()
    assert peak == 2
    assert len(paths) == len(set(paths)) == len(cold)


@pytest.mark.parametrize('phase', ['disk_decode', 'disk_inflate', 'memory_inflate'])
def test_cold_index_admission_includes_lazy_blocks(fixture, monkeypatch, phase):
    """
    Bound concurrent reads through lazy block inflation while leaving warm pages available.
    """
    state, _, _, source, _ = fixture
    monkeypatch.setattr(compact_search_storage, 'MIN_SOURCE_BYTES', 1)
    warm = '5' * 16
    if phase == 'memory_inflate':
        warm = PROJECT
        misses = [(warm, f'missing{i}') for i in range(4)]
        total = 0
    else:
        cold = [PROJECT, OTHER, '3' * 16, '4' * 16]
        for project in [*cold[1:], warm]:
            publish_code(state, source, project)
        for project in cold:
            state.search_project_nodes(project, SNAPSHOT, 'f', compact=True)
        state._search_pages.clear()
        misses = [(project, 'f') for project in cold]
        total = 1
    expected = state.search_project_nodes(warm, SNAPSHOT, 'f', compact=True)
    owner, method = ((compact_search_storage, '_decode') if phase == 'disk_decode'
                     else (compact_search_index, '_inflate'))
    original = getattr(owner, method)
    lock = Lock()
    pair, overflow, release = Event(), Event(), Event()
    active = peak = 0

    def paused(*args, **kwargs):
        """Keep cold work in flight until the warm request completes."""
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            if active == 2:
                pair.set()
            if active > 2:
                overflow.set()
        try:
            assert release.wait(5)
            return original(*args, **kwargs)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(owner, method, paused)
    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = [pool.submit(state.search_project_nodes, p, SNAPSHOT, q, compact=True) for p, q in misses]
        try:
            assert pair.wait(3)
            hit = pool.submit(state.search_project_nodes, warm, SNAPSHOT, 'f', compact=True)
            assert hit.result(timeout=2) == expected
            overflow.wait(.1)
        finally:
            release.set()
        assert all(f.result(timeout=3)['total'] == total for f in futures)
    assert peak == 2
