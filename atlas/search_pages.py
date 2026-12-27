"""Small detached search pages for snapshots too large to retain as Python graphs."""

from collections import OrderedDict
from concurrent.futures import Future
from hashlib import sha256
import json
from threading import BoundedSemaphore, Lock

from .interactive_snapshot import InteractiveCache


class SearchPages:
    """Serialize identical reads per store independently of its registry lock.

    The cache lock protects only references and LRU accounting. Revision checks,
    decoding and JSON conversion run outside it. Cold searches have a separate
    admission limit so even a burst of misses cannot crowd out a warm page.
    """

    MAX_BYTES = 2 * 1024 * 1024
    MAX_PAGES = 16

    def __init__(self):
        """
        Admit up to two cold search decodes per store independently of cache hits.
        """
        self.lock = Lock()
        self.cold_slots = BoundedSemaphore(2)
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
    def key(project_id, path, compact, query, limit, excluded):
        """
        Partition pages by project, snapshot path, query and projection limits.
        Each stored page also carries a revision that must match before delivery.
        """
        identity = [project_id, str(path), compact, query.strip().casefold(), limit, excluded]
        return sha256(json.dumps(identity, separators=(',', ':')).encode()).digest()

    @staticmethod
    def revision(stamp):
        """
        Keep a fixed-size fingerprint of all source, health and semantic inputs in each page.
        """
        return sha256(json.dumps(stamp, separators=(',', ':')).encode()).hexdigest()

    def read(self, key):
        """
        Pin immutable bytes for a page, returning a detached response or None on a miss.
        """
        with self.lock:
            payload = self.pages.get(key)
            if payload is None:
                return None
            self.pages.move_to_end(key)
        return json.loads(payload)

    def publish(self, key, result):
        """
        Encode the page before locking, then update bytes and eviction order atomically.
        """
        payload = json.dumps(result, separators=(',', ':')).encode()
        if len(payload) > self.MAX_BYTES:
            return
        with self.lock:
            self.size -= len(self.pages.pop(key, b''))
            while self.pages and (len(self.pages) >= self.MAX_PAGES or self.size + len(payload) > self.MAX_BYTES):
                self.size -= len(self.pages.popitem(last=False)[1])
            self.pages[key] = payload
            self.size += len(payload)

    def index_for(self, identity):
        """
        Pin the immutable compact index only for the requested project, path and revision.
        """
        with self.lock:
            index = self.compact_index
            return index if index is not None and index.identity == identity else None

    def remember_index(self, index):
        """
        Replace the one retained compact projection without invalidating active readers.
        """
        with self.lock:
            self.compact_index = index

    def discard_index(self, index):
        """
        Remove a malformed projection only if it is still the retained instance.
        """
        with self.lock:
            if self.compact_index is index:
                self.compact_index = None

    def clear(self):
        """Drop all pages during exclusive map maintenance."""
        self.compact_index = None
        self.interactive.clear()
        self.pages.clear()
        self.size = 0
