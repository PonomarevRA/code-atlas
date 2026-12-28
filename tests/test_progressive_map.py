"""Contract tests for persisted overview and node paging across snapshot revisions."""
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from atlas.grouping import GROUPING_VERSION
from atlas.agent_views import AgentViewStore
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
    app.state.agent_views = AgentViewStore(tmp_path)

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


def test_key_nodes_use_local_distinct_neighbors_and_separate_centers(project, monkeypatch):
    """Local ranking ignores containment, duplicate edges and the similarly named sibling folder."""
    client, store, snapshot, graph = project
    subjects = [
        ('table', 'table', 'app/tables.sql', 'p'), ('peer', 'method', 'app/repo.cs', 'p'),
        ('shared', 'query', 'app/tables.sql', 'p'), ('read', 'query', 'app/repo.cs', 'p'),
        ('write', 'query', 'app/repo.cs', 'p'), ('second', 'method', 'app/services/read.cs', 'p'),
        ('leaf', 'query', 'app/services/read.cs', 'p'), ('sibling', 'symbol', 'app2/main.cs', 'p'),
        ('cross', 'symbol', 'app/other.cs', 'q'), ('asset-file', 'file', 'app/services/read.cs', 'p'),
    ]
    graph['nodes'] = [
        {'id': node, 'label': node, 'kind': kind, 'file': file, 'codeProjectId': owner, 'community': 'g'}
        for node, kind, file, owner in subjects
    ]
    graph['edges'] = [
        {'source': source, 'target': target, 'relation': relation} for source, target, relation in (
            ('table', 'shared', 'reads'), ('shared', 'table', 'writes'), ('table', 'shared', 'uses'),
            ('table', 'read', 'reads'), ('write', 'table', 'writes'), ('peer', 'shared', 'calls'),
            ('peer', 'read', 'uses'), ('second', 'leaf', 'calls'), ('table', 'sibling', 'reads'),
            ('table', 'cross', 'reads'), ('table', 'second', 'defines'), ('table', 'table', 'reads'),
        )
    ]
    snapshot.write_text(json.dumps(graph), encoding='utf-8')
    write_progressive_map(store.data_dir, snapshot, graph)

    def fail_read(*_args, **_kwargs):
        pytest.fail('Key node projection attempted to hydrate the graph')

    monkeypatch.setattr('atlas.progressive_map.read_snapshot', fail_read)
    route = '/api/projects/example/map-centers'
    scope = {'snapshotId': 'rev1', 'projectScope': 'p', 'folder': 'app'}
    response = client.get(route, params=scope)
    assert response.status_code == 200
    result = response.json()
    assert result['centerIds'] == ['table', 'second', 'peer']
    assert result['folders'] == ['app/services']
    degrees = {node['id']: node['degree'] for node in result['nodes'] if 'degree' in node}
    assert degrees == {'table': 3, 'second': 1, 'peer': 2}
    assert {'sibling', 'cross'}.isdisjoint(node['id'] for node in result['nodes'])
    assert {'source': 'write', 'target': 'table', 'relation': 'writes'} in result['edges']
    assert all(edge['relation'] != 'defines' and edge['source'] != edge['target'] for edge in result['edges'])
    assert client.get(route, params={**scope, 'dataOnly': True}).json()['centerIds'] == ['table']
    assert client.get(route, params={**scope, 'folder': 'app/services'}).json()['centerIds'] == ['second']
    assert client.get(route, params={**scope, 'snapshotId': 'rev0'}).status_code == 409
    assert client.get(route, params={**scope, 'folder': '../app'}).status_code == 400


