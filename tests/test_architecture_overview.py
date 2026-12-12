"""Global UI and MCP architecture pages share source-bound facts and early phases."""
import asyncio
import json
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from atlas.architecture_overview import ArchitectureOverviewInput, build_overview, overview_page
from atlas.graph_analysis_api import register_graph_analysis_routes
from atlas.store import StoreError
from test_architecture_enrichment import repository


def test_quick_and_full_overview_keep_identity_and_revision(repository):
    """An early config view does not invoke code analysis; full adds all four code resource types."""
    quick = build_overview([repository], 'snap', [], 'repo', 'configuration')
    full = build_overview([repository], 'snap', [], 'repo', 'full')
    assert quick['discovery']['codePending'] and not full['discovery']['codePending']
    assert {node['id'] for node in quick['nodes']} <= {node['id'] for node in full['nodes']}
    assert {'topic', 'queue', 'table', 'endpoint'} <= {node.get('resourceKind') for node in full['nodes']}
    first = overview_page(full, ArchitectureOverviewInput(snapshotId='snap', limit=1))
    second = overview_page(full, ArchitectureOverviewInput(snapshotId='snap', limit=1, offset=first['nextOffset'], expectedRevision=first['revision']))
    assert first['revision'] == second['revision'] and first['items'] != second['items']
    assert len(json.dumps(first, ensure_ascii=False).encode()) <= 62000
    with pytest.raises(StoreError) as error:
        overview_page(quick, ArchitectureOverviewInput(snapshotId='snap', expectedRevision=first['revision']))
    assert error.value.status == 409


def test_global_api_exposes_dependencies_and_file_failures(repository):
    """Real HTTP page search, provenance, bad-file isolation and stale snapshots share one contract."""
    class Store:
        def federation_snapshots(self, project_id, snapshot_id, related_ids):
            """Return only the fixture's pinned primary snapshot."""
            if project_id != 'repo' or snapshot_id != 'snap':
                raise StoreError('stale', 409)
            return [repository]
        def assert_snapshots(self, snapshots):
            """Verify the final pinned identity of this test store."""
            assert snapshots == {'repo': 'snap'}
    app = FastAPI()
    register_graph_analysis_routes(app, Store())
    @app.exception_handler(StoreError)
    def errors(_, error):
        """Translate expected source/revision contract failures."""
        return JSONResponse({'error': str(error)}, status_code=error.status)
    (repository['path'] / 'values-bad.yaml').write_text('broken: [')
    with TestClient(app) as client:
        route = '/api/projects/repo/architecture-overview'
        response = client.post(route, json={'snapshotId': 'snap', 'collection': 'edges', 'query': 'assets'})
        assert response.status_code == 200, response.text
        page = response.json()
        assert page['items'] and any(edge['evidence'] for edge in page['items'])
        issues = client.post(route, json={'snapshotId': 'snap', 'collection': 'issues'}).json()
        assert issues['items'][0]['file'] == 'values-bad.yaml'
        assert client.post(route, json={'snapshotId': 'stale'}).status_code == 409
        assert client.post(route, json={'snapshotId': 'snap', 'limit': 21}).status_code == 422


def test_mcp_architecture_proxies_respect_bound_scope():
    """Public and checkout MCP adapters only forward validated context to the common API."""
    from atlas.architecture_mcp import register_architecture_tools
    from atlas.checkout_maps_mcp import register_checkout_tools
    class MCP:
        def __init__(self):
            self.tools = {}
        def tool(self, **kwargs):
            """Capture normal MCP factory registrations without altering tool behavior."""
            def add(function):
                self.tools[function.__name__] = function
                return function
            return add
    calls = []
    async def request(method, path, body=None):
        """Record exact forwarding rather than replacing graph logic."""
        calls.append((method, path, body))
        return {'items': []}
    def selected(project):
        """Reject a project outside the explicit public MCP binding."""
        if project not in (None, 'repo'):
            raise ValueError('bound')
        return 'repo'
    public = MCP()
    register_architecture_tools(public, request, selected)
    asyncio.run(public.tools['read_system_architecture']('snap', discovery='full', collection='edges',
                                                               codeOffset=1200, expectedCodeRevision='a'*64))
    assert calls[-1][2]['codeOffset'] == 1200
    assert calls[-1][2]['expectedCodeRevision'] == 'a'*64
    assert calls[-1][1] == '/api/projects/repo/architecture-overview'
    with pytest.raises(ValueError):
        asyncio.run(public.tools['read_system_architecture']('snap', projectId='other'))
    private = MCP()
    register_checkout_tools(private, request)
    asyncio.run(private.tools['read_checkout_architecture']('a' * 32, 'snap', query='kafka', discovery='full',
                                                                codeOffset=1200, expectedCodeRevision='b'*64))
    assert calls[-1][2]['codeOffset'] == 1200
    assert calls[-1][2]['expectedCodeRevision'] == 'b'*64
    assert calls[-1][1] == '/api/checkout-sessions/' + 'a' * 32 + '/architecture'
    assert calls[-1][2]['query'] == 'kafka'


