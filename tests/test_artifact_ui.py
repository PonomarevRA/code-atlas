"""Opt-in browser checks with synthetic responses and a real isolated DLL/PDB catalog."""

from hashlib import sha256
import os
from pathlib import Path
import shutil
import socket
import subprocess
from threading import Thread
import time

import pytest
import uvicorn

from atlas import store
from atlas.server import create_app
from test_jobs import fake_build


pytestmark = pytest.mark.skipif(
    not os.environ.get('ATLAS_PLAYWRIGHT_MODULE') or not os.environ.get('ATLAS_TEST_CHROMIUM'),
    reason='Supply a local browser and Playwright module to run isolated browser checks',
)
ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / 'tools' / 'Atlas.Artifacts'
PROJECT = '0123456789abcdef'


def run_browser(script, **env):
    """Run an isolated test without borrowing browser state, network services or user catalogs."""
    node = os.environ.get('ATLAS_TEST_NODE') or shutil.which('node')
    if not node:
        pytest.skip('Node.js unavailable')
    result = subprocess.run([node, str(Path(__file__).with_name(script))], cwd=ROOT, timeout=110,
                            capture_output=True, text=True, env={**os.environ, **env})
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'PASS' in result.stdout
    print(result.stdout.strip())


def test_artifact_interactions():
    """Cover error recovery, accessibility and navigation through the bounded read API."""
    run_browser('test_artifact_ui.mjs')


def seed_snapshot(tmp_path):
    """Provide one source-backed method without running a graph build or changing the checkout."""
    source = (TOOLS / 'Program.cs').read_bytes()
    (tmp_path / 'Program.cs').write_bytes(source)
    lines = source.decode().splitlines()
    start = next(i for i, line in enumerate(lines, 1) if 'private static' in line and ' SelectMethods(' in line)
    end = next(i for i in range(start, len(lines)) if lines[i - 1] == '    }')
    state = store.ProjectStore(tmp_path / 'state')
    try:
        folder = state.data_dir / PROJECT / 'first'
        graph = fake_build(tmp_path, folder)
        graph['nodes'][0].update(label='SelectMethods', kind='method', file='Program.cs', line=start, endLine=end)
        graph['metadata']['sourceFileHashes'] = {'Program.cs': sha256(source).hexdigest()}
        store.write_json(folder / 'atlas-graph.json', graph)
        state.projects[PROJECT] = dict(id=PROJECT, name='Artifacts fixture', path=str(tmp_path), status='completed',
                                      _graph=str(folder / 'atlas-graph.json'), _rawGraph=graph['metadata']['rawGraphPath'])
        store.write_json(state.registry, state.projects)
    finally:
        state.close()


def test_artifact_real_managed_viewer(tmp_path):
    """Check matching before and after preparation with a prebuilt local DLL and Portable PDB."""
    dll = TOOLS / 'bin' / 'Release' / 'net10.0' / 'Atlas.Artifacts.dll'
    if not (dll.exists() and dll.with_suffix('.pdb').exists() and shutil.which('dotnet')):
        pytest.skip('Build Atlas.Artifacts in Release to exercise Portable PDB links')
    seed_snapshot(tmp_path)
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(create_app(tmp_path / 'state'), log_level='error', ws='none'))
        thread = Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(.05)
            assert server.started
            run_browser('test_artifact_ui_dotnet.mjs', ATLAS_BROWSER_ORIGIN=f'http://127.0.0.1:{port}',
                        ATLAS_FIXTURE_PROJECT=PROJECT, ATLAS_FIXTURE_DLL=str(dll))
        finally:
            server.should_exit = True
            thread.join(10)
