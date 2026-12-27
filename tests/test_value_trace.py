"""Pinned HTTP and MCP value-flow queries never use an unrelated or stale source."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import time

from mcp.server.fastmcp.exceptions import ToolError
from fastapi.testclient import TestClient
import pytest

from atlas.agent_mcp import create_mcp
from atlas.api_models import ValueTraceInput
from atlas import code_tree_adapter, code_tree_flow, code_tree_incremental, value_trace
from atlas.server import create_app
from test_jobs import add_project

EXAMPLE = """class A {
  static void Show(int? num) { if (num == null) return; }
  static void Relay(int? x) { var n = x; Show(n); }
  static void Safe(int? value) { if (value == null) return; Relay(value); }
  static void Risk(int? value) { Relay(value); }
}
"""
POINT = "Example.cs:2:36"
CONTROLLER = """class Controller {
    public async Task Post(Request request, Store db) {
        var row = await Service.MapAsync(request).ConfigureAwait(false);
        if (row.Num == null) return;
        db.Rows.Add(row);
        await db.SaveChangesAsync();
    }
}
"""
SERVICE = """class Service {
    public static async Task<Row> MapAsync(Request data) {
        var num = data.Items.Where(x => x.Num != null).Select(item => item.Num).FirstOrDefault();
        return await Task.FromResult(new Row { Num = num });
    }
}
"""
GUARD = """class Reader {
    readonly Options options;
    public Reader(Options config) { options = config; }
    public string Read() => options.Num;
    static void Require(string v) { if (v == null) throw new System.Exception(); }
    static void Run(Options input) {
        var service = new Reader(input);
        var value = service.Read();
        Require(value);
        if (value == null) return;
    }
}
class Options { public string Num { get; set; } }
"""


@pytest.fixture
def case(tmp_path, monkeypatch):
    """Publish a real Atlas map, including its original Code Tree sidecars."""
    default = Path(__file__).resolve().parents[2] / 'code-tree/out/native/code-tree'
    if 'ATLAS_CODE_TREE_BIN' not in os.environ and not default.exists():
        pytest.skip('Set ATLAS_CODE_TREE_BIN to run the native integration')
    monkeypatch.setenv('ATLAS_CODE_TREE_BIN', os.getenv('ATLAS_CODE_TREE_BIN', str(default)))
    monkeypatch.setenv('ATLAS_GRAPH_PROVIDER', 'code-tree')
    if code_tree_adapter.check_installation()['index'] not in ('CTI019', 'CTI020', 'CTI021'):
        pytest.skip('C# flow requires CTI019–CTI021')
    root = tmp_path / 'src'
    root.mkdir()
    for name, source in [('Example', EXAMPLE), ('Controller', CONTROLLER), ('Service', SERVICE), ('Reader', GUARD)]:
        (root / (name + '.cs')).write_text(source)
    app = create_app(data_dir=tmp_path / 'state')
    with TestClient(app, base_url='http://127.0.0.1:8765') as client:
        pid, job = add_project(client, root)
        assert job['status'] == 'completed', job
        raw = app.state.store.raw_graph(pid)
        body = {'snapshotId': raw.parent.parent.name, 'points': [POINT]}
        yield client, f'/api/projects/{pid}/trace-value', body, root, raw


def test_flow_origins_budget_and_multiple_points(case):
    """Do not turn partial evidence or exhausted walks into proven null guards."""
    client, url, body, _, _ = case
    result = client.post(url, json={**body, 'points': [POINT, POINT]}).json()
    assert result['snapshotId'] == body['snapshotId']
    assert [r['coverage'] for r in result['trace']['roots']] == ['mixed', 'mixed']
    assert result['trace']['scope'] == 'resolved-calls'
    short = client.post(url, json={**body, 'budget': 1}).json()['trace']
    assert short['status'] == 'budget-exhausted'
    assert short['roots'][0]['coverage'] == 'unknown'
    assert client.post(url, json={**body, 'snapshotId': 'old'}).status_code == 409
    assert client.post(url, json={**body, 'points': ['Example.cs:1:1']}).status_code == 422


def test_interprocedural_field_linq_await_and_guard(case):
    """Trace a request to a candidate write and a constructor value through a helper guard."""
    client, url, body, _, _ = case
    for direction, points in [('forward', ['Controller.cs:2:36']),
                              ('backward', ['Controller.cs:4:17', 'Controller.cs:6:18'])]:
        r = client.post(url, json={**body, 'points': points, 'direction': direction})
        assert r.status_code == 200, r.text
        trace = r.json()['trace']
        relations = {e['relation'] for e in trace['edges']}
        assert {'argument', 'member-write', 'filter', 'project', 'await', 'track', 'flush'} <= relations
        assert any(n.get('candidate') == 'persistence' for n in trace['nodes'])
    trace = client.post(url, json={**body, 'points': ['Reader.cs:10:14'], 'direction': 'both'}).json()['trace']
    assert {'guard-call', 'member-write', 'initialize', 'read'} <= {e['relation'] for e in trace['edges']}
    assert any(n['method'] == 'Reader.Reader(Options)' and n['name'] == 'config' for n in trace['nodes'])
    assert any(n.get('guardCall') for n in trace['nodes'])


def test_strict_source_checks_and_portable_fallback(case, monkeypatch):
    """The portable path must reject a changed dependency even with a cached native session."""
    client, url, body, root, _ = case
    body['points'] = ['Controller.cs:4:17']
    monkeypatch.delattr(os, 'O_NOFOLLOW_ANY', raising=False)
    monkeypatch.setenv('ATLAS_CODE_TREE_VERIFY_SOURCES', '1')
    for _ in range(2):
        assert client.post(url, json=body).json()['trace']['parsedFiles'] >= 2
    monkeypatch.delenv('ATLAS_CODE_TREE_VERIFY_SOURCES')
    now = time.time_ns() + 3_000_000_000
    monkeypatch.setattr(code_tree_incremental, 'time_ns', lambda: now)
    assert client.post(url, json=body).status_code == 200
    source = root / 'Service.cs'
    source.rename(root / 'Hidden.cs')
    source.symlink_to(root / 'Hidden.cs')
    assert client.post(url, json=body).status_code == 409


def test_changed_callee_and_replaced_index_are_rejected(case):
    """Warm state may not cover up stale callees, even if size and mtime match."""
    client, url, body, root, raw = case
    body['points'] = ['Controller.cs:4:17']
    assert client.post(url, json=body).status_code == 200
    source = root / 'Service.cs'
    before = source.stat()
    source.write_text(SERVICE.replace('Where', 'While'))
    os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert client.post(url, json=body).status_code == 409
    source.write_text(SERVICE)
    assert client.post(url, json=body).status_code == 200
    facts = raw.with_name('facts.cti')
    other = facts.rename(root / 'foreign.cti')
    facts.symlink_to(other)
    assert client.post(url, json=body).status_code == 409


@pytest.mark.parametrize('change', [
    {'points': []}, {'points': [POINT] * 65}, {'points': ['../Example.cs:2:36']},
    {'points': ['/src/A.cs:1:1']}, {'points': ['x.cs:0:1']}, {'points': ['a\x00.cs:1:1']},
    {'points': ['Example.cs:2:4294967295']}, {'points': ['Example.cs:4294967295:1']},
    {'direction': 'invalid'}, {'budget': True}, {'budget': 2001}, {'root': '/untrusted'},
])
def test_invalid_requests(change):
    """Invalid coordinates, root overrides and unbounded work fail before native access."""
    with pytest.raises(ValueError):
        ValueTraceInput.model_validate({'snapshotId': 'a', 'points': [POINT], **change})


def test_mcp_trace_is_scoped(monkeypatch):
    """Forward exact pinned points and refuse other projects before loopback HTTP."""
    calls = []

    async def receive(self, method, path, body):
        """Record the request without relying on an installed Atlas version."""
        calls.append((method, path, body))
        return {'snapshotId': body['snapshotId']}

    monkeypatch.setattr('atlas.agent_mcp.LoopbackTransport.request', receive)
    mcp = create_mcp(project_id='one')
    args = {'snapshotId': 'a', 'points': [POINT], 'direction': 'both', 'budget': 42}
    asyncio.run(mcp.call_tool('trace_value', args))
    with pytest.raises(ToolError, match='другому проекту'):
        asyncio.run(mcp.call_tool('trace_value', {**args, 'projectId': 'two'}))
    assert calls == [('POST', '/api/projects/one/trace-value', args)]


def test_native_session_survives_cursor_misses_and_expires(case, monkeypatch):
    """Keep a warm handle on whitespace, rotate it on source edits, then release idle memory."""
    client, url, body, root, _ = case
    now = time.time_ns() + 3_000_000_000
    monkeypatch.setattr(code_tree_incremental, 'time_ns', lambda: now)
    monkeypatch.setattr(code_tree_flow, 'time_ns', lambda: now)
    monkeypatch.delenv('ATLAS_CODE_TREE_VERIFY_SOURCES', raising=False)
    if not code_tree_incremental.source_identity(root, Path('Example.cs')):
        pytest.skip('This filesystem requires full reads on each access')
    traces = value_trace.ValueTraces(client.app.state.store, idle_seconds=10)
    pid = url.split('/')[3]
    request = ValueTraceInput(**body)
    try:
        traces.run(pid, request)
        cached = traces.session
        assert cached is not None
        missed = request.model_copy(update={'points': ['Example.cs:1:1']})
        with pytest.raises(value_trace.StoreError) as err:
            traces.run(pid, missed)
        assert err.value.status == 422 and traces.session is cached
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(traces.run, pid, request) for _ in range(8)]
            assert all(b'"parsedFiles":0' in item.result().body for item in futures)
        (root / 'Example.cs').write_text(EXAMPLE.replace('Risk', 'Also'))
        with pytest.raises(value_trace.StoreError) as stale:
            traces.run(pid, request)
        assert stale.value.status == 409 and traces.session is None
        (root / 'Example.cs').write_text(EXAMPLE)
        traces.run(pid, request)
        assert traces.session is not None
        traces.deadline = time.monotonic() - 1
        traces.timer.cancel()
        traces._expire()
        assert traces.session is None and traces.timer is None
    finally:
        traces.close()


def test_oversized_response_and_snapshot_change_fail_closed(case, monkeypatch):
    """Publication changes and native response limits must not leak partial JSON."""
    client, url, body, _, _ = case
    with monkeypatch.context() as patch:
        patch.setattr(code_tree_flow, '_MAX_JSON', 20)
        assert client.post(url, json=body).status_code == 413

    def replaced(project_id, snapshot_id):
        """Model a rebuild which published a new generation while the native query ran."""
        raise value_trace.StoreError('changed', 409)

    monkeypatch.setattr(client.app.state.store, 'assert_snapshot', replaced)
    response = client.post(url, json=body)
    assert response.status_code == 409 and 'trace' not in response.json()


def test_retired_environment_cannot_disable_native_flow(tmp_path, monkeypatch):
    """Stale provider settings must not hide the trace endpoint on upgrade."""
    monkeypatch.setenv('ATLAS_GRAPH_PROVIDER', 'graphify')
    with TestClient(create_app(data_dir=tmp_path / 'state')) as client:
        assert any(getattr(r, 'path', '').endswith('/trace-value') for r in client.app.routes)
