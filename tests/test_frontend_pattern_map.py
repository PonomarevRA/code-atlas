"""Run pure pattern physics, viewport and asynchronous sector regressions in the normal test suite."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_pattern_frontend_contracts():
    """Node verifies real numerical buffers, cache provenance, cancellation and bounded sector selection."""
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required for pattern-map verification')
    result = subprocess.run([node, '--test', str(Path(__file__).with_name('test_pattern_map.mjs')),
                             str(Path(__file__).with_name('test_pattern_highlight.mjs'))],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
