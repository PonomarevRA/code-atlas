"""Provider isolation, evidence and Atlas publication contracts for the Code Tree pilot."""
from contextlib import nullcontext
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from atlas import code_tree_adapter as pilot
from atlas import store
from atlas.map_cleanup_inventory import CleanupError, _snapshot_pointers
from atlas.server import create_app
from test_jobs import add_project, wait_for_job


@pytest.fixture
def binary(monkeypatch):
    """Use the configured native CLI and make accidental Graphify use fail the test."""
    default = Path(__file__).resolve().parents[2] / 'code-tree/out/native/code-tree'
    if 'ATLAS_CODE_TREE_BIN' not in os.environ and not default.exists():
        pytest.skip('Set ATLAS_CODE_TREE_BIN to run Code Tree native integration')
    exe = os.environ.get('ATLAS_CODE_TREE_BIN', str(default))
    monkeypatch.setenv('ATLAS_GRAPH_PROVIDER', 'code-tree')
    monkeypatch.setenv('ATLAS_CODE_TREE_BIN', exe)
    monkeypatch.setenv('ATLAS_GRAPHIFY_PYTHON', '/missing-provider')
    return exe


def test_binary_and_output_boundaries(tmp_path, monkeypatch):
    """Never launch a project-owned command or write provider output into sources."""
    root = tmp_path / 'repo'
    root.mkdir()
    monkeypatch.setenv('ATLAS_CODE_TREE_BIN', str(root / 'cli'))
    with pytest.raises(pilot.CodeTreeError, match='outside'):
        pilot.build_graph(root, tmp_path / 'out')
    with pytest.raises(pilot.CodeTreeError, match='separate'):
        pilot.build_graph(root, root / 'out')
    assert not (root / 'out').exists()


def test_default_cli_can_be_discovered_outside_the_project(tmp_path, monkeypatch):
    """Source runs may use an installed CLI, while project-supplied binaries remain blocked."""
    root = tmp_path / 'repo'
    host = tmp_path / 'bin'
    root.mkdir()
    host.mkdir()
    for folder in (root, host):
        binary = folder / 'code-tree'
        binary.touch()
        binary.chmod(0o755)
    monkeypatch.delenv('ATLAS_CODE_TREE_BIN', raising=False)
    monkeypatch.setenv('PATH', str(host))
    assert pilot.executable(root) == str((host / 'code-tree').resolve())
    monkeypatch.setenv('PATH', str(root))
    with pytest.raises(pilot.CodeTreeError, match='outside'):
        pilot.executable(root)


def test_coverage_rejects_extra_inputs():
    """Only a validated export can become a published snapshot."""
    meta = {'providers': {'native-go': {'files': 1, 'errors': 0}}}
    graph = {'metadata': {'codeTree': meta}, 'nodes': [{'file': 'foreign.go'}]}
    for files in ({}, {'own.go': 'abc'}):
        with pytest.raises(pilot.CodeTreeError):
            pilot._check_coverage(graph, files, {})


