"""Indexed read-only report pages; the source graph stays immutable."""

from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3

from ..project_storage import snapshot_directory
from ..store import StoreError
from .presentation import graph_key


_SCHEMA = """
CREATE TABLE IF NOT EXISTS reports (
    number INTEGER PRIMARY KEY, id TEXT UNIQUE, summary TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS producers (
    report INTEGER, run INTEGER, properties TEXT NOT NULL, PRIMARY KEY(report, run)
);
CREATE TABLE IF NOT EXISTS entries (
    report INTEGER, item TEXT, ordinal INTEGER, file TEXT, payload TEXT,
    PRIMARY KEY(report, item)
);
CREATE UNIQUE INDEX IF NOT EXISTS by_page ON entries(report, ordinal);
CREATE INDEX IF NOT EXISTS by_file ON entries(report, file, ordinal);
CREATE TABLE IF NOT EXISTS links (
    report INTEGER, source TEXT, target TEXT, payload TEXT
);
CREATE INDEX IF NOT EXISTS incoming ON links(report, target);
CREATE INDEX IF NOT EXISTS outgoing ON links(report, source);
"""
_MAX_LAYERS = 24


def encode(value):
    """Serialize only parsed JSON records, never executable objects."""
    return json.dumps(value, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def summary(item):
    """Keep previews small even if a producer adds large excerpts or long descriptions."""
    result = {}
    for key in ('id', 'label', 'file', 'line', 'column', 'ruleId', 'tool', 'message', 'severity'):
        if key in item:
            value = item[key]
            # The UI sends both keys back verbatim for item selection and filtering.
            result[key] = value[:320] if isinstance(value, str) and key not in ('id', 'file') else value
    return result


def _entries(number, items, graphify):
    """Remap path-like external identifiers before storing the lookup index."""
    for ordinal, item in enumerate(items):
        if graphify:
            item = {**item, 'id': graph_key(item['id'])}
        yield number, str(item['id']), ordinal, item.get('file', ''), encode(item)


def _links(number, edges):
    """Preserve a navigable external graph even when its keys are file names."""
    for edge in edges:
        source, target = graph_key(edge['source']), graph_key(edge['target'])
        yield number, source, target, encode({**edge, 'source': source, 'target': target})


class Layers:
    """Keep analysis results within the existing snapshot lifecycle and deletion boundary."""

    def __init__(self, data_dir: Path, project: str, snapshot: str):
        """Use only validated identifiers underneath the Atlas-managed directory."""
        folder = snapshot_directory(data_dir, project, snapshot)
        self.path = folder / 'atlas-reports-v1.sqlite'

    @contextmanager
    def _open(self, *, write=False):
        """Use a read-only URI for queries. A missing or retired map cannot be recreated here."""
        if self.path.is_symlink() or not self.path.parent.is_dir():
            raise StoreError('Хранилище снимка недоступно.', 409)
        try:
            mode = 'rwc' if write else 'ro'
            with closing(sqlite3.connect(self.path.as_uri() + '?mode=' + mode, uri=True)) as db:
                db.execute('PRAGMA trusted_schema=OFF')
                if write:
                    db.executescript(_SCHEMA)
                with db:
                    yield db
        except (sqlite3.Error, UnicodeError, ValueError) as exc:
            raise StoreError('Не удалось прочитать или сохранить слой отчёта.', 422) from exc

    def catalog(self):
        """List the most recent imports first, without fetching any diagnostic payload."""
        if not self.path.exists():
            return []
        with self._open() as db:
            return [json.loads(row[0]) for row in db.execute('SELECT summary FROM reports ORDER BY rowid DESC')]

    def save(self, parsed, source_root):
        """Publish all rows in one transaction. A changed mapping root defines a different import."""
        key = hashlib.sha256(encode([parsed['digest'], source_root]).encode()).hexdigest()
        items = parsed['findings'] if parsed['format'] == 'sarif' else parsed['nodes']
        runs = parsed['metadata'].get('runs', [])
        tools = sorted({run['tool'][:100] for run in runs})
        incomplete = sum(run.get('successful') is False for run in runs)
        info = dict(reportId=key, format=parsed['format'], digest=parsed['digest'],
                    count=len(items), edgeCount=len(parsed['edges']), tools=tools[:4],
                    runCount=len(runs), failedRuns=incomplete, toolsTruncated=len(tools)>4)
        with self._open(write=True) as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM reports WHERE id=?', (key,)).fetchone():
                return {**info, 'reused': True}
            if db.execute('SELECT count(*) FROM reports').fetchone()[0] >= _MAX_LAYERS:
                raise StoreError('Достигнут предел отчётов снимка. Удалите ненужный слой.', 409)
            # A small integer avoids repeating the 64-byte layer key in each row and index.
            number = db.execute('INSERT INTO reports(id,summary) VALUES (?,?)', (key, encode(info))).lastrowid
            for i, run in enumerate(runs):
                properties = {k: v for k, v in run.items() if k not in ('artifacts', 'rules')}
                db.execute('INSERT INTO producers VALUES (?,?,?)', (number, i, encode(properties)))
            rows = _entries(number, items, parsed['format'] == 'graphify')
            db.executemany('INSERT INTO entries VALUES (?,?,?,?,?)', rows)
            db.executemany('INSERT INTO links VALUES (?,?,?,?)', _links(number, parsed['edges']))
        return {**info, 'reused': False}

    def remove(self, key):
        """Delete just the requested report and its derived records in one transaction."""
        with self._open(write=True) as db:
            db.execute('BEGIN IMMEDIATE')
            number, _ = self._info(db, key)
            db.execute('DELETE FROM entries WHERE report=?', (number,))
            db.execute('DELETE FROM links WHERE report=?', (number,))
            db.execute('DELETE FROM producers WHERE report=?', (number,))
            db.execute('DELETE FROM reports WHERE number=?', (number,))

    def page(self, key, offset, limit, filename=None):
        """Read at most one indexed page and one lookahead row, including per-file views."""
        if not self.path.exists():
            raise StoreError('Отчёт не найден.', 404)
        with self._open() as db:
            db.execute('BEGIN')
            number, info = self._info(db, key)
            if filename is None:
                # Ordinals are dense. Seek directly instead of skipping N indexed rows.
                rows = db.execute('SELECT payload FROM entries WHERE report=? AND ordinal>=? '
                                  'ORDER BY ordinal LIMIT ?', (number, offset, limit+1)).fetchall()
            else:
                rows = db.execute('SELECT payload FROM entries WHERE report=? AND file=? '
                                  'ORDER BY ordinal LIMIT ? OFFSET ?', (number, filename, limit+1, offset)).fetchall()
            return {**info, 'items': [summary(json.loads(row[0])) for row in rows[:limit]],
                    'nextOffset': offset + limit if len(rows) > limit else None}

    @staticmethod
    def _info(db, key):
        """Fail closed on an unknown report, including IDs copied from another project."""
        row = db.execute('SELECT number,summary FROM reports WHERE id=?', (key,)).fetchone()
        if not row:
            raise StoreError('Отчёт не найден.', 404)
        return row[0], json.loads(row[1])

    def detail(self, key, item):
        """Return one entry, keeping external Graphify evidence separate from native calls."""
        if not self.path.exists():
            raise StoreError('Отчёт не найден.', 404)
        with self._open() as db:
            db.execute('BEGIN')
            number, info = self._info(db, key)
            row = db.execute('SELECT payload FROM entries WHERE report=? AND item=?', (number, item)).fetchone()
            if not row:
                raise StoreError('Запись отчёта не найдена.', 404)
            # Seek both adjacency indexes. An OR on source/target can fall back to scanning the layer.
            edges = db.execute('SELECT payload FROM links WHERE report=? AND source=? UNION ALL '
                               'SELECT payload FROM links WHERE report=? AND target=? AND source!=? LIMIT 25',
                               (number, item, number, item, item)).fetchall()
            data = json.loads(row[0])
            producer = db.execute('SELECT properties FROM producers WHERE report=? AND run=?',
                                  (number, data.get('runIndex'))).fetchone()
            return {**info, 'item': data, 'producer': json.loads(producer[0]) if producer else None,
                    'links': [json.loads(e[0]) for e in edges[:24]],
                    'linksTruncated': len(edges) > 24}
