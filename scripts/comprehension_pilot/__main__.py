"""Prepare and moderate a local Code Atlas comprehension pilot."""

from argparse import ArgumentParser
from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.error import URLError

from .fixtures import VARIANTS, publish_fixture, request
from .recording import MARKS, dry_run, mark, summarize, write_run


def available_port(preferred):
    """Ask the OS for a new loopback port or reject an occupied requested port."""
    if preferred and not 1024 <= preferred <= 65535:
        raise ValueError('The requested port must be between 1024 and 65535')
    if preferred == 8765:
        raise ValueError('Use a separate port from the installed Atlas')
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', preferred or 0))
        return listener.getsockname()[1]


def wait_ready(process, port, logfile):
    """Require this process's bind confirmation before sending any fixture writes."""
    deadline = time.monotonic() + 35
    signature = f'Uvicorn running on http://127.0.0.1:{port} '
    while time.monotonic() < deadline:
        if process.poll() is not None:
            break
        if signature in logfile.read_text(encoding='utf-8', errors='replace'):
            try:
                health = request(port, '/api/health')
                if health.get('status') == 'ok':
                    return
            except (TimeoutError, URLError):
                pass
        time.sleep(.1)
    raise RuntimeError(f'Disposable Atlas did not become ready; see {logfile}')


@contextmanager
def atlas_server(directory, command, checkout, port):
    """Own one Atlas process and stop it on failure, completion or Ctrl+C."""
    logfile = directory / 'atlas.log'
    environment = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
    with logfile.open('w', encoding='utf-8') as output:
        process = subprocess.Popen(
            [*command, '--no-open', '--data-dir', str(directory / 'state'), '--port', str(port)],
            cwd=checkout, env=environment, stdout=output, stderr=subprocess.STDOUT,
        )
        try:
            wait_ready(process, port, logfile)
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def serve(args):
    """Build both fixtures, write instructions, and optionally host a scored session."""
    directory = args.work_dir.expanduser().resolve()
    if not 8 <= args.participants <= 12 or not 30 <= args.task_limit <= 540:
        raise ValueError('Use 8–12 participants and a per-task limit of 30–540 seconds')
    if args.atlas:
        checkout = None
        command = [str(args.atlas.expanduser().resolve(strict=True))]
    else:
        checkout = args.atlas_repo.expanduser().resolve(strict=True)
        if not (checkout / 'atlas' / 'cli.py').is_file():
            raise ValueError('Atlas checkout does not contain atlas/cli.py')
        command = [sys.executable, '-m', 'atlas.cli']
    port = available_port(args.port)
    directory.mkdir(mode=0o700)
    with atlas_server(directory, command, checkout, port) as process:
        fixtures = {}
        for fixture in VARIANTS:
            fixtures[fixture] = publish_fixture(port, directory / f'fixture-{fixture}', fixture)
        write_run(directory, fixtures, port, args.participants, args.task_limit)
        print(f'Participant cards: {directory / "cards"}', flush=True)
        print(f'Moderator only: {directory / "moderator-rubric.json"}', flush=True)
        print(f'Loopback Atlas: http://127.0.0.1:{port}', flush=True)
        if args.check:
            report_dry_run(directory)
            return
        print('Keep this process running during the pilot. Ctrl+C stops only this Atlas.', flush=True)
        if process.wait():
            raise RuntimeError(f'Disposable Atlas stopped; see {directory / "atlas.log"}')


def report_dry_run(directory):
    """Use a separate private database so test events cannot resemble pilot data."""
    with TemporaryDirectory(prefix='atlas-pilot-dry-') as temporary:
        report = dry_run(directory, Path(temporary) / 'dry.sqlite3')
    print(json.dumps(report, ensure_ascii=False), flush=True)


def arguments():
    """Expose the same small moderator workflow on packaged and source Atlas."""
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    host = commands.add_parser('serve', help='prepare and host both synthetic fixtures')
    source = host.add_mutually_exclusive_group(required=True)
    source.add_argument('--atlas', type=Path, help='absolute path to the packaged Code Atlas executable')
    source.add_argument('--atlas-repo', type=Path, help='checkout; invoke this command with its Python environment')
    host.add_argument('--port', type=int, help='default: choose a free loopback port')
    host.add_argument('--participants', type=int, default=8)
    host.add_argument('--task-limit', type=int, default=240, help='seconds per task')
    host.add_argument('--check', action='store_true', help='verify fixtures and the recorder, then stop Atlas')
    recorder = commands.add_parser('record', help='record a stage or rubric judgment')
    recorder.add_argument('participant')
    recorder.add_argument('task')
    recorder.add_argument('event', choices=MARKS)
    report = commands.add_parser('summarize', help='read local outcome counts and paired times')
    dry = commands.add_parser('dry-run', help='simulate the recorder without writing pilot observations')
    for subcommand in (host, recorder, report, dry):
        subcommand.add_argument('--work-dir', type=Path, required=True)
    return parser.parse_args()


def main():
    """Print bounded machine-readable receipts and actionable setup errors."""
    args = arguments()
    directory = args.work_dir.expanduser()
    try:
        if args.command == 'serve':
            signal.signal(signal.SIGTERM, stop_host)
            serve(args)
        elif args.command == 'record':
            print(json.dumps(mark(directory, args.participant, args.task, args.event)))
        elif args.command == 'summarize':
            print(json.dumps(summarize(directory), ensure_ascii=False, indent=2))
        elif args.command == 'dry-run':
            report_dry_run(directory)
    except (OSError, RuntimeError, ValueError) as error:
        raise SystemExit(str(error)) from None
    except KeyboardInterrupt:
        if args.command != 'serve':
            raise SystemExit(130) from None


def stop_host(_signum, _frame):
    """Give the owned Atlas server a graceful shutdown when this wrapper is terminated."""
    raise KeyboardInterrupt


if __name__ == '__main__':
    main()
