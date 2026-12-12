"""Job-scoped language declaration search while Atlas is still building the graph."""

from contextlib import closing
import logging
from pathlib import Path
import sqlite3
from uuid import uuid4

from .map_storage import checked_path
from .mcp_response_budget import bound_list_response
from .project_storage import snapshot_directory


_NAME = 'early-declarations.sqlite'
_LANGUAGES = 'language-declarations.sqlite'
_LOG = logging.getLogger(__name__)
_COLUMNS = 'file, label, kind, line, signature, qualifiedName, sourceHash, project, framework, engine'


def _rows(records):
    """Stream previews only. Raw IDs cannot be used until the final graph exists."""
    for row in records:
        file, label, kind = row['file'], row['label'], row['kind']
        if (not file or len(file) > 4096 or file.startswith('/') or '..' in file.split('/')
                or any(c in file for c in ('\\', ':', '\0'))):
            raise ValueError('Unsafe early declaration path')
        qualified = (row.get('qualifiedName') or '')[:1024]
        signature = (row.get('signature') or '')[:1024]
        label = label[:512]
        # Roslyn method labels use .Method() and file labels can contain the folder.
        name = file.rsplit('/', 1)[-1] if kind == 'file' else label.lstrip('.').removesuffix('()')
        search = '\n'.join((label, qualified, file)).casefold()
        yield (file, label, kind, row.get('line'), signature, qualified, row.get('sourceHash'),
               row.get('project'), row.get('framework'), row.get('engine', 'roslyn'), name.casefold(), search)


def publish(output: Path, records) -> bool:
    """Publish the independent compiler index without replacing the other languages."""
    return _publish(output, records, _NAME)


def publish_languages(output: Path, records) -> bool:
    """Publish local parser previews even if the C# worker is still running."""
    return _publish(output, records, _LANGUAGES)


def _publish(output, records, filename):
    """Publish one complete, regenerable index per build. Failure leaves graph extraction available."""
    temporary = output / f'.declarations-{uuid4().hex}.tmp'
    try:
        output.mkdir(parents=True, exist_ok=True)
        path = checked_path(output, filename, directory=False)
        with closing(sqlite3.connect(temporary)) as db:
            # Worker-owned scratch data is never read until the final rename.
            db.execute('PRAGMA journal_mode=OFF')
            db.execute('PRAGMA synchronous=OFF')
            db.execute('PRAGMA page_size=4096')
            db.execute('PRAGMA max_page_count=262144')
            db.execute(f'CREATE TABLE declarations ({_COLUMNS}, name TEXT, search TEXT)')
            db.executemany('INSERT INTO declarations VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', _rows(records))
            db.execute('CREATE INDEX declarations_by_name ON declarations(name)')
            db.commit()
        temporary.replace(path)
        return True
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, OverflowError) as error:
        _LOG.warning('Early declarations unavailable (%s)', type(error).__name__)
        return False
    finally:
        _retire(temporary)


def _retire(path):
    """Keep cleanup failures, including concurrent Windows readers, outside the build path."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        _LOG.warning('Early declaration index could not be retired')


def cleanup(output: Path) -> None:
    """Remove only this job's disposable index."""
    _retire(output / _NAME)
    _retire(output / _LANGUAGES)


def _matches(path, query, limit, excluded):
    """Use a name lookup first. A miss enables case-folded substring and path search."""
    needle = query.strip().casefold()
    kinds = [kind.casefold() for kind in excluded]
    filters = ''
    if kinds:
        filters = ' AND lower(kind) NOT IN (' + ','.join('?' for _ in kinds) + ')'
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.row_factory = sqlite3.Row
        sql = f'SELECT {_COLUMNS} FROM declarations WHERE '
        rows = db.execute(sql + 'name = ?' + filters + ' LIMIT ?', [needle, *kinds, limit + 1]).fetchall()
        mode = 'exact-name'
        if not rows:
            mode = 'substring'
            rows = db.execute(sql + 'instr(search, ?)' + filters + ' LIMIT ?',
                              [needle, *kinds, limit + 1]).fetchall()
    return [dict(row) for row in rows[:limit]], len(rows) > limit, mode


def search(store, project_id, query, limit, *, session_id=None, excluded=()):
    """Read an unpinned current job only. Recheck ownership after I/O without holding the store lock."""
    job = store.list_projects().get('activeJob') or {}
    if job.get('projectId') != project_id or job.get('status') != 'running':
        return None
    try:
        output = snapshot_directory(store.data_dir, project_id, job['id'])
        matches = []
        for filename in (_NAME, _LANGUAGES):
            try:
                path = checked_path(output, filename, directory=False)
                if path.is_file():
                    matches.append((filename, *_matches(path, query, limit, excluded)))
            except (OSError, sqlite3.Error, ValueError):
                # The other language index may still be healthy and usable.
                continue
        if not matches:
            return None
        # A substring hit in one index must never displace an exact name in the other.
        mode = 'exact-name' if any(page[3] == 'exact-name' for page in matches) else 'substring'
        rows = [row for _, page, _, kind in matches if kind == mode for row in page]
        truncated = len(rows) > limit or any(more for _, _, more, kind in matches if kind == mode)
        rows = rows[:limit]
        compiler_only = len(matches) == 1 and matches[0][0] == _NAME
    except (OSError, sqlite3.Error, ValueError):
        return None
    current = store.list_projects()
    active = current.get('activeJob') or {}
    if active.get('id') != job['id'] or active.get('projectId') != project_id or active.get('status') != 'running':
        return None
    project = next((p for p in current['projects'] if p['id'] == project_id), None)
    if project is None or project['status'] != 'running':
        return None
    result = {
        'state': 'building', 'buildStatus': 'running', 'jobId': job['id'], 'projectId': project_id,
        'sourceKind': 'roslyn-declarations' if compiler_only else 'language-declarations', 'provisional': True, 'declarations': rows,
        'matchMode': mode, 'truncated': truncated, 'retryAfterMs': 1000,
        'message': 'Предварительные объявления. Покрытие может быть неполным. ID узлов и связи появятся после сборки.',
    }
    if project.get('snapshotAvailable'):
        result['previousSnapshotId'] = project['snapshotId']
    if session_id:
        result['nextCalls'] = [{'tool': 'get_checkout_map', 'arguments': {'sessionId': session_id}}]
    return bound_list_response(result, ('declarations',), budget=63_000)
