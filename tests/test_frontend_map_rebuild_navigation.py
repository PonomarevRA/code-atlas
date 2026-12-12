"""Regression for rebuild completion racing with an entrypoint execution path."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_map_rebuild_preserves_entry_path():
    """Run the real path request, completion policy and explicit accept action."""
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required for the frontend regression')
    result = subprocess.run([node, str(Path(__file__).with_name('test_map_rebuild_navigation.mjs'))],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert 'explicit apply PASS' in result.stdout
