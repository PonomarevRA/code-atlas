"""Real stdio MCP and loopback HTTP parity for source-position dependencies."""

import asyncio
from hashlib import sha256
import os
import socket
import sys
from threading import Thread
import time

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest
import uvicorn

from test_agent_mcp import unpack
from test_position_context_api import position_api


@pytest.fixture
def position_http(position_api):
    """Expose the focused host fixture on an owned ephemeral socket; always drain its thread."""
    client, published, manager, _, sid = position_api
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(client.app, log_level='error', lifespan='off'))
        thread = Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 8
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(.01)
            assert server.started, 'Owned fixture server did not become ready'
            yield port, sid, published
        finally:
            server.should_exit = True
            thread.join(timeout=8)
            assert not thread.is_alive(), 'Owned fixture HTTP thread failed to stop'


def test_position_tools_real_sdk_and_http(position_http):
    """Discover96 source tools and verify both new scopes through actual MCP transport."""
    port, sid, published = position_http

    async def scenario():
        """Keep HTTP references and stdio requests on the same immutable fixture snapshot."""
        parameters = StdioServerParameters(command=sys.executable,
            args=['-m', 'atlas.agent_mcp', '--port', str(port)],
            env={**os.environ, 'HTTP_PROXY': 'http://127.0.0.1:1', 'ALL_PROXY': 'http://127.0.0.1:1', 'NO_PROXY': ''})
        async with stdio_client(parameters) as (reader, writer):
            async with ClientSession(reader, writer) as sdk:
                await sdk.initialize()
                tools = {tool.name: tool for tool in (await sdk.list_tools()).tools}
                from atlas.agent_setup import TOOLS
                assert set(tools) == set(TOOLS)
                for name in ['get_position_dependencies', 'get_checkout_position_dependencies']:
                    assert tools[name].annotations.readOnlyHint is True
                    assert tools[name].inputSchema['properties']['depth']['default'] == 2
                    assert tools[name].inputSchema['properties']['view']['default'] == 'full'
                body = {'snapshotId': 'one', 'file': 'sample.py', 'line': 5}
                async with httpx.AsyncClient(trust_env=False, timeout=10) as http:
                    for tool, identity, path in [
                        ('get_position_dependencies', {'projectId': 'permanent'}, '/api/projects/permanent'),
                        ('get_checkout_position_dependencies', {'sessionId': sid}, '/api/checkout-sessions/'+sid),
                    ]:
                        direct = await http.post(f'http://127.0.0.1:{port}'+path+'/position-dependencies', json=body)
                        assert direct.status_code == 200, direct.text
                        returned = unpack(await sdk.call_tool(tool, {**body, **identity}))
                        assert returned['anchorId'] == direct.json()['anchorId'] == 'middle'
                        for key in ['snapshotId', 'status', 'nodes', 'edges', 'incoming', 'outgoing']:
                            assert returned[key] == direct.json()[key]
                        compact = unpack(await sdk.call_tool(tool, {**body, **identity, 'view': 'compact'}))
                        assert compact['view'] == 'compact'
                        assert [e['edgeHash'] for e in compact['edges']] == [e['edgeHash'] for e in returned['edges']]
                        # Follow the actual feedback handoff without guessing a scope or copying a node ID.
                        feedback_tool = 'prepare_checkout_test_feedback' if 'sessionId' in identity else 'prepare_test_feedback'
                        assert tools[feedback_tool].annotations.readOnlyHint is True
                        failure = {'snapshotId': 'one', 'reportId': 'pytest', 'contextLines': 0,
                                   'junitXml': '<testsuite><testcase name="fail"><failure>'
                                               'sample.py:5: ValueError</failure></testcase></testsuite>'}
                        feedback = unpack(await sdk.call_tool(feedback_tool, {**identity, **failure}))
                        route = feedback['items'][0]['navigation']
                        assert route['source']['lines'][0]['text'].strip() == 'return bottom(value)'
                        call = route['nextCall']
                        assert call['tool'] == tool
                        followed = unpack(await sdk.call_tool(call['tool'], call['arguments']))
                        assert followed['anchorId'] == 'middle'
                        assert followed['edges'] == compact['edges']
                    for invalid in [{'depth': 9}, {'line': True}, {'snapshotId': 'old'},
                                    {'expectedSourceHash': '0' * 64}]:
                        failure = await sdk.call_tool('get_checkout_position_dependencies',
                            {**body, 'sessionId': sid, **invalid})
                        assert failure.isError

        # A fresh bound client must refuse foreign/private scope before host reads.
        bound_parameters = StdioServerParameters(command=sys.executable,
            args=['-m', 'atlas.agent_mcp', '--port', str(port), '--project-id', 'permanent'],
            env=parameters.env)
        before = published.reads
        async with stdio_client(bound_parameters) as (reader, writer):
            async with ClientSession(reader, writer) as sdk:
                await sdk.initialize()
                assert (await sdk.call_tool('prepare_checkout_test_feedback',
                        {'sessionId': sid, 'reportId': 'r', 'snapshotId': 'one', 'junitXml': '<testsuite/>'})).isError
                for tool, identity in [
                    ('get_position_dependencies', {'projectId': 'other'}),
                    ('get_checkout_position_dependencies', {'sessionId': sid}),
                ]:
                    result = await sdk.call_tool(tool, {**body, **identity})
                    assert result.isError
        assert published.reads == before

    asyncio.run(scenario())


