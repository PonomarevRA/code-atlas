"""A bounded, process-local inverted index over verified checkout bytes, never raw logs."""

from array import array
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
import re
from threading import Lock

from .source_viewer import SourceError, _read_regular_file


LANGUAGES = frozenset({'.py', '.js', '.mjs', '.cjs', '.jsx', '.ts', '.tsx', '.cs'})
MAX_FILES = 6000
MAX_BYTES = 64 << 20
MAX_FILE_BYTES = 1 << 20
MAX_TERMS = 100_000
MAX_POSTINGS = 600_000
_WORD = re.compile(r'\w+(?:-\w+)*')
_INDEXES = OrderedDict()
_LOCK = Lock()
_BUILD = Lock()


def normalize(value: str) -> str:
    """Compare dashed and underscored event names without applying regexes from logs."""
    return value.casefold().replace('-', '_')


def term_keys(value: str):
    """Keep salted word fingerprints. Collisions can only cause extra syntax checks."""
    for word in _WORD.finditer(value):
        yield hash(normalize(word.group()))


class ChangedSource(Exception):
    """The candidate no longer belongs to this revision."""


def _inventory_bytes(root, path, limit):
    """Only permit regular inventory members, enforcing the remaining budget before reading."""
    relative = Path(path)
    if not relative.parts or relative.is_absolute() or '..' in relative.parts or relative.as_posix() != path:
        raise SourceError('Invalid checkout path', 403)
    return _read_regular_file(root, relative, limit)


def _verify(data, digest):
    """Never feed bytes from a different revision to the index or the syntax verifier."""
    if sha256(data).hexdigest() != digest:
        raise ChangedSource()
    return data


def verified_bytes(root, path, digest):
    """Revalidate the source even if a prior request has already indexed this revision."""
    return _verify(_inventory_bytes(root, path, MAX_FILE_BYTES), digest)


@dataclass
class CandidateIndex:
    """Index a pinned revision once, with explicit gaps and a hard postings limit."""

    paths: list[str] = field(default_factory=list)
    retry: list[str] = field(default_factory=list)
    postings: dict[int, array] = field(default_factory=dict)
    gaps: Counter = field(default_factory=Counter)
    eligible: int = 0
    total_bytes: int = 0
    count: int = 0

    def add_file(self, path, text):
        """One compact ordinal per term per source. Stop even on an adversarial vocabulary."""
        index = len(self.paths)
        self.paths.append(path)
        for key in term_keys(text):
            ids = self.postings.get(key)
            if ids is None:
                if len(self.postings) >= MAX_TERMS:
                    return False
                ids = self.postings[key] = array('H')
            if not ids or ids[-1] != index:
                if self.count >= MAX_POSTINGS:
                    return False
                ids.append(index)
                self.count += 1
        return True

    def candidates(self, needle):
        """Intersect the smallest lists first. The caller verifies every returned site."""
        keys = set(term_keys(needle))
        if not keys:
            return []
        groups = sorted((self.postings.get(key, ()) for key in keys), key=len)
        ids = set(groups[0])
        for group in groups[1:]:
            ids.intersection_update(group)
            if not ids:
                break
        # Recheck a few delayed files without rescanning healthy sources after a local edit.
        return self.retry + [self.paths[i] for i in sorted(ids)]


def _build(root, hashes):
    """Index only supported source languages. Never accept arbitrary paths from a log."""
    result = CandidateIndex()
    paths = [p for p in hashes if Path(p).suffix.lower() in LANGUAGES]
    result.eligible = len(paths)
    # Prefer product code over fixtures when a budget is reached.
    paths.sort(key=lambda p: (bool({'test', 'tests', '__tests__'} & set(Path(p).parts)), p))
    for i, path in enumerate(paths):
        if i >= MAX_FILES or result.total_bytes >= MAX_BYTES:
            result.gaps['scanBudget'] += len(paths) - i
            break
        remaining = min(MAX_FILE_BYTES, MAX_BYTES - result.total_bytes)
        try:
            data = _inventory_bytes(root, path, remaining)
            # A stale or undecodable file still consumed its share of the I/O budget.
            result.total_bytes += len(data)
            text = _verify(data, hashes[path]).decode('utf-8-sig')
        except (ChangedSource, SourceError, ValueError, OSError) as error:
            if isinstance(error, SourceError) and error.status == 413 and remaining < MAX_FILE_BYTES:
                result.gaps['scanBudget'] += 1
                continue
            if len(result.retry) < 8:
                result.retry.append(path)
            else:
                result.gaps['changed' if isinstance(error, ChangedSource) else 'unavailable'] += 1
            continue
        if not result.add_file(path, text):
            result.gaps['postingBudget'] += len(paths) - i
            break
    return result


def _cached(key):
    """Permit a warm search on one revision while another builds its term index."""
    with _LOCK:
        index = _INDEXES.get(key)
        if index is not None:
            _INDEXES.move_to_end(key)
        return index


def candidates_for(root, snapshot, hashes):
    """Reuse immutable fingerprints. A transient checkout gap may resolve on the next request."""
    key = (root, snapshot)
    index = _cached(key)
    if index is not None:
        return index
    with _BUILD:
        index = _cached(key)
        if index is not None:
            return index
        index = _build(root, hashes)
        with _LOCK:
            if len(_INDEXES) >= 2:
                _INDEXES.popitem(last=False)
            _INDEXES[key] = index
        return index
