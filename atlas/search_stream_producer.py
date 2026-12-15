"""Pull bounded coordinate previews from verified blocks before the normal ranked search."""
from dataclasses import dataclass, field
import json

from . import compact_search_index, compact_search_storage, snapshot_objects, snapshot_pages
from .agent_views import searchable_coordinates
from .map_maintenance import map_operation
from .mcp_response_budget import json_bytes
from .search_relevance import match_priority
from .snapshot_object_store import read_object, read_snapshot_bytes
from .store import StoreError


# Limit repeated work when a name occurs only near the end of an unindexed snapshot.
MAX_CHUNKS = 8192
MAX_CHUNK_BYTES = 64 * 1024 * 1024
MAX_LEGACY_BYTES = 512 * 1024
MAX_PREVIEWS = 3
MAX_ROW_BYTES = 4096


@dataclass
class _Scan:
    """An idle stream retains only a revision, bounded references, and a few raw IDs."""
    identity: tuple
    chunks: list | None = None
    wrapped: bool = False
    offset: int = 0
    seen: set = field(default_factory=set)


@map_operation
def _identity(store, project, snapshot):
    """Pin all inputs used by compact search, including semantic and health revisions."""
    store.assert_snapshot(project, snapshot)
    path = store._snapshot_path(project, '_graph')
    if path.parent.name != snapshot:
        raise StoreError('Snapshot changed during search.', 409)
    stamp = store._search_pages.share(('stream-stamp', project, path), lambda: store._search_stamp(path))
    return project, path, stamp


@map_operation
def _check(store, scan):
    """Revalidate after a worker step and when a client resumes an idle cursor."""
    project, path, stamp = scan.identity
    store.assert_snapshot(project, path.parent.name)
    if store._snapshot_path(project, '_graph') != path or store._search_stamp(path) != stamp:
        raise StoreError('Search inputs changed. Start again with the current snapshot.', 409)


def _validate_positions(collection):
    """Reject missing or repeated node coordinates before walking physical rather than logical order."""
    chunks = collection['chunks']
    seen = [bytearray(ref['count']) for ref in chunks]
    for pair in collection['order']:
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError('Invalid node coordinate')
        index, local = pair
        if type(index) is not int or type(local) is not int or not 0 <= index < len(seen):
            raise ValueError('Invalid chunk number')
        block = seen[index]
        if not 0 <= local < len(block) or block[local]:
            raise ValueError('Invalid or repeated node coordinate')
        block[local] = 1


def _plan(path):
    """Read only the manifest or a tiny legacy document, never a full large flat graph."""
    with path.open('rb') as source:
        prefix = source.read(80)
        cap = snapshot_objects.MAX_MANIFEST_BYTES if b'"_snapshotManifest"' in prefix else MAX_LEGACY_BYTES
        source.seek(0)
        data = read_snapshot_bytes(source, cap)
    if data is None:
        return [], False, []
    document = json.loads(data)
    manifest = snapshot_objects._manifest(document)
    if manifest is None:
        return [], False, document['nodes']
    # The stamp reader checked every referenced object revision. Check the descriptor
    # shape and aggregate budget on these bytes before reading any individual page.
    wrapped = manifest['version'] != snapshot_pages.VERSION
    if wrapped:
        size = sum(ref['bytes'] for ref in snapshot_objects._references(manifest))
        if size > snapshot_objects.MAX_EXPANDED_BYTES:
            raise ValueError('Snapshot exceeds budget')
        _validate_positions(manifest['nodes'])
    descriptors = manifest['nodes']['chunks'] if wrapped else manifest['nodes']
    chunks = []
    remaining = MAX_CHUNK_BYTES
    for ref in descriptors[:MAX_CHUNKS]:
        remaining -= ref['bytes']
        if remaining < 0:
            break
        chunks.append((ref['hash'], ref['bytes'], ref['count']))
    return chunks, wrapped, []


