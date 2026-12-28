"""Static Python import coverage must survive publication without changing program facts."""
import asyncio
from hashlib import sha256
import json
from pathlib import Path
import time

from fastapi.testclient import TestClient
import httpx
import pytest

from atlas.agent_mcp import create_mcp
from atlas.analysis_diagnostics import attach_diagnostics, diagnostic_summary
from atlas.code_tree_adapter import build_graph
from atlas.code_tree_files import _file_imports, complete_file_facts
from atlas.server import create_app
from test_agent_mcp_scope import tool_data
from test_code_tree_pilot import binary
from test_jobs import add_project, wait_for_job


def _graph(root, sources):
    """Complete empty native file inventories using the same byte hashes as the adapter."""
    graph = {'nodes': [], 'edges': [], 'metadata': {}}
    hashes = {}
    for file, source in sources.items():
        data = source.encode('utf-8')
        (root / file).write_bytes(data)
        hashes[file] = sha256(data).hexdigest()
    complete_file_facts(graph, root, hashes)
    attach_diagnostics(graph, dict(version=1, analysisStatus='complete', errorCount=0,
                                   failedFileCount=0, excludedDataCount=0, issues=[],
                                   sourceFileCount=len(sources), processedFileCount=len(sources)))
    return graph


def _names(total):
    """Keep one resolvable local name among external imports."""
    return 'import lib\n' + ''.join(f'import m{i}\n' for i in range(total - 1))


@pytest.mark.parametrize('source,reason', [
    (_names(512), None),
    (_names(513), 'NAME_LIMIT'),
    (('import lib\n#').ljust(1 << 20), None),
    (('import lib\n#').ljust((1 << 20) + 1), 'FILE_SIZE_LIMIT'),
    ('import lib, ' + 'x' * 16381, None),
    ('import lib, ' + 'x' * 16382, 'NAME_LENGTH_LIMIT'),
    ('import lib\nbroken(', 'SYNTAX_ERROR'),
    ('import lib\nfrom ..x import a', 'INVALID_IMPORT'),
], ids=['512', '513', '1MiB', '1MiB+1', '16384', '16385', 'syntax', 'relative'])
def test_import_boundaries_preserve_extraction_counters(tmp_path, source, reason):
    """A missing import is a relation issue, independent of successful file extraction."""
    graph = _graph(tmp_path, {'a.py': source, 'lib.py': 'pass'})
    summary = diagnostic_summary(graph)
    coverage = summary['coverage']['relationCoverage']
    assert summary['coverage']['programExtractionStatus'] == 'complete'
    assert summary['failedFileCount'] == summary['errorCount'] == 0
    assert coverage['relation'] == 'python-import'
    assert coverage['status'] == summary['analysisStatus'] == ('partial' if reason else 'complete')
    if reason:
        assert not graph['edges']
        assert coverage['reasonCounts'] == {reason: 1}
        issue, = coverage['issues']
        assert issue['file'] == 'a.py' and issue['code'] == reason
        assert 'зависимост' in coverage['message']
    else:
        assert coverage['affectedFileCount'] == 0 and not coverage['issues']
        edge, = graph['edges']
        assert edge['relation'] == 'python-import'
        assert edge['evidence'] == dict(kind='python-import', line=1,
                                        sourceHash=sha256(source.encode()).hexdigest(),
                                        targetHash=sha256(b'pass').hexdigest())


def test_repeated_sites_stay_distinct_and_empty_files_are_complete(tmp_path):
    """Deduplicate the same target on one line and keep its next appearance."""
    graph = _graph(tmp_path, {'a.py': 'import lib, lib\nimport lib', 'lib.py': '', 'unused.py': 'pass'})
    assert [edge['source_location'] for edge in graph['edges']] == ['L1', 'L2']
    assert diagnostic_summary(graph)['analysisStatus'] == 'complete'


def test_issue_samples_are_bounded_and_safe(tmp_path):
    """Retain exact counts without echoing source text, exception details or the checkout root."""
    sources = {f'file{i}.py': 'import lib\nprivate_data(' for i in range(40)}
    graph = _graph(tmp_path, sources)
    coverage = diagnostic_summary(graph)['coverage']['relationCoverage']
    assert coverage['reasonCounts'] == {'SYNTAX_ERROR': 40}
    assert coverage['affectedFileCount'] == 40 and coverage['truncated']
    assert 0 < len(coverage['issues']) <= 8
    data = json.dumps(coverage, ensure_ascii=False)
    assert len(data.encode()) < 8192
    assert 'private_data' not in data and str(tmp_path) not in data