@pytest.mark.parametrize('version, index, abi, supported', [
    ('0.1.0', 'CTI014', 1, True), ('0.1.0', 'CTI019', 1, True), ('0.1.0', 'CTI020', 1, True),
    ('0.1.0', 'CTI021', 1, True), ('0.1.1', 'CTI021', 1, True), ('0.1.1', 'CTI022', 1, False),
    ('0.1.1', 'CTI021', 2, False), ('0.1.1', 'CTI021', True, False), ('0.2.0', 'CTI021', 1, False),
    ('0.1.2', 'CTI021', 1, True), ('0.1.2', 'CTI020', 1, False), ('0.1.2', 'CTI022', 1, False),
    ('0.1.2', 'CTI021', 2, False), ('0.1.2', 'CTI021', True, False),
    ('0.1.3', 'CTI021', 1, True), ('0.1.3', 'CTI020', 1, False), ('0.1.3', 'CTI022', 1, False),
    ('0.1.3', 'CTI021', 2, False), ('0.1.3', 'CTI021', True, False), ('0.1.4', 'CTI021', 1, True),
    ('0.1.4', 'CTI020', 1, False), ('0.1.4', 'CTI022', 1, False),
    ('0.1.4', 'CTI021', 2, False), ('0.1.4', 'CTI021', True, False),
    ('0.1.5', 'CTI021', 1, True), ('0.1.5', 'CTI020', 1, False), ('0.1.5', 'CTI022', 1, False),
    ('0.1.5', 'CTI021', 2, False), ('0.1.5', 'CTI021', True, False),
    ('0.1.6', 'CTI021', 1, False),
    ('0.1.7', 'CTI021', 1, True), ('0.1.7', 'CTI020', 1, False), ('0.1.7', 'CTI022', 1, False),
    ('0.1.7', 'CTI021', 2, False), ('0.1.7', 'CTI021', True, False), ('0.1.8', 'CTI021', 1, False),
])
def test_native_index_contract(tmp_path, monkeypatch, version, index, abi, supported):
    """Keep the existing provider usable and reject unqualified formats before extraction."""
    info = {'version': version, 'index': index, 'abi': abi}

    def version_process(command, folder, **kwargs):
        """Return the CLI version response through the same bounded reader as a real process."""
        assert command == ['code-tree', '--version']
        return nullcontext(SimpleNamespace(stdout=BytesIO(json.dumps(info).encode())))

    monkeypatch.setattr(pilot, '_worker', version_process)
    if supported:
        assert pilot._version('code-tree', tmp_path) == info
    else:
        with pytest.raises(pilot.CodeTreeError, match='Unsupported Code Tree executable'):
            pilot._version('code-tree', tmp_path)


def test_proof_and_ir_inputs(binary, tmp_path):
    """Check native provider routing without treating general text or logs as source code."""
    if pilot.check_installation()['index'] not in ('CTI019', 'CTI020', 'CTI021'):
        pytest.skip('Requires the CTI019–CTI021 language providers')
    root = tmp_path / 'src'
    root.mkdir()
    sources = {
        'Proof.lean': 'def answer : Nat := 42\n',
        'Proof.agda': 'module Proof where\n',
        'Proof.idr': 'module Proof\n',
        'example.mlir': 'module {\n  func.func @example() {\n    return\n  }\n}\n',
        'example.jit.txt': '; Assembly listing for method App:Main():int (FullOpts)\nG_M000_IG01:\n    ret\n',
    }
    for name, content in sources.items():
        (root / name).write_text(content)
    (root / 'notes.txt').write_text('unrelated text')
    (root / 'example.log').write_text(sources['example.jit.txt'])
    graph = pilot.build_graph(root, tmp_path / 'out')
    meta = graph['metadata']
    assert meta['sourceFileHashes'].keys() == sources.keys()
    providers = meta['codeTree']['providers']
    for language in ('lean', 'agda', 'idris', 'mlir', 'jit'):
        assert providers['native-' + language] == {'files': 1, 'errors': 0}
    assert any(node['file'] == 'Proof.lean' and node['label'] == 'answer' for node in graph['nodes'])


def test_lean_iff_retargets_after_edit(binary, tmp_path):
    """A library-only change must invalidate a projected field on the unchanged consumer."""
    if pilot.check_installation()['index'] != 'CTI021':
        pytest.skip('Quantified Iff projections require CTI021')
    root = tmp_path / 'src'
    root.mkdir()
    (root / 'Core.lean').write_text(
        'structure Iff (a b : Prop) : Prop where\n  intro ::\n  mp : a → b\n  mpr : b → a\n')
    (root / 'Use.lean').write_text('import Lib\ndef useForward := fact.mp\ndef useBack := fact.mpr\n')
    previous = None
    for i, prop in enumerate(('P ↔ ∃ n : Nat, n = n', 'P ∨ Q', 'P ↔ Q')):
        (root / 'Lib.lean').write_text(f'import Core\ntheorem fact : {prop} := sorry\n')
        out = tmp_path / str(i)
        graph = pilot.build_graph(root, out, previous_raw=previous)
        labels = {node['id']: node['label'] for node in graph['nodes']}
        calls = [(labels[edge['source']], labels[edge['target']]) for edge in graph['edges']
                 if edge['relation'] == 'uses' and labels[edge['source']] in {'useForward', 'useBack'}]
        expected = [('useForward', 'mp'), ('useForward', 'fact'), ('useBack', 'mpr'), ('useBack', 'fact')]
        assert sorted(calls) == (sorted(expected) if i != 1 else [])
        if previous:
            info = graph['metadata']['integration']
            assert info['mode'] == 'update'
            assert info['transfer']['put'] == 1 and info['transfer']['unchanged'] == 2
        previous = Path(graph['metadata']['rawGraphPath'])


