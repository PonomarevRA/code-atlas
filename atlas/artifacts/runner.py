"""Run only installed readers on an immutable copy, without network or target execution."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import signal
import sys
import tempfile
import time

from . import managed


class ImportFailure(Exception):
    """A safe diagnostic for the user, independent of the worker's stdout and stderr."""


def _isolate(argv, source, scratch, clr):
    """Deny unconfined execution, including when a launcher is unavailable."""
    if sys.platform == 'darwin':
        from .. import sandbox_macos
        if not clr:
            return sandbox_macos.command(source, scratch, argv)
        profile = sandbox_macos.PROFILE + '\n(allow mach-lookup (global-name "com.apple.system.opendirectoryd.membership"))'
        base = Path(argv[0]).parent
        app = Path(argv[1]).parent
        params = dict(EXEC=argv[0], FRAMEWORK=argv[0], SOURCE=source, STATE=scratch,
                      SCRATCH=scratch.parent, BASE=base, RUNTIME=base, ROOT=app,
                      DESKTOP=app, APP=app, MODS=app, RESOURCES=app)
        return ['/usr/bin/sandbox-exec', '-p', profile, *(f'-D{k}={v}' for k, v in params.items()), '--', *argv]
    if sys.platform == 'linux' and shutil.which('bwrap'):
        args = [shutil.which('bwrap'), '--unshare-all', '--die-with-parent', '--proc', '/proc', '--dev', '/dev']
        paths = [Path('/usr'), Path('/lib'), Path('/lib64'), source]
        if clr:
            paths.extend([Path(argv[0]).parent, Path(argv[1]).parent])
        else:
            paths.extend([Path(sys.base_prefix), Path(sys.prefix), Path(__file__).resolve().parents[1]])
        for item in paths:
            if item.exists() and (item == Path('/usr') or not item.is_relative_to('/usr')):
                args.extend(['--ro-bind', str(item), str(item)])
        return [*args, '--bind', str(scratch), str(scratch), '--chdir', str(scratch), '--', *argv]
    raise ImportFailure('Isolated reader unavailable on this system')


def _read(argv, source, scratch, clr, cancel):
    """Bound child lifetime and output. Always reap it before deleting the private workspace."""
    command = _isolate(argv, source, scratch, clr)
    env = dict(HOME=str(scratch), TMPDIR=str(scratch), LANG='en_US.UTF-8',
               DOTNET_EnableDiagnostics='0', DOTNET_GCHeapHardLimit='10000000')
    if clr:
        env['DOTNET_ROOT'] = str(Path(argv[0]).parent)
    with tempfile.TemporaryFile(dir=scratch) as out:
        with subprocess.Popen(command, cwd=scratch, stdin=subprocess.DEVNULL, env=env,
                              stdout=out, stderr=subprocess.DEVNULL, start_new_session=True) as proc:
            from psutil import Process, NoSuchProcess
            deadline = time.monotonic() + 40
            try:
                while proc.poll() is None:
                    if cancel.wait(0.025) or time.monotonic() > deadline:
                        raise ImportFailure('Cancelled or reader timed out')
                    try:
                        root = Process(proc.pid)
                        rss = root.memory_info().rss
                        if sys.platform == 'linux':
                            for child in root.children(recursive=True):
                                try:
                                    rss += child.memory_info().rss
                                except NoSuchProcess:
                                    continue
                        if rss > 512 << 20:
                            raise ImportFailure('Reader exceeded memory budget')
                    except NoSuchProcess:
                        # psutil can lose the exiting process before waitpid sees it.
                        # Only Popen.poll owns completion, otherwise we can kill a successful reader.
                        continue
                    if os.fstat(out.fileno()).st_size > 16 << 20:
                        raise ImportFailure('Reader exceeded output budget')
            finally:
                if proc.poll() is None:
                    try:
                        if sys.platform == 'linux':
                            os.killpg(proc.pid, signal.SIGKILL)
                        else:
                            proc.kill()
                    except ProcessLookupError:
                        pass
            if proc.returncode:
                raise ImportFailure('Reader rejected this file or isolation failed')
        if out.tell() > 16 << 20:
            raise ImportFailure('Reader exceeded output budget')
        out.seek(0)
        return json.load(out)


def run(image, pdb, symbol_id, cancel):
    """Give the reader fixed paths only, never a project path, repository or user command."""
    with tempfile.TemporaryDirectory(prefix='atlas-artifact-') as tmp:
        base = Path(tmp).resolve()
        source, scratch = base / 'input', base / 'tmp'
        source.mkdir()
        scratch.mkdir()
        file = source / 'image'
        file.write_bytes(image)
        clr = managed.is_managed(file)
        if clr:
            sidecar = source / 'image.pdb' if pdb else None
            if sidecar:
                sidecar.write_bytes(pdb)
            try:
                argv = managed.command(file, symbol_id=symbol_id, pdb=sidecar)
            except FileNotFoundError as error:
                raise ImportFailure('Build Atlas.Artifacts in Release and install the .NET runtime') from error
        else:
            if pdb:
                raise ImportFailure('Portable PDB requires a managed PE')
            if getattr(sys, 'frozen', False):
                argv = [sys.executable, '-m', 'atlas.artifacts.worker']
            else:
                script = 'import sys;sys.path.insert(0,sys.argv.pop(1));from atlas.artifacts.worker import main;main()'
                argv = [sys.executable, '-I', '-B', '-S', '-c', script, str(Path(__file__).resolve().parents[2])]
            argv.extend([str(file), symbol_id or ''])
        return _read(argv, source, scratch, clr, cancel)
