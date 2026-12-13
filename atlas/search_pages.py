"""Small detached search pages for snapshots too large to retain as Python graphs."""

from collections import OrderedDict
from concurrent.futures import Future
from hashlib import sha256
import json
from threading import Lock

from .interactive_snapshot import InteractiveCache


class SearchPages:
    """Serialize identical reads per store independently of its registry lock.

    Callers own the lock while deriving a key and publishing a page. Retained
    values contain JSON bytes only. No raw graph or search history is persisted.
    A miss or an over-budget page follows the ordinary snapshot path.
    """

    MAX_BYTES = 2 * 1024 * 1024
    MAX_PAGES = 16

    def __init__(self):
        self.lock = Lock()
        self.interactive = InteractiveCache()
        self.pending = {}
        self.pending_lock = Lock()
        self.pages = OrderedDict()
        self.compact_index = None
        self.size = 0

    def share(self, key, read):
        """
        Coalesce overlapping requests for the same path, query and projection.

        The reader validates all source stamps. After it returns, later callers
        must validate them anew, including when a page is still cached. A failed
        read wakes all waiters without retaining the failure or its traceback.
        """
        with self.pending_lock:
            pending = self.pending.get(key)
            owner = pending is None
            if owner:
                pending = self.pending[key] = Future()
        if owner:
            try:
                pending.set_result(read())
            except BaseException as error:
                pending.set_exception(error)
                raise
            finally:
                with self.pending_lock:
                    self.pending.pop(key, None)
        return pending.result()

    @staticmethod
    def key(project_id, path, stamp, query, limit, excluded):
        """Partition by project, source and overlay revisions, query and projection limits."""
        identity = [project_id, str(path), stamp, query.strip().casefold(), limit, excluded]
        return sha256(json.dumps(identity, separators=(',', ':')).encode()).digest()

    def read(self, key):
        """Decode a fresh response so callers can safely attach their own checkout metadata."""
        payload = self.pages.get(key)
        if payload is None:
            return None
        self.pages.move_to_end(key)
        return json.loads(payload)

    def publish(self, key, result):
        """Retain bounded detached bytes, evicting least recently used pages first."""
        payload = json.dumps(result, separators=(',', ':')).encode()
        if len(payload) > self.MAX_BYTES:
            return
        self.size -= len(self.pages.pop(key, b''))
        while self.pages and (len(self.pages) >= self.MAX_PAGES or self.size + len(payload) > self.MAX_BYTES):
            self.size -= len(self.pages.popitem(last=False)[1])
        self.pages[key] = payload
        self.size += len(payload)

    def clear(self):
        """Drop all pages during exclusive map maintenance."""
        self.compact_index = None
        self.interactive.entry = None
        self.pages.clear()
        self.size = 0
