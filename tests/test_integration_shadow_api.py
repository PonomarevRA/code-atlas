"""Shadow pages retain revision/private scope and never hydrate nodes or re-run a model."""

import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from mcp.server.fastmcp import FastMCP
import pytest

from atlas.integration_shadow_api import register_integration_shadow_routes
from atlas.integration_shadow_mcp import register_integration_shadow_tools
from atlas.integration_shadow_reader import read_shadow_page
from atlas.snapshot_objects import write_snapshot
from atlas.store import StoreError


class Published:
    """Managed canonical snapshot fixture; any full-graph read would fail explicitly."""
    def __init__(self, path):
        """Bind one project/snapshot and expose the store's registry-lock contract."""
        self.lock, self.path = threading.RLock(), path

    def _snapshot_path(self, project_id, field):
        """Only the selected registry is accessible, independent of caller path strings."""
        if project_id != 'public':
            raise StoreError('Unknown project', 404)
        return self.path

    def integration_candidates(self, project_id, snapshot_id, offset=0, limit=20):
        """Use the production header-only reader, not a copied implementation."""
        return read_shadow_page(self, project_id, snapshot_id, offset, limit)


@pytest.fixture
def published(tmp_path):
    """Include a malformed node chunk sentinel; shadow reads need only verified header data."""
    path = tmp_path / 'project' / 'one' / 'atlas-graph.json'
    path.parent.mkdir(parents=True)
    candidates = [{'id': f'candidate-{index}', 'file': 'file.py', 'sourceHash': 'a' * 64,
                   'predictions': [{'label': 'cache', 'score': .8, 'calibratedProbability': None}]} for index in range(25)]
    write_snapshot(path, {'metadata': {'integrationShadow': {'status': 'complete', 'mode': 'shadow',
                    'candidates': candidates}}, 'nodes': [], 'edges': []})
    return Published(path)


def test_header_page_is_pinned_detached_and_has_no_runtime_claim(published):
    """Pagination keeps hypotheses, hashes and null probability; callers cannot mutate cache."""
    first = read_shadow_page(published, 'public', 'one')
    assert first['total'] == 25 and first['nextOffset'] == 20
    assert first['runtimeSelectionKnown'] is False
    assert first['freshness'] == 'captured-not-rechecked'
    first['candidates'][0]['predictions'][0]['label'] = 'mutated'
    assert read_shadow_page(published, 'public', 'one')['candidates'][0]['predictions'][0]['label'] == 'cache'
    assert len(read_shadow_page(published, 'public', 'one', 20)['candidates']) == 5
    with pytest.raises(StoreError) as error:
        read_shadow_page(published, 'public', 'stale')
    assert error.value.status == 409


def test_eight_cold_reads_share_one_header(published, monkeypatch):
    """A separate singleflight lock prevents duplicate allocations outside the registry lock."""
    import atlas.integration_shadow_reader as reader
    original, reads = reader._header, []

    def counted(path):
        """Force overlapping cold requests without changing production metadata."""
        reads.append(path)
        time.sleep(.01)
        return original(path)

    monkeypatch.setattr(reader, '_header', counted)
    with ThreadPoolExecutor(max_workers=8) as pool:
        pages = list(pool.map(lambda _: read_shadow_page(published, 'public', 'one'), range(8)))
    assert len(reads) == 1 and all(page['total'] == 25 for page in pages)


def test_legacy_graph_does_not_hydrate_nodes(published, monkeypatch):
    """An old monolith needs rebuild rather than allocating its nodes for a shadow read."""
    import atlas.integration_shadow_reader as reader
    published.path.write_text('{"metadata":{},"nodes":[{}],"edges":[]}')

    def forbidden(*args, **kwargs):
        """Any JSON parse of a legacy graph would violate the metadata-only contract."""
        raise AssertionError('Legacy graph hydrated')

    monkeypatch.setattr(reader.json, 'loads', forbidden)
    with pytest.raises(StoreError) as error:
        read_shadow_page(published, 'public', 'one')
    assert error.value.status == 409


def test_private_route_keeps_owned_store_and_validates_budget(published):
    """Foreign sessions/revisions and paths are rejected before reaching permanent data."""
    class Sessions:
        """One private lease fixture uses its explicitly owned store."""
        @contextmanager
        def access(self, session_id):
            """Reject every session except this fixture's current owner."""
            if session_id != 'a' * 32:
                raise StoreError('Unknown session', 404)
            yield SimpleNamespace(store=published, project_id='public')

    app = FastAPI()
    register_integration_shadow_routes(app, published, Sessions())

    @app.exception_handler(StoreError)
    async def error(request, exception):
        """Mirror the host's established StoreError boundary."""
        return JSONResponse({'error': str(exception)}, status_code=exception.status)

    with TestClient(app) as client:
        base = '/api/checkout-sessions/' + 'a' * 32 + '/integration-candidates'
        result = client.post(base, json={'snapshotId': 'one'})
        assert result.status_code == 200 and result.json()['temporary'] is True
        assert client.post(base, json={'snapshotId': 'one', 'limit': True}).status_code == 422
        assert client.post(base, json={'snapshotId': 'one', 'modelPath': '/other'}).status_code == 422
        assert client.post(base, json={'snapshotId': 'old'}).status_code == 409
        assert client.post('/api/projects/foreign/integration-candidates', json={'snapshotId': 'one'}).status_code == 404


def test_mcp_keeps_private_scope_and_bound_project():
    """Real MCP tool validation forwards explicit IDs and bounded pagination only."""
    async def scenario():
        """Exercise registered tool schemas with no filesystem/model selection input."""
        calls = []

        async def request(method, path, body):
            """Capture the exact loopback operation without executing inference."""
            calls.append((method, path, body))
            return {'status': 'not-captured'}

        def selected(project):
            """Enforce a bound client before sending an HTTP request."""
            if project not in (None, 'public'):
                raise ValueError('Foreign project')
            return 'public'

        server = FastMCP('shadow-test')
        register_integration_shadow_tools(server, request, selected)
        result = await server.call_tool('read_checkout_integration_candidates',
                    {'sessionId': 'a' * 32, 'snapshotId': 'one', 'limit': 2})
        assert calls[0][1].startswith('/api/checkout-sessions/')
        await server.call_tool('read_integration_candidates', {'snapshotId': 'one'})
        assert calls[1][1] == '/api/projects/public/integration-candidates'

    asyncio.run(scenario())
