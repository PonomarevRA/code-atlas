"""Small, snapshot-bound overview and drill-down pages for the code map."""
from collections import defaultdict
from contextlib import ExitStack, closing
import json
import logging
import os
from pathlib import Path
import sqlite3
from threading import Lock
from uuid import uuid4

from .graphistry_provider import GraphistryError
from .grouping import GROUPING_VERSION, enrich_graph
from .grouping_providers import DEFAULT_ALGORITHM
from .snapshot_objects import read_snapshot, snapshot_source_stamp
from .map_storage import PREVIEW_INDEX as _FILENAME, checked_path

PROJECT_INVENTORY_VERSION = 'snapshot-project-files-v1'
# Tiny legacy maps finish synchronously so a first read also verifies disk publication.
_BACKGROUND_ROWS = 10_000
_MAX_EDGES = 1200
_MAX_PROJECTION_BYTES = 1024 * 1024
# Runtime has 32k groups and 7.5k project cards (10.3 MiB together).
# Keep the larger allowance exclusive to the aggregate, never a detail page.
_MAX_OVERVIEW_BYTES = 16 * 1024 * 1024
_NODE_FIELDS = ('label', 'kind', 'file', 'source_file', 'line', 'x', 'y', 'excel')
_EDGE_FIELDS = ('relation', 'confidence')
_PREVIEW_NODE_FIELDS = (*_NODE_FIELDS, 'id', 'community', 'codeProjectId', 'entrypointFacts')
_LOG = logging.getLogger(__name__)


def _encode(value):
    """Encode a compact projection without changing list order."""
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _bounded_json(value, limit=_MAX_PROJECTION_BYTES):
    """Verify the UTF-8 byte budget before decoding a persisted projection."""
    if len(value.encode('utf-8')) > limit:
        raise ValueError('Progressive map projection exceeds the size limit')
    return json.loads(value)


def _select(row, fields):
    """Copy only fields consumed by the first-level map."""
    return {key: row[key] for key in fields if key in row}


def _normalized_source_path(value):
    """Normalize captured coordinates like the UI helper, without resolving disk paths."""
    if not isinstance(value, str) or '\0' in value:
        return None
    value = value.replace('\\', '/')
    if value.startswith('/') or ':' in value:
        return None
    parts = []
    for part in value.split('/'):
        if part == '..':
            return None
        if part and part != '.':
            parts.append(part)
    return '/'.join(parts) or None


def _preview_path(root, snapshot):
    """Choose the derivative beside a managed snapshot without following links."""
    relative = snapshot.relative_to(root)
    return checked_path(root, *relative.parts[:-1], _FILENAME, directory=False)


def _source_identity(snapshot):
    """Bind the derivative to the canonical snapshot document, including replacement."""
    if snapshot.is_symlink():
        raise ValueError('Snapshot must not be redirected')
    stat = snapshot.stat()
    return _encode([stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns])


def _grouped(header):
    """
    Return whether a snapshot header already uses the current default grouping.

    Args:
        header: Graph metadata and overview fields from the canonical document.
    """
    metadata = header.get('metadata', {})
    return (metadata.get('groupingVersion') == GROUPING_VERSION
            and metadata.get('groupingProvider') == DEFAULT_ALGORITHM)


class _PreviewProjection:
    """Discard cold node facts only after the snapshot reader verifies their full size."""

    def bind(self, collection, times, header):
        """
        Preserve all input fields when an old snapshot still needs regrouping.

        Args:
            collection: Validated node order, consumed by the snapshot reader.
            times: Health timestamps, unnecessary for the map.
            header: Canonical fields that identify the grouping.
        """
        self.grouped = _grouped(header)

    def reduce_node(self, node):
        """
        Release cold fields of one verified object-store node in place.

        Args:
            node: Reader-owned row, including shared facts that must remain unmodified.
        """
        if self.grouped:
            keep = _select(node, _PREVIEW_NODE_FIELDS)
            node.clear()
            node.update(keep)

    @staticmethod
    def project_page(manifest, header, key, batch):
        """
        Reduce a verified page while retaining the complete inventory and entrypoints.

        Args:
            manifest: Validated page directory owned by the reader.
            header: Grouping evidence for the entire snapshot.
            key: Collection name, nodes or edges.
            batch: Reader-owned rows replaced in their original order.
        """
        if not _grouped(header):
            return
        fields = _PREVIEW_NODE_FIELDS if key == 'nodes' else (*_EDGE_FIELDS, 'source', 'target')
        for index, row in enumerate(batch):
            batch[index] = _select(row, fields)


