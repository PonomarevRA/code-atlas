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
