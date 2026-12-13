"""Contract tests for persisted overview and node paging across snapshot revisions."""
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from atlas.grouping import GROUPING_VERSION
from atlas.progressive_map import write_progressive_map
from atlas.progressive_map_api import register_progressive_map_routes
from atlas.store import ProjectStore, StoreError


def graph_fixture():
    """Return a grouped graph with project and cross-page edges."""
    return {
        'nodes': [
            {'id': 'a', 'label': 'A', 'kind': 'file', 'community': 'g', 'codeProjectId': 'p', 'attributeFacts': {'heavy': 1}},
            {'id': 'b', 'label': 'B', 'kind': 'symbol', 'community': 'g', 'codeProjectId': 'q'},
            {'id': 'c', 'label': 'C', 'kind': 'symbol', 'community': 'h', 'codeProjectId': 'p'},
        ],
        'edges': [{'source': 'a', 'target': 'b', 'relation': 'calls'}, {'source': 'a', 'target': 'c', 'relation': 'uses'}],
        'communities': [{'id': 'g', 'nodeCount': 2}, {'id': 'h', 'nodeCount': 1}],
        'communityEdges': [{'source': 'g', 'target': 'h', 'weight': 1}],
        'codeProjects': [{'id': 'p', 'nodeCount': 2}, {'id': 'q', 'nodeCount': 1}],
        'metadata': {
            'snapshotId': 'rev1', 'groupingVersion': GROUPING_VERSION, 'groupingProvider': 'graphistry',
            'analysisDiagnostics': {'analysisStatus': 'partial'},
        },
    }


@pytest.fixture
def project(tmp_path):
    """Register one snapshot without starting graph analysis or writing source files."""
    store = ProjectStore(tmp_path)
    snapshot = tmp_path / 'rev1' / 'atlas-graph.json'
    snapshot.parent.mkdir()
    graph = graph_fixture()
    snapshot.write_text(json.dumps(graph), encoding='utf-8')
    store.projects['example'] = {'id': 'example', '_graph': str(snapshot)}
    app = FastAPI()

    @app.exception_handler(StoreError)
    async def store_error(request, error):
        """Mirror the product's HTTP status for store failures."""
        from fastapi.responses import JSONResponse
        return JSONResponse({'error': str(error), 'code': getattr(error, 'code', None)}, status_code=error.status)

    register_progressive_map_routes(app, store)
    with TestClient(app) as client:
        yield client, store, snapshot, graph
    store.close()


def test_overview_and_details_without_hydration(project, monkeypatch):
    """A persisted derivative supports overview and paginated scopes without full graph reads."""
    client, store, snapshot, graph = project
    write_progressive_map(store.data_dir, snapshot, graph)

    def fail_read(_path):
        """Fail the test if the compact path tries to hydrate a snapshot."""
        pytest.fail('Compact route hydrated the graph')

    monkeypatch.setattr('atlas.progressive_map.read_snapshot', fail_read)
    base = '/api/projects/example'
    overview = client.get(base + '/map-overview', params={'snapshotId': 'rev1'}).json()
    assert 'nodes' not in overview and overview['groupProjects'] == {'g': {'p': 1, 'q': 1}, 'h': {'p': 1}}
    assert overview['metadata']['analysisStatus'] == 'partial'
    assert overview['communityEdges'] == graph['communityEdges']
    group = client.get(base + '/map-group', params={'snapshotId': 'rev1', 'groupId': 'g', 'limit': 1}).json()
    assert [node['id'] for node in group['nodes']] == ['a']
    assert 'attributeFacts' not in group['nodes'][0]
    assert group['edges'] == [] and group['total'] == 2 and group['nextOffset'] == 1
    project_page = client.get(base + '/map-group', params={'snapshotId': 'rev1', 'projectScope': 'p'}).json()
    assert [node['id'] for node in project_page['nodes']] == ['a', 'c']
    assert project_page['edges'] == [graph['edges'][1]]
    assert project_page['nextOffset'] is None


def test_legacy_bootstrap_and_snapshot_fence(project):
    """Existing maps get a derivative lazily and changed snapshot IDs cannot reuse it."""
    client, store, snapshot, _graph = project
    base = '/api/projects/example'
    assert not list(snapshot.parent.glob('*.sqlite'))
    assert client.get(base + '/map-overview', params={'snapshotId': 'rev1'}).status_code == 200
    assert len(list(snapshot.parent.glob('*.sqlite'))) == 1
    assert client.get(base + '/map-overview', params={'snapshotId': 'other'}).status_code == 409
    assert client.get(base + '/map-overview', params={'snapshotId': 'rev1', 'algorithm': 'louvain'}).status_code == 400
    assert client.get(base + '/map-group', params={'snapshotId': 'rev1'}).status_code == 400
    assert client.get(base + '/map-group', params={'snapshotId': 'rev1', 'groupId': 'g', 'limit': 201}).status_code == 422
    assert store.projects['example']['_graph'] == str(snapshot)


