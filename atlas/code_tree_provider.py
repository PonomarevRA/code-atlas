"""Select a trusted, per-profile Code Tree pair for the lifetime of one Atlas server."""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
import sys
from threading import Lock

from .map_storage import checked_path

LIBRARY = 'libcodetree.dylib' if sys.platform == 'darwin' else 'libcodetree.so'
_guard = Lock()
_active = None
_servers = 0


@dataclass(frozen=True)
class Engine:
    """The two files in a managed release always move together."""

    binary: Path
    library: Path

    @classmethod
    def at(cls, folder: Path):
        """Reject links and partial bundles before launching a CLI or loading native code."""
        binary = checked_path(folder, 'code-tree', directory=False)
        library = checked_path(folder, LIBRARY, directory=False)
        if not binary.is_file() or not os.access(binary, os.X_OK) or not library.is_file():
            raise ValueError(f'Нужны исполняемый code-tree и {LIBRARY} из одной сборки.')
        return cls(binary, library)

    def fingerprint(self) -> str:
        """Use the same content key as the published graph and incremental manifest."""
        from .code_tree_native import engine_digest
        return engine_digest(self.binary, self.library).hex()


def profile_directory(data_dir: Path) -> Path:
    """Keep executable selections outside projects, imported data, backups and the app bundle."""
    profile = sha256(os.fsencode(data_dir.resolve())).hexdigest()
    return checked_path(Path.home(), '.code-atlas', 'engines', profile)


def selected_engine(data_dir: Path) -> Engine | None:
    """Accept a content key, never an arbitrary executable path from a project or registry."""
    directory = profile_directory(data_dir)
    pointer = checked_path(directory, 'active', directory=False)
    if not pointer.exists():
        return None
    with pointer.open('rb') as stream:
        key = stream.read(65)
    if not re.fullmatch(rb'[0-9a-f]{64}', key):
        raise ValueError('Некорректный идентификатор сборки Code Tree.')
    name = key.decode('ascii')
    engine = Engine.at(checked_path(directory, name))
    if engine.fingerprint() != name:
        raise ValueError('Содержимое установленного Code Tree изменилось.')
    return engine


def active_engine() -> Engine | None:
    """Expose one immutable choice to workers, including those outside the event loop."""
    return _active


@contextmanager
def bind_engine(engine: Engine | None):
    """Prevent a second embedded server or a probe from switching libraries under live readers."""
    global _active, _servers
    with _guard:
        if _servers and engine != _active:
            raise RuntimeError('Для другого Code Tree запустите отдельный процесс Atlas.')
        _active = engine
        _servers += 1
    try:
        yield
    finally:
        with _guard:
            _servers -= 1
            if not _servers:
                _active = None
