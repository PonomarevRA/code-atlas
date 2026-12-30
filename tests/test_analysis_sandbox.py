"""Defensive checks for host engine selection and the opt-in disposable checkout."""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
from types import SimpleNamespace

import pytest

from tools.graphify_comparison import adapter, runtime
from atlas.semantic_process import analyzer_environment, outside_checkout
from atlas.semantic_providers import python, typescript
from atlas import sandbox_launcher as launcher


def test_staging_uses_only_regular_source_files(tmp_path, monkeypatch):
    """Neither local tools, arbitrary links nor hidden credentials may enter the staged input."""
    root, stored = tmp_path / 'repo', tmp_path / 'stage'
    stored.mkdir()
    for name in ['main.py', 'src/lib.ts', 'package.json', '.env', '.git/config', '.venv/test.py',
                 'node_modules/typescript/lib/typescript.js', 'data.txt', 'secrets.pem']:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('fixture')
    if os.name == 'posix':
        (root / 'link.py').symlink_to(root / 'data.txt')
        (root / 'loop').symlink_to(root, target_is_directory=True)
        os.mkfifo(root / 'pipe.py')
        os.link(root / 'data.txt', root / 'alias.ts')
    assert launcher.stage(root, stored) == 3
    assert {p.relative_to(stored).as_posix() for p in stored.rglob('*') if p.is_file()} == {
        'main.py', 'src/lib.ts', 'package.json'}
    monkeypatch.setattr(launcher, 'MAX_BYTES', 1)
    with pytest.raises(ValueError, match='budget'):
        launcher.stage(root, tmp_path / 'small')


def test_no_checkout_engines_or_host_secrets(tmp_path, monkeypatch):
    """Reject project paths even when configured explicitly or found in PATH."""
    context = SimpleNamespace(workspace_root=str(tmp_path))
    interpreter = tmp_path / '.venv/bin/python'
    engine = tmp_path / 'node_modules/typescript/lib/typescript.js'
    for tool in (interpreter, engine):
        tool.parent.mkdir(parents=True)
        tool.write_text('fixture')
        tool.chmod(0o700)

    def rejected(*args, **kwargs):
        """A blocked path must be rejected before any process starts."""
        pytest.fail('project executable selected')

    monkeypatch.setattr(python, 'run_bounded', rejected)
    monkeypatch.setattr(typescript, 'run_bounded', rejected)
    monkeypatch.setattr(typescript, 'discover_node_executable', lambda **kw: Path(sys.executable))
    monkeypatch.setattr(runtime, 'probe', rejected)
    monkeypatch.setenv('ATLAS_GRAPHIFY_PYTHON', str(interpreter))
    assert runtime.current_info(tmp_path)['error'] == 'checkout-engine-blocked'
    for provider in [python.JediProvider('py', python_path=interpreter),
                     typescript.TypeScriptProvider('ts', engine_path=engine)]:
        assert provider.probe(context, Event()).availability.reason == 'checkout-engine-blocked'
    if os.name == 'posix':
        link = tmp_path / 'host-python'
        link.symlink_to(sys.executable)
        assert not outside_checkout(link, tmp_path)
    for name in ('GITHUB_TOKEN', 'AWS_SECRET_ACCESS_KEY', 'SSH_AUTH_SOCK', 'NODE_OPTIONS', 'PYTHONHOME'):
        monkeypatch.setenv(name, 'fixture')
        assert name not in analyzer_environment() and name not in adapter._offline_environment()


def test_no_project_runtime_discovery_by_default(tmp_path, monkeypatch):
    """A missing host installation must never select an interpreter or compiler from the checkout."""
    root = tmp_path / 'repo'
    for path in [root / '.venv/bin/python', root / 'node_modules/typescript/lib/typescript.js']:
        path.parent.mkdir(parents=True)
        path.write_text('fixture')
        path.chmod(0o700)
    monkeypatch.delenv('ATLAS_JEDI_PYTHON', raising=False)
    monkeypatch.delenv('ATLAS_TYPESCRIPT_PATH', raising=False)
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    monkeypatch.setenv('PATH', str(root / '.venv/bin'))
    monkeypatch.setattr(typescript, 'discover_node_executable', lambda **kw: tmp_path / 'bin/node')
    context = SimpleNamespace(workspace_root=str(root))
    for provider in [python.JediProvider('py'), typescript.TypeScriptProvider('ts')]:
        assert provider.probe(context, Event()).availability.status == 'missing'


