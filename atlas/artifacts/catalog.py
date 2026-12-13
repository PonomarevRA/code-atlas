"""Private per-owner index. Input bytes, facts and prepared text commit in one transaction."""

from contextlib import contextmanager, closing
import difflib
import hashlib
import json
import sqlite3

from .runner import ImportFailure

_SCHEMA = """
CREATE TABLE IF NOT EXISTS images(
    rev TEXT PRIMARY KEY, summary TEXT, source TEXT, image BLOB, pdb BLOB);
CREATE TABLE IF NOT EXISTS symbols(
    rev TEXT REFERENCES images ON DELETE CASCADE, id TEXT, name TEXT, folded TEXT,
    kind TEXT, info TEXT, ready INTEGER, PRIMARY KEY(rev,id));
CREATE TABLE IF NOT EXISTS points(
    rev TEXT, id TEXT, document TEXT, checksum TEXT, line INTEGER,
    FOREIGN KEY(rev,id) REFERENCES symbols ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS location ON points(checksum,document,line);
CREATE INDEX IF NOT EXISTS point_owner ON points(rev,id);
CREATE TABLE IF NOT EXISTS views(
    rev TEXT, id TEXT, kind TEXT, body TEXT, PRIMARY KEY(rev,id,kind),
    FOREIGN KEY(rev,id) REFERENCES symbols ON DELETE CASCADE);
"""
PAGE = 6000