def _overview(graph, snapshot_id, omitted_edges):
    """Project grouping membership and exact file inventories without node payloads."""
    memberships = defaultdict(lambda: defaultdict(int))
    inventories = {}
    files = defaultdict(set)
    path_cache = {}
    for node in graph['nodes']:
        group_id = node.get('community')
        project_id = node.get('codeProjectId')
        if group_id is not None and project_id is not None:
            memberships[group_id][project_id] += 1
        owner = str(project_id if project_id is not None else '__unassigned__')
        inventory = inventories.setdefault(owner, {'nodeCount': 0, 'fileCount': 0,
            'sourceNodeCount': 0, 'referenceNodeCount': 0, 'invalidPathCount': 0, 'sampleFiles': []})
        inventory['nodeCount'] += 1
        raw_path = node.get('file') or node.get('source_file') or ''
        if isinstance(raw_path, str):
            if raw_path not in path_cache:
                path_cache[raw_path] = _normalized_source_path(raw_path)
            path = path_cache[raw_path]
        else:
            path = None
        if path:
            inventory['sourceNodeCount'] += 1
            if path not in files[owner]:
                files[owner].add(path)
                if len(inventory['sampleFiles']) < 2:
                    inventory['sampleFiles'].append(path)
        elif raw_path:
            inventory['invalidPathCount'] += 1
        else:
            inventory['referenceNodeCount'] += 1
    projects = []
    for project in graph.get('codeProjects', []):
        owner = str(project['id'])
        inventory = inventories.get(owner, {'nodeCount': 0, 'fileCount': 0,
            'sourceNodeCount': 0, 'referenceNodeCount': 0, 'invalidPathCount': 0, 'sampleFiles': []})
        inventory = {**inventory, 'fileCount': len(files[owner])}
        projects.append({**project, **inventory})
    diagnostics = graph.get('metadata', {}).get('analysisDiagnostics') or {}
    return {
        'snapshotId': snapshot_id,
        'communities': graph.get('communities', []),
        'communityEdges': graph.get('communityEdges', []),
        'codeProjects': projects,
        'groupProjects': memberships,
        'metadata': {
            'snapshotId': snapshot_id,
            'groupingAlgorithm': DEFAULT_ALGORITHM,
            'analysisStatus': diagnostics.get('analysisStatus', 'unknown'),
            'nodeCount': len(graph['nodes']),
            'edgeCount': len(graph['edges']),
            'sourceKind': 'snapshot-captured',
            'integrityScope': 'snapshot-document-and-preview',
            'omittedEdges': omitted_edges,
            'projectInventoryVersion': PROJECT_INVENTORY_VERSION,
        },
    }


def _write_orientation(db, graph, snapshot):
    """Persist bounded onboarding evidence next to the preview, never in the raw snapshot."""
    from .project_overview import snapshot_overview

    data = _encode(snapshot_overview(graph, snapshot.parent.name))
    if len(data.encode('utf-8')) > _MAX_PROJECTION_BYTES:
        return
    stamp = _encode(snapshot_source_stamp(snapshot))
    db.execute('CREATE TABLE orientation_v1 (stamp TEXT, data TEXT)')
    db.execute('INSERT INTO orientation_v1 VALUES (?, ?)', (stamp, data))


def _valid_orientation(value):
    """Treat a malformed optional directory as a cache miss, including legacy extra pages."""
    if not isinstance(value, dict) or not isinstance(value.get('purpose'), dict):
        return False
    for key in ('areas', 'moreAreas', 'suggestedStarts', 'readingNotes', 'readingGuide'):
        rows = value.get(key, [] if key in ('moreAreas', 'readingNotes', 'readingGuide') else None)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            return False
    return isinstance(value.get('integrationShadow', {}), dict)


