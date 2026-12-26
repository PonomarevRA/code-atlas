"""Similarity search stays pinned to its project or private checkout through HTTP and MCP."""
import asyncio
import json
import time

from fastapi.testclient import TestClient
import httpx
import pytest

from atlas import agent_mcp, map_explore, store
from atlas.server import create_app
from test_agent_mcp_scope import tool_data
from test_jobs import add_project, fake_build


@pytest.fixture
def maps(tmp_path, monkeypatch):
    """Publish separate snapshots with identical filenames and scope-specific raw IDs."""
    def sample(root, output, **options):
        """Keep provider input tiny while exercising real publication, indexing and scope guards."""
        graph = fake_build(root, output)
        graph['nodes'] = [{'id': f'{root.name}-{i}', 'label': f'Calculate{i}', 'file': 'service.py',
                           'line': i + 1, 'kind': 'function'} for i in range(12)]
        graph['metadata']['nodeCount'] = len(graph['nodes'])
        return graph

    monkeypatch.setattr(store, 'build_graph', sample)
    app = create_app(tmp_path / 'state')
    app.state.references.start_initial_indexing = lambda: None
    permanent, private = tmp_path / 'public', tmp_path / 'private'
    for root in (permanent, private):
        root.mkdir()
        (root / 'service.py').write_text(''.join(f'def Calculate{i}(): return {i}\n' for i in range(12)))

    with TestClient(app, base_url='http://127.0.0.1') as client:
        project, job = add_project(client, permanent)
        assert job['status'] == 'completed'
        created = client.post('/api/checkout-sessions', json={'checkout': str(private), 'ownerKey': 'similarity'})
        sid = created.json()['sessionId']
        base = f'/api/checkout-sessions/{sid}'
        deadline = time.monotonic() + 10
        while True:
            status = client.get(base).json()['project']
            if status['status'] == 'completed':
                break
            assert status['status'] != 'failed' and time.monotonic() < deadline, status
            time.sleep(.02)
        yield client, [
            ('search_nodes', {'projectId': project}, job['id'], f'/api/projects/{project}/search-nodes', 'public'),
            ('search_checkout_nodes', {'sessionId': sid}, status['snapshotId'], base + '/search', 'private'),
        ]


def test_scopes_and_snapshots(maps, monkeypatch):
    """Reject invalid combinations, stale snapshots and foreign IDs before leaking any candidates."""
    client, scopes = maps
    for tool, _, snapshot, path, _ in scopes:
        request = {'query': 'Calculate', 'snapshotId': snapshot, 'explore': True}
        for changes in ({'snapshotId': None}, {'query': ' '}, {'file': 'service.py'},
                        {'codeProjectId': ' '}, {'explore': False, 'codeProjectId': 'p'}, {'limit': 121}):
            assert client.post(path, json={**request, **changes}).status_code == 422
        if tool == 'search_nodes':
            assert client.post(path, json={**request, 'excludeKinds': ['field']}).status_code == 422
        foreign = next(entry[2] for entry in scopes if entry[2] != snapshot)
        assert client.post(path, json={**request, 'snapshotId': foreign}).status_code == 409
        unsafe = {**request, 'codeProjectId': 'p', 'file': '../service.py'}
        assert client.post(path, json=unsafe).status_code == 400

    def unexpected(*args, **kwargs):
        """Ordinary search must not build similarity catalogs."""
        pytest.fail('Similarity was not requested')

    monkeypatch.setattr(map_explore, 'explore', unexpected)
    for _, _, snapshot, path, name in scopes:
        response = client.post(path, json={'query': 'Calculate0', 'snapshotId': snapshot})
        assert response.json()['nodes'][0]['id'] == f'{name}-0'


def test_registered_mcp_drill_down(maps, monkeypatch):
    """Relay the real MCP tools into the API, preserving approximation and complete scope metadata."""
    client, scopes = maps
    # Exercise the actual HNSW path with a tiny corpus, leaving symbol ranking on a scan.
    monkeypatch.setattr(map_explore, '_MIN_INDEX', 1)
    requests = []

    def relay(request):
        """Record wire defaults as well as dispatching the service's actual validation and reads."""
        body = json.loads(request.content)
        requests.append((request.url.path, body))
        reply = client.post(request.url.path, json=body)
        return httpx.Response(reply.status_code, content=reply.content)

    original = httpx.AsyncClient

    def transport(**options):
        """Replace only the network hop between FastMCP and the local HTTP server."""
        return original(**options, transport=httpx.MockTransport(relay))

    monkeypatch.setattr(httpx, 'AsyncClient', transport)

    async def scenario():
        """Repeat or refine the query with the returned IDs, always within the original revision."""
        mcp = agent_mcp.create_mcp(8877)
        for tool, owner, snapshot, path, scope in scopes:
            plain = tool_data(await mcp.call_tool(tool, {**owner, 'query': 'Calculate0', 'compact': True}))
            assert plain['nodes'][0]['id'] == f'{scope}-0'
            assert 'explore' not in requests[-1][1]
            assert requests[-1][1]['limit'] == 5  # compact search caps both map scopes by default
            args = {**owner, 'snapshotId': snapshot, 'explore': True, 'compact': True, 'query': 'service'}
            projects = tool_data(await mcp.call_tool(tool, args))
            assert projects['level'] == 'projects' and requests[-1][0] == path
            assert requests[-1][1]['limit'] == 10
            args['codeProjectId'] = projects['results'][0]['codeProjectId']
            files = tool_data(await mcp.call_tool(tool, args))
            assert files['level'] == 'files' and files['results'][0]['file'] == 'service.py'
            args.update(file=files['results'][0]['file'], query='Calculate2')
            symbols = tool_data(await mcp.call_tool(tool, args))
            assert symbols['level'] == 'symbols' and symbols['truncated'] and len(symbols['results']) == 10
            assert projects['algorithm'] == files['algorithm'] == 'hnsw'
            assert symbols['algorithm'] == 'scan'
            first = symbols['results'][0]
            assert first['id'] == f'{scope}-2' and first['score'] == 1 and first['line'] == 3
            assert first['groupOffset'] >= 0 and 'groupId' in first
            for result in (projects, files, symbols):
                assert result['snapshotId'] == snapshot and result['sourceKind'] == 'map-similarity'
                assert result['approximate'] and 'scopeTruncated' in result and 'nodes' not in result
                if scope == 'private':
                    assert result['temporary'] and result['checkoutSessionId'] == owner['sessionId']
            refined = tool_data(await mcp.call_tool(tool, {**args, 'compact': False, 'limit': 1}))
            assert refined['results'] == [first]
            with pytest.raises(Exception, match='409'):
                await mcp.call_tool(tool, {**args, 'snapshotId': 'stale'})

    asyncio.run(scenario())
