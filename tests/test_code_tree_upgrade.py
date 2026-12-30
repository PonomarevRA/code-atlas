"""Upgrade real registered maps without touching the old published revision."""
from hashlib import sha256
import json
import os
from pathlib import Path
from threading import Event
import time

from fastapi.testclient import TestClient
import pytest

from atlas import code_tree_adapter, code_tree_upgrade, store
from atlas.code_tree_native import engine_digest
from atlas.code_tree_upgrade import needs_upgrade
from atlas.server import create_app
from test_jobs import add_project
from test_value_trace import EXAMPLE, POINT


def legacy(data, root, kind='graphify'):
    """Create an old Atlas graph with the same registration and pointer layout as the desktop."""
    root.mkdir()
    (root / 'Example.cs').write_text(EXAMPLE)
    project = sha256(str(root).encode()).hexdigest()[:16]
    folder = data / 'maps/projects' / project / ('a' * 32)
    raw = folder / ('graphify-out/graph.json' if kind == 'graphify' else 'code-tree/graph.ctg')
    raw.parent.mkdir(parents=True)
    raw.write_text('{}')
    if kind != 'graphify':
        raw.with_name('facts.cti').write_bytes(b'\x08\0\0\0' + kind.encode())
    graph = folder / 'atlas-graph.json'
    graph.write_text(json.dumps({'nodes': [{'id': 'previous', 'label': 'previous', 'file': 'Example.cs'}],
                                 'edges': [], 'metadata': {'snapshotId': folder.name}}))
    return dict(id=project, path=str(root), name=root.name, status='completed',
                _graph=str(graph), _rawGraph=str(raw))


def wait_until(predicate):
    """Bound the background wait so a stuck queue cannot pass the test."""
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.025)
    pytest.fail('Upgrade job did not finish')


@pytest.fixture
def native(monkeypatch):
    """Use the current provider even when retired variables survive a desktop upgrade."""
    default = Path(__file__).resolve().parents[2] / 'code-tree/out/native/code-tree'
    if 'ATLAS_CODE_TREE_BIN' not in os.environ and not default.exists():
        pytest.skip('Set ATLAS_CODE_TREE_BIN for native upgrade tests')
    monkeypatch.setenv('ATLAS_CODE_TREE_BIN', os.getenv('ATLAS_CODE_TREE_BIN', str(default)))
    monkeypatch.setenv('ATLAS_GRAPH_PROVIDER', 'graphify')
    monkeypatch.setenv('ATLAS_GRAPHIFY_PYTHON', '/missing')
    if code_tree_adapter.check_installation()['index'] != code_tree_adapter.CURRENT_INDEX:
        pytest.skip('Upgrade requires the current Code Tree writer')


def test_automatic_upgrade_fifo_failure_and_restart(tmp_path, native, monkeypatch):
    """A failed first map retains its reader, the second migrates and a restart retries only the first."""
    data = tmp_path / 'state'
    old = legacy(data, tmp_path / 'older')
    cti = legacy(data, tmp_path / 'previous', 'CTI020')
    unavailable = legacy(data, tmp_path / 'missing')
    (tmp_path / 'missing').rename(tmp_path / 'offline')
    rows = [old, unavailable, cti]
    store.write_json(data / 'projects.json', {p['id']: p for p in rows})
    original = {path: path.read_bytes() for path in (Path(p['_graph']) for p in rows)}
    started, resume = Event(), Event()
    order = []
    build = store.build_graph

    def controlled(root, output, **options):
        """Pause the first build and fail it once before the real native extraction."""
        order.append(root.name)
        if len(order) == 1:
            started.set()
            assert resume.wait(10)
            raise RuntimeError('failed once')
        return build(root, output, **options)

    monkeypatch.setattr(store, 'build_graph', controlled)
    app = create_app(data_dir=data)
    with TestClient(app, base_url='http://127.0.0.1:8765') as client:
        try:
            assert started.wait(5)
            assert order == ['older']
            reply = client.post(f"/api/projects/{old['id']}/query",
                                json={'snapshotId': 'a' * 32, 'question': 'previous'})
            assert reply.status_code == 200 and 'previous' in reply.json()['text']
        finally:
            resume.set()
        state = app.state.store
        wait_until(lambda: len(order) == 2 and not state.active_job)
        assert order == ['older', 'previous']
        assert state.projects[old['id']]['status'] == 'failed'
        assert state.projects[old['id']]['_graph'] == old['_graph']
        assert state.projects[unavailable['id']]['_graph'] == unavailable['_graph']
        current = state.projects[cti['id']]
        assert current['status'] == 'completed' and current['_graph'] != cti['_graph']
        with Path(current['_rawGraph']).with_name('facts.cti').open('rb') as facts:
            assert facts.read(10) == b'\x08\0\0\0CTI021'
        pin = Path(current['_graph']).parent.name
        endpoint = f"/api/projects/{cti['id']}/trace-value"
        assert client.post(endpoint, json={'snapshotId': 'a' * 32, 'points': [POINT]}).status_code == 409
        trace = client.post(endpoint, json={'snapshotId': pin, 'points': [POINT]}).json()['trace']
        assert trace['roots'][0]['coverage'] == 'mixed'

    app = create_app(data_dir=data)
    with TestClient(app, base_url='http://127.0.0.1:8765'):
        state = app.state.store
        wait_until(lambda: len(order) == 3 and not state.active_job)
        assert state.projects[old['id']]['status'] == 'completed'
        assert state.projects[cti['id']]['_graph'] == current['_graph']
    assert order == ['older', 'previous', 'older']
    assert all(p.read_bytes() == content for p, content in original.items())


