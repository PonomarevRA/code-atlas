"""The optional source handoff must not change Code Tree input or publication rules."""

from dataclasses import FrozenInstanceError, replace
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import time

import pytest

from atlas import code_tree_adapter as adapter
from atlas import code_tree_incremental as incremental
from atlas.prepared_sources import PreparedSources, SourceCapture


def scan(root, names, *, capture=None, previous=None, truncated=False):
    """Collect the ordinary manifest, diagnostics and CTSTREAM1 frames for comparison."""
    stream = BytesIO()
    inventory = {'files': names, 'truncated': truncated}
    records, diagnostics = adapter._send_files(stream, root, inventory, previous, capture=capture)
    return records, diagnostics, stream.getvalue()


def test_capture_retains_original_bytes_in_stream_order(tmp_path, monkeypatch):
    """Source filters, settings order, byte identity and diagnostics match the standard scan."""
    monkeypatch.setenv('ATLAS_CODE_TREE_VERIFY_SOURCES', '1')
    files = {'пример.py': 'def value(): return 5'.encode('utf-16'),
             'empty.py': b'', 'tsconfig.json': b'{}', 'notes.txt': b'excluded',
             'private.asc': b'-----BEGIN PGP PRIVATE KEY BLOCK-----'}
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    names = list(files)
    baseline = scan(tmp_path, names)
    capture = SourceCapture(max_files=3, max_bytes=baseline[1]['sourceScan']['readBytes'])
    assert capture.snapshot is capture.error is None
    original = incremental._read_regular_file
    reads = {}

    def record_read(root, path, limit, **kwargs):
        """Fail if a filtered file is opened or if the capture opens a second descriptor."""
        name = path.as_posix()
        assert name != 'notes.txt' and name not in reads
        reads[name] = original(root, path, limit, **kwargs)
        return reads[name]

    monkeypatch.setattr(incremental, '_read_regular_file', record_read)
    assert scan(tmp_path, names, capture=capture) == baseline
    snapshot = capture.snapshot
    assert isinstance(snapshot, PreparedSources)
    assert snapshot.root == tmp_path and isinstance(snapshot.files, tuple)
    assert tuple(name for name, _ in snapshot.files) == ('tsconfig.json', 'пример.py', 'empty.py')
    assert snapshot.source_bytes == sum(len(data) for _, data in snapshot.files)
    for name, data in snapshot.files:
        assert data is reads[name] and data == files[name]
    with pytest.raises(FrozenInstanceError):
        snapshot.source_bytes = 0
    assert 'tsconfig.json' not in repr(snapshot)


def test_reuse_and_reread_use_current_manifest(tmp_path, monkeypatch):
    """Reuse a metadata hit, retain a same-digest reread, replace changed bytes and drop deletions."""
    initial = {'hit.py': b'x=1', 'same.py': b'y=2', 'edit.py': b'z=3', 'gone.py': b'w=4'}
    for name, data in initial.items():
        (tmp_path / name).write_bytes(data)
    first = SourceCapture()
    previous, _, _ = scan(tmp_path, list(initial), capture=first)
    hit = (1, 2, 3, 4, 5, 6)
    previous['hit.py'] = replace(previous['hit.py'], identity=hit)
    monkeypatch.setattr(adapter, 'source_identity', lambda root, path: hit if path.name == 'hit.py' else None)
    (tmp_path / 'edit.py').write_bytes(b'z=5')
    (tmp_path / 'gone.py').unlink()
    second = SourceCapture(previous=first.snapshot)
    read_input = adapter._read_input
    reads = {}

    def track(root, path):
        """Prove the reread with an unchanged digest is used even when it generates no PUT."""
        assert path.name not in reads and path.name != 'hit.py'
        data, record = read_input(root, path)
        reads[path.name] = data
        return data, record

    monkeypatch.setattr(adapter, '_read_input', track)
    names = ['edit.py', 'same.py', 'hit.py']
    records, diag, _ = scan(tmp_path, names, previous=previous, capture=second)
    assert diag['sourceScan'] == {'reused': 1, 'read': 2, 'readBytes': 6}
    assert diag['transfer']['deleted'] == diag['transfer']['put'] == 1
    assert list(records) == [name for name, _ in second.snapshot.files] == names
    data = dict(second.snapshot.files)
    assert data['hit.py'] is dict(first.snapshot.files)['hit.py']
    assert data['same.py'] is reads['same.py']
    assert data['edit.py'] == b'z=5'


