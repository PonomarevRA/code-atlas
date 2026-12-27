"""Contract and regression checks for a published project, HTTP and FastMCP."""

import asyncio
import json
from hashlib import sha256

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from mcp.server.fastmcp import FastMCP
import pytest

from atlas.local_http_boundary import LocalHTTPBoundary
from atlas.position_context_api import register_position_context_routes
from atlas.project_storage import snapshot_directory
from atlas.report_layers.api import register_report_routes
from atlas.report_layers.mcp import register_report_tools
from atlas.store import StoreError
from test_value_trace import EXAMPLE, case


SNAP = 'a'*32
BASE = '/api/projects/sample/reports/'
PROGRAM = 'def test_call():\n    return check(None)\n\ndef check(x):\n    return x.read()\n'
HASH = sha256(PROGRAM.encode()).hexdigest()


class Published:
    """Isolate the real position engine from background indexing in HTTP tests."""

    def __init__(self, tmp_path, prod=0, tests=1):
        """Create callable nodes and a matching source file for every caller combination."""
        self.data_dir, self.root = tmp_path/'data', tmp_path/'src'
        self.root.mkdir()
        self.program = PROGRAM
        self.graph = {'metadata': {'snapshotId': SNAP, 'analysisStatus': 'partial'}, 'nodes': [], 'edges': []}
        if (prod, tests) != (0, 1):
            self.program = 'def check(x):\n    return x.read()\n'
            for i in range(tests + prod):
                name = ('test_' if i < tests else 'use_') + str(i)
                self.program += f'\ndef {name}():\n    return check(None)\n'
        (self.root/'sample.py').write_text(self.program)
        digest = sha256(self.program.encode()).hexdigest()
        snapshot_directory(self.data_dir, 'sample', SNAP).mkdir(parents=True)
        for line, source in enumerate(self.program.splitlines(), 1):
            if source.startswith('def '):
                name = source[4:].split('(')[0]
                self.graph['nodes'].append({'id':name, 'label':name+'()', 'kind':'function',
                    'file':'sample.py', 'line':line, 'sourceFacts':{
                        'sourceKind':'snapshot-captured-source', 'sourceHash':digest}})
                if name != 'check':
                    self.graph['edges'].append({'source':name, 'target':'check', 'relation':'calls',
                                                'source_location':f'L{line+1}', 'confidence':1})

    def assert_snapshot(self, project, snapshot):
        """Emulate the publication fence used by the production store."""
        if project != 'sample' or snapshot != SNAP:
            raise StoreError('snapshot changed', 409)

    def source_scope(self, project, snapshot):
        """Resolve the fixture root only for its own project."""
        self.assert_snapshot(project, snapshot)
        return self.root

    def comparison_snapshot(self, project):
        """Keep all lookups on the original graph to detect accidental mutations."""
        self.assert_snapshot(project, SNAP)
        return self.root, self.graph


def client_for(store):
    """Exercise the production routes, local HTTP limits and host error handling."""
    app = FastAPI()
    app.add_middleware(LocalHTTPBoundary)
    register_position_context_routes(app, store, None)
    register_report_routes(app, store, None)

    @app.exception_handler(StoreError)
    async def failure(request, error):
        """Expose the host's controlled failure status without debug details."""
        return JSONResponse({'error':str(error)}, status_code=error.status)

    return TestClient(app, base_url='http://127.0.0.1')


def sarif(digest=HASH, line=5, file='sample.py'):
    """A small structural SARIF example, independent of installed analyzers."""
    position = {'physicalLocation':{'artifactLocation':{'uri':file},
                                    'region':{'startLine':line, 'startColumn':12}}}
    artifact = {'location':{'uri':file}}
    if digest:
        artifact['hashes'] = {'sha-256':digest}
    run = {'tool':{'driver':{'name':'PVS-Studio'}}, 'artifacts':[artifact],
           'results':[{'ruleId':'TEST', 'message':{'text':'<warning>'}, 'locations':[position],
                       'relatedLocations':[position]}]}
    return {'version':'2.1.0', 'runs':[run]}


def upload(client, payload):
    """Round-trip a report and capture the transport's exact opaque identifiers."""
    result = client.post(BASE+'import', params={'snapshotId':SNAP}, json=payload)
    assert result.status_code == 200, result.text
    params = {'snapshotId':SNAP, 'reportId':result.json()['reportId']}
    page = client.post(BASE+'list', json=params).json()
    return dict(params, itemId=page['items'][0]['id'])