def test_trx_stack_priority_through_both_sdk_scopes(position_http):
    """
    Follow a real SDK handoff in each scope despite eight plausible Message frames.

    position_http serves a single graph shared by both fixture stores. Both
    filenames exist and carry current hashes, so path rejection cannot mask
    an incorrect choice of diagnostic field.
    """
    port, sid, published = position_http
    for name in ('Real', 'Expected'):
        file = name + '.cs'
        source = f'class {name} {{\n    void Run() {{\n' + '        Work();\n' * 7 + '    }\n}\n'
        (published.root / file).write_bytes(source.encode())
        published.graph['nodes'].append({
            'id': name, 'label': 'Run()', 'file': file, 'kind': 'method', 'line': 2, 'endLine': 10,
            'commentSource': {'sourceKind': 'snapshot-captured-source',
                              'sourceHash': sha256(source.encode()).hexdigest()},
        })
    message = '\n'.join(f'at Expected.Run() in Expected.cs:line {line}' for line in range(2, 10))
    xml = ('<TestRun><Results><UnitTestResult testName="run" outcome="Failed"><Output><ErrorInfo>'
           f'<Message>{message}</Message><StackTrace>at Real.Run() in Real.cs:line 8</StackTrace>'
           '</ErrorInfo></Output></UnitTestResult></Results></TestRun>')
    failure = {'snapshotId': 'one', 'reportId': 'trx', 'contextLines': 0, 'trxXml': xml}

    async def scenario():
        """
        Verify both the proposed and followed position, including scope and byte hash.
        """
        parameters = StdioServerParameters(command=sys.executable, args=['-m', 'atlas.agent_mcp', '--port', str(port)])
        async with stdio_client(parameters) as (reader, writer):
            async with ClientSession(reader, writer) as sdk:
                await sdk.initialize()
                for tool, identity, target in [
                    ('prepare_test_feedback', {'projectId': 'permanent'}, 'get_position_dependencies'),
                    ('prepare_checkout_test_feedback', {'sessionId': sid}, 'get_checkout_position_dependencies'),
                ]:
                    result = unpack(await sdk.call_tool(tool, {**failure, **identity}))
                    route = result['items'][0]['navigation']
                    focus = route['focus']
                    assert (focus['file'], focus['line'], focus['origin']) == ('Real.cs', 8, 'StackTrace')
                    assert route['stack'] == [focus] and route['source']['status'] == 'match'
                    call = route['nextCall']
                    assert call['tool'] == target
                    assert call['arguments'] == {**identity, 'file': 'Real.cs', 'line': 8, 'snapshotId': 'one',
                                                 'view': 'compact', 'expectedSourceHash': focus['sourceHash']}
                    followed = unpack(await sdk.call_tool(call['tool'], call['arguments']))
                    assert followed['anchorId'] == 'Real'
                    assert followed['dependencyFreshness']['status'] == 'match'

    asyncio.run(scenario())
