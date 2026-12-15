"""End-to-end check of a mixed checkout via the actual stdio MCP proxy."""

import asyncio
import os
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from test_agent_mcp import atlas_server, unpack
from test_file_language_mods import EXPECTED, _prepare


def test_language_mods_stdio(atlas_server, tmp_path):
    """Read a pinned description per language through a fresh loopback Atlas service."""
    pytest.importorskip('tree_sitter_language_pack')
    pytest.importorskip('tree_sitter_hcl')
    root = tmp_path / 'mixed'
    _prepare(root)
    port, _ = atlas_server

    async def scenario():
        """Ensure a private map and retire only the session created here."""
        config = StdioServerParameters(command=sys.executable,
            args=['-m', 'atlas.agent_mcp', '--port', str(port)], env=dict(os.environ))
        async with stdio_client(config) as streams, ClientSession(*streams) as client:
            await client.initialize()
            state = unpack(await client.call_tool('ensure_checkout_map', {
                'checkout': str(root.resolve()), 'ownerKey': 'test.languages'}))
            scoped = {'sessionId': state['sessionId']}
            try:
                for _ in range(6):
                    if state.get('mapState') != 'building':
                        break
                    state = unpack(await client.call_tool('get_checkout_map', scoped))
                assert state['mapState'] == 'ready', state
                pinned = dict(scoped, snapshotId=state['project']['snapshotId'])
                for path, (language, anchor) in EXPECTED.items():
                    early = unpack(await client.call_tool('search_checkout_file', dict(scoped, path=path, query=anchor)))
                    assert early['total'] >= 1
                    found = unpack(await client.call_tool('search_checkout_nodes', dict(pinned, query=path)))
                    node = next(n for n in found['nodes'] if n['file'] == path)
                    description = unpack(await client.call_tool('describe_checkout_node', dict(pinned, nodeId=node['id'])))
                    context = description['analysisFacts']['languageRuntimeContext']
                    assert context['language'] == language and context['sourceHash'] == early['sourceHash']
                    assert context['modId'] == 'language-' + language and context['evaluated'] is False
            finally:
                await client.call_tool('finish_checkout_map', scoped)

    asyncio.run(scenario())
