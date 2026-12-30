"""Source manifest reuse detects edits without opening unchanged input files."""

from hashlib import sha256
from io import BytesIO
import os
import time

import pytest

from atlas import code_tree_adapter as pilot
from atlas import code_tree_incremental as incremental


@pytest.fixture
def stable_times(monkeypatch):
    """Advance only the timestamp guard clock, preserving actual filesystem metadata."""
    if not incremental._CAN_STAT:
        pytest.skip('Requires descriptor-relative POSIX metadata')
    monkeypatch.delenv('ATLAS_CODE_TREE_VERIFY_SOURCES', raising=False)
    monkeypatch.setattr(incremental, 'time_ns', lambda: time.time_ns() + 2_000_000_000)


def _scan(root, names, previous=None):
    """Collect stream bytes and metadata without launching the CLI."""
    stream = BytesIO()
    sources, diagnostics = pilot._send_files(
        stream, root, {'files': names, 'truncated': False}, previous,
    )
    return sources, diagnostics, stream.getvalue()


def test_noop_uses_digest_and_go_hint_without_opening_sources(tmp_path, monkeypatch, stable_times):
    """Go factory recovery candidates survive a no-op scan across persisted snapshots."""
    root = tmp_path / 'source'
    root.mkdir()
    go_file = 'with\nnewline.go'
    data = b'package fixture\nfunc factory() func() int { return func() int { return 1 } }\n'
    (root / go_file).write_bytes(data)
    before, diagnostics, _ = _scan(root, [go_file])
    assert diagnostics['goFactoryFiles'] == [go_file]
    assert diagnostics['sourceScan'] == {'reused': 0, 'read': 1, 'readBytes': len(data)}
    snapshot = tmp_path / 'maps' / 'cold' / 'code-tree'
    snapshot.mkdir(parents=True)
    for name in incremental._ARTIFACTS:
        (snapshot / name).write_bytes(name.encode())
    incremental.save_manifest(snapshot, root, before)
    base, previous = incremental.base_snapshot(
        snapshot / 'graph.ctg', snapshot.parent.parent / 'next', root,
    )
    assert base == snapshot
    assert previous == before
    monkeypatch.setattr(incremental, '_read_regular_file', lambda *_a, **_kw: pytest.fail('unexpected source read'))
    after, diagnostics, frames = _scan(root, [go_file], previous)
    assert after == before
    assert diagnostics['goFactoryFiles'] == [go_file]
    assert diagnostics['sourceScan'] == {'reused': 1, 'read': 0, 'readBytes': 0}
    assert frames == b'CTSTREAM1\nEND\n'


@pytest.mark.parametrize('replace', [False, True])
def test_edit_with_restored_mtime_is_read(tmp_path, stable_times, replace):
    """An edit and an inode replacement both invalidate the captured metadata."""
    source = tmp_path / 'input.py'
    source.write_bytes(b'x = 1')
    initial = source.stat()
    previous, _, _ = _scan(tmp_path, [source.name])
    victim = source.with_suffix('.tmp') if replace else source
    victim.write_bytes(b'x = 2')
    os.utime(victim, ns=(initial.st_atime_ns, initial.st_mtime_ns))
    if replace:
        victim.replace(source)
    assert source.stat().st_mtime_ns == initial.st_mtime_ns
    after, diagnostics, frames = _scan(tmp_path, [source.name], previous)
    assert after[source.name].digest == sha256(b'x = 2').hexdigest()
    assert diagnostics['sourceScan'] == {'reused': 0, 'read': 1, 'readBytes': 5}
    assert b'PUT 8 5\ninput.pyx = 2' in frames


def test_config_change_replays_sources_even_on_metadata_match(tmp_path, stable_times):
    """Configuration still precedes source frames and forces a dependent reread."""
    config = tmp_path / 'tsconfig.json'
    body = tmp_path / 'a.ts'
    config.write_text('{}')
    body.write_text('export const value = 1')
    names = [body.name, config.name]
    previous, _, _ = _scan(tmp_path, names)
    config.write_text('{"compilerOptions":{"baseUrl":"src"}}')
    _, diagnostics, frames = _scan(tmp_path, names, previous)
    assert diagnostics['transfer']['settingsChanged'] is True
    assert diagnostics['sourceScan']['read'] == 2
    assert frames.index(b'tsconfig.json') < frames.index(b'a.tsexport')


