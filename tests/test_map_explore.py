"""Similarity search uses only snapshot-scoped SQLite rows and real node addresses."""
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

import pytest

from atlas import map_explore as search
from atlas.progressive_map import ProgressiveMap, write_progressive_map
from atlas.store import ProjectStore, StoreError


@pytest.fixture
def scope(tmp_path):
    """Two projects share a path and group while the selected overload lies on page two."""
    store = ProjectStore(tmp_path)
    snapshot = tmp_path / 'rev' / 'atlas-graph.json'
    snapshot.parent.mkdir()
    snapshot.write_text('{}')
    store.projects['example'] = {'id': 'example', '_graph': str(snapshot)}
    projects = [{'id': str(i), 'label': f'Collections{i}', 'path': f'src/{i}'} for i in range(520)]
    nodes = [{'id': str(i), 'codeProjectId': str(i % 2), 'community': 'group',
              'file': 'src\\String.cs', 'kind': 'method', 'label': f'.Method{i}()', 'line': 1 + i}
             for i in range(104)]
    write_progressive_map(tmp_path, snapshot, {'nodes': nodes, 'edges': [], 'codeProjects': projects})
    try:
        yield store
    finally:
        store.close()


def test_index_is_shared_and_returns_independent_rows(scope, monkeypatch):
    """Eight simultaneous requests should cause one build and no snapshot hydration."""
    calls = []
    lock = Lock()
    original = search.HnswIndex

    def counted(labels):
        """Mark every independent build before calling the real algorithm."""
        with lock:
            calls.append(len(labels))
        return original(labels)

    monkeypatch.setattr(search, 'HnswIndex', counted)
    monkeypatch.setattr('atlas.progressive_map.read_snapshot', lambda *_: pytest.fail('full read'))
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: search.explore(scope, 'example', 'rev', 'Collections11'), range(8)))
    assert calls == [520]
    assert all(r['algorithm'] == 'hnsw' and r['results'][0]['codeProjectId'] == '11' for r in results)
    results[0]['results'][0].clear()
    assert results[1]['results'][0]['label'] == 'Collections11'


def test_navigation_reopens_exact_page(scope):
    """Use normalized paths, project boundaries and the page's actual ordinal ordering."""
    args = scope, 'example', 'rev'
    params = {'code_project_id': '0'}
    files = search.explore(*args, 'String', **params)
    assert files['results'][0]['file'] == 'src/String.cs'
    params['file'] = 'src/String.cs'
    for _ in range(2):
        hit = search.explore(*args, 'Method102', **params)['results'][0]
        assert hit['id'] == '102' and hit['groupOffset'] == 51 and hit['line'] == 103
        page = ProgressiveMap(scope).read('example', 'rev', (hit['groupId'], '0', 48, 48))
        assert page['nodes'][3]['id'] == hit['id']
    assert search.explore(*args, 'String', code_project_id='other', file='src/String.cs')['results'] == []
    with pytest.raises(StoreError):
        search.explore(scope, 'example', 'old', 'String', **params)


def test_capacity_fallback_and_partial_inventory(scope, monkeypatch):
    """An oversized feature vocabulary keeps bounded scanning and exposes its scope limit."""
    def too_large(_labels):
        """Simulate the vector memory guard without allocating a large dataset."""
        raise ValueError('capacity')

    monkeypatch.setattr(search, 'HnswIndex', too_large)
    monkeypatch.setattr(search, '_MAX_ITEMS', 512)
    result = search.explore(scope, 'example', 'rev', 'Collections9')
    assert result['algorithm'] == 'scan' and result['scopeTruncated'] and result['truncated']
    assert result['results'][0]['label'] == 'Collections9'


