"""Opt-in source browser qualification without taking over the user's browser."""

import os
from pathlib import Path
import shutil
import subprocess

import pytest

import test_agent_mcp
from test_agent_mcp import atlas_server


pytestmark = pytest.mark.skipif(
    not os.environ.get("ATLAS_PLAYWRIGHT_MODULE") or not os.environ.get("ATLAS_TEST_CHROMIUM"),
    reason="Isolated browser runtime must be supplied explicitly",
)


def _check_browser(atlas_server, script):
    """Start one opt-in fixture test against the HTTP origin owned by pytest."""
    _, origin = atlas_server
    node = os.environ.get("ATLAS_TEST_NODE") or shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    environment = {**os.environ, "ATLAS_BROWSER_ORIGIN": origin}
    result = subprocess.run(
        [node, str(Path(__file__).with_name(script))],
        env=environment, text=True, capture_output=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"status":"PASS"' in result.stdout


def test_actual_module_analysis_page(atlas_server):
    """Use the real fixture core and clean browser, recording configured artifacts."""
    _check_browser(atlas_server, "browser_module_analysis.mjs")


def test_architecture_module_blocks(request, monkeypatch):
    """Publish one import and enough exports to exercise the interface cursor."""
    original = test_agent_mcp.view_graph

    def blocks_graph():
        """Add facts only to this test's copy of the shared synthetic graph."""
        graph = original()
        graph["edges"].append({"source": "a", "target": "c", "relation": "imports",
                               "confidence": "EXTRACTED", "line": 3})
        for i in range(21):
            graph["nodes"].append({"id": f"helper{i}", "file": "B/Repository.cs", "line": 20 + i,
                                   "label": f"Helper{i}", "kind": "class", "exported": True})
        return graph

    monkeypatch.setattr(test_agent_mcp, "view_graph", blocks_graph)
    # Request the isolated server after choosing this scenario's snapshot.
    _check_browser(request.getfixturevalue("atlas_server"), "browser_module_blocks.mjs")
