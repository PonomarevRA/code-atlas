"""Exercise trusted extension workspaces with a real Atlas server and Chromium."""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from test_agent_mcp import atlas_server


@pytest.mark.skipif(
    not os.environ.get("ATLAS_PLAYWRIGHT_MODULE") or not os.environ.get("ATLAS_TEST_CHROMIUM"),
    reason="Isolated browser runtime must be supplied explicitly",
)
def test_extension_workspaces_in_atlas(atlas_server, tmp_path):
    """Activate one exact SDK fixture in the isolated data directory and drive the UI."""
    _, origin = atlas_server
    package = tmp_path / "state" / "mods" / "workspace-fixture"
    package.mkdir(parents=True, exist_ok=True)
    (package / "mod.json").write_text(json.dumps({
        "apiVersion": 1, "id": "workspace-fixture", "name": "Workspace fixture",
        "version": "1.0.0", "frontend": "mod.js",
    }), encoding="utf-8")
    (package / "mod.js").write_text("""
export function activate(api) {
  const report = window.workspaceFixture = { releases: 0, aborted: 0, failed: null };
  api.registerWorkspace({ id: 'review', label: 'Обзор расширения', mount({ document, signal, getScope }) {
    const element = document.createElement('p');
    element.id = 'workspace-fixture-output';
    element.textContent = getScope().projectId ?? 'Нет проекта';
    signal.addEventListener('abort', () => report.aborted++, { once: true });
    return { element, dispose() { report.releases++; } };
  } });
  api.registerWorkspace({ id: 'broken', label: 'Область с ошибкой', mount({ signal }) {
    report.failed = signal;
    throw new Error('Fixture mount failed');
  } });
}
""", encoding="utf-8")
    node = os.environ.get("ATLAS_TEST_NODE") or shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    environment = {**os.environ, "ATLAS_BROWSER_ORIGIN": origin}
    result = subprocess.run(
        [node, str(Path(__file__).with_name("browser_extension_workspaces.mjs"))],
        env=environment, text=True, capture_output=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"status":"PASS"' in result.stdout