def test_lean_member_resolution_after_edit(binary, tmp_path):
    """CTI020 must retarget a dotted Lean call without resending its unchanged library."""
    if pilot.check_installation()['index'] not in ('CTI020', 'CTI021'):
        pytest.skip('Typed Lean receivers require CTI020')
    root = tmp_path / 'src'
    root.mkdir()
    (root / 'Lib.lean').write_text(
        'structure Data where\n  n : Nat\ndef Data.double (d : Data) := d.n + d.n\n'
        'structure Other where\n  n : Nat\ndef Other.double (d : Other) := d.n + d.n\n')
    previous = None
    for receiver in ('Data', 'Other'):
        (root / 'Use.lean').write_text(f'import Lib\ndef step (d : {receiver}) := d.double\n')
        graph = pilot.build_graph(root, tmp_path / receiver, previous_raw=previous)
        labels = {node['id']: node['label'] for node in graph['nodes']}
        uses = [labels[edge['target']] for edge in graph['edges']
                if edge['relation'] == 'uses' and labels[edge['source']] == 'step']
        assert sorted(uses) == [receiver, f'{receiver}.double']
        if previous:
            info = graph['metadata']['integration']
            assert info['mode'] == 'update'
            assert info['transfer']['put'] == info['transfer']['unchanged'] == 1
        previous = Path(graph['metadata']['rawGraphPath'])


def test_stream_and_evidence(binary, tmp_path):
    """Keep original byte hashes, explicit coverage and an independently readable CTG."""
    root, out = tmp_path / 'src', tmp_path / 'snapshot'
    root.mkdir()
    source = 'def once(): return 1\ndef twice(): return once() + once()\n'.encode('utf-16')
    (root / 'пример.py').write_bytes(source)
    (root / 'bad.py').write_bytes(b'\x00\x01')
    (root / 'private.dat').write_bytes(b'not source')
    graph = pilot.build_graph(root, out)
    meta = graph['metadata']
    assert meta['sourceFileHashes'] == {'пример.py': sha256(source).hexdigest()}
    diagnostics = meta['analysisDiagnostics']
    assert diagnostics['analysisStatus'] == 'partial' and diagnostics['failedFileCount'] == 1
    assert diagnostics['issues'][0]['path'] == 'bad.py'
    raw = Path(meta['rawGraphPath'])
    assert raw == out / 'code-tree' / 'graph.ctg'
    assert json.loads(subprocess.check_output([binary, 'verify', raw.parent]))['verified']
    assert not list(out.rglob('*.json'))
    calls = [e for e in graph['edges'] if e['relation'] == 'calls']
    assert len(calls) == 2 and calls[0]['column'] != calls[1]['column']


def test_native_errors_are_not_file_counts(tmp_path, binary):
    """The adapter distinguishes native file detail from legacy aggregate counts."""
    root = tmp_path / 'src'
    root.mkdir()
    (root / 'ok.py').write_text('def healthy(): return 1\n')
    (root / 'bad.py').write_text('def f()\n    print(42)\n')
    graph = pilot.build_graph(root, tmp_path / 'out')
    diag = graph['metadata']['analysisDiagnostics']
    assert diag['nativeErrorCount'] > 0 and diag['analysisStatus'] == 'partial'
    if 'diagnostics' in graph['metadata']['codeTree']:
        assert diag['failedFileCount'] == diag['processedFileCount'] == 1
        issue, = diag['issues']
        assert issue['path'] == 'bad.py' and issue['code'] == 'PYTHON_ANALYSIS'
        assert issue['line'] == 1 and issue['column'] == 1
    else:
        assert diag['failedFileCount'] is None and diag['issues'] == []
        assert diag['nativeDetails'] == 'unavailable'
    assert any(node.get('name') == 'healthy' for node in graph['nodes'])