def test_missing_or_unverified_previous_never_falls_back_to_disk(tmp_path, monkeypatch):
    """Refuse metadata hits without a matching root, path, immutable bytes and manifest digest."""
    name, data = 'input.py', b'x = 1'
    identity = (1, 2, 3, 4, 5, 6)
    record = incremental.SourceRecord(sha256(data).hexdigest(), identity)
    monkeypatch.setattr(adapter, 'source_identity', lambda *_: identity)
    monkeypatch.setattr(adapter, '_read_input', lambda *_: pytest.fail('unexpected read'))
    baseline = scan(tmp_path, [name], previous={name: record})
    snapshot = PreparedSources(tmp_path, ((name, data),), len(data))
    for previous in (None, replace(snapshot, root=tmp_path / 'foreign'),
                     replace(snapshot, files=(('else.py', data),)),
                     replace(snapshot, files=((name, b'wrong'),)),
                     replace(snapshot, files=((name,),)),
                     replace(snapshot, files=((name, data), (name, data))),
                     replace(snapshot, files=((name, bytearray(data)),))):
        capture = SourceCapture(previous=previous)
        assert scan(tmp_path, [name], previous={name: record}, capture=capture) == baseline
        assert capture.snapshot is None and capture.error == 'missing-or-mismatched-input'


@pytest.mark.parametrize('limits,reason', [
    ({'max_files': 1}, 'file-limit'),
    ({'max_bytes': 5}, 'byte-limit'),
])
def test_capture_limits_leave_analysis_intact(tmp_path, limits, reason):
    """Discard a prefix on overflow while still streaming all sources."""
    names = ['one.py', 'two.py']
    for name in names:
        (tmp_path / name).write_bytes(b'x=1')
    capture = SourceCapture(**limits)
    assert scan(tmp_path, names, capture=capture) == scan(tmp_path, names)
    assert capture.snapshot is None and capture.error == reason


@pytest.mark.parametrize('invalid', [-1, True, None, 1.5])
def test_invalid_limits(invalid):
    """Reject invalid budgets before any scan."""
    with pytest.raises(ValueError):
        SourceCapture(max_bytes=invalid)
    with pytest.raises(ValueError):
        SourceCapture(max_files=invalid)


def test_failed_input_or_incomplete_inventory_drops_capture(tmp_path):
    """Partial scans and duplicate inventory names cannot supply an ambiguous snapshot."""
    (tmp_path / 'valid.py').write_bytes(b'x=1')
    (tmp_path / 'link.py').symlink_to(tmp_path / 'valid.py')
    (tmp_path / 'bad:name.py').write_bytes(b'y=2')
    for names, truncated, reason in [
        (['valid.py'], True, 'incomplete-analysis'),
        (['valid.py', 'link.py'], False, 'incomplete-analysis'),
        (['valid.py', 'valid.py'], False, 'invalid-or-duplicate-path'),
        (['bad:name.py'], False, 'invalid-or-duplicate-path'),
    ]:
        capture = SourceCapture()
        baseline = scan(tmp_path, names, truncated=truncated)
        assert scan(tmp_path, names, capture=capture, truncated=truncated) == baseline
        assert capture.snapshot is None and capture.error == reason


def test_reusing_capture_clears_old_snapshot_even_on_early_error(tmp_path):
    """A second request never sees the previous result through the same capture object."""
    (tmp_path / 'ok.py').write_bytes(b'pass')
    capture = SourceCapture()
    scan(tmp_path, ['ok.py'], capture=capture)
    assert capture.snapshot is not None
    with pytest.raises(adapter.CodeTreeError, match='separate'):
        adapter.build_graph(tmp_path, tmp_path / 'out', capture=capture)
    assert capture.snapshot is None and capture.error == 'capture-already-used'


def test_broken_stream_cannot_publish(tmp_path):
    """Even a failed final frame must leave no complete-looking result."""
    capture = SourceCapture()
    (tmp_path / 'ok.py').write_bytes(b'pass')

    class BrokenStream(BytesIO):
        """Simulate a native process exiting after it reads the last source."""

        def write(self, chunk):
            """Observe the capture before every write, then fail the final frame."""
            assert capture.snapshot is None
            if chunk == b'END\n':
                raise BrokenPipeError
            return super().write(chunk)

    with pytest.raises(BrokenPipeError):
        adapter._send_files(BrokenStream(), tmp_path, {'files': ['ok.py'], 'truncated': False}, capture=capture)
    assert capture.snapshot is None and capture.error == 'analysis-failed'


