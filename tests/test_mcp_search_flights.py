"""Pinned MCP searches share HTTP work only for identical in-flight reads."""
import asyncio

import pytest

from atlas.mcp_transport import LoopbackTransport


def test_search_cancellation_failure_and_retry(monkeypatch):
    """One cancelled caller leaves seven independent results. Failures are never cached."""
    async def scenario():
        """Pause the upstream call so the test cannot pass via a completed response cache."""
        transport = LoopbackTransport(8765)
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def upstream(method, path, body):
            """Fail the second flight, then allow an immediate retry."""
            calls.append((method, path, body))
            entered.set()
            await release.wait()
            if len(calls) == 2:
                raise ValueError('stale')
            return {'nodes': [{'id': 'n'}]}

        monkeypatch.setattr(transport, 'request', upstream)
        body = {'snapshotId': 's', 'query': 'Name'}
        path = '/api/projects/a/search-nodes'
        workers = [asyncio.create_task(transport.search_nodes(path, body)) for _ in range(8)]
        await asyncio.wait_for(entered.wait(), 2)
        workers[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await workers[0]
        release.set()
        pages = await asyncio.gather(*workers[1:])
        assert len(calls) == 1
        pages[0]['nodes'][0].clear()
        assert all(page['nodes'][0]['id'] == 'n' for page in pages[1:])
        errors = await asyncio.gather(transport.search_nodes(path, body),
                                      transport.search_nodes(path, body), return_exceptions=True)
        assert all(isinstance(error, ValueError) and str(error) == 'stale' for error in errors)
        assert len(calls) == 2
        assert await transport.search_nodes(path, body) == pages[1]
        assert len(calls) == 3 and not transport._searches

    asyncio.run(scenario())


def test_independent_scopes_and_unpinned_requests(monkeypatch):
    """Distinct inputs, different sessions and unpinned calls can run concurrently."""
    async def scenario():
        """Require all independent reads to reach the barrier before any replies."""
        a, b = LoopbackTransport(8765), LoopbackTransport(8765)
        path = '/api/projects/a/search-nodes'
        body = {'snapshotId': 's', 'query': 'Name'}
        calls = [a.search_nodes(path, body), b.search_nodes(path, body),
                 a.search_nodes('/api/projects/b/search-nodes', body),
                 a.search_nodes(path, {'query': 'Name'}), a.search_nodes(path, {'query': 'Name'})]
        for field, value in [('query', 'name'), ('limit', 1), ('snapshotId', 'new'),
                             ('excludeKinds', ['file']), ('codeProjectId', 'owner'), ('file', 'a.cs')]:
            calls.append(a.search_nodes(path, {**body, field: value}))
        barrier = asyncio.Barrier(len(calls))

        async def upstream(method, path, body):
            """Simulate overlapping HTTP requests without a real network."""
            await barrier.wait()
            return {}

        monkeypatch.setattr(a, 'request', upstream)
        monkeypatch.setattr(b, 'request', upstream)
        await asyncio.wait_for(asyncio.gather(*calls), 3)

    asyncio.run(scenario())


def test_shutdown_cancels_orphaned_read(monkeypatch):
    """A session closing after its last client leaves releases its pending HTTP task."""
    async def scenario():
        """Close the real transport lifespan around a suspended mock read."""
        transport = LoopbackTransport(8765)
        entered = asyncio.Event()
        stopped = asyncio.Event()

        async def upstream(method, path, body):
            """Model an HTTP request that will outlive the client."""
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        monkeypatch.setattr(transport, 'request', upstream)
        async with transport.lifespan(None):
            task = asyncio.create_task(transport.search_nodes('/api/projects/p/search-nodes',
                                                              {'snapshotId': 's', 'query': 'Name'}))
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not stopped.is_set()
        assert stopped.is_set() and not transport._searches

    asyncio.run(scenario())


def test_checkout_tool_shares_only_identical_pinned_reads(monkeypatch):
    """Eight identical reads share an HTTP lease, while sessions and live previews stay separate."""
    from atlas.checkout_maps_mcp import register_checkout_tools
    from test_checkout_maps_api import ToolRegistry

    async def scenario():
        """Exercise the actual MCP binding and keep the first batch in flight."""
        transport = LoopbackTransport(8765)
        registry = ToolRegistry()
        requests = []
        release = asyncio.Event()
        entered = asyncio.Event()

        async def upstream(method, path, body):
            """Model one independent API response per HTTP call."""
            requests.append((method, path, body.get('snapshotId')))
            entered.set()
            await release.wait()
            return {'temporary': True, 'checkoutSessionId': path.split('/')[-2],
                    'snapshotId': 's', 'nodes': [{'id': 'n'}]}

        monkeypatch.setattr(transport, 'request', upstream)
        register_checkout_tools(registry, transport.request, search=transport.search_nodes)
        search = registry.tools['search_checkout_nodes']
        tasks = [asyncio.create_task(search('a' * 32, 'name', snapshotId='s')) for _ in range(8)]
        tasks.append(asyncio.create_task(search('b' * 32, 'name', snapshotId='s')))
        tasks.extend(asyncio.create_task(search('a' * 32, 'name')) for _ in range(2))
        await asyncio.wait_for(entered.wait(), 2)
        release.set()
        pages = await asyncio.gather(*tasks)
        assert len(requests) == 4
        assert sum(pin is None for _, _, pin in requests) == 2
        assert pages[8]['nextCalls'][0]['arguments']['sessionId'] == 'b' * 32
        pages[0]['nodes'].clear()
        assert all(page['nodes'] for page in pages[1:])

    asyncio.run(scenario())
