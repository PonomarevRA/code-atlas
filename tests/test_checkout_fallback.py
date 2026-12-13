"""The temporary-slot limit must never alias another working copy or create a lease."""
import asyncio
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os

from fastapi.testclient import TestClient
import httpx
import pytest

from atlas import checkout_fallback, store
from atlas.checkout_maps_mcp import register_checkout_tools
from atlas.mcp_transport import CheckoutSlotsFull, LoopbackTransport
from atlas.server import create_app
from test_checkout_maps_api import ToolRegistry
from test_jobs import add_project, fake_build


def test_capacity_chooses_pinned_project_only_for_same_unchanged_checkout(tmp_path, source_project, monkeypatch):
    """Use real HTTP 429 handling, catalog and permanent search while another task owns the only slot."""
    monkeypatch.setattr(store, 'build_graph', fake_build)
    app = create_app(tmp_path / 'state')
    app.state.references.start_initial_indexing = lambda: None
    manager = app.state.checkout_maps
    manager.capacity = 1

    async def ensure():
        """Resolve the same registered checkout via the public MCP proxy."""
        transport = LoopbackTransport(8765)
        registry = ToolRegistry()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
            transport.client = client
            register_checkout_tools(registry, transport.request)
            return await registry.tools['ensure_checkout_map'](checkout=str(source_project), ownerKey='another.task')

    with TestClient(app, base_url='http://127.0.0.1') as client:
        project_id, job = add_project(client, source_project)
        assert job['status'] == 'completed'
        first = manager.ensure(source_project, 'first.task')
        saved = app.state.store.registry.read_bytes()
        reply = asyncio.run(ensure())
        assert reply['state'] == 'permanent' and reply['mapState'] == 'ready'
        public = client.get('/api/projects').json()['projects'][0]
        assert reply['checkedSince'] == public['snapshotStartedAt'] <= public['updatedAt']
        assert reply['freshness'] == 'metadata-only'
        assert reply['readOnly'] and not reply['temporary'] and 'sessionId' not in reply
        assert reply['nextCalls'] == [{'tool': 'search_nodes', 'requires': ['query'], 'arguments': {
            'projectId': project_id, 'snapshotId': job['id'], 'compact': True}}]
        response = client.post(f'/api/projects/{project_id}/search-nodes',
                               json={'query': 'First', 'snapshotId': reply['snapshotId']})
        assert response.status_code == 200 and response.json()['snapshotId'] == job['id']
        source = source_project / 'service.py'
        source.write_text('def different(): return 42')
        assert asyncio.run(ensure())['state'] == 'capacity'
        assert list(manager.entries) == [first['sessionId']]
        assert app.state.store.registry.read_bytes() == saved


def _project(root):
    """Provide one completed permanent registration in the exact canonical naming scheme."""
    path = str(root.resolve())
    return {'path': path, 'id': sha256(path.encode()).hexdigest()[:16], 'status': 'completed',
            'snapshotId': 'c' * 32, 'analysisStatus': 'partial', 'snapshotAvailable': True,
            'updatedAt': datetime.now(timezone.utc).isoformat()}


def _full(root, catalog):
    """Simulate an available reclaim option and check the optional route never reclaims automatically."""
    calls = []

    async def request(method, path, body=None):
        """Declare a full catalog independent of the selected fixture response."""
        calls.append((method, path))
        if path == '/api/checkout-sessions':
            raise CheckoutSlotsFull(8, 1, 0)
        if isinstance(catalog, Exception):
            raise catalog
        return catalog

    registry = ToolRegistry()
    register_checkout_tools(registry, request)
    result = asyncio.run(registry.tools['ensure_checkout_map'](checkout=str(root), ownerKey='reader'))
    assert calls == [('POST', '/api/checkout-sessions'), ('GET', '/api/projects')]
    return result


@pytest.mark.parametrize('bad', [
    {'status': 'failed'}, {'status': 'running'}, {'snapshotAvailable': False}, {'snapshotId': ''},
    {'snapshotStartedAt': None}, {'snapshotStartedAt': '2099-01-01T00:00:00Z'},
    {'updatedAt': None}, {'updatedAt': 'tomorrow'}, {'updatedAt': '2099-01-01T00:00:00Z'},
    {'id': '0' * 16}, {'path': '/different/checkout'}, {'error': 'failed'},
])
def test_bad_identity_or_unavailable_snapshot_keeps_capacity(source_project, bad):
    """No fallback may expose unrelated project IDs or turn a retry into implicit eviction."""
    catalog = {'projects': [{**_project(source_project), **bad}]}
    result = _full(source_project, catalog)
    assert result['state'] == 'capacity' and 'projectId' not in result
    assert result['nextCalls'][0]['tool'] == 'ensure_checkout_map_with_reclaim'


def test_stale_ambiguous_failed_and_budget_exceeded_are_not_routed(tmp_path, source_project, monkeypatch):
    """Only an unambiguous canonical match with a completed filesystem check is usable."""
    row = _project(source_project)
    other = tmp_path / 'other' / source_project.name
    other.mkdir(parents=True)
    for catalog in (None, {}, ValueError('catalog unavailable'), {'projects': [_project(other)]},
                    {'projects': [row, row]}, {'projects': [row], 'activeJob': {'projectId': row['id']}}):
        assert _full(source_project, catalog)['state'] == 'capacity'
    catalog = {'projects': [row]}
    result = _full(source_project, catalog)
    assert result['state'] == 'permanent' and result['analysisStatus'] == 'partial'
    assert result['checkedSince'] == row['updatedAt']
    with monkeypatch.context() as limited:
        limited.setattr(checkout_fallback, 'MAX_FILES', 1)
        assert _full(source_project, catalog)['state'] == 'capacity'
    saved = datetime.now(timezone.utc) - timedelta(days=1)
    # Simulate a source tree edited before publication but after the build began.
    row['snapshotStartedAt'] = saved.isoformat()
    assert _full(source_project, catalog)['state'] == 'capacity'
    row['updatedAt'] = row.pop('snapshotStartedAt')
    assert _full(source_project, catalog)['state'] == 'capacity'


@pytest.mark.skipif(os.name == 'nt', reason='symlink privileges are not guaranteed on Windows')
def test_root_alias_is_resolved_and_nested_links_are_not_followed(tmp_path, source_project):
    """Checkout aliases may match the canonical root but inner links must never be traversed."""
    alias = tmp_path / 'alias'
    alias.symlink_to(source_project, target_is_directory=True)
    assert _full(alias, {'projects': [_project(source_project)]})['state'] == 'permanent'
    (source_project / 'inner').symlink_to(tmp_path, target_is_directory=True)
    assert _full(alias, {'projects': [_project(source_project)]})['state'] == 'capacity'