@pytest.mark.parametrize('prod', range(3))
@pytest.mark.parametrize('tests', range(3))
def test_call_matrix(tmp_path, prod, tests):
    """Verify callers for all nine combinations of production and test methods."""
    store = Published(tmp_path, prod, tests)
    digest = sha256(store.program.encode()).hexdigest()
    line = 5 if (prod, tests) == (0, 1) else 2
    with client_for(store) as client:
        params = upload(client, sarif(digest, line))
        result = client.post(BASE+'explain', json=params).json()
        assert result['binding'] == 'exact' and result['anchorId'] == 'check', result
        assert result['graphStatus'] == 'partial'
        assert len(result['steps']) == prod + tests
        assert sum(step['testCandidate'] for step in result['steps']) == tests
        assert {s['nodeId'] for s in result['steps']} == {e['source'] for e in store.graph['edges']}
        assert result['item']['relatedLocations'] and not result['item']['codeFlows']


def test_fences_and_graphify(tmp_path):
    """Do not promote Graphify edges or accept stale, foreign or malformed input."""
    store = Published(tmp_path)
    with client_for(store) as client:
        params = upload(client, sarif(None))
        assert client.post(BASE+'explain', json=params).json()['binding'] == 'candidate'
        stale = upload(client, sarif('b'*64))
        result = client.post(BASE+'explain', json=stale).json()
        assert result['binding'] == 'stale' and not result['steps']
        assert client.post(BASE+'explain', json={**params, 'snapshotId':'b'*32}).status_code == 409
        assert client.post(BASE+'catalog', json={'snapshotId':SNAP}, headers={'origin':'https://remote.test'}).status_code == 403
        graph = {'nodes':[{'id':'one','label':'Check','source_file':'sample.py','source_location':'L5'},
                          {'id':'two','label':'Unknown'}],
                 'links':[{'source':'one','target':'two','relation':'calls','confidence':'INFERRED'}]}
        ref = upload(client, graph)
        result = client.post(BASE+'explain', json=ref).json()
        assert result['binding'] == 'candidate'
        assert result['links'][0]['confidence'] == 'INFERRED' and len(store.graph['edges']) == 1
        assert client.post(BASE+'import', params={'snapshotId':SNAP}, json={}).status_code == 422
        assert len(client.post(BASE+'catalog', json={'snapshotId':SNAP}).json()['reports']) == 3
        assert client.post(BASE+'remove', json={k:v for k,v in ref.items() if k != 'itemId'}).status_code == 200
        assert client.post(BASE+'explain', json=ref).status_code == 404


def test_agent_http_parity(tmp_path):
    """Ensure the read-only agent returns the same facts as the bound HTTP project."""
    with client_for(Published(tmp_path)) as client:
        params = upload(client, sarif())
        server = FastMCP('reports')
        calls = []

        async def proxy(method, path, body):
            """Capture calls without opening a new server port."""
            calls.append(path)
            return client.request(method, path, json=body).json()

        register_report_tools(server, proxy, lambda _: 'sample')
        async def verify():
            """Exercise both catalog discovery and explanation in the real MCP SDK."""
            tools = {tool.name: tool for tool in await server.list_tools()}
            assert tools['list_findings'].annotations.readOnlyHint
            catalog = await server.call_tool('list_findings', {'snapshotId':SNAP})
            assert json.loads(catalog[0].text)['reports'][0]['reportId'] == params['reportId']
            result = await server.call_tool('explain_finding', params)
            assert json.loads(result[0].text) == client.post(BASE+'explain', json=params).json()
            assert len(calls) == 2

        asyncio.run(verify())


def test_upload_preserves_evidence_but_bounds_public_text(tmp_path):
    """Bound long analyzer messages, redact absolute paths and preserve a failed run."""
    with client_for(Published(tmp_path)) as client:
        data = sarif()
        run = data['runs'][0]
        run['invocations'] = [{'executionSuccessful':False}]
        home = '/'.join(('', 'Users', 'test'))
        run['results'][0]['message']['text'] = f'Read {home}/private.cs ' + 'x'*20000
        params = upload(client, data)
        result = client.post(BASE+'explain', json=params).json()
        assert result['truncated'] and result['failedRuns'] == 1
        assert result['producer']['successful'] is False
        assert home not in result['item']['message']
        assert client.post(BASE+'catalog', json={'snapshotId':SNAP, 'large':'a'*17000}).status_code == 413
        assert client.post(BASE+'import', params={'snapshotId':SNAP},
                           content=b'{"runs":[],"runs":[]}', headers={'content-type':'application/json'}).status_code == 422