def test_symlink_replacement_cannot_reuse_source(tmp_path, stable_times):
    """Reject cached metadata and omit a tracked path once its directory becomes a symlink."""
    directory = tmp_path / 'source'
    directory.mkdir()
    (directory / 'input.py').write_bytes(b'x = 1')
    name = 'source/input.py'
    previous, _, _ = _scan(tmp_path, [name])
    directory.rename(tmp_path / 'other')
    directory.symlink_to(tmp_path / 'other', target_is_directory=True)
    after, diagnostics, frames = _scan(tmp_path, [name], previous)
    assert after == {}
    assert diagnostics['sourceScan']['reused'] == 0
    assert diagnostics['failedFileCount'] == 1
    assert b'DEL 15 0\nsource/input.py' in frames


def test_legacy_manifest_rehashes_before_admitting_identity(tmp_path, stable_times):
    """Old hashes seed the native index without admitting unverified file metadata."""
    path = tmp_path / 'old.py'
    path.write_bytes(b'x = 1')
    records = sha256(b'x = 1').digest() + b'old.py\0'
    legacy = incremental._decode_paths(records, version_two=False)
    assert legacy == {'old.py': incremental.SourceRecord(sha256(b'x = 1').hexdigest())}
    entries, diagnostics, frames = _scan(tmp_path, [path.name], legacy)
    assert entries[path.name].identity is not None
    assert diagnostics['sourceScan'] == {'reused': 0, 'read': 1, 'readBytes': 5}
    assert frames == b'CTSTREAM1\nEND\n'


def test_invalid_records_reject_incremental_base(tmp_path):
    """A structurally invalid manifest fails closed even if its checksum matches."""
    root = tmp_path / 'source'
    root.mkdir()
    snapshot = tmp_path / 'maps' / 'old' / 'code-tree'
    snapshot.mkdir(parents=True)
    for name in incremental._ARTIFACTS:
        (snapshot / name).write_bytes(b'base')
    invalid = incremental._FORMAT + incremental._RECORD.pack(b'0' * 32, 8, *([0] * 6)) + b'a.py\0'
    (snapshot / 'atlas.cth').write_bytes(incremental._stamp(snapshot, root, invalid) + invalid)
    assert incremental.base_snapshot(
        snapshot / 'graph.ctg', snapshot.parent.parent / 'next', root,
    ) == (None, {})


def test_engine_change_invalidates_same_format_cache(tmp_path):
    """Different parser rules cannot inherit facts from an older executable."""
    root = tmp_path / 'source'
    root.mkdir()
    snapshot = tmp_path / 'maps' / 'old' / 'code-tree'
    snapshot.mkdir(parents=True)
    for name in incremental._ARTIFACTS:
        (snapshot / name).write_bytes(b'base')
    sources = {'a.py': incremental.SourceRecord(sha256(b'x = 1').hexdigest())}
    incremental.save_manifest(snapshot, root, sources, engine=b'first')
    raw = snapshot / 'graph.ctg'
    next_snapshot = snapshot.parent.parent / 'next'
    assert incremental.base_snapshot(raw, next_snapshot, root, engine=b'first') == (snapshot, sources)
    assert incremental.base_snapshot(raw, next_snapshot, root, engine=b'second') == (None, {})


def test_fresh_source_has_no_cache_identity(tmp_path, monkeypatch):
    """Guard a freshly edited file against filesystem timestamp races."""
    path = tmp_path / 'input.py'
    path.write_bytes(b'x = 1')
    monkeypatch.setattr(incremental, 'time_ns', lambda: path.stat().st_ctime_ns)
    before, _, _ = _scan(tmp_path, [path.name])
    assert before[path.name].identity is None
    _, diagnostics, _ = _scan(tmp_path, [path.name], before)
    assert diagnostics['sourceScan'] == {'reused': 0, 'read': 1, 'readBytes': 5}


