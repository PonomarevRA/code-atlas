"""Optional, in-process handoff of the exact source bytes accepted by Code Tree."""

from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path


@dataclass(frozen=True, slots=True)
class PreparedSources:
    """Immutable references in scan order, including settings and unchanged inputs."""

    root: Path
    files: tuple[tuple[str, bytes], ...] = field(repr=False)
    source_bytes: int


class SourceCapture:
    """One request for a complete snapshot. Check snapshot and error after the call returns."""

    def __init__(self, *, previous: PreparedSources | None = None,
                 max_files: int = 250_000, max_bytes: int = 2 << 30):
        """
        Retain at most max_files entries and max_bytes of accepted source content.

        Supply previous only for metadata-only reuse. A different root or digest cannot
        supply a missing input. Invalid limits raise ValueError and an invalid previous
        type raises TypeError before analysis starts. Use one instance per operation.
        """
        if type(max_files) is not int or type(max_bytes) is not int or min(max_files, max_bytes) < 0:
            raise ValueError('Source capture limits must be non-negative integers')
        if previous is not None and not isinstance(previous, PreparedSources):
            raise TypeError('Expected a previous PreparedSources snapshot')
        self.snapshot: PreparedSources | None = None
        self.error: str | None = None
        self._used = False
        self._previous = previous
        self._index: dict[str, bytes] | None = None
        self._files: dict[str, bytes] = {}
        self._size = 0
        self._max_files = max_files
        self._max_bytes = max_bytes

    def _discard(self, reason: str) -> None:
        """Drop all retained references as soon as a complete handoff becomes impossible."""
        self.snapshot = None
        self.error = reason
        self._files.clear()
        self._previous = self._index = None

    def _restart_stream(self) -> None:
        """Discard the rejected attempt before the adapter replays every source."""
        self._files.clear()
        self._size = 0
        self._previous = self._index = None
        self.error = None

    def _reuse(self, root: Path, name: str, digest: str) -> bytes | None:
        """Check prior bytes against this scan's source record without opening the path."""
        if self._index is None:
            if self._previous is None or self._previous.root != root.absolute():
                return None
            try:
                self._index = dict(self._previous.files)
                if len(self._index) != len(self._previous.files):
                    return None
            except (TypeError, ValueError):
                # A caller-constructed, malformed snapshot must not abort the native scan.
                return None
            self._previous = None
        data = self._index.get(name)
        if type(data) is not bytes or sha256(data).hexdigest() != digest:
            return None
        return data

    def _add(self, root: Path, name: str, data: bytes | None, digest: str) -> None:
        """Keep the current read or verified prior bytes before the stream skips a PUT."""
        if self.error is not None:
            return
        if len(self._files) >= self._max_files:
            self._discard('file-limit')
            return
        # The adapter already rejects absolute paths, traversal and noncanonical names.
        if name in self._files or '\\' in name or ':' in name:
            self._discard('invalid-or-duplicate-path')
            return
        if data is None:
            data = self._reuse(root, name, digest)
            if data is None:
                self._discard('missing-or-mismatched-input')
                return
        if self._size + len(data) > self._max_bytes:
            self._discard('byte-limit')
            return
        self._files[name] = data
        self._size += len(data)

    def _publish(self, root: Path, diagnostics: dict) -> None:
        """Publish only after this entry point's final coverage and success checks."""
        if self.error is not None:
            return
        if diagnostics['analysisStatus'] != 'complete' or diagnostics['sourceFileCount'] != len(self._files):
            self._discard('incomplete-analysis')
            return
        self.snapshot = PreparedSources(root.absolute(), tuple(self._files.items()), self._size)


@contextmanager
def capture_session(capture: SourceCapture | None):
    """Scope a one-shot capture to one adapter operation, preserving analysis exceptions."""
    if capture is None:
        yield None
        return
    if capture._used:
        capture._discard('capture-already-used')
        yield None
        return
    capture._used = True
    try:
        yield capture
    except BaseException:
        capture._discard('analysis-failed')
        raise
    finally:
        capture._files.clear()
        capture._previous = capture._index = None
