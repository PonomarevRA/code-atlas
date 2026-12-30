"""Session-local Code Tree updates. Published maps and source files stay read-only."""
from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .code_tree_adapter import _read_input, _source_frame, _worker, executable
from .code_tree_incremental import verified_sources
from .code_tree_native import engine_digest, library_path
from .position_context.native import NativeIndex
from .store import StoreError
from .value_trace import _location

_EXTENSIONS = {'.cs', '.py', '.js', '.jsx', '.mjs', '.cjs', '.ts', '.tsx', '.mts', '.cts'}


class EditorUpdate(BaseModel):
    """The editor supplies a relative name and a digest, never bytes or an index path."""

    model_config = ConfigDict(extra='forbid')
    snapshotId: str = Field(min_length=1, max_length=128)
    file: str = Field(min_length=1, max_length=4096)
    expectedSourceHash: str = Field(pattern=r'^[0-9a-f]{64}$')

    @field_validator('file')
    @classmethod
    def relative_source(cls, value):
        """Allow only canonical paths to source types understood by position queries."""
        if (any(ord(char) < 32 or char in '\\:' for char in value)
                or any(part in ('', '.', '..') for part in value.split('/'))
                or len(value.encode()) > 4096 or Path(value).suffix.lower() not in _EXTENSIONS):
            raise ValueError('Expected a project-relative source file')
        return value


class RebuildRequired(StoreError):
    """Distinguish an incompatible base from a stale save that can be retried."""

    def __init__(self):
        """Send no local storage paths across the HTTP boundary."""
        super().__init__('Перестройте карту Atlas с текущей версией Code Tree.', 409)


def _stamp(path):
    """Detect replacement, truncation or an in-place change, including restored mtime."""
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _update(binary, base, work, filename, data):
    """Send exactly one PUT. No inventory or implicit DELETE for other project files."""
    name = filename.encode()
    with _worker([binary, 'update', str(base), 'snapshot'], work,
                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, timeout=90) as child:
        with child.stdin as stream:
            stream.write(f'CTSTREAM1\nPUT {len(name)} {len(data)}\n'.encode('ascii'))
            stream.write(name)
            stream.write(data)
            stream.write(b'END\n')
        # The CLI includes graph metadata. Expose only numeric incremental counters.
        report = child.stdout.read(65537)
        if len(report) > 65536:
            raise ValueError('Code Tree report exceeds editor budget')
    stats = json.loads(report)
    return {key: stats[key] for key in ('parsed', 'rebound', 'reused', 'deleted', 'fastUpdate',
                                        'decodedFiles', 'patched', 'selective')
            if type(stats.get(key)) in (bool, int)}


class EditorIndex:
    """Own a checked base and at most one committed private revision for this server."""

    def __init__(self, store, project, snapshot):
        """Only a complete, engine-bound source manifest may seed an incremental update."""
        self.store, self.project, self.base = store, project, snapshot
        self.root, self.directory, self.files = _location(store, project, snapshot)
        self.manifest = self.directory / 'atlas.cth'
        self.binary = Path(executable(self.root))
        self.library = library_path(self.binary, self.root)
        try:
            self.stamps = self._identities()
            engine = engine_digest(self.binary, self.library)
            records = verified_sources(self.directory, self.root, engine)
            self.hashes = {name: source.digest for name, source in records.items()}
            self.check_base()
        except (OSError, ValueError) as error:
            raise RebuildRequired() from error
        self.revision = snapshot
        self.temporary = None
        self.index = self.original = NativeIndex(self.library, self.directory)
        self.published = self.directory
        self.changed = {}
        self.current_stamps = self.files

    def _identities(self):
        """Pin the original manifest, CLI and ABI library alongside the four base artifacts."""
        return tuple(_stamp(path) for path in (self.manifest, self.binary, self.library))

    def check_base(self):
        """Refuse to reuse a view across map publication, sidecar replacement or upgrade."""
        root, _, files = _location(self.store, self.project, self.base)
        if self.files != files or root != self.root or self._identities() != self.stamps:
            raise RebuildRequired()

    def check_current(self):
        """Reject in-place replacement of any supposedly immutable session artifact."""
        self.check_base()
        if self.temporary is not None and self.current_stamps != self._artifacts(self.directory):
            raise RebuildRequired()

    @staticmethod
    def _artifacts(directory):
        """Record the identities of all four co-dependent private Code Tree files."""
        return tuple(_stamp(directory / name) for name in
                     ('graph.ctg', 'facts.cti', 'symbols.cts', 'bindings.ctb'))

    def close(self):
        """Unmap before deleting only the directory created for this editor revision."""
        self.original.close()
        self._discard_delta()

    def _discard_delta(self):
        """The published index remains mapped for an inexpensive exact undo."""
        if self.temporary is not None:
            self.index.close()
            self.temporary.cleanup()
            self.temporary = None

    def _read(self, body):
        """Read only existing members and require an exact byte match with the save."""
        if body.file not in self.hashes:
            raise StoreError('Файла нет в индексе. Обновите основную карту проекта.', 404)
        data, source = _read_input(self.root, Path(body.file))
        if source.digest != body.expectedSourceHash:
            raise StoreError('Файл уже изменился. Повторите обновление.', 409)
        return _source_frame(Path(body.file), data)[0]

    @contextmanager
    def prepare(self, body):
        """Stage a candidate without excluding readers of the previous revision."""
        data = self._read(body)
        if self.hashes[body.file] == body.expectedSourceHash:
            yield None, {'put': 0}
            return
        if len(self.changed) == 1 and self.changed.get(body.file) == body.expectedSourceHash:
            yield (None, self.original, self.published), {'put': 0, 'restoredBase': True}
            return

        temporary = TemporaryDirectory(prefix='atlas-editor-')
        candidate = None
        try:
            work = Path(temporary.name).resolve()
            if work.is_relative_to(self.root):
                raise StoreError('Временный каталог индекса должен быть вне проекта.', 409)
            stats = _update(str(self.binary), self.directory, work, body.file, data)
            candidate = NativeIndex(self.library, work / 'snapshot')
            yield (temporary, candidate, work / 'snapshot'), {'put': 1, 'incremental': stats}
        finally:
            if self.temporary is not temporary:
                if candidate is not None:
                    candidate.close()
                temporary.cleanup()

    def commit(self, body, candidate):
        """Check for a superseding save before switching mappings under the reader lock."""
        self._read(body)
        if candidate is None:
            return 'unchanged'
        temporary, index, directory = candidate
        stamps = self._artifacts(directory)
        self._discard_delta()
        self.temporary, self.index, self.directory = temporary, index, directory
        self.current_stamps = stamps
        original_hash = self.changed.setdefault(body.file, self.hashes[body.file])
        if original_hash == body.expectedSourceHash:
            del self.changed[body.file]
        self.hashes[body.file] = body.expectedSourceHash
        self.revision = 'editor-' + uuid4().hex
        return 'updated'