def test_empty_and_failed_native_reader_publish_nothing(tmp_path, binary, monkeypatch):
    """A failed extraction must leave no temporary snapshot behind."""
    root, out = tmp_path / 'src', tmp_path / 'out'
    root.mkdir()
    with pytest.raises(pilot.CodeTreeError, match='no readable'):
        pilot.build_graph(root, out)
    (root / 'ok.py').write_text('def ok(): return 1\n')

    def fail_reader(library, snapshot, **kwargs):
        assert (snapshot / 'graph.ctg').is_file()
        raise ValueError('native verification failed')

    monkeypatch.setattr(pilot, 'read_graph', fail_reader)
    with pytest.raises(ValueError, match='native verification failed'):
        pilot.build_graph(root, out)
    assert not list(out.iterdir())


def test_pilot_http_and_failed_rebuild(tmp_path, binary, monkeypatch):
    """Use Atlas lookup, pin revisions and preserve the old graph after a provider failure."""
    root, state = tmp_path / 'src', tmp_path / 'state'
    root.mkdir()
    (root / 'calc.py').write_text('def leaf(): return 1\ndef caller(): return leaf()\n')
    with TestClient(create_app(data_dir=state), base_url='http://127.0.0.1:8765') as client:
        assert client.get('/api/health').json()['graphProvider'] == 'code-tree'
        assert client.get('/api/integrations/graphify').status_code == 404
        pid, job = add_project(client, root)
        assert job['status'] == 'completed', job
        base = f'/api/projects/{pid}'
        graph = client.get(base + '/graph').json()
        assert graph['metadata']['provider'] == 'Code Tree'
        node = next(n for n in graph['nodes'] if n.get('name') == 'caller')
        for action, params in [('query', {'question': 'leaf'}), ('describe', {'nodeId': node['id']})]:
            response = client.post(base + '/' + action, json=dict(params, snapshotId=job['id']))
            assert response.status_code == 200 and 'leaf' in response.json()['text']
            assert client.post(base + '/' + action, json=dict(params, snapshotId='old')).status_code == 409
        row = json.loads((state / 'projects.json').read_text())[pid]
        _snapshot_pointers(state, pid, row, [])
        raw = Path(row['_rawGraph'])
        with pytest.raises(CleanupError):
            _snapshot_pointers(state, pid, dict(row, _rawGraph=str(raw.parent.parent / 'graph.ctg')), [])
        monkeypatch.setenv('ATLAS_CODE_TREE_BIN', str(root / 'untrusted'))
        failed = client.post(base + '/rebuild', json={}).json()['job']
        assert wait_for_job(client, failed['id'])['status'] == 'failed'
        assert client.get(base + '/graph').json()['metadata']['snapshotId'] == job['id']

    # Reopen the catalog and exercise the complete, read-only cleanup preview.
    from atlas.data_store import DataMapStore
    from atlas.map_cleanup import MapCleanup

    reopened = store.ProjectStore(state)
    data = DataMapStore(state, maintenance=reopened.maintenance)
    cleanup = MapCleanup(reopened, data, reopened.maintenance)
    try:
        selection = [{'kind': 'code', 'id': pid}]
        assert cleanup.preview(selection)['planId']
        (raw.parent / 'notes.txt').write_text('not an owned artifact')
        with pytest.raises(CleanupError):
            cleanup.preview(selection)
    finally:
        cleanup.close()
        data.close()
        reopened.close()