def test_same_query_shares_read_and_reuses_offsets(scope, monkeypatch):
    """Hold the owner until seven waiters have joined. Each caller gets its own page."""
    from concurrent.futures import Future
    from threading import Event

    joined = Event()
    waiting = []
    calls = []
    original_read = ProgressiveMap.read_index
    original_offset = search._page_offset

    class CountingFuture(Future):
        """Count followers waiting on an unfinished flight."""

        def result(self, *args, **kwargs):
            """Release the owner when all workers have arrived."""
            if not self.done():
                waiting.append(True)
                if len(waiting) == 7:
                    joined.set()
            return super().result(*args, **kwargs)

    def read(self, *args):
        """Block just the first read so the test is independent of CPU speed."""
        calls.append('read')
        assert joined.wait(10)
        return original_read(self, *args)

    def offset(db, row):
        """Count SQL position lookups separately from snapshot checks."""
        calls.append('offset')
        return original_offset(db, row)

    def request(_):
        """Look up one exact method on the second page."""
        return search.explore(scope, 'example', 'rev', 'Method102', limit=1,
                              code_project_id='0', file='src/String.cs')

    monkeypatch.setattr('atlas.search_pages.Future', CountingFuture)
    monkeypatch.setattr(ProgressiveMap, 'read_index', read)
    monkeypatch.setattr(search, '_page_offset', offset)
    with ThreadPoolExecutor(max_workers=8) as pool:
        pages = list(pool.map(request, range(8)))
    assert calls == ['read', 'offset']
    pages[0]['results'][0].clear()
    assert pages[1]['results'][0]['groupOffset'] == 51
    assert request(0) == pages[1]
    assert calls == ['read', 'offset', 'read']


@pytest.mark.parametrize('capacity', [1, 100])
def test_file_spans_preserve_aliases_and_fall_back_on_truncation(scope, monkeypatch, capacity):
    """The last alias may occur beyond the catalog cut or share a basename with another file."""
    snapshot = scope._snapshot_path('example', '_graph')
    paths = ['src\\Main.cs', 'other/Main.cs', './src/Main.cs']
    nodes = [{'id': str(i), 'codeProjectId': '0', 'file': path, 'kind': 'method',
              'label': f'.Method{i}()', 'line': 1 + i} for i, path in enumerate(paths)]
    write_progressive_map(scope.data_dir, snapshot, {'nodes': nodes, 'edges': [], 'codeProjects': []})
    monkeypatch.setattr(search, '_MAX_ITEMS', capacity)
    args = scope, 'example', 'rev'
    files = search.explore(*args, 'Main', code_project_id='0')
    assert files['scopeTruncated'] == (capacity == 1)
    original = search._symbols
    spans = []

    def record(db, owner, path, span):
        """Check the selected range before applying the normal path filter."""
        spans.append(span)
        return original(db, owner, path, span)

    monkeypatch.setattr(search, '_symbols', record)
    monkeypatch.setattr(search, '_MAX_ITEMS', 100)
    symbols = search.explore(*args, 'Method2', code_project_id='0', file='src/Main.cs')
    assert spans == [None if capacity == 1 else (0, 2)]
    assert [row['id'] for row in symbols['results']] == ['2', '0']


def test_drilling_into_multiple_files_keeps_parent_graph(scope, monkeypatch):
    """Different file scopes must not require rebuilding an unchanged parent HNSW."""
    args = scope, 'example', 'rev'
    projects = search.explore(*args, 'Collections11')
    search.explore(*args, 'String', code_project_id='0')
    for file in ('src/String.cs', 'absent.cs', 'other.cs'):
        search.explore(*args, 'Method0', code_project_id='0', file=file)
    monkeypatch.setattr(search, 'HnswIndex', lambda _: pytest.fail('parent was evicted'))
    assert search.explore(*args, 'Collections11') == projects


def test_replacement_after_shared_read_is_rejected(scope, monkeypatch):
    """A waiter must recheck the document even after the flight owner verified its read."""
    original = scope._search_pages.share

    def replace_before_return(key, read):
        """Simulate publication between the leader completing and a follower resuming."""
        result = original(key, read)
        if key[0] == 'explore':
            snapshot = scope._snapshot_path('example', '_graph')
            replacement = snapshot.with_suffix('.new')
            replacement.write_bytes(snapshot.read_bytes())
            replacement.replace(snapshot)
        return result

    monkeypatch.setattr(scope._search_pages, 'share', replace_before_return)
    with pytest.raises(StoreError) as error:
        search.explore(scope, 'example', 'rev', 'Collections11')
    assert error.value.status == 409
    assert not scope._search_pages.pending