def test_complete_key_map_serves_hierarchy_and_visible_symbols_without_hydration(project, monkeypatch):
    """Cover every saved node while keeping window responses and neighbor queries independent."""
    from atlas.map_storage import KEY_MAP_INDEX

    client, store, snapshot, graph = project
    graph['nodes'][0].update(file='src/one.py', kind='method', line=2)
    graph['nodes'][1].update(file='src/two.py', kind='method', line=7)
    graph['nodes'][2].update(file='src/one.py', kind='method', line=8)
    graph['nodes'].append({'id': 'd', 'label': 'No path', 'kind': 'external'})
    graph['nodes'].append({'id': 'e', 'label': 'Unlinked', 'file': 'src/unlinked.py'})
    snapshot.write_text(json.dumps(graph), encoding='utf-8')
    write_progressive_map(store.data_dir, snapshot, graph)

    def fail_read(*_args, **_kwargs):
        """Reject fallback to the canonical graph once a valid preview exists."""
        pytest.fail('The full Key Nodes view hydrated the graph')

    monkeypatch.setattr('atlas.progressive_map.read_snapshot', fail_read)
    base = '/api/projects/example/map-key-'
    scope = {'snapshotId': 'rev1'}
    layout = client.get(base + 'layout', params=scope)
    assert layout.status_code == 200, layout.text
    assert layout.json()['nodeCount'] == 5
    sidecar = snapshot.parent / KEY_MAP_INDEX
    created = sidecar.stat().st_mtime_ns
    pattern = client.get(base + 'pattern', params=scope).json()
    assert pattern['snapshotId'] == 'rev1'
    assert {item['block']['file'] for item in pattern['files']} == {
        'src/one.py', 'src/two.py', 'src/unlinked.py', '',
    }
    assert pattern['edges'] and not pattern['truncated']
    assert all(0 <= a < len(pattern['files']) and 0 <= b < len(pattern['files']) and weight > 0
               for a, b, weight in pattern['edges'])
    box = layout.json()['bounds']
    window = {**scope, 'x': box['x'], 'y': box['y'], 'right': box['width'], 'bottom': box['height']}
    project_page = client.get(base + 'window', params={**window, 'level': 'projects'}).json()
    landmarks = project_page['fileLandmarks']
    first = landmarks[0]
    anchor = next(item['block'] for item in pattern['files'] if item['block']['id'] == first['id'])
    assert (anchor['x'], anchor['y'], anchor['width'], anchor['height']) == (
        first['x'], first['y'], first['width'], first['height'],
    )
    assert first['rootOrdinal'] == anchor['rootOrdinal']
    assert first['file'] == 'src/one.py' and first['degree'] == 2
    assert {file['file'] for file in landmarks} == {'src/one.py', 'src/two.py'}
    assert all(file['level'] == 2 for file in landmarks)
    for level in ('projects', 'areas', 'files'):
        page = project_page if level == 'projects' else client.get(base + 'window', params={**window, 'level': level}).json()
        assert sum(block['total'] for block in page['blocks']) == 5
        assert page['blockLinks']
        assert all(link['weight'] >= 1 for link in page['blockLinks'])
        assert page['fileLandmarks'] == ([] if level == 'files' else landmarks)
        for block in page['blocks']:
            root = block['root']
            assert block['x'] <= root['x'] <= block['x'] + block['width']
            assert block['y'] <= root['y'] <= block['y'] + block['height']
        if level == 'files':
            file_blocks = page['blocks']
        else:
            assert 0 < len(page['overviewPoints']) <= 28 * 18

    cx, cy = first['x'] + first['width'] / 2, first['y'] + first['height'] / 2
    marker_window = {**window, 'level': 'areas', 'x': cx - 1, 'right': cx + 1, 'y': cy - 1, 'bottom': cy + 1}
    assert client.get(base + 'window', params=marker_window).json()['fileLandmarks'] == [first]
    monkeypatch.setattr('atlas.key_map_view.FILE_LANDMARK_LIMIT', 1)
    assert client.get(base + 'window', params={**window, 'level': 'projects'}).json()['fileLandmarks'] == [first]

    args = {**window, 'level': 'symbols', 'cards': True}
    detail = client.get(base + 'window', params=args).json()
    nodes = {node['id']: node for node in detail['nodes']}
    assert set(nodes) == {'a', 'b', 'c', 'd', 'e'}
    assert detail['fileLandmarks'] == []
    assert nodes['a']['degree'] == 2 and nodes['a']['center']
    assert {b['root']['label'] for b in file_blocks if b['file'] == 'src/one.py'} == {'A', 'C'}
    a_project = next(block for block in project_page['blocks'] if block['degree'] == 2)
    assert a_project['rootOrdinal'] == nodes['a']['ord']
    assert a_project['root'] == {key: nodes['a'][key] for key in
                                 ('x', 'y', 'label', 'kind', 'group', 'codeProjectId', 'colorProject')}
    assert a_project['colorProject'] == nodes['a']['colorProject']
    assert any(point['colorProject'] == a_project['colorProject'] for point in project_page['overviewPoints'])
    file_centers = {(b['x'] + b['width'] / 2, b['y'] + b['height'] / 2) for b in file_blocks if b['file']}
    assert all((point['x'], point['y']) in file_centers for point in project_page['overviewPoints'])
    assert {'source': 'a', 'target': 'b', 'relation': 'calls'} in detail['edges']
    a = nodes['a']
    narrow = client.get(base + 'window', params={**args, 'x': a['x'] - 1, 'right': a['x'] + 1,
                                               'y': a['y'] - 1, 'bottom': a['y'] + 1}).json()
    assert [node['id'] for node in narrow['nodes']] == ['a']
    assert narrow['edges'] == []
    assert {(edge['source'], edge['target']) for edge in narrow['boundaryEdges']} == {('a', 'b'), ('a', 'c')}
    assert {anchor['id']: (anchor['x'], anchor['y']) for anchor in narrow['symbolEdgeAnchors']} == {
        name: (nodes[name]['x'], nodes[name]['y']) for name in ('b', 'c')
    }
    # A file box can show its outgoing curve with no offscreen boxes mounted.
    other_file = next(block for block in file_blocks if block['file'] == 'src/two.py')
    file_window = {**marker_window, 'level': 'files'}
    file_page = client.get(base + 'window', params=file_window).json()
    assert [block['id'] for block in file_page['blocks']] == [first['id']]
    assert {'source': min(first['id'], other_file['id']), 'target': max(first['id'], other_file['id']),
            'weight': 1} in file_page['blockLinks']
    anchor = next(item for item in file_page['blockEdgeAnchors'] if item['id'] == other_file['id'])
    assert anchor == {key: other_file[key] for key in ('id', 'x', 'y', 'width', 'height')}
    area_page = client.get(base + 'window', params=marker_window).json()
    assert area_page['landmarkLinks'] == file_page['blockLinks']
    assert area_page['landmarkEdgeAnchors'] == file_page['blockEdgeAnchors']
    neighbors = client.get(base + 'neighbors', params={**scope, 'ordinal': a['ord']}).json()['neighbors']
    assert {peer['node']['id'] for peer in neighbors} == {'b', 'c'}
    assert sidecar.stat().st_mtime_ns == created
    assert client.get(base + 'layout', params={'snapshotId': 'old'}).status_code == 409
    assert client.get(base + 'window', params={**args, 'right': -1}).status_code == 400
    monkeypatch.setattr('atlas.key_map_view.ROW_LIMIT', 2)
    dense = client.get(base + 'window', params={**args, 'cards': False}).json()
    assert dense['truncated'] and len(dense['nodes']) == 2
    assert sum(cell['count'] for cell in dense['density']) == 5


