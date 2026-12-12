"""Regression coverage for paths jumping off screen after a stale pointer gesture."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_graph_pointer_lifecycle():
    """Exercise actual GraphView listeners and SVG scene replacement with deterministic pointers."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for frontend checks")
    result = subprocess.run(
        [node, str(Path(__file__).with_name("test_graph_pointer_lifecycle.mjs"))],
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "Graph pointer lifecycle" in result.stdout