def read_orientation(root, snapshot, stamp):
    """Read an identity-checked projection or return a miss for stale, legacy and corrupt indexes."""
    try:
        path = _preview_path(root, snapshot)
        if not path.is_file():
            return None
        with _read_connection(path) as db:
            _read_overview(db, snapshot, metadata_only=True)
            row = db.execute('SELECT data FROM orientation_v1 WHERE stamp=? AND length(data)<=? LIMIT 1',
                             (_encode(stamp), _MAX_PROJECTION_BYTES)).fetchone()
            if row:
                value = _bounded_json(row[0])
                if _valid_orientation(value):
                    if 'readingGuide' not in value:
                        from .overview_guides import upgrade_legacy_overview
                        upgrade_legacy_overview(db, snapshot.parent.name, value)
                    return value
    except (sqlite3.Error, OSError, TypeError, ValueError, RecursionError):
        return None
    return None


def _edge_rows(edges, node_order):
    """Stream valid SQLite rows, encoding common relation/confidence pairs once per build.

    Args:
        edges: Snapshot links in original order, including duplicates.
        node_order: Raw node IDs mapped to SQLite ordinals.
    Yields:
        Original edge ordinal, both node ordinals and the compact JSON projection.
    """
    encoded = {}
    for index, edge in enumerate(edges):
        source = node_order.get(edge.get('source'))
        target = node_order.get(edge.get('target'))
        if source is None or target is None:
            continue
        relation, confidence = edge.get('relation'), edge.get('confidence')
        # Keep arbitrary provider values out of the cache, preserving missing vs null.
        if (isinstance(relation, str) and isinstance(confidence, str)
                and len(relation) <= 128 and len(confidence) <= 128):
            key = (relation, confidence)
            data = encoded.get(key)
            if data is None:
                data = _encode(_select(edge, _EDGE_FIELDS))
                if len(encoded) < 128:
                    encoded[key] = data
        else:
            data = _encode(_select(edge, _EDGE_FIELDS))
        yield index, source, target, data


def _populate(db, graph, snapshot, identity, on_overview=None):
    """
    Build a private SQLite index in original graph order.

    Args:
        db: Connection to a fresh temporary database.
        graph: Verified, grouped snapshot.
        snapshot: Source document identifying the revision.
        identity: File identity captured before decoding the graph.
        on_overview: Optional callback receiving the complete bounded aggregate as JSON.
    Raises:
        ValueError: The aggregate exceeds its UTF-8 budget.
        sqlite3.Error: Database creation or population failed.
    """
    # Put metadata first so a symbol lookup skips the overview's SQLite overflow
    # pages. Readers use column names and can still open existing indexes.
    db.executescript("""
        CREATE TABLE overview (snapshot TEXT PRIMARY KEY, identity TEXT NOT NULL, metadata TEXT NOT NULL, data TEXT NOT NULL);
        CREATE TABLE nodes (ord INTEGER PRIMARY KEY, id TEXT NOT NULL, community TEXT, project TEXT, data TEXT);
        CREATE TABLE edges (ord INTEGER PRIMARY KEY, source INTEGER NOT NULL, target INTEGER NOT NULL, data TEXT);
    """)
    node_order = {node['id']: index for index, node in enumerate(graph['nodes'])}
    insert_edges = 'INSERT INTO edges VALUES (?, ?, ?, ?)'
    if on_overview is None:
        # Ordinary graph publication can count omissions in the insertion pass.
        edges = db.executemany(insert_edges, _edge_rows(graph['edges'], node_order))
        omitted = len(graph['edges']) - edges.rowcount
    else:
        # An early overview must have exact diagnostics even before insertion starts.
        omitted = sum(1 for edge in graph['edges']
                      if edge.get('source') not in node_order or edge.get('target') not in node_order)
    summary = _overview(graph, snapshot.parent.name, omitted)
    overview = _encode(summary)
    if len(overview.encode('utf-8')) > _MAX_OVERVIEW_BYTES:
        raise ValueError('Progressive map overview exceeds the size limit')
    if on_overview is not None:
        on_overview(overview)
    db.execute('INSERT INTO overview (snapshot,identity,data,metadata) VALUES (?, ?, ?, ?)',
               (snapshot.parent.name, identity, overview, _encode(summary['metadata'])))
    del summary, overview
    if on_overview is not None:
        db.executemany(insert_edges, _edge_rows(graph['edges'], node_order))
    del node_order
    db.executemany('INSERT INTO nodes VALUES (?, ?, ?, ?, ?)', (
        (index, node['id'], node.get('community'), node.get('codeProjectId'), _encode(_select(node, _NODE_FIELDS)))
        for index, node in enumerate(graph['nodes'])
    ))
    db.executescript("""
        CREATE INDEX nodes_by_group ON nodes(community, ord);
        CREATE INDEX nodes_by_project ON nodes(project, ord);
        CREATE INDEX nodes_by_group_project ON nodes(community, project, ord);
        CREATE INDEX edges_by_endpoints ON edges(source, target, ord);
    """)
    try:
        _write_orientation(db, graph, snapshot)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        # The map itself must remain available when optional evidence cannot be saved.
        _LOG.warning('Project orientation unavailable for %s', snapshot.parent.name)
    db.commit()