def test_full_map_traces_outgoing_dependencies_across_windows(project):
    """Reach transitive peers through cycles while excluding incoming and structural links."""
    client, store, snapshot, graph = project
    for node in graph['nodes']:
        node['file'] = f"src/{node['id']}.py"
    graph['nodes'].extend({'id': key, 'label': key, 'file': f'src/{key}.py'} for key in ('incoming', 'contained'))
    graph['edges'] = [{'source': source, 'target': target, 'relation': relation}
                      for source, target, relation in (('a', 'b', 'calls'), ('b', 'c', 'uses'),
                          ('c', 'a', 'calls'), ('incoming', 'a', 'calls'), ('a', 'contained', 'defines'))]
    snapshot.write_text(json.dumps(graph), encoding='utf-8')
    write_progressive_map(store.data_dir, snapshot, graph)
    base = '/api/projects/example/map-key-'
    scope = {'snapshotId': 'rev1'}
    bounds = client.get(base + 'layout', params=scope).json()['bounds']
    params = {**scope, 'level': 'symbols', 'x': 0, 'y': 0, 'right': bounds['width'], 'bottom': bounds['height']}
    page = client.get(base + 'window', params={**params, 'dependencyRoot': 0}).json()
    nodes = {node['id']: node for node in page['nodes']}
    assert page['dependencyCount'] == 2
    assert {name for name, node in nodes.items() if node['focused']} == {'a', 'b', 'c'}
    assert {(edge['source'], edge['target']) for edge in page['edges'] if edge['focused']} == {
        ('a', 'b'), ('b', 'c'), ('c', 'a')}
    scene = client.get(base + 'pattern', params=scope).json()
    files = {item['block']['file']: item['block'] for item in scene['files']}
    source = files['src/a.py']
    assert source['rootOrdinal'] == nodes['a']['ord']
    focus = client.get(base + 'pattern', params={**scope, 'dependencyRoot': source['rootOrdinal']}).json()
    assert focus['dependencyCount'] == 2
    assert focus['rootFile'] == source['id']
    assert set(focus['focusedFiles']) == {files[f'src/{key}.py']['id'] for key in ('a', 'b', 'c')}
    assert 'files' not in focus
    far = nodes['c']
    cropped = client.get(base + 'window', params={**params, 'dependencyRoot': 0,
        'x': far['x'] - 1, 'y': far['y'] - 1, 'right': far['x'] + 1, 'bottom': far['y'] + 1}).json()
    assert [(node['id'], node['focused']) for node in cropped['nodes']] == [('c', True)]
    assert cropped['dependencyCount'] == 2
    assert {(edge['source'], edge['target']) for edge in cropped['boundaryEdges'] if edge['focused']} == {
        ('b', 'c'), ('c', 'a')}
    projects = client.get(base + 'window', params={**params, 'level': 'projects'}).json()['blocks']
    for index, first in enumerate(projects):
        for second in projects[index + 1:]:
            assert (first['x'] + first['width'] <= second['x'] or second['x'] + second['width'] <= first['x']
                    or first['y'] + first['height'] <= second['y'] or second['y'] + second['height'] <= first['y'])


