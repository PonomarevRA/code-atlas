"""Exercise the frozen provider selection independently of a developer installation."""

import importlib.util
import os
from pathlib import Path
import sys

import pytest


def _runtime():
    """Load the hook without requiring PyInstaller or a real native build."""
    source = Path(__file__).resolve().parents[1] / 'packaging/code_tree_runtime.py'
    spec = importlib.util.spec_from_file_location('atlas_pilot_hook', source)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    return hook


def test_pilot_workers_use_only_bundled_pair(tmp_path, monkeypatch):
    """An incomplete bundle fails before touching the environment, even with a CLI on PATH."""
    hook = _runtime()
    directory = tmp_path / 'ct-pilot'
    directory.mkdir()
    binary = directory / 'code-tree'
    binary.touch()
    for key in ('ATLAS_GRAPH_PROVIDER', 'ATLAS_CODE_TREE_BIN', 'ATLAS_CODE_TREE_LIB'):
        monkeypatch.setenv(key, 'external')
    with pytest.raises(RuntimeError, match='Missing bundled'):
        hook.configure_provider(tmp_path)
    assert os.environ['ATLAS_GRAPH_PROVIDER'] == 'external'
    library = directory / ('libcodetree.dylib' if sys.platform == 'darwin' else 'libcodetree.so')
    library.touch()
    hook.configure_provider(tmp_path)
    assert os.environ['ATLAS_GRAPH_PROVIDER'] == 'code-tree'
    assert os.environ['ATLAS_CODE_TREE_BIN'] == str(binary)
    assert os.environ['ATLAS_CODE_TREE_LIB'] == str(library)


def test_native_build_only_accepts_code_tree(tmp_path, monkeypatch):
    """Require a complete native pair on supported hosts and reject retired providers."""
    packaging = Path(__file__).resolve().parents[1] / 'packaging'
    monkeypatch.syspath_prepend(str(packaging))
    spec = importlib.util.spec_from_file_location('atlas_packaging_build_test', packaging / 'build.py')
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)

    root = tmp_path / 'code-atlas'
    pair = tmp_path / 'code-tree/out/native'
    pair.mkdir(parents=True)
    (pair / 'code-tree').touch()
    with pytest.raises(ValueError, match='Build Code Tree'):
        build.code_tree_directory(root, {}, 'darwin')
    (pair / 'libcodetree.dylib').touch()
    assert build.code_tree_directory(root, {}, 'darwin') == pair.resolve()
    with pytest.raises(ValueError, match='ATLAS_BUILD_GRAPH_PROVIDER'):
        build.code_tree_directory(root, {'ATLAS_BUILD_GRAPH_PROVIDER': 'graphify'}, 'darwin')
    with pytest.raises(ValueError, match='macOS or Linux'):
        build.code_tree_directory(root, {}, 'win32')
