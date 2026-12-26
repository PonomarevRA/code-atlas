"""Verify provisional Roslyn rows remain separate from published graph identities."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import time

from fastapi.testclient import TestClient
import httpx
import pytest

from atlas import early_declarations as early, store
from atlas.checkout_maps_mcp import register_checkout_tools
from atlas.mcp_response_budget import json_bytes
from atlas.mcp_transport import LoopbackTransport
from atlas.server import create_app
from test_checkout_maps_api import ToolRegistry
from test_jobs import fake_build


def records():
    """Include a duplicate name in a path to verify ordering and Unicode path support."""
    data = {'file': 'Код/Count.cs', 'project': 'Код/Test.csproj', 'framework': 'net8.0',
            'sourceHash': '5' * 64, 'id': 'must-never-appear'}
    yield {**data, 'kind': 'file', 'label': 'Count.cs', 'line': None}
    yield {**data, 'kind': 'class', 'label': 'Parser', 'line': 1, 'qualifiedName': 'Demo.Parser'}
    yield {**data, 'kind': 'method', 'label': '.Count()', 'line': 3,
           'qualifiedName': 'Demo.Parser.Count', 'signature': 'int Count()'}


@pytest.fixture
def building(tmp_path, monkeypatch):
    """Pause only synthetic extraction. Exercise real lifecycle, project and checkout HTTP routes."""
    published, resume = Event(), Event()
    root = tmp_path / 'project'
    root.mkdir()
    (root / 'service.py').write_text('def first(): return 42\n')

    def blocked_build(project, output, **options):
        """Publish the early index before the controlled final graph becomes available."""
        assert early.publish(output, records())
        published.set()
        assert resume.wait(20)
        return fake_build(project, output)

    monkeypatch.setattr(store, 'build_graph', blocked_build)
    app = create_app(tmp_path / 'state')
    app.state.references.start_initial_indexing = lambda: None
    with TestClient(app, base_url='http://127.0.0.1') as client:
        try:
            yield client, root, published, resume
        finally:
            resume.set()


def test_checkout_mcp_provisional_then_published_and_pinned_rebuild(building):
    """An unpinned MCP query finds C# syntax before completion. A pinned one stays on its graph."""
    client, root, published, resume = building
    result = client.post('/api/checkout-sessions', json={'checkout': str(root), 'ownerKey': 'roslyn'})
    sid = result.json()['sessionId']
    base = f'/api/checkout-sessions/{sid}'
    assert published.wait(10)

    def relay(request):
        """Send the actual MCP HTTP request to the production API in this process."""
        assert request.url.path == base + '/search'
        reply = client.request(request.method, request.url.path, content=request.content,
                               headers={'Content-Type': 'application/json'})
        return httpx.Response(reply.status_code, content=reply.content)

    async def search():
        """Exercise compact projection in both the HTTP and registered tool layers."""
        transport = LoopbackTransport(8765)
        registry = ToolRegistry()
        async with httpx.AsyncClient(transport=httpx.MockTransport(relay)) as transport.client:
            register_checkout_tools(registry, transport.request)
            return await registry.tools['search_checkout_nodes'](sid, query='count', compact=True)

    payload = asyncio.run(search())
    assert payload['state'] == 'building' and payload['provisional'] is True
    assert 'snapshotId' not in payload and 'nodes' not in payload
    assert payload['checkoutSessionId'] == sid and payload['temporary']
    assert payload['declarations'][0]['label'] == '.Count()'
    assert payload['matchMode'] == 'exact-name' and len(payload['declarations']) == 1
    assert payload['declarations'][0]['sourceHash'] == '5' * 64
    assert all('id' not in row for row in payload['declarations'])
    assert payload['nextCalls'][0]['tool'] == 'get_checkout_map'
    resume.set()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if client.get(base).json()['project']['status'] == 'completed':
            break
        time.sleep(0.01)
    found = client.post(base + '/search', json={'query': 'First'}).json()
    assert any(row['id'] == 'first' for row in found['nodes'])
    resume.clear()
    published.clear()
    assert client.post(base + '/rebuild', json={}).status_code == 202
    assert published.wait(10)
    second = asyncio.run(search())
    assert second['jobId'] != payload['jobId']
    assert second['previousSnapshotId'] == found['snapshotId']
    pinned = client.post(base + '/search', json={'query': 'First', 'snapshotId': found['snapshotId']})
    assert pinned.json()['nodes'] == found['nodes']
    assert client.post(base + '/search', json={'snapshotId': 'stale'}).status_code == 409


def test_project_search_is_scoped_and_concurrent(building):
    """The normal agent route supports file and qualified-name matches, exclusions and scoped reads."""
    client, root, published, _ = building
    created = client.post('/api/projects', json={'path': str(root)}).json()
    project = created['project']['id']
    endpoint = f'/api/projects/{project}/search-nodes'
    assert published.wait(10)
    with ThreadPoolExecutor(max_workers=8) as pool:
        requests = [pool.submit(client.post, endpoint, json={'query': 'Demo.parser.Count'}) for _ in range(8)]
        pages = [request.result().json() for request in requests]
    assert all(page == pages[0] for page in pages)
    assert pages[0]['declarations'][0]['line'] == 3
    hits = client.post(endpoint, json={'query': 'count.cs', 'limit': 1}).json()
    assert hits['declarations'][0]['kind'] == 'file' and hits['matchMode'] == 'exact-name'
    hits = client.post(endpoint, json={'query': 'КОД/', 'limit': 1}).json()
    assert hits['truncated'] and hits['matchMode'] == 'substring'
    hits = client.post(endpoint, json={'query': 'КОД/', 'excludeKinds': ['METHOD', 'file']}).json()
    assert [row['label'] for row in hits['declarations']] == ['Parser']
    assert client.post('/api/projects/other/search-nodes', json={'query': 'count'}).status_code == 404


def test_budget_cleanup_and_corrupt_index(tmp_path, monkeypatch):
    """A missing or invalid derivative is a miss. Never leak stale results when the job changes."""
    state = store.ProjectStore(tmp_path)
    try:
        project, job = 'a' * 16, 'b' * 32
        state.projects[project] = {'id': project, 'status': 'running'}
        state.active_job = job
        state.jobs[job] = {'id': job, 'projectId': project, 'status': 'running'}
        output = store.snapshot_directory(tmp_path, project, job)
        assert early.search(state, project, 'count', 120) is None
        assert early.publish(output, ({**row, 'signature': 'Я' * 1024} for _ in range(40) for row in records()))
        found = early.search(state, project, 'count', 120)
        assert found['truncated'] and 0 < len(found['declarations']) < 120
        assert json_bytes(found) < 64000
        index = output / early._NAME
        index.write_text('broken')
        assert early.search(state, project, 'count', 120) is None
        early.cleanup(output)
        assert not index.exists()
        assert not early.publish(output, [{'file': '../secret.cs', 'label': 'Secret', 'kind': 'class'}])
        assert not index.exists()
        assert early.publish(output, records())
        original = early._matches

        def finish(*args):
            """Model publication during the unlocked SQLite read."""
            result = original(*args)
            state.active_job = None
            return result

        monkeypatch.setattr(early, '_matches', finish)
        assert early.search(state, project, 'count', 120) is None
    finally:
        state.active_job = None
        state.close()