def write_progressive_map(root: Path, snapshot: Path, graph: dict, *, expected_identity: str | None = None,
                          on_overview=None, check_revision=None):
    """
    Atomically publish a complete map index after rechecking the canonical source.

    Args:
        root: Managed data directory.
        snapshot: Source document below root.
        graph: Grouped rows to index.
        expected_identity: Required source identity for a lazy rebuild.
        on_overview: Optional callback receiving verified large aggregates before detail writes.
        check_revision: Optional current-project check before replacing the SQLite file.
    Raises:
        ValueError: The document changed or a projection exceeded its budget.
        OSError: The source or derivative is inaccessible.
        sqlite3.Error: Database writes failed.
        StoreError: The project's pinned revision was superseded.
    """
    path = _preview_path(root, snapshot)
    identity = _source_identity(snapshot)
    if expected_identity is not None and identity != expected_identity:
        raise ValueError('Snapshot changed before indexing the map')
    temporary = path.with_name(f'.{path.name}.{uuid4().hex}.tmp')
    try:
        with closing(sqlite3.connect(temporary)) as db:
            if on_overview is not None and len(graph['nodes']) + len(graph['edges']) >= _BACKGROUND_ROWS:
                _populate(db, graph, snapshot, identity, on_overview)
            else:
                _populate(db, graph, snapshot, identity)
        if check_revision is not None:
            check_revision()
        if _source_identity(snapshot) != identity:
            raise ValueError('Snapshot changed while indexing the map')
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def publish_progressive_map(root: Path, snapshot: Path, graph: dict):
    """Write the fast path without making the canonical snapshot depend on it."""
    try:
        write_progressive_map(root, snapshot, graph)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
        _LOG.warning('Progressive map index unavailable for %s: %s', snapshot.parent.name, error)


def _read_connection(path):
    """Open only an existing, atomically replaced index in read-only mode."""
    return closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True))


def _read_overview(db, snapshot, *, metadata_only=False):
    """Verify the captured source document identity and read the required projection."""
    column = 'metadata' if metadata_only else 'data'
    limit = _MAX_PROJECTION_BYTES if metadata_only else _MAX_OVERVIEW_BYTES
    # Filter a stale identity before SQLite reads the multi-megabyte aggregate.
    row = db.execute(f'SELECT identity, {column} FROM overview '
                     f'WHERE snapshot = ? AND identity = ? AND length({column}) <= ?',
                     (snapshot.parent.name, _source_identity(snapshot), limit)).fetchone()
    if row is None or row[0] != _source_identity(snapshot):
        raise ValueError('Progressive map index is stale')
    value = _bounded_json(row[1], limit)
    if not isinstance(value, dict) or value.get('snapshotId') != snapshot.parent.name:
        raise ValueError('Invalid progressive map projection')
    return row[0], value