def test_key_map_keeps_build_owners_and_splits_folders_without_project_rules(project):
    """A visual directory is not a new project and must preserve the original symbol graph."""
    client, store, snapshot, graph = project
    graph['codeProjects'][0]['label'] = 'engine'
    graph['nodes'][0]['file'] = 'engine/known.c'
    graph['nodes'][1].update(file='engine/given.c', codeProjectId='p')
    graph['nodes'][2].update(file='engine/elsewhere.c', codeProjectId='__unassigned__')
    paths = [r'utils\run.ps1', './lib/helper.rs', 'README.md', '../escape.cs', '/host/private.cs', 'C:/temp/a.js', '']
    for index, path in enumerate(paths):
        graph['nodes'].append({'id': f'path-{index}', 'label': 'helper', 'kind': 'file', 'file': path})
    snapshot.write_text(json.dumps(graph), encoding='utf-8')
    write_progressive_map(store.data_dir, snapshot, graph)
    base = '/api/projects/example/map-key-'
    scope = {'snapshotId': 'rev1'}
    bounds = client.get(base + 'layout', params=scope).json()['bounds']
    window = {**scope, 'x': 0, 'y': 0, 'right': bounds['width'], 'bottom': bounds['height']}
    page = client.get(base + 'window', params={**window, 'level': 'projects'}).json()
    groups = {b['label']: b for b in page['blocks']}
    assert set(groups) == {'engine', 'engine/', 'lib/', 'utils/', 'Файлы в корне', 'Вне подпроектов'}
    assert groups['engine']['total'] == 2 and groups['Вне подпроектов']['total'] == 4
    assert groups['engine/']['codeProjectId'] == '__unassigned__'
    assert groups['engine/']['colorByFolder'] is True and 'colorByFolder' not in groups['engine']
    scene = client.get(base + 'pattern', params=scope).json()
    assert {g['label'] for g in scene['groups']} == set(groups)
    assert len(scene['edges']) == 2
    anchor = next(f['block'] for f in scene['files'] if f['block']['file'] == 'engine/known.c')
    reached = client.get(base + 'pattern', params={**scope, 'dependencyRoot': anchor['rootOrdinal']}).json()
    assert reached['rootFile'] == anchor['id'] and reached['dependencyCount'] == 2
    assert len(reached['focusedFiles']) == 3


