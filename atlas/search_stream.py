"""Demand-driven, snapshot-scoped search with short waits and replayable frames."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import BoundedSemaphore, Condition, Event, Thread
from time import monotonic
from uuid import uuid4
from weakref import ref

from .checkout_maps import CheckoutMapError
from .map_maintenance import guard_executor
from .mcp_response_budget import json_bytes
from .search_stream_sources import capture_anchor, capture_sources, check_sources
from .store import StoreError
from .task_search import search_task
from .task_terms import member_parts, plan

IDLE_SECONDS = 90
MAX_STREAMS = 24
MAX_FRAMES = 4


@dataclass(frozen=True)
class Scope:
    """Bind the opaque cursor to one permanent project or one checkout and its snapshot."""
    temporary: bool
    key: str
    snapshot: str


@dataclass
class _Stream:
    """Only one worker at a time advances the generator. Frames never contain a full graph."""
    scope: Scope
    iterator: object
    touched: float
    stopped: Event
    owner: ref
    identifier: str = field(default_factory=lambda: uuid4().hex)
    frames: list = field(default_factory=list)
    sources: dict = field(default_factory=dict)
    running: bool = False

    def envelope(self, stage, cursor, **fields):
        """Pass the cursor back unchanged on a heartbeat, advancing only on real data."""
        identity = (dict(checkoutSessionId=self.scope.key, temporary=True) if self.scope.temporary
                    else dict(projectId=self.scope.key))
        return dict(streamId=self.identifier, snapshotId=self.scope.snapshot, cursor=cursor,
                    stage=stage, done=stage in ('final', 'error', 'cancelled'), **identity, **fields)


def _reader(scope, store, project, body, stopped):
    """Select a lazy reader. It must release all leases and graph references before yield."""
    if body.kind in ('position', 'impact'):
        from .search_stream_position import position_events
        session = scope.key if scope.temporary else None
        return position_events(store, project, body, stopped, session_id=session)
    if body.kind == 'execution':
        from .search_stream_execution import execution_events
        return execution_events(store, project, body, stopped)
    return _events(store, project, body, stopped)


def _events(store, project, body, stopped):
    """Offer one cheap symbol preview before starting the wider task graph traversal."""
    from .search_stream_producer import preview_nodes, stream_nodes
    if body.kind == 'nodes':
        yield from stream_nodes(store, project, body.snapshotId, body.query, body.limit, stopped)
        return
    terms, _, _ = plan(body.query)
    if not terms:
        raise StoreError('Specify a symbol, route or keyword.', 422)
    member, _ = member_parts(terms[0])
    yield from preview_nodes(store, project, body.snapshotId, member, body.limit, stopped,
                             max_previews=1)
    if not stopped.is_set():
        result = search_task(store, project, body.snapshotId, body.query, body.limit, mode='context')
        yield dict(stage='final', result=result)


class SearchStreams:
    """Own bounded local cursors. No background scan runs while the consumer decides."""

    def __init__(self, store, sessions, clock=monotonic):
        """Keep independent state per running Atlas server. Start the idle reaper on first use."""
        self.store = store
        self.sessions = sessions
        self.clock = clock
        self.changed = Condition()
        self.entries = {}
        self.closed = Event()
        pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='search-stream')
        self.pool = guard_executor(pool, store.maintenance)
        self.slots = BoundedSemaphore(MAX_STREAMS)
        self.reaper = None

    @contextmanager
    def _access(self, scope, owner=None):
        """Never hold a checkout lease across frames or while waiting for the client."""
        if scope.temporary:
            with self.sessions.access(scope.key) as entry:
                if owner is not None and owner() is not entry.store:
                    raise StoreError('Checkout changed. Start a new stream.', 410)
                entry.store.assert_snapshot(entry.project_id, scope.snapshot)
                yield entry.store, entry.project_id
        else:
            self.store.assert_snapshot(scope.key, scope.snapshot)
            yield self.store, scope.key

    def start(self, scope, body):
        """Validate the publication before allocating a cursor, without opening the whole graph."""
        with self._access(scope) as (store, project):
            stopped = Event()
            sources = capture_anchor(store, project, body)
            iterator = _reader(scope, store, project, body, stopped)
        with self.changed:
            self._expire()
            if self.closed.is_set():
                raise StoreError('Atlas is stopping.', 503)
            if len(self.entries) >= MAX_STREAMS:
                # Replay of a completed search is best effort. Never evict active searches.
                completed = (s for s in self.entries.values() if s.frames and s.frames[-1]['done'])
                oldest = min(completed, key=lambda item: item.touched, default=None)
                if oldest is None:
                    raise StoreError('Too many searches. Finish or cancel an existing stream.', 429)
                del self.entries[oldest.identifier]
            if self.reaper is None:
                self.reaper = Thread(target=self._reap, daemon=True, name='search-stream-idle')
                self.reaper.start()
            stream = _Stream(scope, iterator, self.clock(), stopped, ref(store), sources=sources)
            self.entries[stream.identifier] = stream
            return stream.identifier

    def _get(self, scope, identifier):
        """Return the same non-disclosing error for expired cursors and foreign scopes."""
        self._expire()
        stream = self.entries.get(identifier)
        if stream is None or stream.scope != scope:
            raise StoreError('Search stream unavailable. Start a new search.', 410)
        return stream

    def cancel(self, scope, identifier):
        """Stop future work immediately. An in-progress shared read can still serve other users."""
        with self.changed:
            stream = self._get(scope, identifier)
            stream.stopped.set()
            del self.entries[identifier]
            self.changed.notify_all()
            return stream.envelope('cancelled', len(stream.frames))

    def read(self, scope, identifier, cursor, wait_ms):
        """Share duplicate next calls, retaining the exact same frame for transport retries."""
        with self.changed:
            stream = self._get(scope, identifier)
            count = len(stream.frames)
            if cursor < 0 or cursor > count or (cursor == count and count and stream.frames[-1]['done']):
                raise StoreError('Use the cursor from the last nonterminal response.', 409)
            stream.touched = self.clock()
            if cursor == count and not stream.running:
                if not self.slots.acquire(blocking=False):
                    raise StoreError('Search workers busy. Retry shortly.', 429)
                stream.running = True
                try:
                    self.pool.submit(self._advance, stream)
                except BaseException:
                    stream.running = False
                    self.slots.release()
                    raise
            self.changed.wait_for(lambda: stream.stopped.is_set() or cursor < len(stream.frames),
                                  timeout=wait_ms / 1000)
            if stream.stopped.is_set():
                return stream.envelope('cancelled', cursor)
            if cursor == len(stream.frames):
                return stream.envelope('waiting', cursor, retryAfterMs=250)
            frame = stream.frames[cursor]
            sources = stream.sources
        # Never replay a previous publication after a rebuild or checkout retirement.
        if frame['stage'] != 'error':
            with self._access(scope, stream.owner) as (store, project):
                check_sources(store, project, scope.snapshot, sources)
                if stream.stopped.is_set():
                    return stream.envelope('cancelled', cursor)
        return frame

    def _step(self, stream, cursor):
        """Validate prior evidence and detach one frame while its host snapshot is pinned."""
        snapshot = stream.scope.snapshot
        with self._access(stream.scope, stream.owner) as (store, project):
            check_sources(store, project, snapshot, stream.sources)
            event = next(stream.iterator)
            store.assert_snapshot(project, snapshot)
            sources = capture_sources(store, project, snapshot, event)
            check_sources(store, project, snapshot, stream.sources)
        frame = stream.envelope(cursor=cursor, **event)
        if cursor >= MAX_FRAMES and not frame['done']:
            raise StoreError('Too many search frames.', 500)
        if json_bytes(frame) > 64_000:
            raise StoreError('Search frame too large.', 413)
        return frame, sources

    def _advance(self, stream):
        """Publish a single bounded page. Private exception details never cross the transport."""
        try:
            if stream.stopped.is_set():
                return
            cursor = len(stream.frames) + 1
            sources = {}
            try:
                frame, sources = self._step(stream, cursor)
            except (StoreError, CheckoutMapError) as error:
                frame = stream.envelope('error', cursor, status=error.status, code='search_failed')
            except Exception:
                frame = stream.envelope('error', cursor, status=500, code='search_failed')
            with self.changed:
                if not stream.stopped.is_set():
                    stream.sources = sources | stream.sources
                    stream.frames.append(frame)
                    if frame['done']:
                        stream.iterator = None
                stream.running = False
                self.changed.notify_all()
        finally:
            self.slots.release()

    def _expire(self):
        """Release abandoned previews and terminal replies, including any queued worker."""
        for identifier, stream in list(self.entries.items()):
            if self.clock() - stream.touched >= IDLE_SECONDS:
                stream.stopped.set()
                del self.entries[identifier]
                self.changed.notify_all()

    def _reap(self):
        """Collect even when no further requests arrive."""
        while not self.closed.wait(10):
            with self.changed:
                self._expire()

    def close(self):
        """Wake waiters and drain active steps before Atlas closes the underlying stores."""
        with self.changed:
            self.closed.set()
            for stream in self.entries.values():
                stream.stopped.set()
            self.entries.clear()
            self.changed.notify_all()
        self.pool.shutdown(wait=True, cancel_futures=True)
        if self.reaper:
            self.reaper.join()