def _read_page(db, metadata, group_id, project_scope, offset, limit):
    """Return one node page and bounded links whose two endpoints are on the page."""
    criteria, args = [], []
    if group_id is not None:
        criteria.append('community = ?')
        args.append(group_id)
    if project_scope is not None:
        criteria.append('project = ?')
        args.append(project_scope)
    where = ' AND '.join(criteria)
    total = db.execute(f'SELECT count(*) FROM nodes WHERE {where}', args).fetchone()[0]
    page = db.execute(f'SELECT ord, id, community, project, data FROM nodes WHERE {where} ORDER BY ord LIMIT ? OFFSET ?',
                      [*args, limit, offset]).fetchall()
    nodes, edges = [], []
    keys = {}
    for ordinal, node_id, community, project, data in page:
        keys[ordinal] = node_id
        row = json.loads(data)
        # A page may span hundreds of cells. Fetch full formulas only for a selected node.
        row.pop('excel', None)
        nodes.append({'id': node_id, 'community': community, 'codeProjectId': project, **row})
    if keys:
        marks = ','.join('?' for _ in keys)
        rows = db.execute(
            f'SELECT source, target, data FROM edges WHERE source IN ({marks}) AND target IN ({marks}) ORDER BY ord LIMIT ?',
            [*keys, *keys, _MAX_EDGES + 1],
        )
        for source, target, data in rows:
            edges.append({'source': keys[source], 'target': keys[target], **json.loads(data)})
    snapshot_id = metadata['snapshotId']
    return {
        'snapshotId': snapshot_id, 'groupId': group_id, 'projectScope': project_scope,
        'nodes': nodes, 'edges': edges[:_MAX_EDGES],
        'total': total, 'offset': offset, 'nextOffset': offset + len(page) if offset + len(page) < total else None,
        'edgesTruncated': len(edges) > _MAX_EDGES, 'edgeScope': 'page',
        'metadata': metadata,
    }