def test_key_map_splits_a_common_prefix_by_file_count():
    """A large shared source folder splits, while many symbols from a single file do not."""
    import sqlite3
    from atlas.key_map_layout import _group_unassigned
    db = sqlite3.connect(':memory:')
    try:
        db.execute('CREATE TEMP TABLE subjects(project TEXT, path TEXT)')
        paths = [f'src/modules/{part}/lib{i}.ts' for part in ('editor', 'ui') for i in range(70)]
        db.executemany("INSERT INTO subjects VALUES ('', ?)", ((path,) for path in paths + ['app/lib/main.go'] * 200))
        _group_unassigned(db)
        assert dict(db.execute('SELECT project,count(*) FROM subjects GROUP BY project')) == {
            'folder:src/modules/editor': 70, 'folder:src/modules/ui': 70, 'folder:app': 200}
    finally:
        db.close()


def test_key_map_direction_switches_across_windows_and_pattern(project, monkeypatch):
    """
    Check both projections against a cycle, parallel edges and a structural parent.

    The project fixture uses separate files so each particle corresponds to one symbol.
    monkeypatch rejects canonical graph reads after the preview has been published.
    """
    client, store, snapshot, graph = project
    graph['nodes'].extend({'id': key, 'label': key} for key in ('d', 'owner'))
    for node in graph['nodes']:
        node['file'] = f"src/{node['id']}.py"
    graph['edges'] = [
        {'source': 'a', 'target': 'b', 'relation': 'calls'},
        {'source': 'c', 'target': 'a', 'relation': 'calls'},
        {'source': 'c', 'target': 'a', 'relation': 'uses'},
        {'source': 'd', 'target': 'c', 'relation': 'calls'},
        {'source': 'c', 'target': 'd', 'relation': 'calls'},
        {'source': 'owner', 'target': 'a', 'relation': 'defines'},
        {'source': 'a', 'target': 'a', 'relation': 'calls'},
    ]
    snapshot.write_text(json.dumps(graph), encoding='utf-8')
    write_progressive_map(store.data_dir, snapshot, graph)
    monkeypatch.setattr('atlas.progressive_map.read_snapshot', lambda *_: pytest.fail('unexpected hydration'))
    base = '/api/projects/example/map-key-'
    scope = {'snapshotId': 'rev1'}
    bounds = client.get(base + 'layout', params=scope).json()['bounds']
    window = {**scope, 'level': 'symbols', 'x': 0, 'y': 0, 'right': bounds['width'], 'bottom': bounds['height']}
    incoming = {'dependencyRoot': 0, 'dependencyDirection': 'incoming'}
    for route, params in (('window', window), ('pattern', scope)):
        url = base + route
        plain = client.get(url, params=params).json()
        assert client.get(url, params={**params, 'dependencyDirection': 'incoming'}).json() == plain
        default = client.get(url, params={**params, 'dependencyRoot': 0}).json()
        assert default['dependencyCount'] == 1
        assert client.get(url, params={**params, **incoming}).json()['dependencyCount'] == 2
        assert client.get(url, params={**params, 'dependencyRoot': 0, 'dependencyDirection': 'outgoing'}).json() == default
        assert client.get(url, params={**params, 'dependencyRoot': 0, 'dependencyDirection': 'both'}).status_code == 422
        assert client.get(url, params={**params, **incoming, 'snapshotId': 'old'}).status_code == 409

    page = client.get(base + 'window', params={**window, **incoming}).json()
    nodes = {node['id']: node for node in page['nodes']}
    assert {name for name, node in nodes.items() if node['focused']} == {'a', 'c', 'd'}
    scene = client.get(base + 'pattern', params=scope).json()
    files = {item['block']['file']: item['block']['id'] for item in scene['files']}
    focus = client.get(base + 'pattern', params={**scope, **incoming}).json()
    assert focus['rootFile'] == files['src/a.py']
    assert set(focus['focusedFiles']) == {files[f'src/{key}.py'] for key in ('a', 'c', 'd')}
    root = nodes['a']
    cropped = client.get(base + 'window', params={**window, **incoming,
        'x': root['x'] - 1, 'y': root['y'] - 1, 'right': root['x'] + 1, 'bottom': root['y'] + 1}).json()
    assert [node['id'] for node in cropped['nodes']] == ['a']
    assert cropped['dependencyCount'] == 2
    assert {(edge['source'], edge['target']) for edge in cropped['boundaryEdges'] if edge['focused']} == {('c', 'a')}