def test_detect_language(tmp_path, binary, monkeypatch):
    """Classify an isolated fragment and verify the corresponding graph after ingestion."""
    root = tmp_path / 'src'
    root.mkdir()
    (root / 'orders.py').write_text('def read():\n    return "SELECT id FROM purchases"\n')
    with TestClient(create_app(data_dir=tmp_path / 'state'), base_url='http://127.0.0.1:8765') as client:
        pid, job = add_project(client, root)
        assert job['status'] == 'completed', job
        base = f'/api/projects/{pid}'
        endpoint = base + '/detect-language'
        result = client.post(endpoint, json={'fragment': 'SELECT id FROM purchases'})
        assert result.status_code == 200, result.text
        assert result.json()['language'] == 'sql' and 0 < result.json()['score'] <= 100
        assert 'purchases' not in result.text
        fragment = {'fragment': '{{ name }}'}
        assert client.post(endpoint, json=fragment).json()['language'] == 'unknown'
        assert client.post(endpoint, json=dict(fragment, context='Jinja2')).json()['language'] == 'jinja'
        assert client.post(endpoint, json={'fragment': '🐈' * 4097}).status_code == 413
        for bad in [{'fragment': 'private\0'}, {'fragment': 12},
                    dict(fragment, context='x(...)'), dict(fragment, extra=True)]:
            response = client.post(endpoint, json=bad)
            assert response.status_code == 422 and 'private' not in response.text
        assert client.post('/api/projects/absent/detect-language', json=fragment).status_code == 404
        monkeypatch.setenv('ATLAS_CODE_TREE_BIN', str(root / 'untrusted'))
        response = client.post(endpoint, json={'fragment': 'private'})
        assert response.status_code == 503 and 'private' not in response.text
        graph = client.get(base + '/graph').json()
        assert graph['metadata']['snapshotId'] == job['id']
        assert any(n['kind'] == 'embedded:sql:table' and n['name'] == 'purchases' for n in graph['nodes'])


def test_native_routes_ignore_retired_provider(tmp_path, monkeypatch):
    """Legacy environment variables cannot select another engine or an external Python."""
    monkeypatch.setenv('ATLAS_GRAPH_PROVIDER', 'graphify')
    with TestClient(create_app(data_dir=tmp_path / 'state'), base_url='http://127.0.0.1') as client:
        assert client.get('/api/health').json()['graphProvider'] == 'code-tree'
        assert any(getattr(r, 'path', '').endswith('/detect-language') for r in client.app.routes)


def _program(graph):
    """Compare declarations and actual directed sites, ignoring snapshot bookkeeping."""
    return graph['nodes'], graph['edges']


def test_incremental_edits_and_cache_identity(tmp_path, binary):
    """Exercise add, rename, retarget, delete and replay without writing the old revision."""
    root = tmp_path / 'root'
    root.mkdir()
    (root / 'leaf.py').write_text('def leaf(): return 1\ndef other(): return 2\n')
    (root / 'entry.py').write_text('from leaf import leaf\ndef call(): return leaf()\n')
    (root / 'extra.py').write_text('def temporary(): return 1\n')
    previous = pilot.build_graph(root, tmp_path / 'first')
    old = Path(previous['metadata']['rawGraphPath'])
    original = {p.name: p.read_bytes() for p in old.parent.iterdir()}
    same = pilot.build_graph(root, tmp_path / 'same', previous_raw=old)
    assert _program(same) == _program(previous)
    integration = same['metadata']['integration']
    assert integration['reader'] == 'c-api' and integration['mode'] == 'update'
    assert integration['transfer'] == dict(put=0, deleted=0, unchanged=3, sourceBytes=0, settingsChanged=False)
    (root / 'entry.py').write_text('from leaf import other\ndef call(): return other()\n')
    (root / 'extra.py').rename(root / 'renamed.py')
    delta = pilot.build_graph(root, tmp_path / 'delta', previous_raw=old)
    cold = pilot.build_graph(root, tmp_path / 'cold')
    assert _program(delta) == _program(cold)
    sent = delta['metadata']['integration']['transfer']
    assert (sent['put'], sent['deleted'], sent['unchanged']) == (2, 1, 1)
    assert {p.name: p.read_bytes() for p in old.parent.iterdir()} == original
    (old.parent / 'atlas.cth').write_bytes(b'damaged')
    fallback = pilot.build_graph(root, tmp_path / 'fallback', previous_raw=old)
    assert fallback['metadata']['integration']['mode'] == 'stream'
    assert _program(fallback) == _program(cold)


