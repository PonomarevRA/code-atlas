"""Public HTTP/MCP behavior, storage boundaries and conservative source attribution."""

import asyncio
import base64
from contextlib import contextmanager
import json
from pathlib import Path
from threading import Lock
from time import monotonic, sleep
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas import agent_mcp
from atlas.artifacts import catalog, jit, profile, runner
from atlas.artifacts.api import register_artifact_routes
from atlas.artifacts.service import ArtifactService
from atlas.local_http_boundary import LocalHTTPBoundary

OWNER = {'catalogId': 'a' * 32}
PROJECT = {'projectId': '1' * 16}
LOG = b'; Assembly listing for method App:Test(int):int (Tier0)\n; Emitting BLENDED_CODE for ARM64\n'


def upload(data):
    """Make an explicit detached upload with no host path."""
    return dict(**OWNER, fileName='test.jit', contentBase64=base64.b64encode(data).decode())


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Exercise all handlers and the real byte boundary. Replace only the OS launcher."""
    graph = dict(nodes=[], metadata=dict(sourceFileHashes={}))
    store = SimpleNamespace(data_dir=tmp_path / 'state', lock=Lock(), _project=lambda _: dict(path=tmp_path),
                            _read_snapshot_analysis=lambda project, snapshot, reader: reader(tmp_path, graph))
    leases = []

    @contextmanager
    def checkout(sid):
        """Raw map storage is deliberately distinct from the project root."""
        leases.append(sid)
        try:
            yield SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path / 'checkout-state'),
                                  record={'checkout': str(tmp_path)}, project_id=PROJECT['projectId'])
        finally:
            leases.remove(sid)

    def fake(image, pdb, key, cancel):
        """Use the actual JIT parser without requiring macOS in CI."""
        path = tmp_path / 'fixture'
        path.write_bytes(image)
        return jit.analyze(path, symbol_id=key)

    monkeypatch.setattr(runner, 'run', fake)
    service = ArtifactService(store, SimpleNamespace(access=checkout))
    app = FastAPI()
    app.add_middleware(LocalHTTPBoundary)
    register_artifact_routes(app, service)
    with TestClient(app, base_url='http://127.0.0.1') as http:
        http.graph = graph
        http.leases = leases
        yield http
    service.close()


def post(client, action, args, expected=200):
    """Assert the transport outcome before checking evidence."""
    response = client.post('/api/artifacts/' + action, json=args)
    assert response.status_code == expected, response.text
    return response.json()


def wait(client, job, owner=OWNER, expected='completed'):
    """Wait for one job with a hard test deadline."""
    deadline = monotonic() + 5
    while job['status'] in ('queued', 'running'):
        assert monotonic() < deadline
        sleep(0.01)
        job = post(client, 'job', dict(**owner, jobId=job['jobId']))
    assert job['status'] == expected, job
    return job


def test_lazy_pages_identity_cancel_and_diff(client, monkeypatch):
    """Repeated JIT headers remain separate; reads work without a reader after preparation."""
    data = LOG + ('я\n' * 7000).encode() + b'; Total bytes of code 16\n' + LOG + b'; partial\n'
    job = wait(client, post(client, 'import', upload(data)))
    scope = dict(**OWNER, revision=job['revision'])
    assert wait(client, post(client, 'import', upload(data)))['cached']
    post(client, 'job', dict(catalogId='b' * 32, jobId=job['jobId']), 404)
    symbols = post(client, 'search', dict(**scope, query='TEST'))['symbols']
    assert len(symbols) == 2 and symbols[0]['metadata']['tier'] == 'Tier0'
    assert symbols[1]['metadata']['codeBytes'] is None
    addresses = []
    for item in symbols:
        key = dict(**scope, symbolId=item['id'])
        addr = dict(revision=job['revision'], symbolId=item['id'], representation='listing')
        post(client, 'read', dict(**OWNER, **addr), 404)
        wait(client, post(client, 'prepare', key))
        assert wait(client, post(client, 'prepare', key))['cached']
        addresses.append(addr)
    monkeypatch.setattr(runner, 'run', lambda *args: pytest.fail('Read launched a reader'))
    page = post(client, 'read', dict(**OWNER, **addresses[0]))
    assert len(page['text']) == 6000
    assert post(client, 'read', dict(**OWNER, **addresses[0], cursor=page['nextCursor']))['text'].startswith(('я', '\n'))
    post(client, 'read', dict(**OWNER, **addresses[1], cursor=page['nextCursor']), 400)
    result = post(client, 'compare', dict(**OWNER, left=addresses[0], right=addresses[1]))
    assert result['truncated'] and result['environment']['left']['architecture'] == 'ARM64'
    assert post(client, 'delete', scope)['deleted']
    post(client, 'search', scope, 404)


def test_temporary_checkout_and_cancellation(client, tmp_path, monkeypatch):
    """Cancellation releases the lease and cannot publish partial results in a checkout."""
    owner = dict(sessionId='2' * 32)
    (tmp_path / 'sample.jit').write_bytes(LOG)
    job = wait(client, post(client, 'import', dict(**owner, path='sample.jit')), owner)
    assert not client.leases
    assert not post(client, 'list', PROJECT)['artifacts']
    key = dict(**owner, revision=job['revision'])
    item = post(client, 'search', key)['symbols'][0]

    def slow(image, pdb, symbol, cancel):
        """Hold the worker until explicitly cancelled."""
        assert cancel.wait(3)
        raise runner.ImportFailure('cancelled')

    monkeypatch.setattr(runner, 'run', slow)
    job = post(client, 'prepare', dict(**key, symbolId=item['id']))
    post(client, 'delete', key, 409)
    post(client, 'cancel', dict(**owner, jobId=job['jobId']))
    wait(client, job, owner, 'cancelled')
    assert not client.leases
    assert post(client, 'search', key)['symbols'][0]['preparable']


def test_refuse_mixed_paths_symlinks_and_changed_project_files(client, tmp_path):
    """Project paths cannot escape their root or silently pick up a newer build."""
    post(client, 'import', dict(**OWNER, path='example.dll'), 400)
    post(client, 'import', dict(**upload(LOG), **PROJECT), 400)
    post(client, 'list', dict(**OWNER, junk='a' * 20000), 413)
    path = tmp_path / 'source.jit'
    path.write_bytes(LOG)
    (tmp_path / 'redirect.jit').symlink_to(path)
    for name in ('../source.jit', str(path), 'redirect.jit', '.git/config.json'):
        wait(client, post(client, 'import', dict(**PROJECT, path=name)), PROJECT, 'failed')
    job = wait(client, post(client, 'import', dict(**PROJECT, path=path.name)), PROJECT)
    scope = dict(**PROJECT, revision=job['revision'])
    item = post(client, 'search', scope)['symbols'][0]
    path.write_bytes(LOG + b'; changed')
    wait(client, post(client, 'prepare', dict(**scope, symbolId=item['id'])), PROJECT, 'failed')


def test_pdb_evidence(client, tmp_path, monkeypatch):
    """A PDB point alone, stale hash or same-line overload is never sufficient."""
    checksum = catalog.digest(b'original')
    source = tmp_path / 'Sample.cs'
    source.write_bytes(b'original')
    node = dict(id='n', file=source.name, line=4, endLine=7, kind='method')
    client.graph['nodes'].append(node)
    point = dict(algorithm='sha256', checksum=checksum, document=source.name, line=5)
    method = dict(id='t', name='Test', kind='method', metadata=dict(sequencePoints=[point]))
    result = dict(format='dotnet', architecture='AnyCPU', symbols=[method], metadata=dict(pdb='matched'))
    monkeypatch.setattr(runner, 'run', lambda *args: result)
    (tmp_path / 'input.dll').write_bytes(b'fixture')
    wait(client, post(client, 'import', dict(**PROJECT, path='input.dll')), PROJECT)
    args = dict(**PROJECT, snapshotId='snap', nodeId='n')
    assert not post(client, 'node', args)['links']
    client.graph['metadata']['sourceFileHashes'][source.name] = checksum
    assert post(client, 'node', args)['links'][0]['symbolId'] == 't'
    del node['endLine']
    node['metadata'] = {'roslyn': {'endLine': 7}}
    assert post(client, 'node', args)['links'][0]['line'] == 5
    node.pop('metadata')
    node['reviewDeclaration'] = dict(sourceKind='snapshot-captured-source', file=source.name,
                                     sourceHash=checksum, line=4, endLine=7)
    assert post(client, 'node', args)['links'][0]['line'] == 5
    client.graph['nodes'].append(dict(node, id='sibling'))
    assert not post(client, 'node', args)['links']
    client.graph['nodes'].pop()
    source.write_bytes(b'new')
    assert not post(client, 'node', args)['links']


def test_exclusive_weights():
    """Time and code ranges are half open. Conflicting loads cannot inflate totals."""
    load = dict(start=2, end=4, to=10, sha256='d' * 64, symbolId='s', version='1', **{'from': 2})
    data = dict(schema='atlas.profile.v1', event='cpu', unit='samples', runId='test', processId=3,
                processStart=0, window=[1, 12], loads=[load, load, dict(load, version='2', to=4)],
                samples=[dict(time=t, ip=i, weight=w) for t, i, w in [(3, 2, 1), (4, 3, 2), (10, 2, 4), (5, 4, 8)]])
    result = profile.analyze(data)
    totals = json.loads(result['symbols'][0]['representations']['profile'])
    assert totals['totalWeight'] == 15 and totals['ambiguous'] == 1 and totals['unmapped'] == 12
    assert totals['buckets'][0]['weight'] == 2
    data['samples'][0]['time'] = 12
    with pytest.raises(ValueError):
        profile.analyze(data)


def test_scoped_mcp(client, monkeypatch):
    """Run real FastMCP functions and ensure a bound server blocks foreign owners before HTTP."""
    calls = []

    def handle(request):
        """Forward a real request to the same API as the viewer."""
        data = json.loads(request.content)
        calls.append(data)
        return httpx.Response(200, json=post(client, request.url.path.split('/')[-1], data))

    original = httpx.AsyncClient
    monkeypatch.setattr(agent_mcp.httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handle), **kw))

    async def verify():
        """The MCP must inject its bound project and never forward closure variables."""
        mcp = agent_mcp.create_mcp(8877, project_id=PROJECT['projectId'])
        await mcp.call_tool('list_artifacts', {})
        with pytest.raises(Exception, match='cannot access'):
            await mcp.call_tool('list_artifacts', OWNER)
        assert calls == [PROJECT]

    asyncio.run(verify())


def test_jit_sections_preserve_compilation_context(tmp_path):
    """Distinguish OSR and repeated canonical instantiations with no inference about invocation."""
    path = tmp_path / 'run.jit'
    raw = ('; Assembly listing for method App:Test[__Canon]() (Tier1-OSR)\n'
           '; Emitting BLENDED_CODE for X64 with AVX\n; optimized using Dynamic PGO\n'
           '000000000000FF00:  jmp G_M000_IG02\nG_M000_IG02:\n; Total bytes of code 24\n')
    path.write_text(raw + raw.replace('Tier1-OSR', 'FullOpts'))
    first, second = jit.analyze(path)['symbols']
    assert first['metadata']['architecture'] == 'X64' and first['metadata']['pgo'] is True
    assert first['metadata']['tier'] == 'Tier1-OSR' and second['metadata']['tier'] == 'FullOpts'
    assert first['id'] != second['id']
    views = jit.analyze(path, symbol_id=first['id'])['symbols'][0]['representations']
    assert views['listing'] == raw
    assert 'FF00' not in views['normalized'] and 'G_M000_IG02:' in views['normalized']


def test_profile_import_uses_export_run_and_rejects_conflict(client, monkeypatch):
    """A user-supplied run label cannot relabel a different process's profile."""
    data = dict(schema='atlas.profile.v1', event='wait', unit='ns', runId='r1', processId=3,
                processStart=0, window=[1, 12], loads=[], samples=[dict(time=10, ip=1, weight=40)])
    monkeypatch.setattr(runner, 'run', lambda image, *rest: profile.analyze(json.loads(image)))
    payload = upload(json.dumps(data).encode())
    wait(client, post(client, 'import', dict(**payload, runId='r2')), expected='failed')
    wait(client, post(client, 'import', payload))
    summary, = post(client, 'list', OWNER)['artifacts']
    assert summary['runId'] == 'r1' and summary['metadata']['unmapped'] == 40