def test_incoming_focus_refreshes_when_snapshot_is_replaced(project):
    """
    Reusing the project fixture's path and root must invalidate the index and cached mask.
    """
    client, store, snapshot, graph = project
    url = '/api/projects/example/map-key-pattern'
    params = {'snapshotId': 'rev1', 'dependencyRoot': 0, 'dependencyDirection': 'incoming'}
    assert client.get(url, params=params).json()['dependencyCount'] == 0
    graph['edges'].append({'source': 'c', 'target': 'a', 'relation': 'uses'})
    snapshot.write_text(json.dumps(graph), encoding='utf-8')
    write_progressive_map(store.data_dir, snapshot, graph)
    assert client.get(url, params=params).json()['dependencyCount'] == 1


def test_incoming_index_upgrades_legacy_layout_atomically(project):
    """
    Preserve the project fixture's old layout on failure, then retry from its unchanged preview.
    """
    from contextlib import closing
    import sqlite3
    from unittest.mock import patch
    from atlas.map_storage import KEY_MAP_INDEX, PREVIEW_INDEX
    from atlas.progressive_map import _source_identity

    client, store, snapshot, graph = project
    write_progressive_map(store.data_dir, snapshot, graph)
    preview = snapshot.parent / PREVIEW_INDEX
    originals = snapshot.read_bytes(), preview.read_bytes()
    sidecar = snapshot.parent / KEY_MAP_INDEX
    with closing(sqlite3.connect(sidecar)) as db:
        db.execute('CREATE TABLE layout (identity TEXT PRIMARY KEY, data TEXT NOT NULL)')
        db.execute('INSERT INTO layout VALUES (?, ?)', (_source_identity(snapshot) + ':patterns-2', '{}'))
        db.commit()
    legacy = sidecar.read_bytes()
    url = '/api/projects/example/map-key-pattern'
    params = {'snapshotId': 'rev1', 'dependencyRoot': 1, 'dependencyDirection': 'incoming'}
    with patch('atlas.key_map_view.build_layout', side_effect=sqlite3.OperationalError('staging failed')):
        assert client.get(url, params=params).status_code == 503
    assert sidecar.read_bytes() == legacy
    assert client.get(url, params=params).json()['dependencyCount'] == 1
    assert (snapshot.read_bytes(), preview.read_bytes()) == originals


@pytest.mark.parametrize('outgoing,incoming,expected', [
    (40, 40, []), (41, 40, ['outgoing']), (40, 41, ['incoming']), (41, 41, ['outgoing', 'incoming']),
])
def test_key_map_neighbor_overflow_by_direction(project, outgoing, incoming, expected):
    """
    Check the project fixture's outgoing and incoming row counts against the expected overflow list.
    """
    client, store, snapshot, graph = project
    graph['nodes'].extend({'id': str(i), 'label': str(i)} for i in range(max(outgoing, incoming)))
    graph['edges'] = [{'source': 'a', 'target': str(i), 'relation': 'calls'} for i in range(outgoing)]
    graph['edges'].extend({'source': str(i), 'target': 'a', 'relation': 'calls'} for i in range(incoming))
    snapshot.write_text(json.dumps(graph), encoding='utf-8')
    write_progressive_map(store.data_dir, snapshot, graph)
    result = client.get('/api/projects/example/map-key-neighbors', params={'snapshotId': 'rev1', 'ordinal': 0}).json()
    assert result['truncated'] is bool(expected)
    assert result['truncatedDirections'] == expected
    for direction in ('incoming', 'outgoing'):
        assert sum(peer['direction'] == direction for peer in result['neighbors']) == 40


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