def test_sandbox_container_contract(tmp_path):
    """The launcher grants no direct access to the project, host daemon or host network."""
    cmd = launcher.command(['docker'], tmp_path, 'atlas-test', True)
    assert {'--network=none', '--read-only', '--pull=never', '--cap-drop=ALL',
            '--security-opt=no-new-privileges', '--user=65534:65534', '--rm',
            '--memory=2g', '--pids-limit=96', '--cpus=2'} <= set(cmd)
    assert cmd.count('--mount') == 1
    assert cmd[cmd.index('--mount') + 1].endswith('target=/source,readonly,bind-recursive=disabled')
    assert not any('docker.sock' in arg or arg in ('--privileged', '-p', '--env-file') for arg in cmd)


@pytest.mark.parametrize('approved,required', [(False, False), (True, False), (True, True)])
def test_consent_is_per_launch_and_can_be_disabled(tmp_path, monkeypatch, approved, required):
    """Only explicit approval after a failed preflight may start a single unconfined session."""
    from atlas import sandbox_worker
    (tmp_path / 'main.py').write_text('pass')
    asked, started = [], []

    def unavailable(root):
        """Simulate a missing local runtime without accessing Docker or the network."""
        raise ValueError('missing')

    def confirm(root):
        """Record a fresh user decision on each launch."""
        asked.append(root)
        return approved

    def start(source, state, backend, mcp):
        """Check consent is limited to the staged copy."""
        assert source != tmp_path and (source / 'main.py').is_file()
        started.append((backend, mcp))

    monkeypatch.setattr(launcher, 'local_docker', unavailable)
    monkeypatch.setattr(launcher, 'confirm_unconfined', confirm)
    monkeypatch.setattr(sandbox_worker, 'start', start)
    for mcp in (True, False):
        if approved and not required:
            assert launcher.run(tmp_path, mcp, 'docker', required) == 0
        else:
            with pytest.raises(SystemExit, match='cancelled'):
                launcher.run(tmp_path, mcp, 'docker', required)
    assert asked == ([] if required else [tmp_path, tmp_path])
    assert started == ([('unconfined', True), ('unconfined', False)] if approved and not required else [])


def test_failed_analysis_does_not_prompt(tmp_path, monkeypatch):
    """A parser failure cannot trigger a second run with weaker restrictions."""
    (tmp_path / 'main.py').write_text('pass')
    monkeypatch.setattr(launcher, 'local_docker', lambda root: ['docker'])
    monkeypatch.setattr(launcher, 'confirm_unconfined', lambda root: pytest.fail('unexpected consent request'))

    def launch(args, **kwargs):
        """Only the isolated worker exits unsuccessfully."""
        return SimpleNamespace(returncode=0 if args[-1] == '--check' else 7)

    monkeypatch.setattr(subprocess, 'run', launch)
    assert launcher.run(tmp_path, False, 'docker', False) == 7


@pytest.mark.parametrize('status,answer,expected', [(0, 'approved\n', True), (1, 'approved', False),
                                                    (0, 'cancelled', False), (0, '', False), (None, '', False)])
def test_mac_consent_rejects_timeout_or_ambiguous_response(monkeypatch, status, answer, expected):
    """Names remain data and neither stdin nor a timeout can grant consent."""
    root = Path('/sample/"файл"')

    def dialog(args, **kwargs):
        """Avoid opening any OS windows in tests."""
        assert args[-1] == str(root) and str(root) not in args[2]
        assert kwargs['stdin'] == subprocess.DEVNULL and 'default button 1' in args[2]
        if status is None:
            raise subprocess.TimeoutExpired('osascript', 70)
        return SimpleNamespace(returncode=status, stdout=answer)

    monkeypatch.setattr(sys, 'platform', 'darwin')
    monkeypatch.setattr(subprocess, 'run', dialog)
    assert launcher.confirm_unconfined(root) is expected