def test_partial_pdb_cannot_be_promoted_by_one_method(client, tmp_path, monkeypatch):
    """Truncation can hide competing methods even if the remaining checksum is exact."""
    source = tmp_path / 'Truncated.cs'
    source.write_bytes(b'code')
    checksum = catalog.digest(source.read_bytes())
    client.graph['nodes'].append(dict(id='n', file=source.name, line=4, endLine=9, kind='method'))
    client.graph['metadata']['sourceFileHashes'][source.name] = checksum
    point = dict(algorithm='sha256', checksum=checksum, document=source.name, line=6)
    method = dict(id='one', name='A', kind='method', metadata=dict(sequencePoints=[point]))

    def truncated(image, pdb, key, cancel):
        """Detail can be complete even when the preview omitted a second method."""
        return dict(format='dotnet', architecture='AnyCPU', symbols=[method], metadata=dict(pdb='matched'),
                    diagnostics=[] if key else ['pdb-points-truncated'])

    monkeypatch.setattr(runner, 'run', truncated)
    (tmp_path / 'demo.dll').write_bytes(b'fixture')
    job = wait(client, post(client, 'import', dict(**PROJECT, path='demo.dll')), PROJECT)
    args = dict(**PROJECT, snapshotId='snap', nodeId='n')
    assert not post(client, 'node', args)['links']
    wait(client, post(client, 'prepare', dict(**PROJECT, revision=job['revision'], symbolId='one')), PROJECT)
    assert not post(client, 'node', args)['links']


def test_mcp_catalog_pagination():
    """Page the full HTTP catalog within a bounded MCP response and keep revision order."""
    from mcp.server.fastmcp import FastMCP
    from atlas.artifacts.mcp import register_artifact_tools
    from atlas.mcp_response_budget import json_bytes

    rows = [dict(revision=str(i), metadata=dict(label='a' * 30000)) for i in range(3)]

    async def request(method, path, body):
        """Pagination is local to the proxy and cannot widen the scope."""
        assert body == PROJECT
        return dict(artifacts=rows)

    async def verify():
        """Use the advertised cursor until all three summaries have been returned."""
        server = FastMCP('artifacts')
        register_artifact_tools(server, request, lambda _: PROJECT['projectId'], PROJECT['projectId'], None)
        cursor, seen = None, []
        for _ in range(3):
            result = await server.call_tool('list_artifacts', dict(afterRevision=cursor))
            data = result[1] if isinstance(result, tuple) else json.loads(result[0].text)
            assert json_bytes(data) <= 64000
            seen.extend(data['artifacts'])
            cursor = data['nextAfterRevision']
            if cursor is None:
                break
        assert seen == rows and cursor is None

    asyncio.run(verify())