@pytest.fixture
def journey(project, monkeypatch):
    """A cycle, parallel edges, a longer detour, and a structural shortcut off the valid path."""
    client, store, snapshot, graph = project
    graph['nodes'].extend({'id': key, 'label': key} for key in ('d', 'e', 'f', 'g'))
    for node in graph['nodes']:
        node['file'] = node['id'] + '.py'
    graph['edges'] = [
        {'source': a, 'target': b, 'relation': 'calls'} for a, b in
        ('ab', 'ac', 'bd', 'cd', 'df', 'fb', 'de', 'ea', 'bc')
    ] + [
        {'source': 'a', 'target': 'b', 'relation': 'uses'},
        {'source': 'a', 'target': 'e', 'relation': 'contains'},
    ]
    snapshot.write_text(json.dumps(graph), encoding='utf-8')
    write_progressive_map(store.data_dir, snapshot, graph)
    monkeypatch.setattr('atlas.progressive_map.read_snapshot', lambda *_: pytest.fail('unexpected hydration'))
    monkeypatch.setattr(store, 'comparison_snapshot', lambda *_: pytest.fail('unexpected full graph'))
    return client, store, '/api/projects/example/map-key-', {'snapshotId': 'rev1', 'dependencyRoot': 0}


def test_directed_path_status_and_budget(journey, monkeypatch):
    """A hop limit is distinct from disconnection, missing data and an exhausted search budget."""
    client, _, base, scope = journey

    def path(**params):
        return client.get(base+'path', params={**scope, 'dependencyTarget': 4, **params})

    result = path(dependencyDepth=3).json()
    assert result['status'] == 'found' and result['distance'] == 3
    assert [n['id'] for n in result['nodes']] == ['a', 'b', 'd', 'e']
    assert path(dependencyDepth=2).json()['status'] == 'depth-exhausted'
    assert path(dependencyTarget=6).json()['status'] == 'no-path'
    assert path(dependencyTarget=0, dependencyDepth=0).json()['distance'] == 0
    assert path(dependencyTarget=91).status_code == 404
    assert path(snapshotId='stale').status_code == 409
    assert path(dependencyDepth=120).status_code == 422
    assert path(dependencyDirection='incoming').json()['distance'] == 1
    monkeypatch.setattr('atlas.key_map_walk.EDGE_BUDGET', 1)
    limited = path(dependencyTarget=3).json()
    assert limited['status'] == 'budget-exhausted' and not limited['nodes']


def test_path_focus_and_depth_use_same_graph(journey):
    """Ensure chords and the closing edge of the cycle stay muted at every zoom."""
    client, _, base, scope = journey
    window = dict(level='symbols', x=0, y=0, right=100000, bottom=100000)
    for depth, count in [(0, 0), (1, 2), (2, 3), (3, 5), (1, 2)]:
        for route, extra in [('window', window), ('pattern', {})]:
            result = client.get(base+route, params={**scope, **extra, 'dependencyDepth': depth})
            assert result.json()['dependencyCount'] == count
    params = {**scope, 'dependencyTarget': 4}
    scene = client.get(base+'window', params={**params, **window}).json()
    assert {n['id'] for n in scene['nodes'] if n['focused']} == set('abde')
    assert {(e['source'], e['target']) for e in scene['edges'] if e['focused']} == {
        ('a', 'b'), ('b', 'd'), ('d', 'e')}
    pattern = client.get(base+'pattern', params=params).json()
    assert len(pattern['focusedFileEdges']) == 3
    files = client.get(base+'window', params={**params, **window, 'level':'files'}).json()
    assert sum(edge['focused'] for edge in files['blockLinks']) == 3
    assert client.get(base+'pattern', params={'snapshotId':'rev1','dependencyDepth':1}).status_code == 400