def test_native_csharp_flow_from_verified_report(case):
    """A real native graph yields mixed caller evidence; a changed file must fence the trace."""
    client, trace_url, body, root, _ = case
    base = trace_url.removesuffix('trace-value') + 'reports/'
    payload = sarif(sha256(EXAMPLE.encode()).hexdigest(), 2, 'Example.cs')
    position = payload['runs'][0]['results'][0]['locations'][0]
    position['physicalLocation']['region']['startColumn'] = 36
    scope = {'snapshotId':body['snapshotId']}
    result = client.post(base+'import', params=scope, json=payload)
    assert result.status_code == 200, result.text
    scope['reportId'] = result.json()['reportId']
    first = client.post(base+'list', json=scope).json()['items'][0]
    query = {**scope, 'itemId':first['id'], 'includeValue':True}
    detail = client.post(base+'explain', json=query).json()
    assert detail['binding'] == 'exact', detail
    assert detail['valueTrace']['roots'][0]['coverage'] == 'mixed', detail
    (root/'Example.cs').write_text(EXAMPLE + '// changed')
    stale = client.post(base+'explain', json=query).json()
    assert stale['binding'] == 'stale' and 'valueTrace' not in stale


def test_paths_masked_in_messages_metadata_and_graph_keys(tmp_path):
    """Neither free text nor producer metadata should publish local absolute paths."""
    with client_for(Published(tmp_path)) as client:
        data = sarif()
        run = data['runs'][0]
        run['automationDetails'] = {'id':'/opt/Private Build/runner'}
        run['results'][0]['message']['text'] = r'Check C:\Work Data\Secret\File.cs'
        params = upload(client, data)
        result = client.post(BASE+'explain', json=params)
        assert result.status_code == 200
        assert 'Private Build' not in result.text and 'Secret' not in result.text
        assert result.json()['item']['message'].startswith('Check [path]')
        key = '/opt/Private Build/module'
        graph = {'nodes':[{'id':key, '_origin':key}, {'id':'two'}],
                 'links':[{'source':key, 'target':'two', '_origin':key, 'relation':'calls'}]}
        params = upload(client, graph)
        assert 'Private Build' not in params['itemId']
        result = client.post(BASE+'explain', json=params)
        assert result.status_code == 200 and 'Private Build' not in result.text
        assert result.json()['links'][0]['source'] == params['itemId']


@pytest.mark.parametrize('kind,column,end_line,end_column,valid', [
    ('utf16CodeUnits', 9000, 0, 0, False),
    ('utf16CodeUnits', 14, 0, 0, False),
    ('utf16CodeUnits', 15, 5, 16, True),
    ('unicodeCodePoints', 14, 0, 15, True),
    ('unicodeCodePoints', 15, 0, 17, False),
    ('unicodeCodePoints', 14, 9, 1, False),
])
def test_position_extent(tmp_path, kind, column, end_line, end_column, valid):
    """A matching digest alone cannot validate a split surrogate or a nonexistent position."""
    store = Published(tmp_path)
    raw = PROGRAM.replace('x.read()', '"😀"').replace('\n', '\r\n').encode()
    (store.root/'sample.py').write_bytes(raw)
    digest = sha256(raw).hexdigest()
    for node in store.graph['nodes']:
        node['sourceFacts']['sourceHash'] = digest
    data = sarif(digest)
    run = data['runs'][0]
    run['columnKind'] = kind
    region = run['results'][0]['locations'][0]['physicalLocation']['region']
    region['startColumn'] = column
    if end_line:
        region['endLine'] = end_line
    if end_column:
        region['endColumn'] = end_column
    with client_for(store) as client:
        result = client.post(BASE+'explain', json=upload(client, data)).json()
        assert result['binding'] == ('exact' if valid else 'unmapped'), result
        if not valid:
            assert result['reason'] == 'invalid-region' and not result['steps']


def test_large_fingerprints_leave_explanation_accessible(tmp_path):
    """Drop optional metadata before giving up the position, steps or diagnostic."""
    data = sarif()
    finding = data['runs'][0]['results'][0]
    finding['fingerprints'] = {str(i):'x'*1024 for i in range(64)}
    with client_for(Published(tmp_path)) as client:
        response = client.post(BASE+'explain', json=upload(client, data))
        assert response.status_code == 200 and len(response.content) <= 64000
        detail = response.json()
        assert detail['truncated'] and 'fingerprints' in detail['omitted']
        assert detail['binding'] == 'exact' and detail['steps']