class ProgressiveMap:
    """Read lightweight projections and build the derivative once for saved legacy maps."""

    def __init__(self, store):
        """
        Use the store's shared refresh queue, retaining a local lock for standalone readers.

        Args:
            store: Snapshot resolver with an optional store-owned preview queue.
        """
        self.store = store
        self.bootstrap_lock = Lock()

    def _snapshot(self, project_id, snapshot_id):
        """Resolve only the current canonical path and enforce the requested revision."""
        from .store import StoreError

        snapshot = self.store._snapshot_path(project_id, '_graph')
        if snapshot.parent.name != snapshot_id:
            raise StoreError('Карта обновилась. Откройте актуальный снимок.', 409)
        return snapshot

    def _read(self, path, snapshot, scope, *, metadata_only=False):
        """
        Read one immutable derivative, checking the same projection on a retry.

        Args:
            path: Managed index file.
            snapshot: Current canonical document.
            scope: Optional detail page selector.
            metadata_only: Check the index reader's compact metadata without decoding the overview.
        Returns:
            Verified projection, or None for absent, damaged or obsolete data.
        """
        if not path.is_file():
            return None
        try:
            with _read_connection(path) as db:
                identity, value = _read_overview(db, snapshot, metadata_only=metadata_only or scope is not None)
                result = value if scope is None else _read_page(db, value, *scope)
                if _source_identity(snapshot) != identity:
                    return None
                return result
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError):
            return None

    def _bootstrap(self, project_id, snapshot_id, snapshot, path, scope, *, require_index=False):
        """
        Share lazy regeneration across all services reading the same canonical revision.

        Args:
            project_id: Registered project.
            snapshot_id: Pinned current revision.
            snapshot: Canonical source path.
            path: Managed SQLite path.
            scope: Optional detail page selector.
            require_index: Wait for atomic publication even when no detail page is requested.
        Returns:
            A detached complete projection, or None for an index-only reader.
        Raises:
            StoreError: The project changed during the refresh.
            ValueError: The canonical document is invalid or changed during the refresh.
        """
        identity = _source_identity(snapshot)

        def check_revision():
            """
            Reject a queued refresh after a project switch or a document replacement.
            """
            if self._snapshot(project_id, snapshot_id) != snapshot or _source_identity(snapshot) != identity:
                raise ValueError('Snapshot changed while preparing the map')

        def build(on_overview):
            """
            Decode at most once and publish the derived index outside the registry lock.

            Args:
                on_overview: Optional callback for early delivery to overview readers.
            """
            check_revision()
            if self._read(path, snapshot, scope, metadata_only=require_index) is not None:
                return
            graph = read_snapshot(snapshot, projection=_PreviewProjection())
            if (not isinstance(graph, dict) or not isinstance(graph.get('nodes'), list)
                    or not isinstance(graph.get('edges'), list)):
                raise ValueError('Invalid canonical map')
            if not _grouped(graph):
                graph = enrich_graph(graph)
            check_revision()
            write_progressive_map(self.store.data_dir, snapshot, graph, expected_identity=identity,
                                  on_overview=on_overview, check_revision=check_revision)

        refresh = getattr(self.store, 'preview_refresh', None)
        if refresh is None:
            with self.bootstrap_lock:
                build(None)
        else:
            encoded = refresh.run((project_id, snapshot, identity), build,
                                  overview_only=scope is None and not require_index)
            if encoded is not None:
                result = _bounded_json(encoded, _MAX_OVERVIEW_BYTES)
                check_revision()
                return result
        if not require_index:
            return self._read(path, snapshot, scope)

    @staticmethod
    def _unavailable():
        """Return a typed failure so the interface can load the canonical map."""
        from .store import StoreError

        error = StoreError('Обзор карты недоступен. Откройте полную карту.', 503)
        error.code = 'MAP_PREVIEW_UNAVAILABLE'
        return error

    def read(self, project_id, snapshot_id, scope=None):
        """
        Read a complete current projection and lazily refresh obsolete SQLite indexes.

        Args:
            project_id: Registered project.
            snapshot_id: Pinned current revision.
            scope: Optional group, project, offset and page size tuple.
        Returns:
            Independent overview or bounded detail page. A large overview can arrive
            while the worker is still writing details for the same verified snapshot.
        Raises:
            StoreError: The snapshot changed or the requested projection is unavailable.
        """

        snapshot = self._snapshot(project_id, snapshot_id)
        try:
            path = _preview_path(self.store.data_dir, snapshot)
            result = self._read(path, snapshot, scope)
            if result is None:
                result = self._bootstrap(project_id, snapshot_id, snapshot, path, scope)
            self._snapshot(project_id, snapshot_id)
            if scope is not None and result is not None and len(_encode(result).encode('utf-8')) > _MAX_PROJECTION_BYTES:
                raise ValueError('Progressive map page exceeds the size limit')
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, GraphistryError) as error:
            raise self._unavailable() from error
        if result is None:
            raise self._unavailable()
        return result

    def read_index(self, project_id, snapshot_id, reader):
        """
        Execute a bounded projection against the verified immutable preview index.

        Args:
            project_id: Registered repository ID.
            snapshot_id: Expected current snapshot ID.
            reader: Trusted application callback(db, metadata, identity), without source writes.
        Returns:
            Callback result after verifying the current snapshot and document identity again.
        Raises:
            StoreError: The snapshot changed or its derivative cannot be read.
        """
        from .store import StoreError

        snapshot = self._snapshot(project_id, snapshot_id)
        path = _preview_path(self.store.data_dir, snapshot)
        try:
            with ExitStack() as stack:
                try:
                    db = stack.enter_context(_read_connection(path))
                    identity, metadata = _read_overview(db, snapshot, metadata_only=True)
                except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
                    # Release stale handles before replacing the derivative, including on Windows.
                    stack.close()
                    self._bootstrap(project_id, snapshot_id, snapshot, path, None, require_index=True)
                    db = stack.enter_context(_read_connection(path))
                    identity, metadata = _read_overview(db, snapshot, metadata_only=True)
                result = reader(db, metadata, identity)
            self._snapshot(project_id, snapshot_id)
            if _source_identity(snapshot) != identity:
                raise StoreError('Карта обновилась. Повторите запрос.', 409)
            return result
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, GraphistryError) as error:
            raise self._unavailable() from error