def test_configuration_change_matches_cold(tmp_path, binary):
    """Even alphabetically earlier files must see new settings or their removal."""
    root = tmp_path / 'root'
    root.mkdir()
    (root / 'a.ts').write_text('export function run() { return 1; }')
    config = root / 'tsconfig.test.json'
    graph = pilot.build_graph(root, tmp_path / 'base')
    for i, text in enumerate(('{"compilerOptions":{"baseUrl":"src"}}', '{}', None)):
        if text is None:
            config.unlink()
        else:
            config.write_text(text)
        graph = pilot.build_graph(root, tmp_path / f'update{i}', previous_raw=graph['metadata']['rawGraphPath'])
        integration = graph['metadata']['integration']
        assert integration['mode'] == 'update' and integration['transfer']['settingsChanged']
        assert integration['transfer']['put'] == (1 if text is None else 2)
        assert _program(graph) == _program(pilot.build_graph(root, tmp_path / f'cold{i}'))


def test_reopen_and_incremental_publication(tmp_path, binary):
    """Reopen a pilot catalog and resolve the previous generation from the project registry."""
    root, state = tmp_path / 'src', tmp_path / 'state'
    root.mkdir()
    (root / 'a.py').write_text('def one(): return 1\n')
    (root / 'b.py').write_text('def two(): return 2\n')
    with TestClient(create_app(data_dir=state), base_url='http://127.0.0.1:8765') as client:
        pid, job = add_project(client, root)
        assert job['status'] == 'completed'
    (root / 'a.py').write_text('def three(): return 3\n')
    with TestClient(create_app(data_dir=state), base_url='http://127.0.0.1:8765') as client:
        base = f'/api/projects/{pid}'
        job = client.post(base + '/rebuild', json={}).json()['job']
        assert wait_for_job(client, job['id'])['status'] == 'completed'
        graph = client.get(base + '/graph').json()
        integration = graph['metadata']['integration']
        assert integration['mode'] == 'update'
        assert integration['transfer']['put'] == 1
        assert integration['transfer']['unchanged'] == 1
        names = {n.get('name') for n in graph['nodes']}
        assert 'one' not in names and {'two', 'three'} <= names


def test_git_rename_before_staging(tmp_path, binary):
    """A tracked file can be deleted on disk before its removal from the index."""
    root = tmp_path / 'repo'
    root.mkdir()
    subprocess.run(['git', 'init', '-q', str(root)], check=True)
    (root / 'keep.py').write_text('def keep(): pass\n')
    (root / 'before.py').write_text('def renamed(): pass\n')
    subprocess.run(['git', '-C', str(root), 'add', '.'], check=True)
    graph = pilot.build_graph(root, tmp_path / 'first')
    (root / 'before.py').rename(root / 'after.py')
    updated = pilot.build_graph(root, tmp_path / 'second', previous_raw=graph['metadata']['rawGraphPath'])
    meta = updated['metadata']
    assert meta['analysisDiagnostics']['analysisStatus'] == 'complete'
    assert set(meta['sourceFileHashes']) == {'keep.py', 'after.py'}
    assert meta['integration']['transfer']['put'] == meta['integration']['transfer']['deleted'] == 1


