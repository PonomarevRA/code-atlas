"""Opt-in Linux preview. Keep the map, database and checkout outside the reader."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import subprocess
import sys
from time import monotonic

from ..semantic_process import outside_checkout
from .ag_worker import HEADER, MAX_REPLY, READY, SIZE, revision
from .runtime import language_name

SETTING = 'ATLAS_AG_PREVIEW_HOME'
_START = "import sys;sys.path.insert(0,'/app');from atlas.language_analysis.ag_worker import main;main()"


def command(home, checkout, timeout):
    """Use only an explicitly configured host installation, never a checkout or PATH lookup."""
    if sys.platform != 'linux' or not home.is_absolute() or home == Path('/'):
        raise ValueError('ag-container preview requires a dedicated Linux installation')
    binary, root = home / 'ag-container', home / 'root'
    for path in (home, binary, root, home / 'revision'):
        if not outside_checkout(path, checkout) or path.resolve(strict=True) != path:
            raise ValueError('Untrusted preview installation')
    if home.stat().st_mode & 0o022 or home.stat().st_uid not in (0, os.getuid()):
        raise ValueError('Insecure preview installation directory')
    if not binary.is_file() or not os.access(binary, os.X_OK) or not root.is_dir():
        raise ValueError('Invalid ag-container installation')
    if Path(checkout).resolve().is_relative_to(root):
        raise ValueError('Checkout inside preview root')
    expected = revision(Path(__file__).resolve().parents[1])
    if (home / 'revision').read_text().strip() != expected or revision(root / 'app/atlas') != expected:
        raise ValueError('Refresh the ag-container preview root')
    return [str(binary), '--netns', '--timeout-ms', str(int(timeout * 1000)), '--memory-mib', '384',
            str(root), '/usr/local/bin/python3', '-IBS', '-c', _START]


def checked_reply(payload, path, digest):
    """Validate identity and index fields before admitting a reply to the shared cache."""
    file, source_hash, facts = json.loads(payload)
    if file != path or source_hash != digest or not isinstance(facts, dict):
        raise ValueError('Invalid ag-container preview evidence')
    language = language_name(path)
    expected = 'cpython-ast' if language == 'python' else 'tree-sitter-' + language
    if facts.get('status') == 'unavailable':
        return dict(engine=language, status='unavailable', declarations=[], diagnostics=[], tests=[])
    if facts.get('engine') != expected or facts.get('status') not in ('complete', 'partial'):
        raise ValueError('Unexpected ag-container parser')
    for field in ('declarations', 'diagnostics', 'tests'):
        rows = facts.get(field)
        if not isinstance(rows, list) or len(rows) > 4096:
            raise ValueError('Invalid preview rows')
        for row in rows:
            if not isinstance(row, dict) or type(row.get('line')) is not int or row['line'] < 1:
                raise ValueError('Invalid preview position')
            if any(key in row for key in ('sourceHash', 'file', 'project', 'engine')):
                raise ValueError('Worker cannot set source metadata')
    for row in facts['declarations']:
        if not all(isinstance(row.get(key), str) and row[key] for key in ('label', 'kind')):
            raise ValueError('Invalid preview declaration')
    for row in facts['diagnostics']:
        if row.get('severity') not in ('info', 'warning', 'error'):
            raise ValueError('Invalid preview diagnostic')
    return facts


class Reader:
    """One lazy child per preview. Cache hits and singleflight waiters never spawn a child."""

    def __init__(self, args, deadline):
        """Keep a single wall-clock budget across the handshake and all file exchanges."""
        self.args = args
        self.deadline = deadline
        self.process = None
        self.namespace = ('ag-container', args[0])

    def _transfer(self, stream, data, *, write=False):
        """Handle short pipe transfers with the same absolute deadline, including a stalled reader."""
        poll = select.poll()
        poll.register(stream, select.POLLOUT if write else select.POLLIN)
        pending = memoryview(data)
        while pending:
            left = self.deadline - monotonic()
            if left <= 0 or not poll.poll(max(1, int(left * 1000))):
                raise TimeoutError('ag-container preview timed out')
            count = stream.write(pending) if write else stream.readinto(pending)
            if not count:
                raise EOFError('ag-container preview stopped')
            pending = pending[count:]

    def _read(self, size):
        """Allocate only validated frame sizes."""
        data = bytearray(size)
        self._transfer(self.process.stdout, data)
        return data

    def analyze(self, path, content, digest):
        """Send only a relative identifier and the captured bytes, never a mount or host path."""
        if self.process is None:
            self.process = subprocess.Popen(
                self.args, cwd='/', env={}, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, bufsize=0)
            os.set_blocking(self.process.stdin.fileno(), False)
            os.set_blocking(self.process.stdout.fileno(), False)
            if self._read(len(READY)) != READY:
                raise ValueError('Incompatible ag-container preview')
        name = path.encode()
        self._transfer(self.process.stdin, HEADER.pack(len(name), len(content)) + name, write=True)
        self._transfer(self.process.stdin, content, write=True)
        size, = SIZE.unpack(self._read(SIZE.size))
        if not 0 < size <= MAX_REPLY:
            raise ValueError('Invalid ag-container frame')
        return checked_reply(self._read(size), path, digest)

    def close(self):
        """Close stdin on success and reap the supervisor even after malformed output or timeout."""
        if self.process is None:
            return
        with self.process as child:
            child.stdin.close()
            try:
                child.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


@contextmanager
def isolated_reader(checkout, timeout):
    """Missing or incompatible installations must never silently invoke the host parser."""
    home = Path(os.environ[SETTING])
    reader = Reader(command(home, checkout, timeout), monotonic() + timeout)
    try:
        yield reader
    finally:
        reader.close()