@pytest.mark.parametrize('kind,expected', [('graphify', True), ('CTI014', True), ('CTI019', True),
                                            ('CTI020', True), ('CTI021', False), ('CTI022', False), ('CTI01', False),
                                            ('CTI000', False), ('bad', False)])
def test_owned_layout_and_header_only(tmp_path, kind, expected):
    """Unknown and future indexes, arbitrary paths and data-map directories must not queue work."""
    data = tmp_path / 'state'
    row = legacy(data, tmp_path / 'source', kind)
    assert needs_upgrade(data, row) is expected
    assert not needs_upgrade(data, {**row, '_rawGraph': '/other/graphify-out/graph.json'})
    assert not needs_upgrade(data, {**row, '_graph': '/other/atlas-graph.json'})
    if kind == 'graphify':
        assert needs_upgrade(data, {**row, '_rawGraph': None})


def test_registry_failure_keeps_published_map(tmp_path, native, monkeypatch):
    """A completed extractor must not replace the live pointer if the registry cannot commit."""
    data = tmp_path / 'state'
    original = legacy(data, tmp_path / 'source')
    key = original['id']
    registry = data / 'projects.json'
    write = store.write_json
    write(registry, {key: original})
    rejected = Event()

    def reject_publication(path, payload):
        """Simulate a storage error only at the final atomic replacement."""
        if path == registry and payload[key]['_graph'] != original['_graph']:
            rejected.set()
            raise OSError('storage full')
        write(path, payload)

    monkeypatch.setattr(store, 'write_json', reject_publication)
    app = create_app(data_dir=data)
    with TestClient(app, base_url='http://127.0.0.1:8765') as client:
        state = app.state.store
        wait_until(lambda: rejected.is_set() and not state.active_job)
        assert state.projects[key]['status'] == 'failed'
        assert state.projects[key]['_graph'] == original['_graph']
        assert json.loads(registry.read_text())[key]['_graph'] == original['_graph']
        reply = client.post(f'/api/projects/{key}/query',
                            json={'snapshotId': 'a' * 32, 'question': 'previous'})
        assert reply.status_code == 200 and 'previous' in reply.json()['text']


def test_pair_identity_is_content_based(tmp_path):
    """Changing either half invalidates the key. Moving the same bytes does not."""
    cli, reader = tmp_path / 'code-tree', tmp_path / 'reader'
    cli.write_bytes(b'writer')
    reader.write_bytes(b'reader')
    first = engine_digest(cli, reader)
    cli = cli.rename(tmp_path / 'new-path')
    assert engine_digest(cli, reader) == first
    cli.write_bytes(b'WRITER')
    assert engine_digest(cli, reader) != first
    cli.write_bytes(b'writer')
    reader.write_bytes(b'READER')
    assert engine_digest(cli, reader) != first


@pytest.mark.parametrize('previous', [None, 'older-pair'])
def test_same_format_refreshes_once(tmp_path, native, monkeypatch, previous):
    """A same-version replacement or pre-marker map rebuilds once, from the sources."""
    root, data = tmp_path / 'source', tmp_path / 'state'
    root.mkdir()
    (root / 'Example.cs').write_text(EXAMPLE)
    app = create_app(data_dir=data)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        key, job = add_project(client, root)
        assert job['status'] == 'completed'
    registry = data / 'projects.json'
    rows = json.loads(registry.read_text())
    old_graph = Path(rows[key]['_graph'])
    original = old_graph.read_bytes()
    initial = rows[key]['_codeTreeFingerprint']
    if previous is None:
        del rows[key]['_codeTreeFingerprint']
        store.write_json(registry, rows)
        expected = initial
    else:
        # Change only the identity seen by both the queue and the real extraction.
        changed = sha256(b'new provider').digest()
        for module in (code_tree_adapter, code_tree_upgrade):
            monkeypatch.setattr(module, 'engine_digest', lambda *_: changed)
        expected = changed.hex()

    modes = []
    build = store.build_graph

    def record(*args, **kwargs):
        """Check the actual provider transfer, including the incremental manifest."""
        graph = build(*args, **kwargs)
        modes.append(graph['metadata']['integration']['mode'])
        return graph

    monkeypatch.setattr(store, 'build_graph', record)
    for _ in range(2):
        app = create_app(data_dir=data)
        with TestClient(app, base_url='http://127.0.0.1'):
            state = app.state.store
            state.executor.submit(lambda: None).result(timeout=10)
            wait_until(lambda: not state.active_job)
            row = state.projects[key]
            assert row['status'] == 'completed' and row['_codeTreeFingerprint'] == expected
            assert Path(row['_graph']) != old_graph
            assert old_graph.read_bytes() == original
    assert modes == ['stream']