def test_restore_other_indexes_with_preserved_times(tmp_path, binary):
    """A different valid graph with identical file sizes cannot be paired with old hashes."""
    root = tmp_path / 'src'
    root.mkdir()
    source = root / 'sample.py'
    source.write_text('def bar():\n    return 1\n')
    before = pilot.build_graph(root, tmp_path / 'first')
    source.write_text('def biz():\n    return 1\n')
    other = pilot.build_graph(root, tmp_path / 'other')
    source.write_text('def bar():\n    return 1\n')
    old = Path(before['metadata']['rawGraphPath'])
    for sidecar in Path(other['metadata']['rawGraphPath']).parent.iterdir():
        if sidecar.name == 'atlas.cth':
            continue
        target = old.parent / sidecar.name
        info = target.stat()
        target.write_bytes(sidecar.read_bytes())
        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
    recovered = pilot.build_graph(root, tmp_path / 'recovered', previous_raw=old)
    assert recovered['metadata']['integration']['mode'] == 'stream'
    assert _program(recovered) == _program(before)


def test_project_alias_moves_both_import_and_call(tmp_path, binary):
    """An unchanged caller must follow its new module even when two exports are identical."""
    root = tmp_path / 'src'
    for package in ('left', 'right'):
        folder = root / package
        folder.mkdir(parents=True)
        (folder / 'leaf.ts').write_text('export function leaf() { return 1; }\n')
    (root / 'caller.ts').write_text("import { leaf } from '@pkg/leaf';\nexport function caller() { return leaf(); }\n")
    previous = None
    for package in ('left', 'right'):
        options = {'baseUrl': '.', 'paths': {'@pkg/*': [package + '/*']}}
        (root / 'tsconfig.json').write_text(json.dumps({'compilerOptions': options}))
        graph = pilot.build_graph(root, tmp_path / package, previous_raw=previous)
        targets = {n['id']: n['file'] for n in graph['nodes']}
        resolved = [(e['relation'], targets[e['target']]) for e in graph['edges']
                    if e['relation'] in ('calls', 'imports') and targets[e['source']] == 'caller.ts']
        assert sorted(resolved) == [('calls', package + '/leaf.ts'), ('imports', package + '/leaf.ts')]
        previous = graph['metadata']['rawGraphPath']
    assert graph['metadata']['integration']['mode'] == 'update'
    assert _program(graph) == _program(pilot.build_graph(root, tmp_path / 'cold'))


def test_configured_library_must_be_external(tmp_path, binary, monkeypatch):
    """Never load a library provided by the target even if the CLI itself is trusted."""
    root = tmp_path / 'repo'
    root.mkdir()
    library = root / 'custom.so'
    library.write_bytes(b'untrusted')
    monkeypatch.setenv('ATLAS_CODE_TREE_LIB', str(library))
    with pytest.raises(ValueError, match='outside'):
        pilot.build_graph(root, tmp_path / 'out')


def test_staged_native_provider_routes(binary, tmp_path):
    """Verify named, compound and content-dependent inputs with the actual native parser."""
    if pilot.check_installation()['index'] != 'CTI021':
        pytest.skip('Requires CTI021 language providers')
    from atlas.sandbox_launcher import stage
    root = tmp_path / 'source'
    root.mkdir()
    sources = {
        'setup.in': '#!/usr/bin/env bash\nfunction prepare() { echo ok; }\n',
        'sdkconfig.defaults.esp32': 'CONFIG_IDF_TARGET="esp32"\n',
        'chart/templates/NOTES.txt': '{{ .Values.message }}\n',
        'demo.abi.json': '[{"type":"function","name":"read","inputs":[],"outputs":[]}]',
        'demo.evm.hex': '0x6001600055',
        'lookup.xqm': 'module namespace local = "urn:local"; declare function local:twice($n) { $n * 2 };',
        'design.scad': 'module block() { cube(10); }\nblock();\n',
        'chapter.asciidoc': '= Chapter\n\n== Section\n',
        'view.twig': '{% block content %}{{ user.name }}{% endblock %}',
        'ui.pegjs': 'start = "a"\n',
        'build.xml': '<project name="demo"><target name="compile"/></project>',
        'test.c++': 'int add(int x) { return x + 1; }\n',
    }
    for name, content in sources.items():
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(content)
    (root / 'not-shell.in').write_text('data')
    copy = tmp_path / 'staged'
    assert stage(root, copy) == len(sources)
    native = pilot.build_graph(copy, tmp_path / 'out')['metadata']
    assert native['sourceFileHashes'].keys() == sources.keys()
    providers = ('shell', 'esp-idf', 'helm', 'evm-abi', 'evm-bytecode', 'xquery',
                 'openscad', 'asciidoc', 'twig', 'peg', 'ant', 'cpp')
    assert native['codeTree']['providers'] == {
        'native-' + provider: {'files': 1, 'errors': 0} for provider in providers}