def test_independent_path_and_manual_views(journey):
    """Saved ordinals preserve repeat visits and do not pull in unrelated edges or projects."""
    client, store, base, scope = journey
    api = base+'view'
    params = dict(scope, title='Via D', dependencyRoot=4, dependencyTarget=0, dependencyDirection='incoming')
    view = client.post(api, json=params).json()['view']
    assert view['metadata']['journey']['nodeIds'] == ['e', 'd', 'b', 'a']
    assert view['metadata']['sourceNodeCount'] == 7
    assert all(e['relation'] != 'contains' and e['source'] != 'e' for e in view['edges'])
    assert [n['id'] for n in view['nodes']] == ['e','d','b','a']
    assert view['nodes'][-1]['codeProjectId'] == 'p'
    near = client.post(api, json=dict(scope, title='One', dependencyDepth=1)).json()['view']
    assert near['metadata']['journey']['kind'] == 'neighborhood'
    assert set(n['id'] for n in near['nodes']) == set('abc')
    manual = {'snapshotId':'rev1','ordinals':[0,1,0,2],'title':'Visited'}
    recorded = client.post(api, json=manual).json()['view']
    assert recorded['metadata']['journey']['nodeIds'] == ['a','b','a','c']
    assert {e['source'] for e in recorded['edges']} == {'a'}
    assert client.post(api, json=dict(manual, ordinals=[0,6])).status_code == 400
    assert client.post(api, json=dict(manual, ordinals=[999])).status_code == 404
    assert client.post(api, json=dict(manual, dependencyRoot=0)).status_code == 422
    assert client.post(api, json=dict(params, snapshotId='rev0')).status_code == 409
    assert client.post(api, json=dict(params, dependencyDepth=1)).status_code == 400
    store.projects.pop('example')
    assert client.app.state.agent_views.get(view['id']) == view
    assert len(client.app.state.agent_views.list()['views']) == 3


def test_path_not_limited_to_neighbor_panel(project):
    """Search beyond the 40 direct previews and never silently truncate a large view."""
    client, store, snapshot, graph = project
    graph['nodes'] += [{'id': f'n{i}', 'label': f'Node {i}'} for i in range(150)]
    graph['edges'] = [{'source': 'a','target': n['id'], 'relation': 'calls'} for n in graph['nodes'][1:]]
    snapshot.write_text(json.dumps(graph), encoding='utf-8')
    write_progressive_map(store.data_dir, snapshot, graph)
    params = dict(snapshotId='rev1',dependencyRoot=0,dependencyDepth=1)
    base = '/api/projects/example/map-key-'
    result = client.get(base+'path',params=dict(params,dependencyTarget=152)).json()
    assert result['nodes'][-1]['id'] == 'n149'
    assert client.post(base+'view',json=dict(params,title='Too many')).status_code == 400
    assert not client.app.state.agent_views.list()['views']


def test_longest_savable_path_includes_both_endpoints(project):
    """119 hops fit exactly, and a farther target must never produce a shortened view."""
    client, store, snapshot, graph = project
    graph['nodes'] = [{'id': f'n{i}', 'label': f'Node {i}'} for i in range(121)]
    graph['edges'] = [{'source': f'n{i}', 'target': f'n{i+1}', 'relation': 'calls'} for i in range(120)]
    snapshot.write_text(json.dumps(graph), encoding='utf-8')
    write_progressive_map(store.data_dir, snapshot, graph)
    base = '/api/projects/example/map-key-'
    params = dict(snapshotId='rev1', dependencyRoot=0, dependencyTarget=119)
    path = client.get(base+'path', params=params).json()
    assert path['distance'] == 119
    view = client.post(base+'view', json=dict(params, title='Exact fit')).json()['view']
    assert view['metadata']['journey']['nodeIds'] == [f'n{i}' for i in range(120)]
    assert len(view['edges']) == 119
    params['dependencyTarget'] = 120
    assert client.get(base+'path', params=params).json()['status'] == 'depth-exhausted'
    assert client.post(base+'view', json=dict(params, title='Over limit')).status_code == 400
    assert len(client.app.state.agent_views.list()['views']) == 1