def test_change_during_read_cannot_seed_cached_identity(tmp_path, monkeypatch, stable_times):
    """Use both descriptor observations to detect a write racing with content capture."""
    path = tmp_path / 'input.py'
    path.write_bytes(b'x = 1')

    def racing_read(root, relative, limit, *, observe):
        """Simulate an edit between the final byte read and the final fstat."""
        file = root / relative
        before = file.stat()
        data = file.read_bytes()
        file.write_bytes(b'x = 20')
        observe(before, file.stat())
        return data

    monkeypatch.setattr(incremental, '_read_regular_file', racing_read)
    data, identity = incremental.read_fenced_source(tmp_path, path.relative_to(tmp_path), 1024)
    assert data == b'x = 1'
    assert identity is None


def test_explicit_verification_bypasses_manifest_metadata(tmp_path, monkeypatch, stable_times):
    """A content-verification run reads the input even when the unchanged cache can be reused."""
    path = tmp_path / 'input.py'
    path.write_bytes(b'x = 1')
    before, _, _ = _scan(tmp_path, [path.name])
    assert before[path.name].identity is not None
    monkeypatch.setenv('ATLAS_CODE_TREE_VERIFY_SOURCES', '1')
    after, diagnostics, frames = _scan(tmp_path, [path.name], before)
    assert after[path.name].identity is None
    assert diagnostics['sourceScan'] == {'reused': 0, 'read': 1, 'readBytes': 5}
    assert frames == b'CTSTREAM1\nEND\n'


def test_content_probes_protect_the_stream_and_remove_stale_symbols(tmp_path):
    """A shell template may turn into plain configuration, and a document into a key."""
    shell = '#!/usr/bin/env bash\necho ok\n'.encode('utf-16')
    scene = b'BLENDER-v300\0\xff'
    inputs = {'setup.in': shell, 'scene.blend': scene, 'guide.asc': b'= Introduction',
              'misc.in': b'#!/usr/bin/python3\n', 'config.in': b'#!\n/bin/sh',
              'docs.lean': b'def foo := 1', 'sdkconfig.defaults.pem': b'private'}
    for name, data in inputs.items():
        (tmp_path / name).write_bytes(data)
    before, diagnostics, frames = _scan(tmp_path, list(inputs))
    assert before.keys() == {'setup.in', 'scene.blend', 'guide.asc', 'docs.lean'}
    assert diagnostics['failedFileCount'] == 0
    assert shell in frames and scene in frames and b'private' not in frames
    assert pilot.has_code_inputs({'files': ['setup.in']}, tmp_path)

    (tmp_path / 'setup.in').write_bytes(b'@PLACEHOLDER@')
    (tmp_path / 'guide.asc').write_bytes(b'-----BEGIN PGP PRIVATE KEY BLOCK-----')
    after, diagnostics, frames = _scan(tmp_path, list(inputs), before)
    assert after.keys() == {'scene.blend', 'docs.lean'}
    assert diagnostics['transfer']['deleted'] == 2
    assert frames == b'CTSTREAM1\nDEL 9 0\nguide.ascDEL 8 0\nsetup.inEND\n'
    assert not pilot.has_code_inputs({'files': ['guide.asc', 'setup.in']}, tmp_path)


@pytest.mark.parametrize('encoding', ['utf-8', 'utf-8-sig', 'utf-16', 'utf-32'])
def test_template_probe_checks_interpreter_boundary(tmp_path, encoding):
    """A truncated non-shell interpreter would abort even unrelated Lean inputs."""
    from atlas.sandbox_launcher import stage
    root = tmp_path / 'src'
    root.mkdir()
    (root / 'ok.lean').write_bytes(b'def answer := 42')
    unit = len(' '.encode(encoding)) - len(''.encode(encoding))
    padding = (256 - len('#!/bin/sh'.encode(encoding))) // unit
    head = '#!' + ' ' * padding + '/bin/sh'
    assert len(head.encode(encoding)) == 256
    (root / 'good.in').write_bytes((head + '\necho ok').encode(encoding))
    (root / 'bad.in').write_bytes((head + 'x\n').encode(encoding))
    names = ['ok.lean', 'good.in', 'bad.in']
    assert stage(root, tmp_path / 'copy') == 2
    sources, diagnostics, _ = _scan(root, names)
    assert sources.keys() == {'ok.lean', 'good.in'}
    assert diagnostics['failedFileCount'] == 0
