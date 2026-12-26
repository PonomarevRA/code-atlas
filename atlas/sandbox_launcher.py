"""Analyze a staged checkout with native macOS isolation or an offline Docker container."""

import argparse
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
from atlas.project_discovery_io import discovery_directory
from atlas.source_viewer import SourceError, _read_regular_file

IMAGE = 'code-atlas-sandbox:local'
MAX_BYTES = 256 * 1024 * 1024
MAX_FILE = 4 * 1024 * 1024
MAX_FILES = 20000
MAX_ENTRIES = 100000
EXTENSIONS = frozenset((
    'py pyi js jsx ts tsx mjs mts cjs cts cs csproj sln java kt kts go rs swift php rb lua '
    'c h cpp hpp cc cxx m mm sql scala groovy zig sh fs fsproj vb vue svelte'
).split())
MANIFESTS = {'package.json', 'pyproject.toml', 'go.mod', 'pom.xml', 'cargo.toml', 'tsconfig.json'}
SKIP = {'node_modules', 'vendor', 'venv', '__pycache__', 'bin', 'obj', 'dist', 'target'}


def stage(root, directory):
    """Copy only bounded ordinary source files without invoking Git or following links."""
    pending = [Path('.')]
    total = files = visited = 0
    while pending:
        parent = pending.pop()
        with discovery_directory(root, parent) as source, os.scandir(source) as entries:
            for entry in entries:
                visited += 1
                if visited > MAX_ENTRIES:
                    raise ValueError('Too many entries for isolated analysis')
                name = entry.name
                if name.startswith('.') or name.lower() in SKIP or ':' in name or '\\' in name or not name.isprintable():
                    continue
                path = parent / name
                if entry.is_dir(follow_symlinks=False):
                    pending.append(path)
                    continue
                if path.suffix[1:].lower() not in EXTENSIONS and name.lower() not in MANIFESTS:
                    continue
                info = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    continue
                if files >= MAX_FILES or info.st_size > min(MAX_FILE, MAX_BYTES - total):
                    raise ValueError('Source file or checkout exceeds the sandbox budget')
                data = _read_regular_file(root, path, min(MAX_FILE, MAX_BYTES - total))
                destination = directory / path
                destination.parent.mkdir(parents=True, exist_ok=True)
                with destination.open('xb') as stream:
                    stream.write(data)
                destination.chmod(0o444)
                files += 1
                total += len(data)
    if not files:
        raise ValueError('No eligible source files in this checkout')
    return files


def local_docker(root):
    """Honor only local Docker sockets. Do not send source paths to a remote context."""
    executable = shutil.which('docker')
    if (not executable or not Path(executable).is_absolute()
            or Path(executable).absolute().is_relative_to(root) or Path(executable).resolve().is_relative_to(root)):
        raise ValueError('A trusted Docker installation outside the checkout is required')
    host = os.environ.get('DOCKER_HOST')
    if not host:
        host = subprocess.check_output(
            [executable, 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}'],
            text=True, timeout=10, cwd=ROOT).strip()
    if not host.startswith(('unix:///', 'npipe:////./pipe/')):
        raise ValueError('Sandbox requires a local Docker socket')
    if host.startswith('unix:///') and Path(host[7:]).resolve().is_relative_to(root):
        raise ValueError('Do not use a Docker socket supplied by a checkout')
    return [executable, '--host', host]


def command(docker, directory, name, mcp):
    """Mount only the sanitized copy and prohibit automatic image downloads."""
    if ',' in str(directory):
        raise ValueError('Docker staging path contains a comma')
    args = [*docker, 'run', '--name', name, '--rm', '--init', '--pull=never', '--network=none',
            '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges', '--user=65534:65534',
            '--memory=2g', '--memory-swap=2g', '--cpus=2', '--pids-limit=96', '--log-driver=none',
            '--tmpfs', '/tmp:rw,noexec,nosuid,nodev,size=768m,mode=1777',
            '--mount', f'type=bind,source={directory},target=/source,readonly,bind-recursive=disabled']
    return [*args, '-i', IMAGE, '--mcp'] if mcp else [*args, IMAGE]


def confirm_unconfined(root):
    """Ask the person outside MCP. No saved consent, command-line yes or stdin fallback."""
    label = ascii(str(root)) if not str(root).isprintable() else str(root)
    if len(label) > 400:
        return False
    if sys.platform == 'darwin':
        script = """
        on run argv
            set prompt to "Не удалось включить песочницу. Разрешить один сеанс анализа с правами вашего пользователя?" & return & return & (item 1 of argv) & return & return & "Atlas обработает копию файлов. Доступ к сети и личным файлам не будет ограничен песочницей. Продолжайте только для доверенного проекта."
            set choice to display dialog prompt with title "Code Atlas" buttons {"Отмена", "Разрешить один раз"} default button 1 cancel button 1 with icon caution giving up after 60
            if gave up of choice then return "cancelled"
            if button returned of choice is "Разрешить один раз" then return "approved"
        end run
        """
        try:
            choice = subprocess.run(['/usr/bin/osascript', '-e', script, '--', label], timeout=70,
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True, cwd='/')
            return choice.returncode == 0 and choice.stdout.strip() == 'approved'
        except (OSError, UnicodeError, subprocess.SubprocessError):
            return False
    try:
        # Never consume a JSON-RPC message, pipe or redirected input as human approval.
        with open('CONOUT$' if os.name == 'nt' else '/dev/tty', 'w', encoding='utf-8') as output:
            print(f'Atlas не смог включить изоляцию для {label}. Один сеанс получит права пользователя, '
                  'включая доступ к файлам и сети. Только для доверенного проекта. '
                  'Введите ALLOW ONCE для разрешения или Enter для отмены.', file=output, flush=True)
        with open('CONIN$' if os.name == 'nt' else '/dev/tty', encoding='utf-8') as terminal:
            if not terminal.isatty():
                return False
            if os.name == 'posix':
                import select
                if not select.select([terminal], [], [], 60)[0]:
                    return False
            return terminal.readline(64).strip() == 'ALLOW ONCE'
    except (OSError, UnicodeError):
        return False


