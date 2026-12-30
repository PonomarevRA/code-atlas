"""Serve bounded, snapshot-pinned C# flow queries without materializing the Atlas graph."""
import json
import stat
from threading import Lock, Timer
from time import monotonic

from fastapi import Response

from .api_models import ValueTraceInput
from .code_tree_flow import FlowSession
from .map_storage import checked_path
from .project_storage import snapshot_directory
from .store import StoreError


def _location(store, project: str, snapshot: str):
    """Accept only the published sidecars of the requested project, never paths from a client."""
    root = store.source_scope(project, snapshot)
    raw = store.raw_graph(project)
    try:
        folder = snapshot_directory(store.data_dir, project, snapshot)
        index = checked_path(folder, 'code-tree')
        if raw != index / 'graph.ctg':
            raise ValueError('Unexpected provider')
        files = []
        for name in ('graph.ctg', 'facts.cti', 'symbols.cts', 'bindings.ctb'):
            info = (index / name).lstat()
            if not stat.S_ISREG(info.st_mode):
                raise ValueError('Missing or linked sidecar')
            files.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    except (OSError, ValueError) as error:
        raise StoreError('Перестройте карту с Code Tree для трассировки C#.', 409) from error
    return root, index, tuple(files)


class ValueTraces:
    """Keep at most one native snapshot per server and serialize its non-reentrant API."""

    def __init__(self, store, idle_seconds=10):
        """Bound idle retention even if the editor never explicitly closes the map."""
        self.store = store
        self.idle_seconds = idle_seconds
        self.lock = Lock()
        self.timer = None
        self.session = None
        self.key = None
        self.deadline = 0
        self.closed = False

    def _discard(self):
        """Drop mappings under the session lock, including after failed native calls."""
        if self.session is not None:
            self.session.close()
            self.session = self.key = None

    def _schedule(self, delay):
        """Run one expiry check per idle interval, not a new thread per cursor event."""
        self.timer = Timer(delay, self._expire)
        self.timer.daemon = True
        self.timer.start()

    def _expire(self):
        """Recheck the latest deadline under the lock before closing a session."""
        with self.lock:
            self.timer = None
            if self.session is None:
                return
            remaining = self.deadline - monotonic()
            if remaining > 0:
                self._schedule(remaining)
            else:
                self._discard()

    def close(self):
        """Stop the timer and release the session on application shutdown."""
        with self.lock:
            self.closed = True
            if self.timer:
                self.timer.cancel()
            self._discard()

    def _query(self, key, body):
        """Reopen on a changed snapshot or source, even for hits in the C++ file cache."""
        root, index, _ = key
        if self.key != key or monotonic() >= self.deadline:
            self._discard()
        if self.session is not None and not self.session.sources_match():
            self._discard()
        if self.session is None:
            self.session = FlowSession(root, index)
            self.key = key
        result = self.session.query(body)
        stamps = self.session.stamps
        # Coarse timestamps and very recent writes require a fresh fingerprint next time.
        if len(stamps) > 256 or None in stamps.values():
            self._discard()
        else:
            self.deadline = monotonic() + self.idle_seconds
            if self.timer is None:
                self._schedule(self.idle_seconds)
        return result

    def run(self, project_id: str, body: ValueTraceInput):
        """Return only results for a still-published snapshot, without holding the store lock."""
        if not self.lock.acquire(timeout=2):
            raise StoreError('Трассировка занята. Повторите запрос.', 429)
        try:
            if self.closed:
                raise StoreError('Atlas завершает работу.', 503)
            key = _location(self.store, project_id, body.snapshotId)
            result = self._query(key, body)
            self.store.assert_snapshot(project_id, body.snapshotId)
        except Exception:
            self._discard()
            raise
        finally:
            self.lock.release()
        return trace_response(project_id, body.snapshotId, result)


def trace_response(project_id, snapshot, result):
    """Keep the same JSON envelope and cursor-miss status for both snapshot scopes."""
    if result is None:
        raise StoreError('В одной из позиций нет отслеживаемого значения C# в этом снимке.', 422)
    # Code Tree already wrote a complete JSON object. Only encode the Atlas IDs.
    ids = json.dumps({'snapshotId': snapshot, 'projectId': project_id}).encode()
    return Response(b''.join((ids[:-1], b',"trace":', result, b'}')), media_type='application/json')
