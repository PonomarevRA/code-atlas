"""Explicit XML imports share existing HTTP/storage behavior and atomic publication."""
from hashlib import sha256
import asyncio
import sys
from fastapi.testclient import TestClient
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from atlas.server import create_app
from atlas.data_models import DataInput, DataQuery
from atlas.data_store import DataMapStore
from test_data_maps import wait
from test_agent_mcp import atlas_server, unpack


def test_xml_explicit_import_and_query_over_stdio(atlas_server, tmp_path):
    """
    An agent discovers XML names, explicitly imports, and reads actual persisted records.

    Args:
        atlas_server: Isolated HTTP host used by the real stdio MCP proxy.
        tmp_path: Source directory owned by this test, never a user project.
    """
    port, _ = atlas_server
    source = tmp_path / 'xml-source'
    source.mkdir()
    (source / 'events.xml').write_text('<root><item id="001">hello</item></root>')

    async def scenario():
        """
        Use the advertised MCP contract through a new local agent process.

        Returns:
            None after verifying explicit import and query of persisted XML records.
        """
        parameters = StdioServerParameters(command=sys.executable, args=['-m', 'atlas.agent_mcp', '--port', str(port)])
        async with stdio_client(parameters) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                files = unpack(await session.call_tool('discover_data_files', {'root': str(source)}))
                assert files['built'] is False
                assert files['files'][0]['format'] == 'xml'
                assert unpack(await session.call_tool('list_data_maps', {})) == {'maps': []}
                created = unpack(await session.call_tool('create_data_map', {'root': str(source), 'files': ['events.xml']}))
                for _ in range(100):
                    job = unpack(await session.call_tool('get_data_job', {'jobId': created['job']['id']}))
                    if job['status'] not in {'queued', 'running'}:
                        break
                    await asyncio.sleep(.03)
                assert job['status'] == 'completed', job
                args = {'mapId': created['map']['id'], 'snapshotId': job['snapshotId']}
                schema = unpack(await session.call_tool('get_data_schema', args))
                collection = next(item['id'] for item in schema['items'] if item['kind'] == 'collection')
                records = unpack(await session.call_tool('query_data_records', {**args, 'collectionId': collection}))
                item = next(row for row in records['items'] if row['values'].get('localName') == 'item')
                assert item['values']['attributes']['id'] == '001'
                assert item['provenance']['pointerKind'] == 'xml-infoset'

    asyncio.run(scenario())


def test_xml_discovery_and_explicit_http_import(tmp_path):
    """
    Discover XML without reading/importing it, then expose its persisted infoset records.

    Args:
        tmp_path: Isolated source and application storage roots.
    """
    root = tmp_path / 'source'
    root.mkdir()
    raw = b'<root xmlns="urn:test"><item id="001">hello</item></root>'
    (root / 'events.xml').write_bytes(raw)
    app = create_app(tmp_path / 'state')
    app.state.store.projects['p'] = {'id': 'p', 'name': 'Fixture', 'path': str(root), 'status': 'completed'}
    with TestClient(app, base_url='http://127.0.0.1:8765') as client:
        found = client.get('/api/projects/p/data-files').json()
        assert found['files'] == [{'path': 'events.xml', 'sizeBytes': len(raw), 'format': 'xml'}]
        assert client.get('/api/data-maps').json() == {'maps': []}
        response = client.post('/api/data-maps', json={'projectId': 'p', 'files': ['events.xml']})
        assert response.status_code == 202
        assert wait(app.state.data_maps, response.json())['status'] == 'completed'
        map_id = response.json()['map']['id']
        overview = client.get('/api/data-maps/' + map_id).json()
        schema = client.post('/api/data-maps/' + map_id + '/query/schema', json={'snapshotId': overview['snapshotId']}).json()
        collection = next(item['id'] for item in schema['items'] if item['kind'] == 'collection')
        body = {'snapshotId': overview['snapshotId'], 'collectionId': collection, 'limit': 20}
        records = client.post('/api/data-maps/' + map_id + '/query/records', json=body).json()['items']
        assert len(records) == 4
        item = next(row for row in records if row['values'].get('localName') == 'item')
        assert item['values']['attributes']['id'] == '001'
        assert item['provenance']['sourceHash'] == sha256(raw).hexdigest()
        assert item['provenance']['pointerKind'] == 'xml-infoset'


def test_failed_xml_refresh_retains_old_queryable_snapshot(tmp_path):
    """
    A failure after completed records reach SQLite never replaces the published snapshot.

    Args:
        tmp_path: Isolated source files and durable staging area.
    """
    root = tmp_path / 'source'
    root.mkdir()
    path = root / 'events.xml'
    path.write_text('<root><item id="001"/></root>')
    state = DataMapStore(tmp_path / 'state')
    try:
        initial = state.create(DataInput(files=['events.xml']), root)
        assert wait(state, initial)['status'] == 'completed'
        before = state.overview(initial['map']['id'])
        path.write_text('<root>' + '<item/>' * 1500)
        refresh = state.refresh(before['id'], True)
        failed = wait(state, refresh)
        assert failed['status'] == 'failed' and failed['code'] == 'XML_PARSE'
        after = state.overview(before['id'])
        assert after['snapshotId'] == before['snapshotId']
        schema = state.query(before['id'], 'schema', DataQuery(snapshotId=before['snapshotId']))
        collection = next(item['id'] for item in schema['items'] if item['kind'] == 'collection')
        assert len(state.query(before['id'], 'records', DataQuery(snapshotId=before['snapshotId'], collectionId=collection))['items']) == 3
        assert not list(state.directory(before['id']).glob('.staging-*'))
    finally:
        state.close()
