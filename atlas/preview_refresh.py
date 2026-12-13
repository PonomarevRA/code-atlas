"""One store-owned queue for lazy SQLite map refreshes across all projection readers."""
from concurrent.futures import Future, ThreadPoolExecutor
import logging
from threading import Lock

from .map_maintenance import guard_executor

_LOG = logging.getLogger(__name__)


class PreviewRefresh:
    """Share one in-flight refresh per canonical revision and hold at most one graph."""

    def __init__(self, maintenance):
        """
        Register queued work with the store's cleanup boundary.

        Args:
            maintenance: Gate shared with requests, map publication and exclusive cleanup.
        """
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='map-preview')
        self._executor = guard_executor(pool, maintenance)
        self._lock = Lock()
        self._pending = {}

    def run(self, key, build, *, overview_only):
        """
        Join an existing build or schedule one without retaining a graph in the queue.

        Args:
            key: Project, canonical path and exact source identity.
            build: Worker receiving a callback for an optional complete, encoded overview.
            overview_only: Allow the caller to resume before the detail index is published.
        Returns:
            Detached overview JSON if supplied early, otherwise None to reopen SQLite.
        Raises:
            Exception: Worker failure before the requested projection became ready.
        """
        with self._lock:
            if key not in self._pending:
                ready = Future()
                done = self._executor.submit(self._run, key, build, ready)
                self._pending[key] = ready, done
            ready, done = self._pending[key]
        return ready.result() if overview_only else done.result()

    def _run(self, key, build, ready):
        """
        Finish both wait paths and forget the job on success or failure.

        Args:
            key: Revision admitted by run.
            build: Worker that publishes a complete SQLite file atomically.
            ready: Overview waiters, possibly already released with a verified aggregate.
        Raises:
            BaseException: Propagated to detail readers and any waiting overview readers.
        """
        try:
            build(ready.set_result)
            if not ready.done():
                ready.set_result(None)
        except BaseException as error:
            if ready.done():
                _LOG.warning('Background map index unavailable for %s: %s', key[0], error)
            else:
                ready.set_exception(error)
            raise
        finally:
            with self._lock:
                self._pending.pop(key, None)

    def close(self):
        """
        Drain admitted jobs before the store releases its map storage.
        """
        self._executor.shutdown(wait=True)
