"""Public MCP selectors and real stdio continuation for the graph stream operations."""
import asyncio
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError

from atlas import agent_mcp, store
from atlas.search_stream import SearchStreams
from atlas.search_stream_api import register_stream_routes
from test_agent_mcp import unpack
from test_agent_mcp_scope import tool_data
from test_grouping_cache import legacy_store
from test_position_context import fixture
from test_position_context_api import position_api
from test_position_context_sdk import position_http

SESSION = 'a' * 32
STREAM = 'b' * 32


def test_graph_stream_forwarding(monkeypatch):
    """Send only the chosen traversal settings, preserving the original session and wait."""
    calls = []

    async def request(self, method, path, body, timeout):
        """Echo the pinned identity without needing a live HTTP server."""
        calls.append((path, body))
        return dict(checkoutSessionId=SESSION, temporary=True, snapshotId='first',
                    streamId=STREAM, cursor=0, stage='waiting', done=False)

    monkeypatch.setattr(agent_mcp.LoopbackTransport, 'request', request)
    server = agent_mcp.create_mcp()
    common = dict(action='start', snapshotId='first', waitMs=0)
    operations = [
        dict(kind='position', file='code.py', line=5, depth=3, view='full', direction='outgoing',
             expectedSourceHash='a' * 64, maxNodes=50, maxEdges=60),
        dict(kind='impact', file='code.py', line=8),
        dict(kind='execution', nodeId='method:2', maxDepth=4, maxNodes=25),
    ]
    for options in operations:
        result = asyncio.run(server.call_tool('search_stream', dict(common, sessionId=SESSION, **options)))
        assert tool_data(result)['stage'] == 'waiting'
    route = f'/api/checkout-sessions/{SESSION}/search-stream'
    assert calls == [(route, common | options) for options in operations]


def test_graph_stream_rejects_mixed_operations(monkeypatch):
    """No incompatible selectors, out-of-budget traversals or mutated continuations reach HTTP."""
    async def deny(*args, **kwargs):
        """Fail if the MCP boundary admits an invalid action."""
        pytest.fail('Unexpected HTTP request')

    monkeypatch.setattr(agent_mcp.LoopbackTransport, 'request', deny)
    server = agent_mcp.create_mcp(project_id='one')
    position = dict(kind='position', file='code.py', line=5)
    execution = dict(kind='execution', nodeId='foo')
    bad = [dict(kind='position', line=2), dict(kind='impact', file='code.py'),
           dict(position, line=True), dict(position, depth=9), dict(position, nodeId='x'),
           dict(position, maxEdges=241), dict(position, kind='impact', view='full'),
           dict(position, kind='impact', direction='both'), dict(position, expectedSourceHash='bad'),
           dict(execution, depth=1), dict(execution, maxDepth=31), dict(execution, query='x'),
           dict(execution, maxNodes=121), dict(execution, limit=1), dict(kind='execution'),
           dict(kind='task', query='test', line=3), dict(query='test', maxNodes=1),
           dict(action='next', streamId=STREAM, cursor=0, file='code.py'),
           dict(action='cancel', streamId=STREAM, maxNodes=2)]
    for options in bad:
        args = dict(action='start', snapshotId='first') | options
        with pytest.raises(ToolError):
            asyncio.run(server.call_tool('search_stream', args))


@pytest.fixture
def graph_routes(position_api, tmp_path):
    """Register real stream routes on the existing position fixture with a published store."""
    client, _, manager, _, _ = position_api
    state, project, path, _ = legacy_store(tmp_path)
    streams = SearchStreams(state, manager)
    try:
        text = 'def top():\n    mid()\n\ndef mid():\n    bottom()\n\ndef bottom():\n    pass\n'
        graph, digest = fixture(tmp_path, text, [('top', 'top', 1), ('mid', 'mid', 4), ('bottom', 'bottom', 7)],
                                edges=[('top', 'mid', 'calls', 2), ('mid', 'bottom', 'calls', 5)])
        graph['metadata']['snapshotId'] = graph['snapshotId'] = 'first'
        store.write_json(path, graph)
        register_stream_routes(client.app, streams)
        yield dict(projectId=project, snapshotId='first'), digest
    finally:
        streams.close()
        state.close()


async def _traverse(session, scope, **options):
    """Consume one actual graph preview and its terminal result using the pinned cursor."""
    args = dict(scope, action='start', waitMs=3000, **options)
    seen = []
    for _ in range(6):
        frame = unpack(await session.call_tool('search_stream', args))
        assert frame['snapshotId'] == scope['snapshotId']
        if frame['stage'] != 'waiting':
            assert frame['stage'] in ('preview', 'final'), frame
            assert frame['kind'] == options['kind']
            seen.append(frame['result'])
        if frame['done']:
            break
        args = dict(scope, action='next', waitMs=3000, streamId=frame['streamId'], cursor=frame['cursor'])
    assert frame['stage'] == 'final' and len(seen) == 2
    return seen


def test_graph_stream_real_stdio(graph_routes, position_http):
    """Traverse an incoming and an outgoing two-hop chain through stdio, HTTP and the store."""
    scope, digest = graph_routes
    port, _, _ = position_http

    async def exercise():
        """Use a fresh client to exercise the MCP schema and compare both depths."""
        params = StdioServerParameters(command=sys.executable, args=['-m', 'atlas.agent_mcp', '--port', str(port)])
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                before, after = await _traverse(session, scope, kind='position', file='code.py',
                                                expectedSourceHash=digest, line=2, direction='outgoing')
                assert before['anchorId'] == after['anchorId'] == 'top'
                assert len(before['edges']) == 1 and len(after['edges']) == 2
                before, after = await _traverse(session, scope, kind='impact', file='code.py', line=7)
                assert before['impact']['directCallerCount'] == 1
                assert after['impact']['transitiveCallerCount'] == 1
                before, after = await _traverse(session, scope, kind='execution', nodeId='top', maxDepth=2)
                assert before['rootNodeId'] == after['rootNodeId'] == 'top'
                assert [step['nodeId'] for step in after['steps']] == ['top', 'mid', 'bottom']

    asyncio.run(exercise())