def test_shortened_paths_keep_the_file_anchor_and_healthy_imports(tmp_path):
    """A failure in a long path cannot hide the original file ID or another module's edge."""
    path = 'long' * 45 + '.py'
    graph = _graph(tmp_path, {path: _names(513), 'lib.py': 'pass', 'a.py': 'import lib'})
    coverage = diagnostic_summary(graph)['coverage']['relationCoverage']
    issue, = coverage['issues']
    assert issue['fileTruncated'] and len(issue['file']) == 160
    assert next(n['file'] for n in graph['nodes'] if n['id'] == issue['sourceNodeId']) == path
    edge, = graph['edges']
    assert edge['source_file'] == 'a.py'


def test_utf16_import_does_not_look_like_an_empty_utf8_module(tmp_path):
    """The native provider accepts UTF-16, while the lexical fallback supports only UTF-8."""
    data = 'import lib'.encode('utf-16')
    (tmp_path / 'a.py').write_bytes(data)
    assert _file_imports(tmp_path, 'a.py', sha256(data).hexdigest()) == ((), 'UNSUPPORTED_ENCODING')


@pytest.mark.parametrize('extra', [0, 1])
def test_limit_counts_distinct_edges_and_stops_at_the_first_omission(tmp_path, extra):
    """Use the real 100,000-edge budget and separate known losses from unchecked files."""
    sources = {'lib.py': ''}
    for number in range(200):
        sources[f'site{number:03}.py'] = 'import lib, lib\n' * 500
    sources['tail.py'] = 'import lib\n' * extra
    sources['unchecked.py'] = 'pass'
    graph = _graph(tmp_path, sources)
    coverage = diagnostic_summary(graph)['coverage']['relationCoverage']
    assert len(graph['edges']) == 100_000
    assert graph['edges'][-1]['source_file'] == 'site199.py'
    assert graph['metadata'].get('pythonImportsTruncated', False) == bool(extra)
    if extra:
        assert coverage['status'] == 'partial'
        assert coverage['reasonCounts'] == {'EDGE_LIMIT': 1, 'NOT_SCANNED': 1}
        assert [i['file'] for i in coverage['issues']] == ['tail.py', 'unchecked.py']
    else:
        assert coverage['status'] == 'complete'
        assert coverage['issues'] == []


def test_transient_reads_do_not_poison_the_digest_cache(tmp_path):
    """A missing, then changed source is eligible again as soon as its bytes match."""
    file = tmp_path / 'a.py'
    data = b'import lib'
    digest = sha256(data).hexdigest()
    assert _file_imports(tmp_path, file.name, digest) == ((), 'SOURCE_UNAVAILABLE')
    file.write_bytes(b'private')
    assert _file_imports(tmp_path, file.name, digest) == ((), 'SOURCE_CHANGED')
    file.write_bytes(data)
    assert _file_imports(tmp_path, file.name, digest) == ((('lib', 1),), None)


def test_cached_sites_rebind_after_rename_and_deletion(binary, tmp_path):
    """Replay a warm build and compare target resolution with fresh extraction after changes."""
    root = tmp_path / 'src'
    root.mkdir()
    (root / 'a.py').write_text(_names(513))
    target = root / 'lib.py'
    target.write_text('pass')
    previous = None
    for step in ('cold', 'unchanged', 'fixed', 'renamed', 'deleted'):
        if step == 'fixed':
            (root / 'a.py').write_text('import lib\n')
        elif step == 'renamed':
            target = target.rename(root / 'other.py')
        elif step == 'deleted':
            target.unlink()
        graph = build_graph(root, tmp_path / step, previous_raw=previous)
        fresh = build_graph(root, tmp_path / (step + '-fresh'))
        assert graph['nodes'] == fresh['nodes'] and graph['edges'] == fresh['edges']
        assert diagnostic_summary(graph) == diagnostic_summary(fresh)
        info = graph['metadata']['integration']
        if previous:
            assert info['mode'] == 'update'
        if step == 'unchanged':
            assert info['transfer']['put'] == 0
        partial = step in ('cold', 'unchanged')
        assert diagnostic_summary(graph)['analysisStatus'] == ('partial' if partial else 'complete')
        imports = [edge for edge in graph['edges'] if edge['relation'] == 'python-import']
        assert len(imports) == int(step == 'fixed')
        previous = Path(graph['metadata']['rawGraphPath'])


