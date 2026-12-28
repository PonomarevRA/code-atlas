"""Partial-map diagnostics and live freshness on the ordinary private MCP search path."""

import asyncio
from hashlib import sha256
import time

import pytest

from atlas import checkout_coverage, snapshot_objects, store
from atlas.analysis_diagnostics import attach_diagnostics, diagnostic_summary
from atlas.checkout_coverage import local_coverage
from atlas.checkout_coverage_index import _published
from atlas.checkout_maps_mcp import register_checkout_tools
from atlas.mcp_response_budget import json_bytes
from atlas.project_storage import snapshot_directory
from test_checkout_maps_api import private_api, ToolRegistry
from test_jobs import fake_build


def _issue(path, prefix='ct-error:'):
    """Use a native or comparison-provider coordinate and a private message that must not escape."""
    return dict(path=path, code='NATIVE_ANALYSIS', nodeId=prefix + sha256(path.encode()).hexdigest(),
                message='SECRET FROM THE WORKER', line=9, trace='private data')


def _diagnostics(issues):
    """Model healthy extractions alongside independently failed files."""
    return dict(analysisStatus='partial', errorCount=len(issues), issues=issues,
                failedFileCount=len(issues), excludedDataCount=0, processedFileCount=1,
                sourceFileCount=len(issues) + 1, truncated=False)


def test_safe_projection_both_providers_and_truncation():
    """Exclude malformed paths, worker text and private fields, and keep usable IDs in a short list."""
    rows = [_issue('one.py'), _issue('two.py', 'atlas-analysis-error:'), _issue('д' * 512 + '.py'),
            _issue('../outside'), _issue('/other'), _issue('unsafe\nfile'), _issue('bad.py'), _issue('bad-id.py')]
    rows[6]['code'] = 'SECRET FROM THE WORKER'
    rows[7]['nodeId'] = 'private data'
    rows.extend(_issue(f'file{i}.py') for i in range(240))
    summary = diagnostic_summary({'metadata': {'analysisDiagnostics': _diagnostics(rows)}})
    coverage = summary['coverage']
    assert summary['errorCount'] == 248 and coverage['issuesTruncated']
    first, second, long_name = coverage['issues']
    assert first == {key: rows[0][key] for key in ('path', 'code', 'nodeId', 'line')}
    assert second['nodeId'] == rows[1]['nodeId']
    assert long_name['pathTruncated'] and len(long_name['path']) == 200
    assert 'SECRET' not in str(summary) and 'private data' not in str(summary) and json_bytes(summary) < 4000


def test_partial_mcp_search_and_live_changes(private_api, monkeypatch):
    """Published errors remain addressable and a cached page cannot retain an old freshness verdict."""
    client, manager, clocks, source, _, sid, _ = private_api
    error = _issue('broken.metal')
    (source / 'broken.metal').write_bytes(b'not parsed')

    def build(root, output, **kwargs):
        """Publish good declarations, captured file digests and one bounded extraction issue."""
        graph = fake_build(root, output, **kwargs)
        graph['metadata']['sourceFileHashes'] = {
            name: sha256((root / name).read_bytes()).hexdigest() for name in ('service.py', 'broken.metal')}
        attach_diagnostics(graph, _diagnostics([error]))
        return graph

    async def request(method, path, body=None):
        """Invoke the actual checkout endpoints and MCP projection on a private TestClient."""
        response = client.request(method, path, json=body)
        assert response.is_success, response.text
        return response.json()

    monkeypatch.setattr(store, 'build_graph', build)
    registry = ToolRegistry()
    register_checkout_tools(registry, request)
    manager.rebuild(sid)
    deadline = time.monotonic() + 10
    while manager.status(sid)['activeJob']:
        assert time.monotonic() < deadline
        time.sleep(.01)
    expires = manager.status(sid)['expiresAt']
    clocks.advance(30)
    status = asyncio.run(registry.tools['get_checkout_map'](sid))
    assert status['mapState'] == 'ready'
    assert manager.status(sid)['expiresAt'] == expires
    reused = asyncio.run(registry.tools['ensure_checkout_map'](str(source), 'test.private'))
    assert reused['coverage'] == status['coverage'] and reused['expiresAt'] == expires
    issue, = status['coverage']['issues']
    assert issue['nodeId'] == error['nodeId'] and 'SECRET' not in str(status)
    pin = {'sessionId': sid, 'snapshotId': status['project']['snapshotId']}
    brief = asyncio.run(registry.tools['get_checkout_brief'](**pin))
    assert brief['coverage']['issues'] == [issue]

    def search(query, compact=True):
        """Repeat the exact search and verify the snapshot-wide status separately."""
        page = asyncio.run(registry.tools['search_checkout_nodes'](**pin, query=query, compact=compact))
        assert page['analysisStatus'] == 'partial' and page['coverage']['issues'] == [issue]
        assert 'SECRET' not in str(page['coverage'])
        return page['coverage']['local']

    for compact in (True, False):
        healthy = search('First', compact)
        assert healthy['status'] == 'covered' and healthy['freshness'] == 'match'
    broken = search('ct-error:')
    assert broken['status'] == 'partial' and broken['freshness'] == 'match'
    assert broken['files'][0]['code'] == 'NATIVE_ANALYSIS'
    assert search('NeverDeclared')['status'] == 'unknown'
    original = (source / 'service.py').read_bytes()
    (source / 'service.py').write_bytes(original.replace(b'return 1', b'return 2'))
    assert search('First')['freshness'] == 'changed'
    (source / 'service.py').unlink()
    assert search('First')['freshness'] == 'unknown'


