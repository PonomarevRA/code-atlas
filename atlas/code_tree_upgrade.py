"""Upgrade registered code maps in the existing single-worker build queue."""
from collections import deque
from hashlib import sha256
import logging
from pathlib import Path
from threading import Event

from .code_tree_adapter import CURRENT_INDEX, check_installation, executable
from .code_tree_native import library_path
from .map_maintenance import MaintenanceBusy
from .store import StoreError
from .map_storage import checked_path, identifier
from .project_storage import project_directories

_LOG = logging.getLogger(__name__)


def needs_upgrade(data_dir, project):
    """Recognize only owned legacy snapshots. Read at most the native format header."""
    if not project.get('_graph'):
        return False
    graph = Path(project['_graph'])
    snapshot = graph.parent
    if graph.name != 'atlas-graph.json' or snapshot.parent not in project_directories(data_dir, project['id']):
        return False
    if not (len(snapshot.name) == 32 and snapshot.name.isalnum()):
        return False
    identifier(snapshot.name, snapshot=True)
    published = checked_path(snapshot.parent, snapshot.name, graph.name, directory=False)
    if not published.is_file():
        return False
    raw = project.get('_rawGraph')
    if not raw:
        return checked_path(snapshot, 'graphify-out', 'graph.json', directory=False).is_file()
    if Path(raw) == snapshot / 'graphify-out' / 'graph.json':
        return True
    if Path(raw) != snapshot / 'code-tree' / 'graph.ctg':
        return False
    facts = checked_path(snapshot, 'code-tree', 'facts.cti', directory=False)
    with facts.open('rb') as stream:
        header = stream.read(10)
    # Never downgrade a newer index or guess the format of a damaged file.
    return (len(header) == 10 and header[:7] == b'\x08\x00\x00\x00CTI' and header[7:].isdigit()
            and 0 < int(header[7:]) < int(CURRENT_INDEX[3:]))


def _source_available(data_dir, project):
    """Require the original registered directory. A moved checkout must not redirect a build."""
    root = Path(project['path'])
    if not root.is_absolute() or not root.is_dir() or root.resolve(strict=True) != root:
        return False
    if data_dir.is_relative_to(root) or root.is_relative_to(data_dir):
        return False
    return sha256(str(root).encode()).hexdigest()[:16] == project['id']


class CodeTreeUpgrade:
    """Queue one rebuild per old revision on startup, without opening the complete graph."""

    def __init__(self, store):
        """Only the permanent server store participates. Temporary checkouts have their own TTL."""
        self.store = store
        self.pending = deque()
        self.stopped = Event()
        self.ready = False

    def start(self):
        """Capture registration identities before admitting user traffic. Do disk checks off-loop."""
        with self.store.lock:
            for project in self.store.projects.values():
                if project.get('_graph'):
                    self.pending.append(project.copy())
        if self.pending:
            try:
                self.store.executor.submit(self._advance)
            except MaintenanceBusy:
                _LOG.warning('Map upgrade deferred during storage recovery')

    def close(self):
        """Stop admission. The store owns and drains the active build."""
        self.stopped.set()

    def _advance(self):
        """Use FIFO order so the next check follows both successful and failed jobs."""
        while self.pending and not self.stopped.is_set():
            project = self.pending.popleft()
            try:
                if not needs_upgrade(self.store.data_dir, project):
                    continue
                if not _source_available(self.store.data_dir, project):
                    _LOG.warning('Map upgrade deferred for unavailable project %s', project['id'])
                    continue
                root = Path(project['path'])
                library_path(executable(root), root)
                if not self.ready:
                    if check_installation()['index'] != CURRENT_INDEX:
                        _LOG.warning('Map upgrade requires Code Tree %s', CURRENT_INDEX)
                        return
                    self.ready = True
                if self._enqueue(project):
                    return
            except (OSError, StoreError, RuntimeError, ValueError, KeyError, TypeError):
                _LOG.exception('Map upgrade deferred for project %s', project['id'])

    def _enqueue(self, project):
        """Recheck the original revision under the same lock as manual project builds."""
        with self.store.lock:
            current = self.store.projects.get(project['id'])
            if self.stopped.is_set() or not current:
                return False
            if any(current.get(key) != project.get(key) for key in ('path', '_graph', '_rawGraph')):
                return False
            if self.store.active_job:
                # A manual job was submitted during discovery. Its worker is already ahead of us.
                self.pending.appendleft(project)
            else:
                self.store.rebuild(project['id'])
            if self.pending:
                self.store.executor.submit(self._advance)
            return True
