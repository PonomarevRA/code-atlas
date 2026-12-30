"""Offline activation and rollback using real CTI021 builds in private profiles."""
import json
import os
from pathlib import Path
import shutil
import sys

from fastapi.testclient import TestClient
import pytest

from atlas import cli, code_tree_adapter
from atlas.code_tree_install import manage
from atlas.code_tree_native import library_path
from atlas.code_tree_provider import LIBRARY, active_engine, profile_directory, selected_engine
from atlas.process_lock import ProcessLock
from atlas.server import create_app
from test_code_tree_upgrade import legacy, wait_until
from test_jobs import add_project


@pytest.fixture
def package(tmp_path, monkeypatch):
    """Supply the native reader and a CLI with a distinct compatible patch identity."""
    binary = Path(os.environ.get('ATLAS_CODE_TREE_BIN', Path(__file__).resolve().parents[2]
                                / 'code-tree/out/native/code-tree'))
    if not binary.is_file() or sys.platform not in ('darwin', 'linux'):
        pytest.skip('Set ATLAS_CODE_TREE_BIN to a native CTI021 provider')
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('ATLAS_CODE_TREE_BIN', str(binary))
    if code_tree_adapter.check_installation()['index'] != code_tree_adapter.CURRENT_INDEX:
        pytest.skip('These tests require a CTI021 provider')
    folder = tmp_path / 'release'
    folder.mkdir()
    shutil.copy2(library_path(binary, folder), folder / LIBRARY)
    _wrapper(folder, binary, '0.1.5')
    return folder


def _wrapper(folder, binary, version):
    """Simulate a future patch version but delegate real extraction to the host binary."""
    from shlex import quote
    response = json.dumps(dict(version=version, abi=1, index='CTI021'))
    path = folder / 'code-tree'
    path.write_text(f'#!/bin/sh\nif [ "$1" = "--version" ]; then echo {quote(response)}; exit 0; fi\n'
                    f'exec {quote(str(binary))} "$@"\n')
    path.chmod(0o700)


def test_install_restart_and_reset(tmp_path, package):
    """Rebuild a registered map on activation and rollback, preserving its last good revision."""
    root, data = tmp_path / 'src', tmp_path / 'profile'
    root.mkdir()
    (root / 'a.py').write_text('def foo():\n    return 0\n')
    before = manage(data)
    with TestClient(create_app(data), base_url='http://127.0.0.1') as client:
        key, job = add_project(client, root)
        assert job['status'] == 'completed'
    installed = manage(data, install=package)
    assert installed['version'] == '0.1.5' and installed['source'] == 'managed'
    assert installed['engineFingerprint'] != before['engineFingerprint']
    assert manage(tmp_path / 'another') == before
    assert not profile_directory(data).is_relative_to(data)
    assert manage(data, install=package) == installed
    package.rename(tmp_path / 'unmounted')
    previous = job['id']
    for choice in (installed, before):
        app = create_app(data)
        with TestClient(app, base_url='http://127.0.0.1'):
            state = app.state.store
            wait_until(lambda: not state.active_job and state.projects[key]['_codeTreeFingerprint']
                       == choice['engineFingerprint'])
            row = state.projects[key]
            assert row['status'] == 'completed'
            current = Path(row['_graph']).parent
            assert current.name != previous and state.jobs[current.name]['engineUpdate']
            assert (current.parent / previous / 'atlas-graph.json').is_file()
            previous = current.name
        assert active_engine() is None
        if choice is installed:
            reset = manage(data, reset=True)
            assert reset['engineFingerprint'] == before['engineFingerprint']


def test_bad_update_does_not_replace_selection(tmp_path, package):
    """An incompatible CLI, invalid C API, failed write or link must not replace the working pair."""
    data = tmp_path / 'profile'
    manage(data, install=package)
    saved = manage(data)
    binary = Path(os.environ['ATLAS_CODE_TREE_BIN'])
    _wrapper(package, binary, '0.2.0')
    with pytest.raises(code_tree_adapter.CodeTreeError):
        manage(data, install=package)
    _wrapper(package, '/usr/bin/false', '0.1.5')
    with pytest.raises(code_tree_adapter.CodeTreeError):
        manage(data, install=package)
    _wrapper(package, binary, '0.1.5')
    reader = package / LIBRARY
    reader.write_bytes(b'not a library')
    with pytest.raises(ValueError, match='ABI'):
        manage(data, install=package)
    reader.unlink()
    reader.symlink_to(selected_engine(data).library)
    with pytest.raises(ValueError, match='symbolic'):
        manage(data, install=package)
    assert manage(data) == saved
    assert active_engine() is None


def test_no_replacement_during_build_and_no_unverified_load(tmp_path, package):
    """A running server pins its pair. A modified on-disk override fails closed."""
    data = tmp_path / 'profile'
    with ProcessLock(data / 'server.lock'):
        with pytest.raises(RuntimeError, match='Code Atlas'):
            manage(data, install=package)
        assert selected_engine(data) is None
    manage(data, install=package)
    engine = selected_engine(data)
    engine.binary.chmod(0o700)
    engine.binary.write_bytes(b'changed')
    with pytest.raises(ValueError, match='изменилось'):
        selected_engine(data)
    row = legacy(data, tmp_path / 'existing')
    (data / 'projects.json').write_text(json.dumps({row['id']: row}))
    with TestClient(create_app(data), base_url='http://127.0.0.1') as client:
        health = client.get('/api/health').json()
        assert health['codeTreeSource'] == 'default' and '--reset-code-tree' in health['codeTreeWarning']
        assert active_engine() is None
        assert client.get('/api/projects').json()['projects'][0]['snapshotId'] == 'a' * 32
        assert not client.app.state.store.jobs
    assert manage(data, reset=True)['source'] == 'default'
    restored = manage(data, install=package)
    assert restored['engineFingerprint'] == engine.fingerprint()
    assert selected_engine(data) == engine
    assert engine.binary.read_bytes() == (package / 'code-tree').read_bytes()


def test_failed_default_extraction_keeps_working_override(tmp_path, package, monkeypatch):
    """A version-compatible fallback with a broken writer must not remove the good selection."""
    data = tmp_path / 'state'
    managed = manage(data, install=package)
    marker = profile_directory(data) / 'active'
    initial = marker.read_bytes()
    fallback = tmp_path / 'default'
    fallback.mkdir()
    _wrapper(fallback, '/usr/bin/false', '0.1.4')
    monkeypatch.setenv('ATLAS_CODE_TREE_BIN', str(fallback / 'code-tree'))
    monkeypatch.setenv('ATLAS_CODE_TREE_LIB', str(package / LIBRARY))
    assert code_tree_adapter.check_installation()['version'] == '0.1.4'
    with pytest.raises(code_tree_adapter.CodeTreeError):
        manage(data, reset=True)
    assert marker.read_bytes() == initial
    assert manage(data)['engineFingerprint'] == managed['engineFingerprint']


def test_cli_profile_status(tmp_path, package, monkeypatch, capsys):
    """Exercise the standalone flags without opening a window or touching the real profile."""
    def invoke(*args):
        """Run a single CLI maintenance command and parse its JSON response."""
        monkeypatch.setattr(sys, 'argv', ['atlas', '--data-dir', str(tmp_path / 'state'), *args])
        cli.main()
        return json.loads(capsys.readouterr().out)

    assert invoke('--code-tree-status')['source'] == 'default'
    update = invoke('--install-code-tree', str(package))
    assert invoke('--code-tree-status')['engineFingerprint'] == update['engineFingerprint']
    assert invoke('--reset-code-tree')['source'] == 'default'
