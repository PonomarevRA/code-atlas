"""File-level pattern scenes and bounded visible-sector symbols from the immutable preview index."""
from collections import OrderedDict
from hashlib import sha256
import json
from pathlib import PurePosixPath
from threading import Lock

from .progressive_map import ProgressiveMap
from .store import StoreError

SCENE_VERSION = 1
MAX_FILES = 4000
MAX_PROJECTS = 64
MAX_SOURCE_NODES = 250_000
MAX_SOURCE_EDGES = 1_000_000
MAX_PAIRS = 24_000
MAX_SECTOR_FILES = 12
SYMBOL_PAGE = 12
MAX_BYTES = 1024 * 1024
_RELATIONS = {'calls', 'dispatches_to', 'reads', 'writes', 'references', 'inherits', 'implements', 'imports', 'uses'}


def _bounded(value):
    """
    Enforce the serialized one-MiB response budget without dropping unknown fields silently.

    Args:
        value: JSON-compatible scene or sector response; source strings remain data.
    Returns:
        The original value after validation.
    Raises:
        StoreError: The response exceeds the transport budget.
    """
    if len(json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')) > MAX_BYTES:
        raise StoreError('Данные узора превышают бюджет ответа.', 413)
    return value


def _file_id(project, file):
    """Return a derived file-point ID, separate from all original symbol identifiers."""
    return 'pattern-file:' + sha256(json.dumps([project, file], ensure_ascii=False).encode()).hexdigest()[:24]


def _file_catalog(db):
    """
    Group captured source files without hydrating node bodies or changing the saved graph.

    Args:
        db: Verified immutable preview SQLite connection.
    Returns:
        Up to MAX_FILES source buckets and an explicit overflow flag.
    """
    rows = db.execute("""SELECT project, json_extract(data, '$.file') AS file,
        COUNT(*), MIN(ord) FROM nodes
        WHERE json_type(data, '$.file') = 'text' AND json_extract(data, '$.file') <> ''
        AND COALESCE(json_extract(data, '$.kind'), '') NOT IN ('analysis_error','diagnostic')
        GROUP BY project, file ORDER BY MIN(ord) LIMIT ?""", (MAX_FILES + 1,)).fetchall()
    return rows[:MAX_FILES], len(rows) > MAX_FILES


def _build_scene(db, metadata, identity):
    """
    Build compact file atoms and directed aggregate dependencies within fixed source/edge budgets.

    Args:
        db: Current verified read-only index.
        metadata: Captured snapshot metadata; no source text is added to the overview.
        identity: Canonical snapshot document identity, including same-ID replacement.
    Returns:
        Public scene plus private file-key lookup used only by bounded sector reads.
    """
    catalog, files_truncated = _file_catalog(db)
    projects = []
    project_index = {}
    overview_row = db.execute('SELECT data FROM overview LIMIT 1').fetchone()
    overview = json.loads(overview_row[0])
    labels = {str(row['id']): str(row.get('label') or row['id']) for row in overview.get('codeProjects', [])}
    files, lookup, buckets = [], {}, {}
    projects_truncated = False
    for project, file, count, _ordinal in catalog:
        project_key = str(project) if project is not None else '__unassigned__'
        if project_key not in project_index:
            # Each project owns a pigment grid in the client; bound that independent of file count.
            if len(projects) >= MAX_PROJECTS:
                projects_truncated = True
                continue
            project_index[project_key] = len(projects)
            projects.append({'id': project_key, 'label': labels.get(project_key, 'Без подпроекта' if project is None else project_key)})
        key = _file_id(project, file)
        if key in lookup:
            raise StoreError('Конфликт идентификаторов файлов карты.', 503)
        index = len(files)
        lookup[key] = {'project': project, 'file': file, 'count': count, 'index': index}
        buckets[(project, file)] = index
        files.append({'id': key, 'g': project_index[project_key], 'nodes': count})
    node_files = {}
    total_nodes = db.execute('SELECT COUNT(*) FROM nodes').fetchone()[0]
    for ordinal, project, data in db.execute('SELECT ord, project, data FROM nodes ORDER BY ord LIMIT ?', (MAX_SOURCE_NODES,)):
        row = json.loads(data)
        if row.get('kind') in {'analysis_error', 'diagnostic'}:
            continue
        index = buckets.get((project, row.get('file')))
        if index is not None:
            node_files[ordinal] = index
    pairs = {}
    omitted_pairs = 0
    total_edges = db.execute('SELECT COUNT(*) FROM edges').fetchone()[0]
    for source, target, data in db.execute('SELECT source, target, data FROM edges ORDER BY ord LIMIT ?', (MAX_SOURCE_EDGES,)):
        relation = json.loads(data).get('relation')
        if relation not in _RELATIONS:
            continue
        a, b = node_files.get(source), node_files.get(target)
        if a is None or b is None or a == b:
            continue
        pair = (a, b)
        if pair not in pairs and len(pairs) >= MAX_PAIRS:
            omitted_pairs += 1
            continue
        pairs[pair] = pairs.get(pair, 0) + 1
    links = {}
    edges = []
    for (a, b), weight in pairs.items():
        edges.append([a, b, weight])
        ga, gb = files[a]['g'], files[b]['g']
        if ga != gb:
            links[(ga, gb)] = links.get((ga, gb), 0) + weight
    token = sha256(f'{SCENE_VERSION}:{metadata["snapshotId"]}:{identity}'.encode()).hexdigest()
    result = {'snapshotId': metadata['snapshotId'], 'sceneToken': token,
              'groups': projects, 'files': files, 'edges': edges,
              'links': [[a, b, w] for (a, b), w in links.items()],
              'metadata': {**metadata, 'sceneVersion': SCENE_VERSION, 'pointKind': 'derived-file',
                           'filesTruncated': files_truncated, 'projectsTruncated': projects_truncated,
                           'sourceNodesOmitted': max(0, total_nodes - MAX_SOURCE_NODES),
                           'sourceEdgesOmitted': max(0, total_edges - MAX_SOURCE_EDGES), 'pairFactsOmitted': omitted_pairs,
                           'detailsDeferred': True, 'fileCount': len(files)}}
    return _bounded(result), lookup


class PatternMap:
    """Own at most four compact scenes; symbol details are read only for requested visible files."""

    def __init__(self, store):
        """Share the existing preview reader and keep all derivative cache state application-local."""
        self.reader = ProgressiveMap(store)
        self.scenes = OrderedDict()
        self.lock = Lock()

    def _entry(self, db, metadata, identity, project_id):
        """Reuse an identity-pinned scene or build it once; never serve a different snapshot replacement."""
        key = (project_id, metadata['snapshotId'], identity)
        with self.lock:
            entry = self.scenes.pop(key, None)
            if entry is None:
                entry = _build_scene(db, metadata, identity)
            self.scenes[key] = entry
            while len(self.scenes) > 4:
                self.scenes.popitem(last=False)
            return entry

    def scene(self, project_id, snapshot_id):
        """
        Read the minimal file graph for a pinned current snapshot.

        Args:
            project_id: Registered repository, never a client-supplied filesystem path.
            snapshot_id: Expected current snapshot ID.
        Returns:
            Compact atoms and aggregate edges without file names, symbol bodies or rich facts.
        Raises:
            StoreError: Snapshot is stale, unavailable or exceeds the projection budget.
        """
        return self.reader.read_index(project_id, snapshot_id,
            lambda db, metadata, identity: self._entry(db, metadata, identity, project_id)[0])

    def sector(self, project_id, snapshot_id, scene_token, file_ids, offset=0):
        """
        Read at most twelve captured symbols per file for up to twelve visible file points.

        Args:
            project_id: Current repository registration.
            snapshot_id: Expected current snapshot ID.
            scene_token: Exact scene identity, also protecting same-ID document replacements.
            file_ids: Derived point IDs from that scene, not paths or arbitrary raw node IDs.
            offset: Symbol-page offset; nonzero offsets require exactly one selected file.
        Returns:
            Bounded original node IDs, captured labels/kinds and source positions for the sector.
        Raises:
            StoreError: Invalid scope, stale scene or response budget violation.
        """
        unique = list(dict.fromkeys(file_ids))
        if not unique or len(unique) > MAX_SECTOR_FILES or offset < 0 or offset > 2_000_000 or offset and len(unique) != 1:
            raise StoreError('Некорректный сектор карты.', 400)

        def read(db, metadata, identity):
            """Resolve known file IDs inside the verified snapshot; all query values are bound parameters."""
            scene, lookup = self._entry(db, metadata, identity, project_id)
            if scene_token != scene['sceneToken']:
                raise StoreError('Карта обновилась. Перезагрузите узоры.', 409)
            result = []
            for file_id in unique:
                file = lookup.get(file_id)
                if file is None:
                    raise StoreError('Файл не принадлежит этой карте.', 400)
                rows = db.execute("""SELECT id, community, project, data FROM nodes
                    WHERE project IS ? AND json_extract(data, '$.file') = ?
                    AND COALESCE(json_extract(data, '$.kind'), '') NOT IN ('analysis_error','diagnostic')
                    ORDER BY ord LIMIT ? OFFSET ?""", (file['project'], file['file'], SYMBOL_PAGE, offset))
                nodes = []
                for node_id, community, project, raw in rows:
                    row = json.loads(raw)
                    nodes.append({'id': node_id, 'community': community, 'codeProjectId': project,
                                  **{k: row[k] for k in ('label', 'kind', 'file', 'line') if k in row}})
                end = offset + len(nodes)
                result.append({'id': file_id, 'label': PurePosixPath(file['file']).name,
                               'file': file['file'], 'nodes': nodes, 'total': file['count'], 'offset': offset,
                               'nextOffset': end if end < file['count'] else None})
            return _bounded({'snapshotId': snapshot_id, 'sceneToken': scene_token,
                             'files': result, 'metadata': {**metadata, 'detailScope': 'requested-sector',
                                                         'limitPerFile': SYMBOL_PAGE}})

        return self.reader.read_index(project_id, snapshot_id, read)