def _mcp(client, monkeypatch):
    """Route SDK requests through the real Atlas HTTP application without opening a port."""
    original = httpx.AsyncClient

    def dispatch(request):
        """Preserve request paths and bodies, including pinned snapshot IDs."""
        reply = client.request(request.method, str(request.url), content=request.content,
                               headers=request.headers)
        return httpx.Response(reply.status_code, content=reply.content, headers=reply.headers)

    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(**kw, transport=httpx.MockTransport(dispatch)))
    server = create_mcp()

    def invoke(tool, **arguments):
        """Read the same structured response that an agent receives."""
        return tool_data(asyncio.run(server.call_tool(tool, arguments)))

    return invoke


def _wait_for_health(client, base, snapshot_id):
    """Wait for the asynchronous overlay. Searches racing its publication correctly return 409."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        health = client.get(base + '/code-health/refresh').json()
        assert health['snapshotId'] == snapshot_id
        if health['status'] == 'completed':
            return
        time.sleep(0.02)
    pytest.fail(f'Health overlay unavailable: {health}')


def test_published_warning_survives_reopen_and_clears_after_rebuild(binary, tmp_path, monkeypatch):
    """Exercise persisted overview, permanent and temporary MCP including zero-hit searches."""
    root, state = tmp_path / 'src', tmp_path / 'state'
    root.mkdir()
    (root / 'a.py').write_text(_names(513))
    (root / 'lib.py').write_text('pass')
    with TestClient(create_app(state), base_url='http://127.0.0.1:8765') as client:
        client.app.state.store.on_map_used = None  # Keep optional semantic discovery out of this test.
        pid, job = add_project(client, root)
        assert job['status'] == 'completed'
        base = f'/api/projects/{pid}'
        _wait_for_health(client, base, job['id'])
        overview = client.get(base + '/overview', params={'snapshotId': job['id']}).json()
        expected = overview['diagnostics']['relationCoverage']
        assert expected['status'] == 'partial' and expected['reasonCounts'] == {'NAME_LIMIT': 1}
        assert expected['issues'][0]['file'] == 'a.py'

    with TestClient(create_app(state), base_url='http://127.0.0.1:8765') as client:
        client.app.state.store.on_map_used = None
        invoke = _mcp(client, monkeypatch)
        for compact in (True, False):
            result = invoke('search_nodes', projectId=pid, snapshotId=job['id'], query='absent', compact=compact)
            assert result['total'] == 0 and result['analysisStatus'] == 'partial'
            assert result['coverage']['relationCoverage'] == expected
        session = invoke('ensure_checkout_map', checkout=str(root), ownerKey='import-coverage')
        sid = session['sessionId']
        try:
            result = invoke('search_checkout_nodes', sessionId=sid, query='absent', compact=True, waitMs=10000)
            assert result['total'] == 0 and result['analysisStatus'] == 'partial'
            assert result['coverage']['relationCoverage'] == expected
        finally:
            invoke('finish_checkout_map', sessionId=sid)

        (root / 'a.py').write_text('import lib\n')
        new_job = client.post(base + '/rebuild', json={}).json()['job']
        assert wait_for_job(client, new_job['id'])['status'] == 'completed'
        new_id = new_job['id']
        assert new_id != job['id']
        _wait_for_health(client, base, new_id)
        fixed = invoke('search_nodes', projectId=pid, snapshotId=new_id, query='absent', compact=True)
        assert fixed['analysisStatus'] == 'complete'
        current = client.get(base + '/overview', params={'snapshotId': new_id}).json()
        coverage = current['diagnostics']['relationCoverage']
        assert coverage == fixed['coverage']['relationCoverage']
        assert coverage['status'] == 'complete' and not coverage['issues']
        assert client.get(base + '/overview', params={'snapshotId': job['id']}).status_code == 409
