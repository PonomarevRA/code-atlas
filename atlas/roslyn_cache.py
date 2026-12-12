"""Bounded Roslyn replay for one project's snapshots, with compilation-aware keys."""
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3
import time
import zlib

from .map_storage import checked_path

_VERSION = 'roslyn-v1'
_DATABASE = _VERSION + '.sqlite'
_MAX_BYTES = 256 * 1024 * 1024
_MAX_COMPRESSED = 8 * 1024 * 1024
_MAX_EXPANDED = 32 * 1024 * 1024
_KEY = re.compile('[a-f0-9]{64}')
_ERRORS = (OSError, sqlite3.Error, TypeError, ValueError, OverflowError, RecursionError, zlib.error)


def _digest(value):
    """Fingerprint a deterministic sequence without relying on process-randomized hashes."""
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _project_keys(plan, hashes):
    """Hash each project's complete membership once, including additions and removals."""
    members = defaultdict(list)
    for path in sorted(plan):
        for context in plan[path]:
            members[context['project']].append((path, hashes.get(path), context['fingerprint']))
    return {project: _digest(entries) for project, entries in members.items()}


def cache_keys(plan: dict, hashes: dict[str, str], engine: str,
               syntax_only: set[str] | None = None) -> dict[str, str]:
    """Bind each file to engine, ordered variants, project cohort and referenced projects.

    The planner supplies the transitive closure including source-less intermediate
    projects. Syntax-only cohorts never bind peer declarations, so their own project
    source hash is omitted. Switching modes or changing a dependency forces a miss.
    """
    projects = _project_keys(plan, hashes)
    syntax_only = syntax_only or set()
    fingerprints = {}
    keys = {}
    for path, variants in plan.items():
        if path not in hashes:
            continue
        scopes = []
        for context in variants:
            # One immutable context instance is shared by all sources in its target.
            identity = id(context)
            if identity not in fingerprints:
                project = context['project']
                references = context.get('transitiveReferences', context.get('references', []))
                dependencies = [(name, projects.get(name)) for name in sorted(references)]
                cohort = None if project in syntax_only else projects[project]
                fingerprints[identity] = _digest([context, cohort, dependencies])
            scopes.append(fingerprints[identity])
        keys[path] = _digest([_VERSION, engine, path, hashes[path], scopes])
    return keys


def _positive(row, key):
    """Validate physical source coordinates, excluding booleans."""
    return type(row.get(key)) is int and row[key] > 0


def _valid_variant(value):
    """Reject partial ASTs, malformed source evidence and unrecognized worker results."""
    if (not isinstance(value, dict) or set(value) != {'path', 'ok', 'reason', 'nodes', 'edges', 'calls'}
            or not isinstance(value['path'], str)
            or not all(isinstance(value[k], list) for k in ('nodes', 'edges', 'calls'))):
        return False
    path = PurePosixPath(value['path'])
    if (path.is_absolute() or path.suffix.lower() != '.cs' or '..' in path.parts
            or ':' in value['path'] or '\\' in value['path'] or '\0' in value['path']
            or path.as_posix() != value['path']):
        return False
    # A declaration-free target still belongs to the project. Its deterministic
    # fallback must not force unchanged peers to rebind on every warm build.
    if value['ok'] is False:
        return (value['reason'] == 'no-declarations'
                and not value['nodes'] and not value['edges'] and not value['calls'])
    if value['ok'] is not True or value['reason'] != '' or not value['nodes']:
        return False
    identifiers = set()
    for node in value['nodes']:
        if (not isinstance(node, dict) or not _positive(node, 'line') or not _positive(node, 'column')
                or not _positive(node, 'endLine') or node['endLine'] < node['line']
                or not all(isinstance(node.get(k), str) and node[k] for k in
                           ('id', 'label', 'name', 'kind', 'signature', 'qualifiedName'))
                or node['id'] in identifiers):
            return False
        identifiers.add(node['id'])
    for edge in value['edges']:
        if (not isinstance(edge, dict) or not _positive(edge, 'line')
                or edge.get('source') not in identifiers or not isinstance(edge.get('target'), str)
                or not edge['target'] or edge.get('relation') not in ('contains', 'calls')
                or edge['relation'] == 'contains' and edge['target'] not in identifiers):
            return False
    for call in value['calls']:
        if (not isinstance(call, dict) or call.get('source') not in identifiers
                or not _positive(call, 'line') or not _positive(call, 'column')
                or not isinstance(call.get('name'), str) or not call['name']
                or type(call.get('argumentCount')) is not int or call['argumentCount'] < 0
                or not all(call.get(k) is None or isinstance(call[k], str) for k in ('receiver', 'target'))):
            return False
    return True


def _valid(results):
    """Keep declarations and explicit no-declaration results in target order for one path."""
    return (isinstance(results, list) and bool(results)
            and all(_valid_variant(row) and row['path'] == results[0]['path'] for row in results))