def encode(value):
    """Use one stable serialization for revision keys, cursor bindings and stored metadata."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(',', ':'))


def digest(value):
    """Return a full SHA-256 identity."""
    return hashlib.sha256(value).hexdigest()


def _token(scope, key, offset):
    """Bind offsets to a specific view and owner. Authorization always precedes pagination."""
    return str(offset) + '.' + digest(encode([scope, key, offset]).encode())[:24]


def _offset(scope, key, cursor):
    """Reject stale or cross-view cursors rather than silently showing another method."""
    if not cursor:
        return 0
    offset = int(cursor.split('.')[0])
    if not 0 <= offset <= 16 << 20 or cursor != _token(scope, key, offset):
        raise ValueError('Invalid cursor')
    return offset


@contextmanager
def connect(directory, *, writable=True):
    """Keep the index outside the graph and enforce the per-catalog size limit in SQLite."""
    if writable:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    file = directory / 'index.sqlite'
    if directory.is_symlink() or file.is_symlink():
        raise ValueError('Invalid catalog')
    if not writable:
        with closing(sqlite3.connect(file.as_uri() + '?mode=ro', uri=True)) as db:
            yield db
        return
    with closing(sqlite3.connect(file)) as db:
        db.execute('PRAGMA auto_vacuum=FULL')
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA secure_delete=ON')
        db.execute('PRAGMA max_page_count=65536')
        db.executescript(_SCHEMA)
        with db:
            yield db


def _one(db, sql, args):
    """Never use another revision as a fallback."""
    row = db.execute(sql, args).fetchone()
    if not row:
        raise LookupError('Missing revision or method')
    return row


def inputs(db, rev, key):
    """Fetch the private copy only for an unprepared symbol in the requested revision."""
    if _one(db, 'SELECT ready FROM symbols WHERE rev=? AND id=?', (rev, key))[0]:
        return None
    return _one(db, 'SELECT image,pdb,source,summary FROM images WHERE rev=?', (rev,))


def _write_method(db, rev, item, detail, summary):
    """Only update an existing identity on detail reads. Retain all representations independently."""
    key, name = item['id'], item['name']
    if not isinstance(key, str) or not 1 <= len(key) <= 1024 or not 1 <= len(name) <= 4096:
        raise ImportFailure('Invalid symbol')
    texts = item.get('representations', {})
    meta = item.get('metadata', {})
    info = encode(meta)
    if len(info) > 5000:
        # Keep large call and sequence point tables available without inflating search pages.
        texts = dict(texts, evidence=info)
    if detail:
        db.execute('DELETE FROM views WHERE rev=? AND id=?', (rev, key))
        db.execute('UPDATE symbols SET info=?,ready=1 WHERE rev=? AND id=?', (info, rev, key))
    else:
        ready = bool(item.get('representations')) or meta.get('preparable') is False
        db.execute('INSERT INTO symbols VALUES(?,?,?,?,?,?,?)',
                   (rev, key, name, name.casefold(), item['kind'], info, ready))
    # A missing competing method could turn an ambiguous location into a false match.
    # An individual preparation cannot establish completeness of the whole module.
    if not detail and summary['metadata'].get('sourceIndexComplete') and summary['format'] == 'dotnet':
        for point in meta.get('sequencePoints', []):
            if point['algorithm'] == 'sha256':
                db.execute('INSERT INTO points VALUES(?,?,?,?,?)',
                           (rev, key, point['document'], point['checksum'], point['line']))
    for kind, body in texts.items():
        if not isinstance(body, str) or not 1 <= len(kind) <= 64:
            raise ImportFailure('Invalid representation')
        db.execute('INSERT INTO views VALUES(?,?,?,?)', (rev, key, kind, body))


def publish(db, rev, result, summary, image, pdb, path, key):
    """Insert a catalog or attach a single validated method, leaving prior revisions intact."""
    symbols = result['symbols']
    if key:
        if len(symbols) != 1 or symbols[0]['id'] != key or result['format'] != summary['format']:
            raise ImportFailure('Reader returned a different method')
        symbols[0].setdefault('metadata', {})['diagnostics'] = result.get('diagnostics', [])[:16]
        _write_method(db, rev, symbols[0], True, summary)
        return
    if len(symbols) > 50000 or db.execute('SELECT count(*) FROM images').fetchone()[0] >= 32:
        raise ImportFailure('Catalog quota exceeded')
    summary.update(format=result['format'], architecture=result['architecture'], symbolCount=len(symbols),
                   metadata=result.get('metadata', {}), diagnostics=result.get('diagnostics', [])[:16])
    if summary['format'] == 'dotnet':
        incomplete = {'catalog-truncated', 'pdb-points-invalid', 'pdb-name-too-long', 'pdb-points-truncated'}
        summary['metadata']['sourceIndexComplete'] = (
            summary['metadata'].get('pdb') == 'matched' and not incomplete.intersection(result.get('diagnostics', [])))
    if summary['format'] == 'profile':
        if summary['runId'] and summary['runId'] != summary['metadata']['runId']:
            raise ImportFailure('Run ID differs from the profile')
        summary['runId'] = summary['metadata']['runId']
    if len(encode(summary).encode()) > 32768:
        raise ImportFailure('Catalog metadata budget exceeded')
    db.execute('INSERT INTO images VALUES(?,?,?,?,?)', (rev, encode(summary), path, image, pdb))
    for item in symbols:
        _write_method(db, rev, item, False, summary)


def search(db, scope, revision, query='', symbolId=None, cursor=None):
    """Return compact descriptors, never materializing code or implicitly running a reader."""
    _one(db, 'SELECT 1 FROM images WHERE rev=?', (revision,))
    view = [revision, query, symbolId]
    index = _offset(scope, view, cursor)
    if symbolId:
        rows = db.execute('''SELECT id,name,kind,info,ready FROM symbols
                             WHERE rev=? AND id=? AND instr(folded,?)''', (revision, symbolId, query.casefold()))
    else:
        rows = db.execute('''SELECT id,name,kind,info,ready FROM symbols
                             WHERE rev=? AND instr(folded,?) ORDER BY id LIMIT 41 OFFSET ?''',
                          (revision, query.casefold(), index))
    items, size, more = [], 0, None
    for key, name, kind, info, ready in rows:
        meta = json.loads(info)
        if len(info) > 5000:
            meta = {k: v for k, v in meta.items() if len(encode(v)) < 512}
            meta['metadataTruncated'] = True
        views = db.execute('SELECT kind FROM views WHERE rev=? AND id=?', (revision, key))
        item = dict(id=key, name=name, kind=kind, metadata=meta, preparable=not ready,
                    representations=[row[0] for row in views])
        size += len(encode(item).encode())
        if items and (len(items) == 40 or size > 44000):
            more = _token(scope, view, index + len(items))
            break
        items.append(item)
    return dict(symbols=items, nextCursor=more)


def read(db, scope, revision, symbolId, representation, cursor=None):
    """Page by Unicode code point, with one character of lookahead."""
    key = [revision, symbolId, representation]
    start = _offset(scope, key, cursor)
    text = _one(db, 'SELECT substr(body,?,?) FROM views WHERE rev=? AND id=? AND kind=?',
                (start + 1, PAGE + 1, *key))[0]
    return dict(text=text[:PAGE], nextCursor=_token(scope, key, start + PAGE) if len(text) > PAGE else None)


def compare(db, scope, left, right):
    """Limit diff complexity and display both environments. A clipped diff cannot prove equality."""
    pages, environment = [], {}
    truncated = False
    for side, args in [('left', left), ('right', right)]:
        page = read(db, scope, **args)
        summary, info = _one(db, '''SELECT summary,info FROM images JOIN symbols USING(rev)
                                    WHERE rev=? AND id=?''', (args['revision'], args['symbolId']))
        meta = json.loads(info)
        env = json.loads(summary)
        environment[side] = {k: env.get(k) for k in ('format', 'architecture', 'sha256', 'runId', 'engine')}
        for field in ('major', 'targetFramework', 'language', 'compilerSpec', 'event', 'unit', 'window'):
            if field in env['metadata']:
                environment[side][field] = env['metadata'][field]
        for field in ('tier', 'pgo', 'codeBytes', 'ordinal', 'architecture', 'mvid', 'token'):
            if field in meta:
                environment[side][field] = meta[field]
        lines = page['text'].splitlines()
        truncated |= bool(page['nextCursor']) or len(lines) > 800
        pages.append(lines[:800])
    diff = '\n'.join(difflib.unified_diff(*pages, fromfile='left', tofile='right', lineterm=''))
    return dict(text=diff[:PAGE], environment=environment, truncated=truncated or len(diff) > PAGE)
