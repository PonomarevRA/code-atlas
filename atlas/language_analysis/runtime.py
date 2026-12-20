"""Bounded file-local analysis. Only plain JSON facts survive a parser invocation."""

from collections import OrderedDict
from concurrent.futures import Future
from hashlib import sha256
import json
import logging
from pathlib import PurePosixPath
from threading import Lock

from ..mcp_response_budget import json_bytes

_LANGUAGES = {
    'python': ('.py', '.pyi'),
    'javascript': ('.js', '.jsx', '.mjs', '.cjs'),
    'typescript': ('.ts', '.tsx', '.mts', '.cts'),
    'java': ('.java',),
    'go': ('.go',),
}
SUFFIXES = {ext: name for name, extensions in _LANGUAGES.items() for ext in extensions}
_MAX_ITEMS = 4096
_MAX_BYTES = 8 * 1024 * 1024
_LOG = logging.getLogger(__name__)


def language_name(path):
    """Select a bundled parser using only the file suffix."""
    return SUFFIXES.get(PurePosixPath(path).suffix.lower())


def _run(path, content, tree):
    """Isolate an optional provider failure from the graph and the lexical file reader."""
    language = language_name(path)
    try:
        if language == 'python':
            from .python import analyze
            return analyze(path, content)
        if language in ('javascript', 'typescript'):
            from .javascript import analyze
        elif language in ('java', 'go'):
            from .java_go import analyze
        else:
            raise ValueError('Unknown source language')
        return analyze(path, content, tree=tree)
    except Exception as error:
        # A broken optional grammar must not interrupt another language or leak source text.
        _LOG.warning('Local %s analysis unavailable (%s)', language, type(error).__name__)
        return dict(engine=language, status='unavailable', declarations=[], diagnostics=[], tests=[])


class AnalysisCache:
    """Coalesce identical reads within a store. Never keep source bytes, parser trees or failures."""

    def __init__(self):
        """Share a bounded cache across rebuilds until the store closes."""
        self.lock = Lock()
        self.pending = {}
        self.entries = OrderedDict()
        self.size = 0

    def _put(self, key, payload):
        """Charge serialized bytes and file names to the cache while holding its lock."""
        cost = len(payload) + len(key[0].encode()) + 64
        if cost > _MAX_BYTES:
            return
        while self.entries and (self.size + cost > _MAX_BYTES or len(self.entries) >= _MAX_ITEMS):
            _, (_, removed) = self.entries.popitem(last=False)
            self.size -= removed
        self.entries[key] = (payload, cost)
        self.size += cost

    def analyze(self, path, content, *, tree=None, reader=None):
        """Return a detached result, raw byte hash and origin. Waiters never hold the cache lock."""
        digest = sha256(content).hexdigest()
        key = (path, digest) if reader is None else (path, digest, reader.namespace)
        with self.lock:
            cached = self.entries.get(key)
            if cached:
                self.entries.move_to_end(key)
            future = self.pending.get(key)
            leader = not cached and future is None
            if leader:
                future = self.pending[key] = Future()
        if cached:
            return json.loads(cached[0]), digest, 'cached'
        if not leader:
            return json.loads(future.result()), digest, 'shared'
        try:
            facts = reader.analyze(path, content, digest) if reader else _run(path, content, tree)
            payload = json.dumps(facts, ensure_ascii=False, separators=(',', ':')).encode()
            if facts['status'] != 'unavailable':
                with self.lock:
                    self._put(key, payload)
            future.set_result(payload)
            return facts, digest, 'parsed'
        except BaseException as error:
            future.set_exception(error)
            raise
        finally:
            with self.lock:
                self.pending.pop(key, None)


def compact(facts, budget, query=''):
    """Project whole-file warnings and test roles without letting hints crowd out search hits."""
    result = {'engine': facts['engine'], 'status': facts['status'], 'scope': 'file',
              'runtimeVerified': False, 'diagnostics': [], 'tests': [],
              'truncated': bool(facts.get('truncated'))}
    remaining = min(12_000, budget) - 400
    for field in ('diagnostics', 'tests'):
        rows = facts[field]
        result[field + 'Count'] = len(rows)
        if field == 'tests' and query:
            # Put matching tests and fixture aliases ahead of unrelated candidates on a long page.
            term = query.casefold()
            rows = sorted(rows, key=lambda row: term not in row['name'].casefold()
                          and term not in row.get('qualifiedName', '').casefold())
        for row in rows:
            cost = json_bytes(row) + 2
            if cost > remaining or len(result[field]) >= 16:
                result['truncated'] = True
                break
            result[field].append(row)
            remaining -= cost
    return result