@pytest.fixture
def native_project(tmp_path, monkeypatch):
    """Use the same optional native installation as the adapter integration suite."""
    binary = Path(__file__).resolve().parents[2] / 'code-tree/out/native/code-tree'
    if 'ATLAS_CODE_TREE_BIN' not in os.environ and not binary.exists():
        pytest.skip('Set ATLAS_CODE_TREE_BIN to test the native provider')
    monkeypatch.setenv('ATLAS_CODE_TREE_BIN', os.environ.get('ATLAS_CODE_TREE_BIN', str(binary)))
    root = tmp_path / 'source'
    root.mkdir()
    (root / 'ok.py').write_bytes(b'def value(): return 123\n')
    return root


def test_build_graph_publishes_after_native_success(native_project, tmp_path, monkeypatch):
    """Keep raw bytes out of graph metadata and wait until Atlas has saved the manifest."""
    capture = SourceCapture()
    save_manifest = adapter.save_manifest

    def save(*args, **kwargs):
        """Ensure source bytes cannot be consumed before the graph is durable."""
        assert capture.snapshot is None
        return save_manifest(*args, **kwargs)

    monkeypatch.setattr(adapter, 'save_manifest', save)
    graph = adapter.build_graph(native_project, tmp_path / 'out', capture=capture)
    snapshot = capture.snapshot
    assert snapshot.root == native_project.resolve()
    assert snapshot.files == (('ok.py', b'def value(): return 123\n'),)
    hashes = {name: sha256(data).hexdigest() for name, data in snapshot.files}
    assert graph['metadata']['sourceFileHashes'] == hashes
    assert 'def value(): return 123' not in json.dumps(graph['metadata'])


def test_native_partial_and_failure_never_publish(native_project, tmp_path, monkeypatch):
    """Native diagnostics and a reader exception both suppress the optional handoff."""
    (native_project / 'bad.py').write_text('def f()\n    print(42)\n')
    partial = SourceCapture()
    graph = adapter.build_graph(native_project, tmp_path / 'partial', capture=partial)
    assert graph['metadata']['analysisDiagnostics']['analysisStatus'] == 'partial'
    assert partial.snapshot is None and partial.error == 'incomplete-analysis'
    failed = SourceCapture()

    def fail(*args, **kwargs):
        """Fail after the worker has accepted the entire stream."""
        assert failed.snapshot is None
        raise ValueError('native read failed')

    monkeypatch.setattr(adapter, 'read_graph', fail)
    with pytest.raises(ValueError, match='native read failed'):
        adapter.build_graph(native_project, tmp_path / 'failed', capture=failed)
    assert failed.snapshot is None and failed.error == 'analysis-failed'


def test_native_incremental_capture_uses_prior_objects(native_project, tmp_path, monkeypatch):
    """An incremental native build with a read cache still needs explicit prior source bytes."""
    if not incremental._CAN_STAT:
        pytest.skip('Requires descriptor-relative POSIX metadata')
    monkeypatch.delenv('ATLAS_CODE_TREE_VERIFY_SOURCES', raising=False)
    monkeypatch.setattr(incremental, 'time_ns', lambda: time.time_ns() + 2_000_000_000)
    cache = adapter.GraphReadCache()
    initial = SourceCapture()
    graph = adapter.build_graph(native_project, tmp_path / 'first', read_cache=cache, capture=initial)
    base = graph['metadata']['rawGraphPath']
    monkeypatch.setattr(adapter, '_read_input', lambda *_: pytest.fail('unexpected source read'))
    update = SourceCapture(previous=initial.snapshot)
    result = adapter.build_graph(native_project, tmp_path / 'update', read_cache=cache,
                                 previous_raw=base, capture=update)
    assert result['metadata']['integration']['sourceScan'] == {'read': 0, 'readBytes': 0, 'reused': 1}
    assert update.snapshot.files[0][1] is initial.snapshot.files[0][1]
    missing = SourceCapture()
    result = adapter.build_graph(native_project, tmp_path / 'missing', read_cache=cache,
                                 previous_raw=base, capture=missing)
    assert result['metadata']['analysisDiagnostics']['analysisStatus'] == 'complete'
    assert missing.snapshot is None and missing.error == 'missing-or-mismatched-input'