def test_cold_overview_coalesces_and_invalidates_manifest(repository):
    """Eight misses perform one build; manifest/config edits invalidate a retained quick model."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Lock
    from atlas.architecture_enrichment import enrich_architecture
    calls, lock, barrier = [], Lock(), Barrier(8)
    def counted(*args, **kwargs):
        """Count actual cold enrichment invocations without replacing their implementation."""
        with lock:
            calls.append(1)
        return enrich_architecture(*args, **kwargs)
    def read(_):
        """Start requests together so both cache reuse and singleflight are exercised."""
        barrier.wait()
        return build_overview([repository], 'snap', [], 'repo', 'configuration', enricher=counted)
    with ThreadPoolExecutor(max_workers=8) as pool:
        models = list(pool.map(read, range(8)))
    assert len(calls) == 1 and all(model is models[0] for model in models)
    (repository['path'] / 'App.csproj').write_text('<Project><ItemGroup><PackageReference Include="New.Package"/></ItemGroup></Project>')
    newer = build_overview([repository], 'snap', [], 'repo', 'configuration', enricher=counted)
    assert len(calls) == 2 and newer is not models[0]
    assert any(node.get('label') == 'New.Package' for node in newer['nodes'])


def test_same_snapshot_topology_publication_invalidates_model(tmp_path):
    """Semantic calls can change while snapshot/source files stay fixed; the overview must refresh."""
    for name in ['A', 'B']:
        (tmp_path / name).mkdir()
        (tmp_path / name / (name + '.csproj')).write_text('<Project/>')
        (tmp_path / name / 'Code.cs').write_text('class C { void Run(){} }')
    graph = {'nodes': [{'id': 'pa', 'file': 'A/A.csproj'}, {'id': 'pb', 'file': 'B/B.csproj'},
                        {'id': 'a', 'file': 'A/Code.cs', 'kind': 'method', 'label': 'Run'},
                        {'id': 'b', 'file': 'B/Code.cs', 'kind': 'method', 'label': 'Run'}],
             'edges': [], 'metadata': {'snapshotId': 's'}}
    repository = {'id': 'repo', 'name': 'test', 'snapshotId': 's', 'path': tmp_path, 'graph': graph}
    old = build_overview([repository], 's', [], 'repo')
    graph['edges'].append({'source': 'a', 'target': 'b', 'relation': 'calls'})
    new = build_overview([repository], 's', [], 'repo')
    assert new is not old
    assert any(edge['relation'] == 'code-dependency' for edge in new['edges'])
    graph['metadata']['architectureSourceRevision'] = 'semantic-1'
    stamped = build_overview([repository], 's', [], 'repo')
    graph['edges'].clear()
    graph['metadata']['architectureSourceRevision'] = 'semantic-2'
    restamped = build_overview([repository], 's', [], 'repo')
    assert stamped is not restamped
    assert not any(edge['relation'] == 'code-dependency' for edge in restamped['edges'])


def test_private_checkout_architecture_uses_real_store_and_scoped_route(tmp_path):
    """The actual private HTTP route uses the common compact reader and refuses related maps."""
    from contextlib import contextmanager
    from types import SimpleNamespace
    from atlas.checkout_maps_api import register_checkout_routes
    from atlas.store import write_json
    from test_grouping_cache import legacy_store
    state, project_id, snapshot, _ = legacy_store(tmp_path)
    (tmp_path / 'app.py').write_text('import requests\ndef first():\n requests.get("https://api.example/private?token=PRIVATE_TOKEN")\n')
    write_json(snapshot, {'nodes': [{'id': 'first', 'file': 'app.py', 'label': 'first', 'kind': 'function', 'line': 2}],
                          'edges': [], 'metadata': {}})
    class Sessions:
        @contextmanager
        def access(self, session_id):
            """Pin only the declared real temporary fixture store for this request."""
            assert session_id == 'a' * 32
            yield SimpleNamespace(store=state, project_id=project_id)
    app = FastAPI()
    register_checkout_routes(app, Sessions())
    @app.exception_handler(StoreError)
    def errors(_, error):
        """Expose expected typed scope errors instead of raising them through the test transport."""
        return JSONResponse({'error': str(error)}, status_code=error.status)
    try:
        with TestClient(app) as client:
            route = '/api/checkout-sessions/' + 'a' * 32 + '/architecture'
            response = client.post(route, json={'snapshotId': 'first', 'query': 'http'})
            assert response.status_code == 200, response.text
            result = response.json()
            assert result['temporary'] and result['checkoutSessionId'] == 'a' * 32
            assert any(node.get('host') == 'api.example' for node in result['items'])
            assert 'PRIVATE_TOKEN' not in response.text
            assert client.post(route, json={'snapshotId': 'first', 'relatedProjectIds': ['other']}).status_code == 422
    finally:
        state.close()
