"""MCP stream contract, project isolation, cursor forwarding and a real stdio replay."""
import asyncio
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError

from atlas import agent_mcp
from atlas.agent_setup import TOOLS
from test_agent_mcp import atlas_server, unpack
from test_agent_mcp_scope import tool_data

SID = 'a' * 32
STREAM = 'b' * 32


def test_stream_mcp_frames(monkeypatch):
    """Use one short HTTP request per SDK call, even on a retry of the same cursor."""
    calls = []

    async def request(self, method, path, body, timeout):
        """Return synthetic frames to verify arguments sent by the registered proxy."""
        calls.append((method, path, body, timeout))
        scope = dict(projectId='one') if '/projects/' in path else dict(checkoutSessionId=SID, temporary=True)
        stage = {'start': 'waiting', 'next': 'preview', 'cancel': 'cancelled'}[body['action']]
        return dict(**scope, snapshotId='first', streamId=STREAM, cursor=int(stage == 'preview'),
                    stage=stage, done=stage == 'cancelled')

    monkeypatch.setattr(agent_mcp.LoopbackTransport, 'request', request)

    async def exercise():
        """Advance the same scoped cursor and explicitly stop before the final ranking."""
        bound = agent_mcp.create_mcp(project_id='one')
        unbound = agent_mcp.create_mcp()
        start = dict(snapshotId='first', action='start', query='Handle')
        waiting = tool_data(await bound.call_tool('search_stream', start))
        assert not waiting['done'] and waiting['cursor'] == 0
        args = dict(snapshotId='first', streamId=waiting['streamId'])
        next_args = dict(args, action='next', cursor=waiting['cursor'], waitMs=0)
        first = tool_data(await bound.call_tool('search_stream', next_args))
        assert first['stage'] == 'preview'
        assert first == tool_data(await bound.call_tool('search_stream', next_args))
        assert tool_data(await bound.call_tool('search_stream', dict(args, action='cancel')))['done']
        result = await unbound.call_tool('search_stream', dict(start, sessionId=SID, kind='task', limit=3))
        assert tool_data(result)['checkoutSessionId'] == SID

    asyncio.run(exercise())
    common = dict(snapshotId='first', streamId=STREAM)
    read = dict(common, action='next', cursor=0, waitMs=0)
    assert [body for _, _, body, _ in calls] == [
        dict(action='start', snapshotId='first', query='Handle', kind='nodes', limit=5, waitMs=1200),
        read, read, dict(common, action='cancel'),
        dict(action='start', snapshotId='first', query='Handle', kind='task', limit=3, waitMs=1200)]
    expected_paths = ['/api/projects/one/search-stream'] * 4 + [f'/api/checkout-sessions/{SID}/search-stream']
    assert [path for _, path, _, _ in calls] == expected_paths
    assert all(method == 'POST' and timeout == 10 for method, _, _, timeout in calls)


def test_stream_mcp_rejects_mixed_scope_and_fields(monkeypatch):
    """No invalid action, wrong scope or malformed token may reach the local service."""
    async def deny(*args, **kwargs):
        """Fail outside MCP exception translation if invalid parameters reached HTTP."""
        pytest.fail('Unexpected HTTP request')

    monkeypatch.setattr(agent_mcp.LoopbackTransport, 'request', deny)

    async def exercise():
        """Drive invalid requests through the published FastMCP schema and validation."""
        bound = agent_mcp.create_mcp(project_id='one')
        unbound = agent_mcp.create_mcp()
        data = agent_mcp.create_mcp(data_map_id='data')
        start = dict(action='start', snapshotId='first', query='Handle')
        advance = dict(action='next', snapshotId='first', streamId=STREAM, cursor=0)
        cancel = dict(action='cancel', snapshotId='first', streamId=STREAM)
        for host, args in [
            (bound, dict(start, projectId='other')), (bound, dict(cancel, sessionId=SID)),
            (unbound, dict(advance, projectId='one', sessionId=SID)), (unbound, start),
            (data, dict(start, projectId='one')), (bound, dict(start, query=' ')),
            (bound, dict(start, streamId=STREAM)), (bound, dict(start, limit=True)),
            (bound, dict(advance, cursor=-1)), (bound, dict(advance, waitMs=5001)),
            (bound, dict(advance, query='other')), (bound, dict(advance, streamId='../bad')),
            (bound, dict(cancel, cursor=1)), (bound, dict(cancel, waitMs=4)),
            (bound, dict(cancel, action='next')),
        ]:
            with pytest.raises(ToolError):
                await host.call_tool('search_stream', args)

    asyncio.run(exercise())


def test_stream_mcp_rejects_wrong_response(monkeypatch):
    """A cross-snapshot response must not expose any of its content to a bound MCP client."""
    async def request(*args, **kwargs):
        """Return a frame from another revision despite matching project and stream."""
        return dict(projectId='one', streamId=STREAM, snapshotId='second', nodes=['foreign-content'])

    monkeypatch.setattr(agent_mcp.LoopbackTransport, 'request', request)
    server = agent_mcp.create_mcp(project_id='one')
    with pytest.raises(ToolError, match='snapshot') as error:
        asyncio.run(server.call_tool('search_stream', dict(snapshotId='first', action='start', query='Handle')))
    assert 'foreign-content' not in str(error.value)


def test_stream_mcp_real_stdio(atlas_server):
    """A real agent receives the same final node page as ordinary compact search."""
    port, _ = atlas_server

    async def exercise():
        """Use a fresh stdio process to cover discovery, HTTP routing and cursor progression."""
        params = StdioServerParameters(command=sys.executable, args=['-m', 'atlas.agent_mcp', '--port', str(port)])
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                assert 'search_stream' in TOOLS
                names = {tool.name for tool in (await session.list_tools()).tools}
                assert 'search_stream' in names
                scope = dict(snapshotId='first', projectId='legacy-fixture')
                start = dict(scope, action='start', query='Handle', waitMs=0)
                frame = unpack(await session.call_tool('search_stream', start))
                for _ in range(8):
                    if frame['done']:
                        break
                    assert frame['stage'] in ('preview', 'waiting')
                    args = dict(scope, action='next', streamId=frame['streamId'], cursor=frame['cursor'])
                    frame = unpack(await session.call_tool('search_stream', args))
                assert frame['stage'] == 'final' and frame['done']
                classic_args = dict(scope, query='Handle', compact=True, limit=5)
                classic = unpack(await session.call_tool('search_nodes', classic_args))
                assert frame['result']['nodes'] == classic['nodes']

                # The task may end at the first useful declaration without expanding neighbors.
                task = dict(scope, action='start', query='Handle', kind='task', waitMs=5000)
                preview = unpack(await session.call_tool('search_stream', task))
                assert preview['stage'] == 'preview' and preview['provisional'] and not preview['done']
                assert 'b' in {row['id'] for row in preview['nodes']}
                cancel = dict(scope, action='cancel', streamId=preview['streamId'])
                stopped = unpack(await session.call_tool('search_stream', cancel))
                assert stopped['done'] and stopped['stage'] == 'cancelled'

    asyncio.run(exercise())
