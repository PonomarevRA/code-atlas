"""Regression for path ownership over outstanding window operations."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_frontend_path_navigation_ownership():
    """Old history/search responses and late entry catalogues cannot redraw a path."""
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required for frontend checks')
    result = subprocess.run([node, str(Path(__file__).with_name('test_path_navigation_ownership.mjs'))],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert 'late catalogue repaint PASS' in result.stdout