def test_report_uses_snapshot_paths_without_reparsing_callers(tmp_path, monkeypatch):
    """The map and reports share resolution, but only a full position request needs source events."""
    from atlas.position_context import service

    def unexpected(*args):
        pytest.fail('An explanation should not parse unrelated caller bodies')

    with client_for(Published(tmp_path)) as client:
        args = {'snapshotId': SNAP, 'file': 'sample.py', 'line': 5, 'depth': 3}
        full = client.post('/api/projects/sample/position-dependencies', json=args).json()
        assert full['status'] == 'resolved' and full['incoming']['nodes'] == ['test_call']
        monkeypatch.setattr(service, 'callers', unexpected)
        result = client.post(BASE+'explain', json=upload(client, sarif())).json()
        assert result['anchorId'] == full['anchorId']
        assert [step['nodeId'] for step in result['steps']] == full['incoming']['nodes']


@pytest.mark.parametrize('depth', [0, 24])
def test_route_groups_keep_usable_paths_and_distinct_ids(tmp_path, depth):
    """A folder such as (app) must survive list → file filter → caller navigation."""
    store = Published(tmp_path)
    path = 'pages/(app)/' + 'examplefolder/' * depth + 'sample.py'
    (store.root/path).parent.mkdir(parents=True)
    (store.root/'sample.py').rename(store.root/path)
    for node in store.graph['nodes']:
        node['file'] = path
        node['id'] = path + '#' + node['id']
    for edge in store.graph['edges']:
        for key in ('source', 'target'):
            edge[key] = path + '#' + edge[key]
    data = sarif(file=path)
    run = data['runs'][0]
    run['automationDetails'] = {'id':'file:/opt/Secret/name'}
    run['results'][0]['message']['text'] = 'source:/opt/Secret/name'
    with client_for(store) as client:
        params = upload(client, data)
        scope = {k:v for k,v in params.items() if k != 'itemId'}
        page = client.post(BASE+'list', json=scope)
        assert page.json()['items'][0]['file'] == path and 'Secret' not in page.text
        filtered = client.post(BASE+'list', json={**scope, 'file':page.json()['items'][0]['file']})
        assert filtered.json()['items'] == page.json()['items']
        response = client.post(BASE+'explain', json=params)
        assert 'Secret' not in response.text
        result = response.json()
        assert result['anchorId'] == path+'#check'
        assert result['steps'][0]['nodeId'] == path+'#test_call'
        assert result['steps'][0]['parentId'] == result['anchorId']
        origin = 'file:/opt/Secret/alpha'
        graph = {'nodes':[{'id':origin, '_origin':origin}], 'links':[]}
        ref = upload(client, graph)
        assert 'Secret' not in ref['itemId']
        assert 'Secret' not in client.post(BASE+'explain', json=ref).text


@pytest.mark.parametrize('key', ['fingerprints', 'partialFingerprints'])
def test_producer_keys_do_not_become_navigation_fields(tmp_path, key):
    """A free-form fingerprint named like a host field must still be treated as text."""
    data = sarif()
    fields = ('file', 'nodeId', 'parentId', 'anchorId', 'model')
    data['runs'][0]['results'][0][key] = dict.fromkeys(fields, 'source:/opt/Secret/Result.cs')
    with client_for(Published(tmp_path)) as client:
        response = client.post(BASE+'explain', json=upload(client, data))
        assert response.status_code == 200 and 'Secret' not in response.text
        assert set(response.json()['item'][key].values()) == {'source:[path]'}


def test_expanding_redactions_are_budgeted(tmp_path):
    """Each replacement can be longer than the path it replaces."""
    graph = {'nodes':[{'id':str(i)} for i in range(25)],
             'links':[{'source':'0','target':str(i),'relation':'calls','_origin':'/a\n'*330}
                      for i in range(1,25)]}
    with client_for(Published(tmp_path)) as client:
        response = client.post(BASE+'explain', json={**upload(client, graph), 'depth':1})
        assert response.status_code == 200 and len(response.content) <= 64000
        result = response.json()
        assert result['truncated'] and result['linksTruncated'] and result['links']
