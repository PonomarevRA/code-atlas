"""Single-file updates are visible only to the editor that selects the checked revision."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import os
from pathlib import Path
from threading import Event

from fastapi.testclient import TestClient
import pytest

from atlas import editor_index
from atlas.server import create_app
from test_jobs import add_project

EDITOR = {'X-Atlas-Editor': 'vscode'}
SOURCE = """class A {
    public static int Core(int value) { return Leaf(value); }
    static int Leaf(int value) { return value; }
}
"""
CHANGED = SOURCE.replace('class A {', 'class A {\n    static int Caller(int n) { return Core(n); }')


def body(snapshot, source, filename='A.cs'):
    """Pin the address to the exact saved bytes expected by VS Code."""
    return dict(file=filename, snapshotId=snapshot, expectedSourceHash=sha256(source.encode()).hexdigest())


@pytest.fixture
def project(tmp_path, monkeypatch):
    """Exercise the CLI, ABI, storage boundary and routes on a real registered fixture."""
    default = Path(__file__).resolve().parents[2] / 'code-tree/out/native/code-tree'
    if 'ATLAS_CODE_TREE_BIN' not in os.environ and not default.exists():
        pytest.skip('Set ATLAS_CODE_TREE_BIN to exercise editor updates')
    monkeypatch.setenv('ATLAS_CODE_TREE_BIN', os.getenv('ATLAS_CODE_TREE_BIN', str(default)))
    root = tmp_path / 'project'
    root.mkdir()
    (root / 'A.cs').write_text(SOURCE)
    (root / 'B.cs').write_text('class B {}')
    app = create_app(tmp_path / 'data')
    with TestClient(app, base_url='http://127.0.0.1') as client:
        project_id, job = add_project(client, root)
        assert job['status'] == 'completed', job
        raw = app.state.store.raw_graph(project_id)
        yield client, f'/api/projects/{project_id}/', root, raw.parent.parent.name, raw


def listed(client, headers=EDITOR):
    """Read the revision the extension will actually see on its next request."""
    return client.get('/api/projects', headers=headers).json()['projects'][0]['snapshotId']


def test_live_calls_flow_undo_and_published_isolation(project):
    """Rebind on insert, keep both directions, reject stale reads and restore original calls."""
    client, prefix, root, original, raw = project
    digest = sha256(raw.read_bytes()).digest()
    url = prefix + 'editor-update'
    (root / 'A.cs').write_text(CHANGED)
    result = client.post(url, json=body(original, CHANGED), headers=EDITOR).json()
    assert result['status'] == 'updated' and result['put'] == result['incremental']['parsed'] == 1
    live = result['snapshotId']
    assert live == listed(client) != original == listed(client, {})
    assert client.post(url, json=body(original, CHANGED), headers=EDITOR).status_code == 409
    same = client.post(url, json=body(live, CHANGED), headers=EDITOR).json()
    assert same['status'] == 'unchanged' and same['snapshotId'] == live and same['put'] == 0
    position = dict(body(live, CHANGED), line=3, view='compact', depth=1)
    calls = client.post(prefix + 'position-dependencies', json=position, headers=EDITOR).json()
    assert calls['status'] == 'resolved'
    assert {n['label'] for n in calls['nodes']} == {'.Core()', '.Leaf()', '.Caller()'}
    assert {e['source_location'] for e in calls['edges']} == {'L2', 'L3'}
    assert client.post(prefix + 'position-dependencies', json=position).status_code == 409
    trace = dict(snapshotId=live, points=['A.cs:3:32'], direction='both')
    response = client.post(prefix + 'trace-value', json=trace, headers=EDITOR)
    assert response.status_code == 200 and response.json()['snapshotId'] == live
    (root / 'A.cs').write_text(SOURCE)
    restored = client.post(url, json=body(live, SOURCE), headers=EDITOR).json()
    assert restored['restoredBase'] and restored['put'] == 0
    assert client.post(prefix + 'trace-value', json=trace, headers=EDITOR).status_code == 409
    after = dict(body(restored['snapshotId'], SOURCE), line=2, view='compact', depth=1)
    calls = client.post(prefix + 'position-dependencies', json=after, headers=EDITOR).json()
    assert {n['label'] for n in calls['nodes']} == {'.Core()', '.Leaf()'}
    assert sha256(raw.read_bytes()).digest() == digest and listed(client, {}) == original


def test_editor_requires_current_member_and_verified_engine(project):
    """A client cannot submit source, escape the project, or update a damaged index."""
    client, prefix, root, original, raw = project
    url = prefix + 'editor-update'
    valid = body(original, SOURCE)
    for headers in ({}, {**EDITOR, 'Origin': 'http://127.0.0.1'}):
        assert client.post(url, json=valid, headers=headers).status_code == 403
    for change in ({'file': '../A.cs'}, {'file': 'D:\\A.cs'}, {'file': 'A.props'},
                   {'source': SOURCE}, {'expectedSourceHash': 'short'}):
        assert client.post(url, json={**valid, **change}, headers=EDITOR).status_code == 422
    assert client.post(url, json={**valid, 'file': 'Other.cs'}, headers=EDITOR).status_code == 404
    assert client.post(url, json=body(original, CHANGED), headers=EDITOR).status_code == 409
    (root / 'A.cs').unlink()
    (root / 'A.cs').symlink_to(root / 'B.cs')
    assert client.post(url, json=body(original, 'class B {}'), headers=EDITOR).status_code == 409
    raw.with_name('atlas.cth').write_bytes(b'changed')
    conflict = client.post(url, json=valid, headers=EDITOR)
    assert conflict.status_code == 409 and conflict.json()['code'] == 'editor_rebuild_required'
    assert listed(client) == original


def test_save_race_never_exposes_candidate(project, monkeypatch):
    """The project list remains responsive and a second edit invalidates an in-flight PUT."""
    client, prefix, root, original, _ = project
    started, finish = Event(), Event()
    real = editor_index._update

    def blocked(*args):
        """Pause after parsing and before validating the input a second time."""
        stats = real(*args)
        started.set()
        assert finish.wait(5)
        return stats

    monkeypatch.setattr(editor_index, '_update', blocked)
    (root / 'A.cs').write_text(CHANGED)
    with ThreadPoolExecutor(2) as executor:
        future = executor.submit(client.post, prefix + 'editor-update',
                                 json=body(original, CHANGED), headers=EDITOR)
        try:
            assert started.wait(5)
            assert executor.submit(listed, client).result(timeout=2) == original
            (root / 'A.cs').write_text(SOURCE)
        finally:
            finish.set()
        assert future.result().status_code == 409
    assert listed(client) == original


def test_two_files_do_not_undo_each_other(project):
    """An exact undo can return to the published graph only after all deltas are undone."""
    client, prefix, root, revision, _ = project
    for filename, source, restore in [('A.cs', CHANGED, False), ('B.cs', 'class B { int n; }', False),
                                      ('A.cs', SOURCE, False), ('B.cs', 'class B {}', True)]:
        (root / filename).write_text(source)
        result = client.post(prefix + 'editor-update', headers=EDITOR,
                             json=body(revision, source, filename)).json()
        assert result.get('restoredBase', False) == restore and result['status'] == 'updated'
        revision = result['snapshotId']


def test_publication_retires_the_private_revision(project):
    """A new Atlas build always wins over a temporary editor revision."""
    client, prefix, root, original, _ = project
    (root / 'A.cs').write_text(CHANGED)
    response = client.post(prefix + 'editor-update', json=body(original, CHANGED), headers=EDITOR)
    live = response.json()['snapshotId']
    _, job = add_project(client, root)
    assert job['status'] == 'completed'
    current = listed(client)
    assert current == listed(client, {}) and current not in (original, live)
    late = client.post(prefix + 'editor-update', json=body(live, CHANGED), headers=EDITOR)
    assert late.status_code == 409
    same = client.post(prefix + 'editor-update', json=body(current, CHANGED), headers=EDITOR)
    assert same.json()['status'] == 'unchanged'


@pytest.mark.parametrize('extension,source,caller', [
    ('py', 'def core():\n    return 1\n', 'def caller():\n    return core()\n'),
    ('ts', 'function core() { return 1; }\n', 'function caller() { return core(); }\n'),
    ('js', 'function core() { return 1; }\n', 'function caller() { return core(); }\n'),
])
def test_editor_position_other_sources(project, extension, source, caller):
    """An existing module can gain an incoming call without rebuilding Atlas."""
    client, prefix, root, _, _ = project
    filename = 'entry.' + extension
    file = root / filename
    file.write_text(source)
    _, job = add_project(client, root)
    assert job['status'] == 'completed'
    file.write_text(source + caller)
    result = client.post(prefix + 'editor-update', headers=EDITOR,
                         json=body(listed(client), source + caller, filename)).json()
    assert result['status'] == 'updated'
    position = dict(body(result['snapshotId'], source + caller, filename), line=1, view='compact', depth=1)
    response = client.post(prefix + 'position-dependencies', json=position, headers=EDITOR)
    calls = response.json()
    assert calls['status'] == 'resolved', calls
    assert {n['label'].lstrip('.') for n in calls['nodes']} == {'core()', 'caller()'}
    assert calls['edges'][0]['target'] == calls['anchorId']


def test_pressure_recycles_clean_views_only(project, monkeypatch):
    """Eviction must not silently forget a saved change when another project opens."""
    from atlas import editor_graph
    monkeypatch.setattr(editor_graph, '_MAX_ACTIVE_PROJECTS', 1)
    client, prefix, root, original, _ = project
    other = root.parent / 'other'
    other.mkdir()
    (other / 'A.cs').write_text(SOURCE)
    other_id, job = add_project(client, other)
    assert job['status'] == 'completed'
    other_url = f'/api/projects/{other_id}/editor-update'
    (root / 'A.cs').write_text(CHANGED)
    change = client.post(prefix + 'editor-update', headers=EDITOR, json=body(original, CHANGED))
    live = change.json()['snapshotId']
    other_body = body(job['id'], SOURCE)
    assert client.post(other_url, headers=EDITOR, json=other_body).status_code == 429
    (root / 'A.cs').write_text(SOURCE)
    undone = client.post(prefix + 'editor-update', headers=EDITOR, json=body(live, SOURCE))
    assert undone.json()['restoredBase']
    assert client.post(other_url, headers=EDITOR, json=other_body).json()['status'] == 'unchanged'


@pytest.mark.parametrize('route', ['position-dependencies', 'trace-value'])
def test_editor_rejects_base_during_and_after_other_file_update(project, monkeypatch, route):
    """The unchanged anchor hash cannot establish freshness after a caller was added."""
    from atlas import position_context_api, value_trace

    client, prefix, root, original, _ = project
    body_at_base = (dict(body(original, SOURCE), line=2, view='compact', depth=1)
                    if route == 'position-dependencies' else
                    dict(snapshotId=original, points=['A.cs:2:32'], direction='both'))
    target, name = ((position_context_api, 'read_position_context') if route == 'position-dependencies'
                    else (value_trace.ValueTraces, 'run'))
    # The health overlay can publish immediately after the test job completes.
    for _ in range(3):
        response = client.post(prefix + route, json=body_at_base, headers=EDITOR)
        if response.status_code != 409:
            break
    assert response.status_code == 200, response.text
    read = getattr(target, name)
    started, finish = Event(), Event()

    def delayed(*args, **kwargs):
        """Pause the base reader after computing the response but before handing it back."""
        result = read(*args, **kwargs)
        started.set()
        assert finish.wait(5)
        return result

    monkeypatch.setattr(target, name, delayed)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(client.post, prefix + route, json=body_at_base, headers=EDITOR)
        try:
            assert started.wait(5)
            source = 'class B { static int Cross(int n) { return A.Core(n); } }'
            (root / 'B.cs').write_text(source)
            response = client.post(prefix + 'editor-update', headers=EDITOR,
                                   json=body(original, source, 'B.cs'))
            assert response.status_code == 200
            live = response.json()['snapshotId']
        finally:
            finish.set()
        assert future.result().status_code == 409
    assert client.post(prefix + route, json=body_at_base, headers=EDITOR).status_code == 409
    assert client.post(prefix + route, json=body_at_base).status_code == 200
    live_body = {**body_at_base, 'snapshotId': live}
    response = client.post(prefix + route, json=live_body, headers=EDITOR)
    assert response.status_code == 200 and response.json()['snapshotId'] == live
    if route == 'position-dependencies':
        assert {node['label'] for node in response.json()['nodes']} == {'.Core()', '.Leaf()', '.Cross()'}