def test_no_unverified_file_read_and_hard_limits(tmp_path, monkeypatch):
    """Deduplicate reads, reject traversal and symlinks, and limit both source bytes and path count."""
    root = tmp_path / 'checkout'
    root.mkdir()
    (tmp_path / 'private').write_bytes(b'test')
    (root / 'link.py').symlink_to(tmp_path / 'private')
    paths = ['one.py', 'two.py', 'three.py']
    for path in paths:
        (root / path).write_bytes(b'test')
    digest = sha256(b'test').hexdigest()
    metadata = {'analysisDiagnostics': _diagnostics([_issue('broken')]),
                'sourceFileHashes': {key: digest for key in (*paths, 'link.py', '../private')}}
    invalid = local_coverage(root, metadata, ['../private', 'link.py', 'other.py'])
    assert invalid['status'] == invalid['freshness'] == 'unknown'
    assert invalid['checkedBytes'] == 0 and invalid['truncated']
    assert [row['reason'] for row in invalid['files']] == ['unavailable', 'missing-hash']
    monkeypatch.setattr(checkout_coverage, 'MAX_FILES', 2)
    sample = local_coverage(root, metadata, [paths[0], *paths])
    assert sample['truncated'] and len(sample['files']) == 2 and sample['checkedBytes'] == 8
    monkeypatch.setattr(checkout_coverage, 'MAX_BYTES', 4)
    capped = local_coverage(root, metadata, paths[:2])
    assert capped['checkedBytes'] == 4 and capped['status'] == 'unknown'
    assert capped['files'][1]['reason'] == 'byte-limit'


def test_missing_or_truncated_diagnostics_never_grant_coverage(tmp_path):
    """A matching hash cannot settle extraction when the worker omitted failed-file identities."""
    (tmp_path / 'x.py').write_bytes(b'pass')
    metadata = {'sourceFileHashes': {'x.py': sha256(b'pass').hexdigest()}}
    for diagnostics in ({}, {**_diagnostics([]), 'truncated': True}, {**_diagnostics([]), 'processedFileCount': 2},
                        {**_diagnostics([]), 'failedFileCount': None}):
        metadata['analysisDiagnostics'] = diagnostics
        report = local_coverage(tmp_path, metadata, ['x.py'])
        assert report['freshness'] == 'match' and report['status'] == 'unknown'
    metadata['analysisDiagnostics'] = {**_diagnostics([]), 'relationCoverage': {
        'status': 'partial', 'issues': [{'file': 'x.py', 'code': 'INVALID_IMPORT'}]}}
    report = local_coverage(tmp_path, metadata, ['x.py'])
    assert report['status'] == 'partial' and report['files'][0]['code'] == 'INVALID_IMPORT'


@pytest.mark.parametrize('paged', [False, True])
def test_header_only_both_layouts_and_revision_change(tmp_path, monkeypatch, paged):
    """Use only the verified header, and refuse to mix a changed header with an old snapshot."""
    sid, project = '7' * 32, '8' * 16
    folder = snapshot_directory(tmp_path, project, sid)
    folder.mkdir(parents=True)
    path = folder / 'atlas-graph.json'
    if paged:
        monkeypatch.setattr(snapshot_objects, 'PAGE_THRESHOLD', 0)
    metadata = dict(snapshotId=sid, sourceFileHashes={'x.py': 'b' * 64},
                    analysisDiagnostics=_diagnostics([_issue('broken')]))
    graph = {'metadata': metadata, 'nodes': [{'file': 'x.py', 'id': 'x'}], 'edges': []}
    snapshot_objects.write_snapshot(path, graph)
    assert _published(tmp_path, project, sid)['sourceFileHashes'] == metadata['sourceFileHashes']
    metadata['snapshotId'] = '0' * 32
    snapshot_objects.write_snapshot(path, graph)
    assert _published(tmp_path, project, sid) == {}
