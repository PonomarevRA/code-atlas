"""Snapshot fencing, compact first load and bounded visible-sector symbol reads."""
import json

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import pytest

from atlas.grouping import GROUPING_VERSION
from atlas.pattern_map_api import register_pattern_map_routes
from atlas.progressive_map import write_progressive_map
from atlas.store import ProjectStore, StoreError


@pytest.fixture
def pattern_project(tmp_path):
    """Create an immutable indexed snapshot without analysing or running fixture source files."""
    store = ProjectStore(tmp_path)
    snapshot = tmp_path / 'rev1' / 'atlas-graph.json'
    snapshot.parent.mkdir()
    nodes = []
    for file in range(16):
        for symbol in range(25):
            nodes.append({'id': f'n{file}:{symbol}', 'kind': 'method', 'label': f'Method{symbol}()',
                          'file': f'src/File{file}.cs', 'line': symbol + 1,
                          'community': 'group', 'codeProjectId': 'code',
                          'description': 'private-heavy-fact-' * 100, 'attributeFacts': {'heavy': True}})
    nodes.append({'id': 'diagnostic', 'kind': 'analysis_error', 'file': 'src/File0.cs', 'codeProjectId': 'code'})
    graph = {'nodes': nodes, 'edges': [
        {'source': 'n0:0', 'target': 'n1:0', 'relation': 'calls'},
        {'source': 'n0:1', 'target': 'n1:1', 'relation': 'references'},
        {'source': 'n1:0', 'target': 'n0:0', 'relation': 'reads'},
        {'source': 'n0:2', 'target': 'n0:3', 'relation': 'calls'},
    ], 'communities': [{'id': 'group', 'nodeCount': len(nodes)}], 'communityEdges': [],
        'codeProjects': [{'id': 'code', 'label': 'Example', 'nodeCount': len(nodes)}],
        'metadata': {'snapshotId': 'rev1', 'groupingVersion': GROUPING_VERSION,
                     'groupingProvider': 'graphistry', 'analysisDiagnostics': {'analysisStatus': 'partial'}}}
    snapshot.write_text(json.dumps(graph), encoding='utf-8')
    store.projects['example'] = {'id': 'example', '_graph': str(snapshot)}
    write_progressive_map(store.data_dir, snapshot, graph)
    app = FastAPI()

    @app.exception_handler(StoreError)
    async def store_error(_request, error):
        """Use the product status contract without starting its unrelated background services."""
        return JSONResponse({'error': str(error)}, status_code=error.status)

    register_pattern_map_routes(app, store)
    with TestClient(app) as client:
        yield client, store, snapshot, graph
    store.close()


def test_scene_is_compact_and_sector_is_lazy(pattern_project, monkeypatch):
    """The scene omits raw symbol/file details; only twelve requested symbols are returned later."""
    client, _store, snapshot, _graph = pattern_project
    before = snapshot.read_bytes()

    def fail_hydration(_path):
        """Prove warm reads do not hydrate the canonical graph."""
        pytest.fail('Pattern read hydrated the full graph')

    monkeypatch.setattr('atlas.progressive_map.read_snapshot', fail_hydration)
    from atlas import progressive_map
    decode = progressive_map._bounded_json

    def compact_only(text, limit=progressive_map._MAX_PROJECTION_BYTES):
        """Warm index access decodes metadata, never the existing potentially large overview."""
        value = decode(text, limit)
        assert 'communities' not in value
        return value

    monkeypatch.setattr(progressive_map, '_bounded_json', compact_only)
    response = client.get('/api/projects/example/pattern-scene', params={'snapshotId': 'rev1'})
    assert response.status_code == 200
    scene = response.json()
    assert len(scene['files']) == 16 and scene['metadata']['detailsDeferred'] is True
    assert scene['metadata']['analysisStatus'] == 'partial'
    assert 'private-heavy' not in response.text and 'Method0' not in response.text and 'File0.cs' not in response.text
    assert scene['edges'] == [[0, 1, 2], [1, 0, 1]]
    body = {'snapshotId': 'rev1', 'sceneToken': scene['sceneToken'], 'fileIds': [scene['files'][0]['id']]}
    details = client.post('/api/projects/example/pattern-sector', json=body).json()
    file = details['files'][0]
    assert file['file'] == 'src/File0.cs'
    assert [node['id'] for node in file['nodes']] == [f'n0:{i}' for i in range(12)]
    assert file['nextOffset'] == 12 and file['total'] == 25
    assert all('attributeFacts' not in node and 'description' not in node for node in file['nodes'])
    last = client.post('/api/projects/example/pattern-sector', json={**body, 'offset': 24}).json()['files'][0]
    assert [node['id'] for node in last['nodes']] == ['n0:24'] and last['nextOffset'] is None
    assert snapshot.read_bytes() == before