@pytest.mark.skipif(sys.platform != 'darwin' or os.environ.get('ATLAS_SANDBOX_TEST') != '1',
                    reason='requires macOS outside a parent sandbox')
def test_seatbelt_denies_loopback_and_foreign_files(tmp_path):
    """Attempt a real connection to our own socket only. Grant writes solely to worker state."""
    import socket
    (tmp_path / 'source').mkdir()
    (tmp_path / 'state').mkdir()
    args, env = launcher.native_command(tmp_path, False, checkout=tmp_path / 'source')
    probe = """
import socket
import sys
from pathlib import Path
from atlas.sandbox_macos import verify
root = Path.cwd()
verify(root / 'source', root / 'state')
(root / 'state' / 'allowed').write_text('ok')
try:
    with socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=2):
        raise AssertionError('Network access was permitted')
except PermissionError:
    pass
"""
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        subprocess.run([*args[:-2], '-c', probe, str(listener.getsockname()[1])],
                       env=env, cwd=tmp_path, check=True, timeout=10)
    assert (tmp_path / 'state' / 'allowed').read_text() == 'ok'


@pytest.mark.skipif(os.environ.get('ATLAS_SANDBOX_TEST') != '1', reason='requires native isolation or prepared image')
@pytest.mark.parametrize('backend', ['docker', 'seatbelt'])
def test_real_sandbox(tmp_path, backend):
    """Exercise isolation, summary and MCP in a throwaway checkout without any approval prompts."""
    if backend == 'seatbelt' and sys.platform != 'darwin':
        pytest.skip('Seatbelt needs macOS')
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    root = tmp_path / 'sample'
    root.mkdir()
    (root / 'main.py').write_text('def double(value): return value * 2')
    (root / 'util.ts').write_text('export const f = (a: number) => a + 1;')
    (root / 'Proof.lean').write_text('def twiceAgain (n : Nat) : Nat := n + n\n')
    (root / 'Paper.tex').write_text(r'\section{Convergence}\label{sec:proof}\cite{atlasbook}')
    (root / 'refs.bib').write_text('@book{atlasbook, title={Example}, author={Alice}, year={2020}}')
    (root / 'Module.bsl').write_text(
        'Функция Удвоить(Значение) Экспорт\n    Возврат Значение + Значение;\nКонецФункции\n'
        'Процедура Проверить()\n    Сумма = Удвоить(10);\nКонецПроцедуры\n')
    (root / '.env').write_text('local-only')
    script = str(launcher.ROOT / 'scripts/atlas_sandbox.py')
    args = ['-I', script, str(root), '--backend', backend, '--require-isolation']
    report = json.loads(subprocess.check_output([sys.executable, *args], timeout=60))
    assert report['isolated'] and report['backend'] == backend
    assert report['nodes'] and report['languageAnalysis']['matchedFiles'] == 2
    assert report['sourceFileCount'] == report['processedFileCount'] == 6
    assert report['failedFileCount'] == 0
    for language in ('lean', 'tex', 'bibtex', 'bsl'):
        assert report['codeTreeProviders']['native-' + language] == {'files': 1, 'errors': 0}

    async def scenario():
        """Use only the public stdio interface for the final search."""
        engine = {key: os.environ[key] for key in ('ATLAS_CODE_TREE_BIN', 'ATLAS_CODE_TREE_LIB')
                  if key in os.environ}
        params = StdioServerParameters(command=sys.executable, args=[*args, '--mcp'], env=engine)
        async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
            await session.initialize()

            async def tool(name, values):
                """Unwrap the MCP SDK response and fail on tool errors."""
                reply = await session.call_tool(name, values)
                assert not reply.isError, reply
                return reply.structuredContent or json.loads(reply.content[0].text)

            advice = await tool('recommend_code_patterns', {'task': 'конфликты при MR'})
            read = advice['items'][0]['read']
            pattern = await tool(read['tool'], read['arguments'])
            assert pattern['sandboxBackend'] == backend and pattern['pattern']['id'] == 'change-boundaries'
            denied = await session.call_tool('ensure_checkout_map', {'checkout': '/tmp', 'ownerKey': 'sandbox'})
            assert denied.isError
            result = await tool('ensure_checkout_map', {'checkout': '/source', 'ownerKey': 'sandbox'})
            sid = result['sessionId']
            for _ in range(10):
                if result['mapState'] != 'building':
                    break
                result = await tool('get_checkout_map', {'sessionId': sid, 'waitMs': 3000})
            assert result['mapState'] == 'ready', result
            for label, file in [('double', 'main.py'), ('twiceAgain', 'Proof.lean'),
                                ('Convergence', 'Paper.tex'), ('atlasbook', 'refs.bib')]:
                data = await tool('search_checkout_nodes', {'sessionId': sid, 'query': label,
                                  'snapshotId': result['project']['snapshotId']})
                assert data['sandboxBackend'] == backend
                assert any(node['file'] == file and node['label'].removesuffix('()') == label
                           for node in data['nodes']), (label, data['nodes'])
            pin = {'sessionId': sid, 'snapshotId': result['project']['snapshotId']}
            hits = await tool('search_checkout_nodes', {**pin, 'query': 'Удвоить'})
            target = next(node for node in hits['nodes'] if node['file'] == 'Module.bsl')
            facts = await tool('describe_checkout_node', {**pin, 'nodeId': target['id'], 'sections': ['incoming']})
            assert facts['kind'] == 'function' and facts['sourceKind'] == 'snapshot'
            assert facts['sourceStatus'] != 'parsed' and 'C#' not in str(facts['unresolved'])
            assert [(edge['sourceLabel'], edge['sourceLine']) for edge in facts['calls']['incoming']] == [
                ('Проверить()', 5)]
            await tool('finish_checkout_map', {'sessionId': sid})

    asyncio.run(scenario())