def _blocks(store, scan, needle, cancelled):
    """Use one verified index block or checksummed node object at a time."""
    _, path, _ = scan.identity
    if scan.chunks is None:
        index = store._search_pages.compact_index
        if index is None or index.identity != scan.identity:
            index = store._search_pages.share(
                ('stream-index', scan.identity), lambda: compact_search_storage.load_index(store.data_dir, scan.identity))
        if index is not None:
            encoded = needle.encode('utf-8')
            while scan.offset < len(index.blocks) and not cancelled.is_set():
                block = index.blocks[scan.offset]
                scan.offset += 1
                if encoded in compact_search_index._inflate(block.terms, compact_search_index.MAX_BLOCK_TERMS):
                    yield block.coordinates()
            return
        if scan.offset:
            # Never translate an index offset to a different ordering of source objects.
            return
        scan.chunks, scan.wrapped, legacy = store._search_pages.share(
            ('stream-plan', scan.identity), lambda: _plan(path))
        if legacy:
            yield legacy

    root = snapshot_objects.object_root(path)
    while scan.offset < len(scan.chunks) and not cancelled.is_set():
        digest, size, count = scan.chunks[scan.offset]
        scan.offset += 1
        rows = read_object(root, {'hash': digest, 'bytes': size})
        if not isinstance(rows, list) or len(rows) != count:
            raise ValueError('Wrong number of snapshot rows')
        if scan.wrapped:
            if any(not isinstance(row, list) or len(row) not in (1, 2) for row in rows):
                raise ValueError('Invalid snapshot node wrapper')
            rows = [row[0] for row in rows]
        yield rows


def _coordinates(node, needle):
    """Never include comments, arbitrary facts, or absolute paths in provisional rows."""
    raw = node.get('id')
    path = node.get('file') or node.get('source_file')
    if not isinstance(raw, str) or not raw or not isinstance(path, str) or not path:
        return None
    if '\0' in path or path.startswith(('/', '\\')) or ':' in path or '..' in path.replace('\\', '/').split('/'):
        return None
    if needle not in searchable_coordinates(node):
        return None
    row = {key: node.get(key) for key in ('id', 'label', 'kind', 'line')}
    row['file'] = path
    if not all(isinstance(row[k], (str, type(None))) for k in ('label', 'kind')):
        return None
    if row['line'] is not None and type(row['line']) is not int:
        return None
    row['matchReason'] = match_priority(row, needle, {}, None)[1]
    return row if json_bytes(row) <= MAX_ROW_BYTES else None


@map_operation
def _next_batch(store, scan, needle, remaining, cancelled):
    """Detach a small batch under maintenance admission, releasing it before every client wait."""
    rows = []
    if scan.offset:
        _check(store, scan)
    try:
        for block in _blocks(store, scan, needle, cancelled):
            for node in block:
                row = _coordinates(node, needle)
                if row is not None and row['id'] not in scan.seen:
                    scan.seen.add(row['id'])
                    rows.append(row)
                    if len(rows) == remaining:
                        break
            if rows or cancelled.is_set():
                break
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
        # The canonical reader decides whether a failed preview is a cache miss or a broken map.
        return []
    if rows:
        _check(store, scan)
    return rows


def preview_nodes(store, project_id, snapshot_id, query, limit, cancelled, *, max_previews=MAX_PREVIEWS):
    """Yield optional matches in storage order, with no ranking or completeness promise."""
    needle = query.strip().casefold()
    if not needle or cancelled.is_set():
        return
    scan = _Scan(_identity(store, project_id, snapshot_id))
    for _ in range(min(max_previews, MAX_PREVIEWS)):
        remaining = limit - len(scan.seen)
        if remaining <= 0 or cancelled.is_set():
            break
        rows = _next_batch(store, scan, needle, remaining, cancelled)
        if not rows or cancelled.is_set():
            break
        yield dict(stage='preview', nodes=rows, provisional=True)
    if scan.seen and not cancelled.is_set():
        _check(store, scan)


def stream_nodes(store, project_id, snapshot_id, query, limit, cancelled):
    """Start the ordinary compact search only when the caller asks beyond the last preview."""
    yield from preview_nodes(store, project_id, snapshot_id, query, limit, cancelled)
    if not cancelled.is_set():
        page = store.search_project_nodes(project_id, snapshot_id, query, limit, compact=True)
        if not cancelled.is_set():
            yield dict(stage='final', result=page)