def native_command(private, mcp, *, checkout):
    """Build the Seatbelt command using the same interpreter or bundled executable as Atlas."""
    from atlas.sandbox_macos import command as seatbelt
    state = private / 'state'
    (private / 'private-check').write_bytes(b'private')
    python = [sys.executable]
    if not getattr(sys, 'frozen', False):
        python += ['-B', '-P']
    worker = [*python, '-m', 'atlas.sandbox_worker']
    env = {'HOME': str(state), 'TMPDIR': str(state), 'PATH': '/usr/bin:/bin',
           'LANG': 'en_US.UTF-8', 'PYTHONPATH': str(ROOT), 'PYTHONNOUSERSITE': '1'}
    from atlas.code_tree_adapter import CodeTreeError, executable
    from atlas.code_tree_native import library_path
    from atlas.semantic_process import outside_checkout

    # Check the original checkout as well as its staged copy before allowing a host binary.
    try:
        binary = executable(checkout)
        library = library_path(binary, checkout)
        if not all(outside_checkout(asset, private) for asset in (binary, library)):
            raise ValueError('Code Tree cannot run from temporary staging')
    except (ValueError, CodeTreeError) as error:
        raise SystemExit(f'Atlas: native analysis requires a trusted Code Tree installation. {error}') from None
    env.update(ATLAS_CODE_TREE_BIN=binary, ATLAS_CODE_TREE_LIB=str(library))
    args = seatbelt(private / 'source', state, worker, code_tree=(binary, library))
    return args + (['--mcp'] if mcp else []), env


def run(root, mcp, backend, require_isolation):
    """Probe separately only for interactive consent. The worker always verifies its own isolation."""
    base = Path(tempfile.gettempdir()).resolve()
    if base.is_relative_to(root) or not root.is_dir():
        raise ValueError('Choose a project directory separate from temporary storage')
    with tempfile.TemporaryDirectory(prefix='atlas-sandbox-', dir=base) as scratch:
        private = Path(scratch)
        staged = private / 'source'
        staged.mkdir()
        state = private / 'state'
        state.mkdir(mode=0o700)
        count = stage(root, staged)
        print(f'Atlas: {count} staged files. Only this copy is covered.', file=sys.stderr)
        try:
            if backend == 'seatbelt' and sys.platform == 'darwin':
                args, env = native_command(private, mcp, checkout=root)
            elif backend == 'docker':
                docker = local_docker(root)
                config = private / 'config'
                config.mkdir()
                docker.extend(['--config', str(config)])
                # The outer scratch folder stays private even under a restrictive umask.
                staged.chmod(0o755)
                for folder in staged.rglob('*'):
                    if folder.is_dir():
                        folder.chmod(0o755)
                name = 'atlas-sandbox-' + uuid4().hex
                args, env = command(docker, staged, name, mcp), None
            else:
                raise ValueError('No native sandbox on this platform')
            # A separate probe distinguishes startup errors from parser failures only
            # when offering one-time consent. Strict sessions cannot downgrade.
            if not require_isolation:
                probe = args[:-1] if mcp else args
                subprocess.run([*probe, '--check'], cwd=private, env=env, timeout=20,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=True)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f'Atlas: {backend} preflight failed ({type(error).__name__}).', file=sys.stderr)
            if require_isolation or not confirm_unconfined(root):
                raise SystemExit('Atlas: isolation required. Analysis cancelled.') from None
            from atlas.sandbox_worker import start
            print('Atlas: one unconfined session approved.', file=sys.stderr)
            start(staged, state, 'unconfined', mcp)
            return 0
        try:
            return subprocess.run(args, cwd=private, env=env, timeout=3600, check=False,
                                  stdin=None if mcp else subprocess.DEVNULL).returncode
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            if backend == 'docker':
                subprocess.run([*docker, 'container', 'rm', '--force', name], cwd=ROOT, timeout=10,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            raise


def main():
    """Prefer the built-in macOS sandbox. Other platforms use a prepared local Docker image."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('checkout', type=Path)
    parser.add_argument('--mcp', action='store_true', help='Serve temporary Atlas checkout tools over stdio')
    parser.add_argument('--backend', choices=['seatbelt', 'docker'],
                        default='seatbelt' if sys.platform == 'darwin' else 'docker')
    parser.add_argument('--require-isolation', action='store_true', help='Cancel on failure without prompting')
    options = parser.parse_args()
    try:
        sys.exit(run(options.checkout.resolve(strict=True), options.mcp, options.backend, options.require_isolation))
    except (OSError, SourceError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f'Atlas sandbox unavailable ({type(error).__name__}): {error}')


if __name__ == '__main__':
    main()
