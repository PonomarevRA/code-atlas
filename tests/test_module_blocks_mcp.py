"""Smoke tests of both MCP scopes through an isolated HTTP server."""
import asyncio
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from test_agent_mcp import atlas_server, unpack


def test_blocks_across_both_scopes(atlas_server, tmp_path):
    """Check tool registration, directed import evidence, snapshot scope and follow-ups."""
    port, _ = atlas_server
    root = tmp_path / 'block-checkout'
    for path, source in [('service/entry.py', 'from logic.calc import start\nstart()\n'),
                         ('logic/calc.py', 'def start():\n    return 1\n')]:
        file = root / path
        file.parent.mkdir(parents=True)
        file.write_text(source, encoding='utf-8')

    async def scenario():
        """Validate transport and session lifetime, including cleanup after failed assertions."""
        params = StdioServerParameters(command=sys.executable, args=['-m', 'atlas.agent_mcp', '--port', str(port)])
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            saved = unpack(await client.call_tool('read_module_blocks', {'projectId': 'legacy-fixture', 'snapshotId': 'first'}))
            assert saved['total'] > 0 and saved['readOnly']
            info = unpack(await client.call_tool('ensure_checkout_map', {'checkout': str(root), 'ownerKey': 'test.blocks'}))
            scope = {'sessionId': info['sessionId']}
            try:
                for _ in range(6):
                    if info.get('mapState') != 'building':
                        break
                    info = unpack(await client.call_tool('get_checkout_map', scope))
                assert info['mapState'] == 'ready'
                tool = 'read_checkout_module_blocks'
                pin = dict(scope, snapshotId=info['project']['snapshotId'])
                bad = await client.call_tool(tool, dict(scope, snapshotId='first'))
                assert bad.isError
                page = unpack(await client.call_tool(tool, pin))
                assert page['checkoutSessionId'] == scope['sessionId']
                assert {'logic', 'service'} <= {b['id'] for b in page['items']}
                detail = unpack(await client.call_tool(tool, dict(pin, blockId='service')))
                assert detail['items'][0]['outgoing'][0]['id'] == 'logic'
                call = detail['nextCalls'][0]
                imports = unpack(await client.call_tool(call['tool'], call['arguments']))
                assert imports['items'][0]['targetFile'] == 'logic/calc.py'
            finally:
                await client.call_tool('finish_checkout_map', scope)

    asyncio.run(scenario())