def test_staged_1c_calls_and_queries(binary, tmp_path):
    """Exercise Cyrillic identifiers, a query inside BSL, separate queries and OneScript."""
    if pilot.check_installation()['index'] != 'CTI021':
        pytest.skip('Requires CTI021 language providers')
    from atlas.sandbox_launcher import stage
    root = tmp_path / 'src'
    root.mkdir()
    query = 'ВЫБРАТЬ Ссылка ИЗ Справочник.Клиенты'
    module = ('Функция Удвоить(Значение) Экспорт\n    Возврат Значение + Значение;\nКонецФункции\n'
              'Процедура Проверить() Экспорт\n    Сумма = Удвоить(10);\n    Запрос = Новый Запрос;\n'
              f'    Запрос.Текст = "{query}";\nКонецПроцедуры\n')
    (root / 'Модуль.bsl').write_text(module, encoding='utf-8-sig')
    (root / 'run.os').write_text('Процедура Запуск() Экспорт\nКонецПроцедуры\nЗапуск();\n', encoding='utf-8')
    for suffix in ('1cquery', '1cq', 'sdbl'):
        (root / f'list.{suffix}').write_text(query, encoding='utf-8')
    copy = tmp_path / 'staged'
    assert stage(root, copy) == 5
    graph = pilot.build_graph(copy, tmp_path / 'out')
    assert graph['metadata']['codeTree']['providers'] == {
        'native-bsl': {'files': 1, 'errors': 0}, 'native-oscript': {'files': 1, 'errors': 0},
        'native-1cquery': {'files': 3, 'errors': 0}}
    nodes = {node['id']: node for node in graph['nodes']}
    calls, reads = set(), set()
    for edge in graph['edges']:
        source, target = nodes[edge['source']], nodes[edge['target']]
        if edge['relation'] == 'calls':
            calls.add((source['label'], target['label']))
        if edge['relation'] == 'reads' and target['label'] == 'Справочник.Клиенты':
            reads.add(source['file'])
    assert ('Проверить()', 'Удвоить()') in calls
    assert ('<script>', 'Запуск()') in calls
    assert reads == {'Модуль.bsl', 'list.1cquery', 'list.1cq', 'list.sdbl'}


def test_replay_requests_fresh_inputs_and_resets_capture(tmp_path, monkeypatch, binary):
    """Only status 75 on update triggers one clean stream. Never publish the rejected capture."""
    from atlas.prepared_sources import SourceCapture

    root = tmp_path / 'source'
    root.mkdir()
    (root / 'a.py').write_bytes(b'a = 1')
    prior = pilot.build_graph(root, tmp_path / 'prior')
    (root / 'a.py').write_bytes(b'a = 2')
    real = pilot.subprocess.Popen
    commands = []

    def replay_update(command, **kwargs):
        """Simulate an engine without the previous header bytes."""
        import sys
        commands.append(command[1])
        if command[1] == 'update':
            command = [sys.executable, '-c', 'import sys; sys.stdin.buffer.read(); sys.exit(75)']
        return real(command, **kwargs)

    monkeypatch.setattr(pilot.subprocess, 'Popen', replay_update)
    capture = SourceCapture(max_files=1, max_bytes=5)
    result = pilot.build_graph(root, tmp_path / 'second', previous_raw=prior['metadata']['rawGraphPath'],
                               capture=capture)
    assert commands.count('stream') == commands.count('update') == 1
    assert result['metadata']['integration']['replayed']
    assert capture.snapshot.files == (('a.py', b'a = 2'),)
