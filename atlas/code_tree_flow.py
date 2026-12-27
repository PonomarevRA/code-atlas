"""Bounded, synchronous value-flow bindings for Code Tree ABI 1."""
import ctypes as c
from functools import lru_cache
import os
from pathlib import Path
from time import time_ns

from .api_models import ValueTraceInput
from .code_tree_adapter import CURRENT_INDEX, CodeTreeError, executable
from .code_tree_incremental import read_fenced_source, source_identity, stable_source_identity
from .code_tree_native import _View, _load, library_path
from .store import StoreError

_READ = c.CFUNCTYPE(c.c_int32, c.c_void_p, _View, c.POINTER(_View))
_WRITE = c.CFUNCTYPE(c.c_int32, c.c_void_p, _View)
_DIRECTIONS = {"backward": 0, "forward": 1, "both": 2}
_MAX_JSON = 2 << 20


@lru_cache(maxsize=1)
def _bind(library: Path):
    """Bind the optional flow entry points separately so older readers still work."""
    api = _load(library)
    api.ct_flow_open.argtypes = [c.c_char_p, c.c_char_p, _READ, c.c_void_p, c.POINTER(c.c_void_p)]
    api.ct_flow_query.argtypes = [c.c_void_p, c.POINTER(c.c_char_p), c.c_size_t, c.c_uint32,
                                  c.c_size_t, _WRITE, c.c_void_p]
    api.ct_flow_open.restype = api.ct_flow_query.restype = c.c_int32
    api.ct_last_error.argtypes = []
    api.ct_last_error.restype = c.c_char_p
    api.ct_flow_close.argtypes = [c.c_void_p]
    api.ct_flow_close.restype = None
    return api


class FlowSession:
    """Own one ABI handle and keep the borrowed input buffer alive until the next read."""

    def __init__(self, root: Path, index: Path):
        """Open an incremental index with descriptor-fenced reads from the registered root."""
        self.root = root
        self.handle = c.c_void_p()
        self.buffer = None
        self.stamps = {}
        try:
            self.api = _bind(library_path(executable(root), root))
        except (AttributeError, CodeTreeError, OSError, ValueError) as error:
            raise StoreError('Установите Code Tree с поддержкой ct_flow_query.', 503) from error
        self.read = _READ(self._read)
        if self.api.ct_flow_open(os.fsencode(index), None, self.read, None, c.byref(self.handle)):
            self.read = None
            raise StoreError(f'Для трассировки пересоберите снимок с Code Tree {CURRENT_INDEX}.', 409)

    def _read(self, context, name, output):
        """Supply the original bytes for native fingerprint checks. Never unwind through C."""
        try:
            path = Path(name.text())
            if path.is_absolute() or '..' in path.parts or not path.parts:
                return -1
            self.buffer, stamp = read_fenced_source(self.root, path, 16 << 20)
            self.stamps.setdefault(path, stamp)
            output[0] = _View(c.cast(c.c_char_p(self.buffer), c.c_void_p), len(self.buffer))
            return 0
        except Exception:
            return -1

    def query(self, body: ValueTraceInput) -> bytes | None:
        """Copy bounded JSON, returning None only for a cursor miss on an intact session."""
        payload = []
        oversized = False

        @_WRITE
        def receive(context, view):
            """Copy the transient bytes before the native result is destroyed."""
            nonlocal oversized
            if view.size > _MAX_JSON:
                oversized = True
                return -1
            try:
                payload.append(c.string_at(view.data, view.size))
                return 0
            except Exception:
                return -1

        points = (c.c_char_p * len(body.points))(*(point.encode() for point in body.points))
        status = self.api.ct_flow_query(self.handle, points, len(points), _DIRECTIONS[body.direction],
                                        body.budget, receive, None)
        self.buffer = None
        if oversized:
            raise StoreError('Уменьшите бюджет обхода или число точек.', 413)
        if status == -1:
            # Cursor motion over whitespace is normal. Never expose native path diagnostics.
            reason = self.api.ct_last_error() or b''
            if reason == b'no traceable value at point' or reason.startswith(b'source absent from snapshot:'):
                return None
            raise StoreError('Укажите позицию внутри имени C# в текущем снимке.', 422)
        if status:
            raise StoreError('Исходники или индекс недоступны. Проверьте ревизию карты.', 409)
        return payload[0]

    def sources_match(self) -> bool:
        """Check all previously parsed files, including helpers absent from visible edges.

        On hosts with O_NOFOLLOW_ANY, the kernel enforces the full relative path
        in one open. Other hosts use Atlas's descriptor walk for every component.
        In either case a changed identity forces native fingerprint verification.
        """
        if os.environ.get('ATLAS_CODE_TREE_VERIFY_SOURCES') == '1':
            return False
        if not hasattr(os, 'O_NOFOLLOW_ANY'):
            return all(source_identity(self.root, path) == identity for path, identity in self.stamps.items())
        try:
            directory = os.open(self.root, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
            try:
                return self._match_files(directory)
            finally:
                os.close(directory)
        except OSError:
            return False

    def _match_files(self, directory: int) -> bool:
        """Validate readable files against their original descriptor identity without reading contents."""
        flags = os.O_RDONLY | os.O_NOFOLLOW_ANY | os.O_NONBLOCK
        now = time_ns()
        for path, identity in self.stamps.items():
            fd = os.open(path, flags, dir_fd=directory)
            try:
                if stable_source_identity(os.fstat(fd), now) != identity:
                    return False
            finally:
                os.close(fd)
        return True

    def close(self):
        """Release native snapshot mappings after the last synchronous call."""
        self.api.ct_flow_close(self.handle)
        self.read = None