@pytest.mark.parametrize('mcp', [True, False])
def test_strict_worker_starts_once_and_fails_closed(tmp_path, monkeypatch, mcp):
    """A strict worker verifies policy before reading input and never prompts on failure."""
    (tmp_path / 'main.py').write_text('pass')
    launched = []
    monkeypatch.setattr(launcher, 'local_docker', lambda root: ['docker'])
    monkeypatch.setattr(launcher, 'confirm_unconfined', lambda root: pytest.fail('unexpected prompt'))

    def launch(args, **kwargs):
        """Record the invocation and simulate a worker isolation error."""
        launched.append(args)
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(subprocess, 'run', launch)
    assert launcher.run(tmp_path, mcp, 'docker', True) == 1
    assert len(launched) == 1 and '--check' not in launched[0]
    assert ('--mcp' in launched[0]) == mcp

def test_native_graph_worker_receives_only_the_checked_pair(tmp_path, monkeypatch):
    """Reject source and staging tools, keep unrelated artifact workers on the base profile."""
    from atlas.sandbox_macos import command
    private = tmp_path / 'private'
    source = tmp_path / 'checkout'
    for directory in (private, source):
        directory.mkdir()
    binary = tmp_path / 'code-tree'
    binary.touch(mode=0o755)
    library = tmp_path / 'libcodetree.dylib'
    library.touch()
    monkeypatch.setenv('ATLAS_CODE_TREE_BIN', str(binary))
    monkeypatch.setenv('ATLAS_CODE_TREE_LIB', str(library))
    monkeypatch.setenv('ATLAS_SECRET_TEST', 'secret')
    args, env = launcher.native_command(private, False, checkout=source)
    assert 'ATLAS_SECRET_TEST' not in env
    assert f'-DTREE_BIN={binary.resolve()}' in args
    assert f'-DTREE_LIB={library.resolve()}' in args
    base = command(source, private, ['python'])
    assert not any('TREE_BIN' in arg or 'TREE_LIB' in arg for arg in base)
    for folder in (private, source):
        untrusted = folder / 'library'
        untrusted.touch()
        monkeypatch.setenv('ATLAS_CODE_TREE_LIB', str(untrusted))
        with pytest.raises(SystemExit, match='trusted Code Tree'):
            launcher.native_command(private, False, checkout=source)