def test_real_application_registers_page_and_read_only_routes(tmp_path):
    """Exercise the actual composition root and loopback boundary, not only a fixture router."""
    from atlas.server import create_app

    with TestClient(create_app(tmp_path / 'isolated'), base_url='http://127.0.0.1:8765') as client:
        page = client.get('/patterns.html')
        assert page.status_code == 200 and 'pattern-map/controller.js' in page.text
        assert client.get('/api/projects/unknown/pattern-scene').status_code == 422
        assert client.get('/api/projects/unknown/pattern-scene?snapshotId=rev1').status_code == 404
        assert client.post('/api/projects/unknown/pattern-sector', json={}).status_code == 422
        assert client.get('/api/projects/unknown/pattern-scene?snapshotId=rev1',
                          headers={'Origin': 'https://untrusted.example'}).status_code == 403


def test_sector_scope_limits_and_snapshot_replacement(pattern_project):
    """Reject stale scopes, unknown points and oversized sectors before returning unrelated nodes."""
    client, store, snapshot, graph = pattern_project
    base = '/api/projects/example'
    scene = client.get(base + '/pattern-scene', params={'snapshotId': 'rev1'}).json()
    body = {'snapshotId': 'rev1', 'sceneToken': scene['sceneToken'], 'fileIds': [scene['files'][0]['id']]}
    assert client.get(base + '/pattern-scene', params={'snapshotId': 'old'}).status_code == 409
    assert client.post(base + '/pattern-sector', json={**body, 'sceneToken': '0' * 64}).status_code == 409
    assert client.post(base + '/pattern-sector', json={**body, 'fileIds': ['../../secret']}).status_code == 400
    assert client.post(base + '/pattern-sector', json={**body, 'fileIds': [row['id'] for row in scene['files'][:13]]}).status_code == 422
    assert client.post(base + '/pattern-sector', json={**body, 'fileIds': []}).status_code == 422
    assert client.post(base + '/pattern-sector', json={**body, 'offset': -1}).status_code == 422
    assert client.post(base + '/pattern-sector', json={**body, 'fileIds': [row['id'] for row in scene['files'][:2]], 'offset': 12}).status_code == 400
    graph['nodes'][0]['label'] = 'Replacement'
    snapshot.write_text(json.dumps(graph), encoding='utf-8')
    write_progressive_map(store.data_dir, snapshot, graph)
    newer = client.get(base + '/pattern-scene', params={'snapshotId': 'rev1'}).json()
    assert newer['sceneToken'] != scene['sceneToken']
    assert client.post(base + '/pattern-sector', json=body).status_code == 409
    assert store.projects['example']['_graph'] == str(snapshot)


def test_oversized_scene_is_explicitly_bounded(pattern_project, monkeypatch):
    """Budgeting limits files and pairs while retaining original directed relation weights."""
    from atlas import pattern_map
    client, _store, _snapshot, _graph = pattern_project
    monkeypatch.setattr(pattern_map, 'MAX_FILES', 2)
    monkeypatch.setattr(pattern_map, 'MAX_PAIRS', 1)
    scene = client.get('/api/projects/example/pattern-scene', params={'snapshotId': 'rev1'}).json()
    assert len(scene['files']) == 2 and scene['metadata']['filesTruncated'] is True
    assert scene['edges'] == [[0, 1, 2]] and scene['metadata']['pairFactsOmitted'] == 1