def _database(output):
    """Open only a regular project-owned database with no redirected SQLite sidecars."""
    project = output.parent
    if project.is_symlink() or getattr(project, 'is_junction', lambda: False)():
        raise ValueError('Redirected Roslyn cache root')
    root = checked_path(project, '_provider-cache')
    root.mkdir(exist_ok=True, parents=True)
    for suffix in ('', '-journal', '-wal', '-shm'):
        path = checked_path(project, '_provider-cache', _DATABASE + suffix, directory=False)
        if path.exists() and path.stat().st_nlink != 1:
            raise ValueError('Shared Roslyn cache file')
    return sqlite3.connect(root / _DATABASE, timeout=0)


class ResultCache:
    """Keep replay optional. A busy, corrupt or inaccessible cache never blocks analysis."""

    def __init__(self, output: Path):
        """Use the snapshot's project namespace without referencing user source paths."""
        self.output = output
        self.db = None
        self.size = 0

    def __enter__(self):
        """Open a single nonblocking transaction and measure retained compressed bytes once."""
        try:
            self.db = _database(self.output)
            if hasattr(self.db, 'setlimit'):
                self.db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _MAX_COMPRESSED + 1024)
            self.db.execute('PRAGMA trusted_schema = OFF')
            self.db.execute('PRAGMA journal_mode = MEMORY')
            self.db.execute('BEGIN IMMEDIATE')
            self.db.execute('CREATE TABLE IF NOT EXISTS results (key TEXT PRIMARY KEY, payload BLOB, stamp INTEGER)')
            self.db.execute('CREATE INDEX IF NOT EXISTS oldest ON results(stamp)')
            self.size = self.db.execute('SELECT coalesce(sum(length(payload)),0) FROM results').fetchone()[0]
            self._make_room(0)
        except _ERRORS:
            self._close(False)
        return self

    def _close(self, publish):
        """Commit a complete run or discard all pending writes, even after an I/O failure."""
        db, self.db = self.db, None
        if db is None:
            return
        try:
            if publish:
                db.commit()
        except sqlite3.Error:
            pass
        finally:
            db.close()

    def __exit__(self, kind, value, traceback):
        """Propagate analysis errors and discard writes from interrupted builds."""
        self._close(kind is None)

    def get(self, key: str) -> list[dict] | None:
        """Check the key, compressed stream, byte ceiling and evidence before returning facts."""
        if self.db is None or not isinstance(key, str) or not _KEY.fullmatch(key):
            return None
        try:
            entry = self.db.execute('SELECT payload FROM results WHERE key=? AND length(payload)<=?',
                                    (key, _MAX_COMPRESSED)).fetchone()
            if entry is None:
                return None
            decoder = zlib.decompressobj()
            raw = decoder.decompress(entry[0], _MAX_EXPANDED + 1)
            if (not decoder.eof or decoder.unused_data or len(raw) > _MAX_EXPANDED
                    or raw[:64] != key.encode('ascii')):
                return None
            results = json.loads(raw[64:])
            if not _valid(results):
                return None
            self.db.execute('UPDATE results SET stamp=? WHERE key=?', (time.time_ns(), key))
            return results
        except _ERRORS:
            return None

    def _make_room(self, incoming):
        """Evict in access order, keeping the total compressed payload within its quota."""
        while self.size + incoming > _MAX_BYTES:
            rows = self.db.execute('SELECT key,length(payload) FROM results ORDER BY stamp LIMIT 128').fetchall()
            if not rows:
                raise ValueError('Inconsistent cache size')
            for key, size in rows:
                deleted = self.db.execute('DELETE FROM results WHERE key=?', (key,))
                if deleted.rowcount != 1:
                    raise ValueError('Invalid cache eviction target')
                self.size -= size
                if self.size + incoming <= _MAX_BYTES:
                    return

    def put(self, key: str, results: list[dict]) -> None:
        """Persist eligible variants as one bounded, key-bound compressed entry."""
        if self.db is None or not isinstance(key, str) or not _KEY.fullmatch(key):
            return
        try:
            if not _valid(results):
                return
            raw = key.encode('ascii') + json.dumps(results, ensure_ascii=False, separators=(',', ':')).encode()
            if len(raw) > _MAX_EXPANDED:
                return
            encoded = zlib.compress(raw, 3)
            if len(encoded) > min(_MAX_COMPRESSED, _MAX_BYTES):
                return
            old = self.db.execute('SELECT length(payload) FROM results WHERE key=?', (key,)).fetchone()
            if old:
                self.db.execute('DELETE FROM results WHERE key=?', (key,))
                self.size -= old[0]
            self._make_room(len(encoded))
            self.db.execute('INSERT INTO results VALUES (?,?,?)', (key, encoded, time.time_ns()))
            self.size += len(encoded)
        except _ERRORS:
            self._close(False)