def test_legacy_bootstrap_deduplicates_parallel_requests(project, monkeypatch):
    """Concurrent readers of a legacy map perform one full read and share its derivative."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from atlas import progressive_map

    client, _store, _snapshot, _graph = project
    read = progressive_map.read_snapshot
    reads = []

    def record_read(path, **options):
        """Count real hydration calls while keeping the graph decoder in use."""
        reads.append(path)
        return read(path, **options)

    monkeypatch.setattr(progressive_map, 'read_snapshot', record_read)
    barrier = Barrier(8)

    def request(_index):
        """Start concurrent requests with identical revision pins."""
        barrier.wait(timeout=5)
        return client.get('/api/projects/example/map-overview', params={'snapshotId': 'rev1'})

    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(request, range(8)))
    assert len(reads) == 1
    assert all(response.status_code == 200 and response.content == responses[0].content for response in responses)


def test_canonical_replacement_refreshes_derivative(project):
    """Replacing a legacy document cannot keep stale grouping facts in its index."""
    client, _store, snapshot, graph = project
    url = '/api/projects/example/map-overview'
    params = {'snapshotId': 'rev1'}
    assert 'changed label' not in client.get(url, params=params).text
    graph['communities'][0]['label'] = 'changed label'
    snapshot.write_text(json.dumps(graph), encoding='utf-8')
    assert 'changed label' in client.get(url, params=params).text
    snapshot.unlink()
    assert client.get(url, params=params).status_code == 409


def test_dangling_edges_are_reported_and_do_not_block_preview(project):
    """A non-renderable edge remains counted but does not break saved overview publication."""
    client, store, snapshot, graph = project
    graph['edges'].append({'source': 'a', 'target': 'missing', 'relation': 'calls'})
    write_progressive_map(store.data_dir, snapshot, graph)
    payload = client.get('/api/projects/example/map-overview', params={'snapshotId': 'rev1'}).json()
    assert payload['metadata']['edgeCount'] == 3
    assert payload['metadata']['omittedEdges'] == 1


def test_same_length_replacement_with_preserved_mtime(project):
    """A replacement under the same revision and mtime invalidates the index."""
    import os

    client, _store, snapshot, _graph = project
    url = '/api/projects/example/map-overview'
    params = {'snapshotId': 'rev1'}
    assert client.get(url, params=params).status_code == 200
    stat = snapshot.stat()
    replacement = snapshot.with_name('replacement.json')
    replacement.write_bytes(snapshot.read_bytes().replace(b'"nodeCount": 2', b'"nodeCount": 7', 1))
    os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    replacement.replace(snapshot)
    assert client.get(url, params=params).json()['communities'][0]['nodeCount'] == 7


def test_large_overview_keeps_all_projects_without_loading_graph(project, monkeypatch):
    """The aggregate may span MiBs while details keep the original per-page bound."""
    client, store, snapshot, graph = project
    graph['codeProjects'].extend({'id': f'project-{i}', 'label': 'Ж' * 180} for i in range(7500))
    graph['communities'].extend({'id': f'group-{i}', 'label': 'Г' * 72} for i in range(32000))
    write_progressive_map(store.data_dir, snapshot, graph)
    monkeypatch.setattr('atlas.progressive_map.read_snapshot', lambda *_: pytest.fail('unexpected hydration'))
    response = client.get('/api/projects/example/map-overview', params={'snapshotId': 'rev1'})
    assert response.status_code == 200 and len(response.content) > 8 * 1024 * 1024
    assert len(response.json()['communities']) == len(graph['communities'])
    assert len(response.json()['codeProjects']) == len(graph['codeProjects'])


def test_oversized_page_reports_full_map_fallback(project):
    """A bounded page that exceeds the byte limit returns a controlled error."""
    client, store, snapshot, graph = project
    graph['nodes'][0]['label'] = 'a' * (1024 * 1024)
    write_progressive_map(store.data_dir, snapshot, graph)
    base = '/api/projects/example'
    assert client.get(base + '/map-overview', params={'snapshotId': 'rev1'}).status_code == 200
    response = client.get(base + '/map-group', params={'snapshotId': 'rev1', 'groupId': 'g'})
    assert response.status_code == 503 and response.json()['code'] == 'MAP_PREVIEW_UNAVAILABLE'


def test_corrupt_derivative_rebuilds_on_read(project):
    """A damaged preview is regenerated from the canonical snapshot."""
    import sqlite3

    client, _store, snapshot, graph = project
    url = '/api/projects/example/map-overview'
    params = {'snapshotId': 'rev1'}
    assert client.get(url, params=params).status_code == 200
    with sqlite3.connect(next(snapshot.parent.glob('*.sqlite'))) as db:
        db.execute("UPDATE overview SET data = '[]'")
    assert client.get(url, params=params).json()['communities'] == graph['communities']


def test_project_inventory_counts_exact_paths_and_retains_raw_graph(project):
    """File counts use safe captured coordinates; references and invalid paths stay distinct."""
    from copy import deepcopy
    from atlas.progressive_map import PROJECT_INVENTORY_VERSION

    client, store, snapshot, graph = project
    graph['nodes'] = [
        {'id': 'a', 'codeProjectId': 'p', 'file': 'src/a.js'},
        {'id': 'b', 'codeProjectId': 'p', 'source_file': 'src\\a.js'},
        {'id': 'c', 'codeProjectId': 'p', 'file': './src/b.js'},
        {'id': 'reference', 'codeProjectId': 'p', 'origin_file': 'invented.js'},
        {'id': 'invalid', 'codeProjectId': 'p', 'file': '../private.js'},
        {'id': 'absolute', 'codeProjectId': 'p', 'file': '/private.js'},
        {'id': 'drive', 'codeProjectId': 'p', 'file': 'C:\\private.js'},
        {'id': 'other', 'codeProjectId': 'q', 'file': 'src/a.js'},
    ]
    graph['edges'] = [{'source': 'a', 'target': 'b', 'relation': 'calls'},
                      {'source': 'a', 'target': 'b', 'relation': 'calls'},
                      {'source': 'b', 'target': 'a', 'relation': 'calls'}]
    before = deepcopy(graph)
    canonical_before = snapshot.read_bytes()
    write_progressive_map(store.data_dir, snapshot, graph)
    overview = client.get('/api/projects/example/map-overview', params={'snapshotId': 'rev1'}).json()
    projects = {row['id']: row for row in overview['codeProjects']}
    p = projects['p']
    assert (p['nodeCount'], p['fileCount'], p['sourceNodeCount'], p['referenceNodeCount'], p['invalidPathCount']) == (7, 2, 3, 1, 3)
    assert p['sampleFiles'] == ['src/a.js', 'src/b.js']
    assert projects['q']['fileCount'] == 1
    assert overview['metadata']['projectInventoryVersion'] == PROJECT_INVENTORY_VERSION
    page = client.get('/api/projects/example/map-group', params={'snapshotId': 'rev1', 'projectScope': 'p'}).json()
    assert page['edges'] == graph['edges']
    assert next(node for node in page['nodes'] if node['id'] == 'b')['source_file'] == 'src\\a.js'
    assert graph == before
    assert snapshot.read_bytes() == canonical_before


def test_old_inventory_derivative_is_not_reused(project):
    """The v4 inventory schema cannot consume a prior v3 SQLite file as fresh counts."""
    client, _store, snapshot, _graph = project
    old = snapshot.parent / 'atlas-map-preview-v3.sqlite'
    old.write_bytes(b'old-schema')
    response = client.get('/api/projects/example/map-overview', params={'snapshotId': 'rev1'})
    assert response.status_code == 200
    assert (snapshot.parent / 'atlas-map-preview-v4.sqlite').is_file()
    assert old.read_bytes() == b'old-schema'


def test_paged_preview_discards_cold_fields_without_losing_onboarding(project, monkeypatch):
    """A missing derivative keeps links, file inventory and the captured entrypoint."""
    from atlas import progressive_map, snapshot_objects
    client, state, snapshot, graph = project
    monkeypatch.setattr(snapshot_objects, 'PAGE_THRESHOLD', 1)
    graph['nodes'][0].update(file='app.py', line=1, entrypointFacts=[{
        'file': 'app.py', 'id': 'route', 'kind': 'http', 'label': '/health', 'handlerNodeIds': ['a']}])
    snapshot_objects.write_snapshot(snapshot, graph)
    populate = progressive_map._populate
    seen = []

    def inspect_rows(db, projected, path, identity):
        """Observe the actual bootstrap input before encoding SQLite pages."""
        seen.append(projected['nodes'][0])
        return populate(db, projected, path, identity)

    monkeypatch.setattr(progressive_map, '_populate', inspect_rows)
    service = progressive_map.ProgressiveMap(state)
    result = service.read('example', 'rev1')
    assert result['codeProjects'][0]['sampleFiles'] == ['app.py']
    assert len(seen) == 1 and 'attributeFacts' not in seen[0]
    stamp = snapshot_objects.snapshot_source_stamp(snapshot)
    orientation = progressive_map.read_orientation(state.data_dir, snapshot, stamp)
    assert orientation['suggestedStarts'][0]['nodeId'] == 'a'
    assert service.read('example', 'rev1', ('g', None, 0, 10))['edges'][0]['relation'] == 'calls'
    assert snapshot_objects.read_snapshot(snapshot) == graph


def test_background_overview_shared_until_atomic_index_publication(project, monkeypatch):
    """
    Return exact, independent overviews during a single refresh and gate detail readers.
    """
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from atlas import progressive_map, snapshot_objects
    from atlas.map_maintenance import MaintenanceBusy

    client, store, snapshot, graph = project
    graph['edges'].append({'source': 'a', 'target': 'missing'})
    snapshot_objects.write_snapshot(snapshot, graph)
    waiting, release, joined = Event(), Event(), Event()
    calls = []
    populate = progressive_map._populate
    run = store.preview_refresh.run

    def hold_publication(db, projected, path, identity, on_overview):
        """
        Hold the private database after encoding all rows and before atomic replacement.
        """
        calls.append(path)
        assert 'attributeFacts' not in projected['nodes'][0]
        populate(db, projected, path, identity, on_overview)
        waiting.set()
        assert release.wait(10)

    def track_readers(key, build, *, overview_only):
        """
        Signal when a detail reader requests the entire SQLite file.
        """
        if not overview_only:
            joined.set()
        return run(key, build, overview_only=overview_only)

    monkeypatch.setattr(progressive_map, '_BACKGROUND_ROWS', 1)
    monkeypatch.setattr(progressive_map, '_populate', hold_publication)
    monkeypatch.setattr(store.preview_refresh, 'run', track_readers)
    service = progressive_map.ProgressiveMap(store)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = service.read('example', 'rev1')
            assert waiting.wait(5)
            assert first['metadata']['omittedEdges'] == 1
            first['communities'].clear()
            url = '/api/projects/example/map-overview'
            repeated = client.get(url, params={'snapshotId': 'rev1'}).json()
            assert repeated['communities'] == graph['communities']
            assert not snapshot.with_name(progressive_map._FILENAME).exists()
            with pytest.raises(MaintenanceBusy), store.maintenance.exclusive():
                pytest.fail('A background writer must exclude map cleanup')
            other = progressive_map.ProgressiveMap(store)
            index = pool.submit(other.read_index, 'example', 'rev1',
                                lambda db, *_: db.execute('SELECT count(*) FROM edges').fetchone()[0])
            assert joined.wait(5)
            assert not index.done()
            page = pool.submit(service.read, 'example', 'rev1', ('g', None, 0, 10))
        finally:
            release.set()
        assert index.result(timeout=5) == 2
        assert page.result(timeout=5)['edges'] == graph['edges'][:1]
    assert service.read('example', 'rev1') == repeated
    assert calls == [snapshot]
    assert snapshot_objects.read_snapshot(snapshot) == graph


@pytest.mark.parametrize('failure', ['write', 'replace', 'switch'])
def test_background_failure_preserves_previous_index_and_allows_retry(project, monkeypatch, failure):
    """
    Reject late writes to superseded snapshots and discard failed jobs before retry.
    """
    from threading import Event
    from atlas import progressive_map

    _client, store, snapshot, graph = project
    write_progressive_map(store.data_dir, snapshot, graph)
    index = snapshot.with_name(progressive_map._FILENAME)
    before = index.read_bytes()
    graph['communities'][0]['label'] = 'updated'
    snapshot.write_text(json.dumps(graph))
    ready, release = Event(), Event()
    populate = progressive_map._populate
    calls = []

    def fail_or_pause(*args):
        """
        Simulate a disk error or replacement after the first aggregate was delivered.
        """
        calls.append(True)
        populate(*args)
        if len(calls) == 1:
            ready.set()
            assert release.wait(10)
            if failure == 'write':
                raise OSError('simulated disk failure')

    monkeypatch.setattr(progressive_map, '_BACKGROUND_ROWS', 1)
    monkeypatch.setattr(progressive_map, '_populate', fail_or_pause)
    service = progressive_map.ProgressiveMap(store)
    try:
        assert service.read('example', 'rev1')['communities'][0]['label'] == 'updated'
        assert ready.wait(5)
        if failure == 'replace':
            graph['communities'][0]['label'] = 'replaced'
            snapshot.write_text(json.dumps(graph))
        if failure == 'switch':
            newer = store.data_dir / 'rev2' / snapshot.name
            newer.parent.mkdir()
            newer.write_text(json.dumps(graph))
            store.projects['example']['_graph'] = str(newer)
            with pytest.raises(StoreError) as changed:
                service.read('example', 'rev1')
            assert changed.value.status == 409
    finally:
        release.set()
    # A queue barrier makes the previous job's terminal state observable without polling.
    store.preview_refresh.run(('barrier',), lambda _: None, overview_only=False)
    assert index.read_bytes() == before
    assert not list(snapshot.parent.glob('.*.tmp'))
    store.projects['example']['_graph'] = str(snapshot)
    assert service.read('example', 'rev1', ('g', None, 0, 10))['total'] == 2
    assert service.read('example', 'rev1')['communities'] == graph['communities']
    assert len(calls) == 2


def test_index_refresh_failure_before_overview_is_typed_and_retryable(project, monkeypatch):
    """
    Return a typed unavailable result if regrouping fails before either waiter can resume.
    """
    from atlas import progressive_map

    _client, store, snapshot, graph = project
    graph['metadata'].pop('groupingVersion')
    snapshot.write_text(json.dumps(graph))

    def fail_regroup(source):
        """
        Reject a legacy graph after proving regrouping received the full input.
        """
        assert source['nodes'][0]['attributeFacts'] == {'heavy': 1}
        raise progressive_map.GraphistryError('test failure')

    monkeypatch.setattr(progressive_map, 'enrich_graph', fail_regroup)
    service = progressive_map.ProgressiveMap(store)
    with pytest.raises(StoreError) as unavailable:
        service.read_index('example', 'rev1', lambda *_: pytest.fail('unexpected partial read'))
    assert unavailable.value.status == 503
    assert unavailable.value.code == 'MAP_PREVIEW_UNAVAILABLE'
    assert not snapshot.with_name(progressive_map._FILENAME).exists()
    graph['metadata']['groupingVersion'] = GROUPING_VERSION
    snapshot.write_text(json.dumps(graph))
    assert service.read('example', 'rev1')['communities'] == graph['communities']


def test_index_reader_rebuilds_corrupt_metadata_despite_valid_overview(project):
    """
    Repair a failed metadata lookup without treating the larger aggregate as proof of health.
    """
    import sqlite3
    from atlas import progressive_map

    _client, store, snapshot, graph = project
    write_progressive_map(store.data_dir, snapshot, graph)
    db = sqlite3.connect(snapshot.with_name(progressive_map._FILENAME))
    try:
        db.execute("UPDATE overview SET metadata='[]'")
        db.commit()
    finally:
        db.close()
    service = progressive_map.ProgressiveMap(store)
    metadata = service.read_index('example', 'rev1', lambda _, row, __: row)
    assert metadata['nodeCount'] == len(graph['nodes'])


def test_close_drains_background_refresh(project, monkeypatch):
    """
    Keep a running index writer admitted until publication finishes, including on shutdown.
    """
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from atlas import progressive_map

    _client, store, snapshot, _graph = project
    closing, release = Event(), Event()
    populate = progressive_map._populate
    close = store.preview_refresh.close

    def hold_writer(*args):
        """
        Wait for store shutdown after releasing the overview reader.
        """
        populate(*args)
        assert release.wait(10)

    def signal_close():
        """
        Observe store shutdown reaching the preview queue.
        """
        closing.set()
        close()

    monkeypatch.setattr(progressive_map, '_BACKGROUND_ROWS', 1)
    monkeypatch.setattr(progressive_map, '_populate', hold_writer)
    monkeypatch.setattr(store.preview_refresh, 'close', signal_close)
    service = progressive_map.ProgressiveMap(store)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            assert service.read('example', 'rev1')['snapshotId'] == 'rev1'
            stopped = pool.submit(store.close)
            assert closing.wait(5)
            assert not stopped.done()
        finally:
            release.set()
        stopped.result(timeout=5)
    assert snapshot.with_name(progressive_map._FILENAME).is_file()
    with store.maintenance.exclusive():
        assert store.maintenance.workers == 0
