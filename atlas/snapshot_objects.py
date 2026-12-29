"""
Lossless file-owned graph chunks and small, atomically published snapshot manifests.
"""
from collections import OrderedDict
from hashlib import sha256
import json
from threading import Lock
from pathlib import Path
from uuid import uuid4

from . import snapshot_pages
from .build_progress import publication_rows
from .json_copy import copy_json
from .snapshot_object_store import (
    MAX_OBJECT_BYTES, canonical_bytes, compressed_revision, object_revisions, read_object,
    read_snapshot_bytes, write_object,
)

VERSION = 'atlas-snapshot-objects-v1'
MARKER = '_snapshotManifest'
MAX_MANIFEST_BYTES = 32 * 1024 * 1024
MAX_EXPANDED_BYTES = 512 * 1024 * 1024
MAX_RECORDS = 256
TARGET_CHUNK_BYTES = 1024 * 1024
MAX_RECORD_COUNT = 2_000_000
PAGE_THRESHOLD = 500_000


def object_root(snapshot: Path) -> Path:
    """
    Derive the shared project store without accepting a manifest-controlled path.
    """
    return Path(snapshot).parent.parent / '_objects'


def _owner(node: dict) -> str:
    """
    Group captured symbols by exact source file, preserving unknown-file symbols too.
    """
    return str(node.get('file') or node.get('source_file') or '')


def _chunks(records: list, owners: list[str]):
    """
    Yield bounded, file-owned groups with original positions for lossless reconstruction.
    """
    groups = OrderedDict()
    for index, (record, owner) in enumerate(zip(records, owners)):
        groups.setdefault(owner, []).append((index, record))
    for entries in groups.values():
        current, size = [], 0
        for entry in entries:
            encoded_size = len(canonical_bytes(entry[1]))
            if current and (len(current) >= MAX_RECORDS or size + encoded_size > TARGET_CHUNK_BYTES):
                yield current
                current, size = [], 0
            current.append(entry)
            size += encoded_size
        if current:
            yield current


def _pack_edges(edges: list[dict]) -> dict:
    """
    Intern endpoint strings inside one chunk while retaining every ordered edge occurrence.
    """
    names, indexes, rows = [], {}, []
    for edge in edges:
        endpoints = []
        for key in ('source', 'target'):
            name = edge[key]
            if name not in indexes:
                indexes[name] = len(names)
                names.append(name)
            endpoints.append(indexes[name])
        remainder = {key: value for key, value in edge.items() if key not in {'source', 'target'}}
        rows.append([*endpoints, remainder])
    return {'endpoints': names, 'rows': rows}


def _unpack_edges(payload: object) -> list[tuple[dict, int]]:
    """
    Restore each ordered edge with its exact compact JSON size, excluding separators.

    The chunk expansion check already measures every field. Carry the byte count
    with the row so the graph-wide check need not serialize the restored edge again.
    """
    if not isinstance(payload, dict) or set(payload) != {'endpoints', 'rows'}:
        raise ValueError('Invalid snapshot edge chunk')
    names, rows = payload['endpoints'], payload['rows']
    if (not isinstance(names, list) or not all(isinstance(name, str) for name in names)
            or not isinstance(rows, list)):
        raise ValueError('Invalid snapshot edge table')
    # Endpoint references can repeat a long name thousands of times even though
    # the compressed table is tiny. Charge their restored JSON size before
    # constructing an expanded edge collection or serializing repeated strings.
    name_sizes = [_json_size(name) for name in names]
    result, expanded = [], 0
    for row in rows:
        if (not isinstance(row, list) or len(row) != 3 or not isinstance(row[2], dict)
                or any(type(index) is not int or not 0 <= index < len(names) for index in row[:2])
                or 'source' in row[2] or 'target' in row[2]):
            raise ValueError('Invalid snapshot edge row')
        row_size = (_json_size(row[2]) + len(b'"source":') + len(b'"target":')
                    + name_sizes[row[0]] + name_sizes[row[1]] + (2 if row[2] else 1))
        expanded += row_size + (1 if result else 0)
        if expanded > MAX_EXPANDED_BYTES:
            raise ValueError('Snapshot edge expansion exceeds budget')
        edge = {'source': names[row[0]], 'target': names[row[1]], **row[2]}
        result.append((edge, row_size))
    return result


def _write_collection(root: Path, records: list, owners: list[str], *, edges: bool, verified=None) -> dict:
    """
    Store groups independently and preserve original graph order using compact index pairs.

    The worker reports completed rows after each closed object. BuildCancelled
    stops the writer before the graph manifest can be published.
    """
    references, order = [], [None] * len(records)
    completed = 0
    for entries in _chunks(records, owners):
        values = [entry[1] for entry in entries]
        payload = _pack_edges(values) if edges else values
        reference = write_object(root, payload, verified=verified)
        number = len(references)
        references.append({**reference, 'count': len(values)})
        for local, (original, _) in enumerate(entries):
            order[original] = [number, local]
        completed += len(entries)
        publication_rows('edges' if edges else 'nodes', completed, len(records))
    return {'chunks': references, 'order': order, 'count': len(records)}


def _pack_nodes(originals: list[dict]) -> tuple[list, dict, list, int]:
    """
    Separate shared project facts and volatile health timestamps from stable node chunks.
    """
    facts, nodes, times, time_indexes, expanded = {}, [], [], {}, 0
    for original in originals:
        if not isinstance(original, dict):
            raise ValueError('Invalid snapshot node')
        node = dict(original)
        extras = {}
        if 'codeProjectFacts' in node:
            value = node.pop('codeProjectFacts')
            encoded = canonical_bytes(value)
            expanded += len(encoded)
            key = sha256(encoded).hexdigest()
            facts[key] = value
            extras['projectFact'] = key
        health = node.get('health')
        if isinstance(health, dict) and 'measuredAt' in health:
            health = dict(health)
            value = health.pop('measuredAt')
            node['health'] = health
            encoded = canonical_bytes(value)
            expanded += len(encoded)
            if encoded not in time_indexes:
                time_indexes[encoded] = len(times)
                times.append(value)
            extras['healthMeasuredAt'] = time_indexes[encoded]
        # The wrapper is unambiguous even for original values containing codec
        # marker-like keys. Timestamps live separately so rebuild time alone does
        # not rewrite every otherwise unchanged node object.
        nodes.append([node, extras] if extras else [node])
    return nodes, facts, times, expanded


def _publish_manifest(path: Path, manifest: dict) -> None:
    """
    Replace one manifest only after every referenced immutable object is available.
    """
    encoded = canonical_bytes({MARKER: manifest})
    limit = snapshot_pages.MAX_TOTAL_BYTES if manifest['version'] == snapshot_pages.VERSION else MAX_EXPANDED_BYTES
    if len(encoded) > MAX_MANIFEST_BYTES or manifest['logicalBytes'] > limit:
        raise ValueError('Snapshot manifest exceeds budget')
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError('Snapshot manifest must not be redirected')
    temporary = path.with_name('.' + path.name + '.' + uuid4().hex + '.tmp')
    try:
        temporary.write_bytes(encoded)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _bounded_graph_size(header: dict, payload: dict) -> int:
    """Count compact JSON bytes up to the file-owned format's limit."""
    size = _json_size({**header, 'nodes': [], 'edges': []})
    for key in ('nodes', 'edges'):
        for index, row in enumerate(payload[key]):
            size += _json_size(row) + (1 if index else 0)
            if size > MAX_EXPANDED_BYTES:
                return size
    return size


def _write_file_owned(root: Path, header: dict, payload: dict, logical_size: int, verified) -> dict | None:
    """Write file-owned objects when their references and restored facts fit the reader's budget."""
    nodes, facts, times, fact_expanded = _pack_nodes(payload['nodes'])
    if _json_size(facts) > MAX_OBJECT_BYTES or _json_size(times) > MAX_OBJECT_BYTES:
        return None
    by_id = {node['id']: _owner(node) for node in payload['nodes']}
    node_owners = [_owner(node) for node in payload['nodes']]
    edge_owners = [by_id.get(edge.get('source'), '') for edge in payload['edges']]
    manifest = {'version': VERSION, 'logicalBytes': logical_size,
                'header': write_object(root, header, verified=verified),
                'facts': write_object(root, facts, verified=verified),
                'healthTimes': write_object(root, times, verified=verified),
                'nodes': _write_collection(root, nodes, node_owners, edges=False, verified=verified),
                'edges': _write_collection(root, payload['edges'], edge_owners, edges=True, verified=verified)}
    if sum(reference['bytes'] for reference in _references(manifest)) + fact_expanded > MAX_EXPANDED_BYTES:
        return None
    return manifest


def write_snapshot(path: Path, payload: dict, *, verified=None) -> dict:
    """
    Write immutable compressed objects, then atomically publish their manifest.

    The payload is a storage projection (health codec may already be applied).
    Unknown top-level fields and graph list ordering are preserved. Failure leaves
    the previous manifest intact; unreferenced new objects can be collected later.
    verified optionally reuses recently authenticated immutable page revisions.
    """
    if (not isinstance(payload, dict) or not isinstance(payload.get('nodes'), list)
            or not isinstance(payload.get('edges'), list) or MARKER in payload):
        raise ValueError('Invalid graph for snapshot storage')
    node_count, edge_count = len(payload['nodes']), len(payload['edges'])
    if node_count > snapshot_pages.MAX_NODES or edge_count > snapshot_pages.MAX_EDGES:
        raise ValueError(
            f'Graph exceeds snapshot record limits ({node_count:,}/{snapshot_pages.MAX_NODES:,} nodes, '
            f'{edge_count:,}/{snapshot_pages.MAX_EDGES:,} edges)'
        )
    root = object_root(path)
    header = {key: value for key, value in payload.items() if key not in {'nodes', 'edges'}}
    manifest = None
    if node_count + edge_count <= PAGE_THRESHOLD and _json_size(header) <= MAX_OBJECT_BYTES:
        logical_size = _bounded_graph_size(header, payload)
        if logical_size <= MAX_EXPANDED_BYTES:
            manifest = _write_file_owned(root, header, payload, logical_size, verified)
    if manifest is None:
        manifest = snapshot_pages.write_pages(root, header, payload, verified=verified)
    _publish_manifest(path, manifest)
    return manifest


def _manifest(value: object) -> dict | None:
    """
    Recognize one strict version; legacy graph dictionaries pass through unchanged.
    """
    if not isinstance(value, dict) or MARKER not in value:
        return None
    result = value[MARKER]
    if set(value) == {MARKER} and isinstance(result, dict) and result.get('version') == snapshot_pages.VERSION:
        snapshot_pages.validate(result)
        return result
    if (set(value) != {MARKER} or not isinstance(result, dict)
            or set(result) != {'version', 'logicalBytes', 'header', 'facts', 'healthTimes', 'nodes', 'edges'}
            or result.get('version') != VERSION or type(result.get('logicalBytes')) is not int
            or not 0 < result['logicalBytes'] <= MAX_EXPANDED_BYTES):
        raise ValueError('Invalid snapshot manifest')
    return result


def _read_document(path: Path) -> object:
    """
    Read a manifest or legacy JSON under an expanded snapshot cap without following links.
    """
    if path.is_symlink():
        raise ValueError('Snapshot must not be redirected')
    with path.open('rb') as source:
        content = read_snapshot_bytes(source, MAX_EXPANDED_BYTES)
    if content is None:
        raise ValueError('Snapshot document exceeds budget')
    value = json.loads(content)
    if isinstance(value, dict) and MARKER in value and len(content) > MAX_MANIFEST_BYTES:
        raise ValueError('Snapshot manifest exceeds budget')
    return value


def _references(manifest: dict):
    """
    Validate collection descriptors before opening any manifest-selected object.
    """
    if manifest['version'] == snapshot_pages.VERSION:
        yield from snapshot_pages.references(manifest)
        return
    for key in ('header', 'facts', 'healthTimes'):
        reference = manifest[key]
        if (not isinstance(reference, dict) or set(reference) != {'hash', 'bytes'}
                or type(reference.get('bytes')) is not int or reference['bytes'] <= 0):
            raise ValueError('Invalid snapshot header reference')
        yield reference
    for key in ('nodes', 'edges'):
        collection = manifest[key]
        if (not isinstance(collection, dict) or set(collection) != {'chunks', 'order', 'count'}
                or not isinstance(collection['chunks'], list) or not isinstance(collection['order'], list)
                or type(collection['count']) is not int or not 0 <= collection['count'] <= MAX_RECORD_COUNT
                or len(collection['order']) != collection['count']):
            raise ValueError('Invalid snapshot collection')
        total = 0
        for reference in collection['chunks']:
            if (not isinstance(reference, dict) or set(reference) != {'hash', 'bytes', 'count'}
                    or type(reference['count']) is not int or not 0 < reference['count'] <= MAX_RECORDS):
                raise ValueError('Invalid snapshot chunk reference')
            total += reference['count']
            yield {key: reference[key] for key in ('hash', 'bytes')}
        if total != collection['count']:
            raise ValueError('Snapshot collection count differs from chunks')


def _read_collection(root: Path, collection: dict, *, edges: bool):
    """
    Yield raw node rows or (edge, byte count) pairs in validated manifest order.
    """
    references = collection['chunks']
    remaining = [reference['count'] for reference in references]
    chunks, seen = {}, set()
    for pair in collection['order']:
        if (not isinstance(pair, list) or len(pair) != 2 or any(type(i) is not int for i in pair)
                or not 0 <= pair[0] < len(references) or not 0 <= pair[1] < references[pair[0]]['count']
                or tuple(pair) in seen):
            raise ValueError('Invalid snapshot record order')
        seen.add(tuple(pair))
        number, local = pair
        if number not in chunks:
            reference = references[number]
            value = read_object(root, {key: reference[key] for key in ('hash', 'bytes')})
            rows = _unpack_edges(value) if edges else value
            if not isinstance(rows, list) or len(rows) != reference['count']:
                raise ValueError('Snapshot chunk count mismatch')
            chunks[number] = rows
        row = chunks[number][local]
        chunks[number][local] = None  # The validated coordinate cannot be consumed twice.
        remaining[number] -= 1
        if remaining[number] == 0:
            # A source file may be interleaved with other owners in graph order.
            # Keep its chunk only until its final actual occurrence is consumed.
            del chunks[number]
        yield row


def _json_size(value: object) -> int:
    """
    Count exact compact JSON bytes for one bounded record; key sorting cannot affect length.
    """
    return len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))


def read_snapshot(path: Path, *, projection=None, project_page=None) -> dict:
    """
    Restore exact graph facts from a manifest, or read an unchanged legacy graph.

    An internal read-only projection can discard cold fields after each size check.
    Each object is bounded and checksummed. Aggregate declared expanded bytes are
    checked before decompression; numeric intern references never escape this API.
    """
    value = _read_document(path)
    manifest = _manifest(value)
    if manifest is None:
        return value
    if manifest['version'] == snapshot_pages.VERSION:
        if projection is not None:
            project_page = projection.project_page
        return snapshot_pages.read_pages(object_root(path), manifest, project_page=project_page)
    references = list(_references(manifest))
    if sum(reference.get('bytes', MAX_EXPANDED_BYTES + 1) for reference in references) > MAX_EXPANDED_BYTES:
        raise ValueError('Snapshot expanded object budget exceeded')
    root = object_root(path)
    header = read_object(root, manifest['header'])
    facts = read_object(root, manifest['facts'])
    times = read_object(root, manifest['healthTimes'])
    if (not isinstance(header, dict) or 'nodes' in header or 'edges' in header
            or not isinstance(facts, dict) or not isinstance(times, list)):
        raise ValueError('Invalid snapshot header or fact table')
    fact_sizes = {}
    for key, value in facts.items():
        encoded = canonical_bytes(value)
        if not isinstance(key, str) or sha256(encoded).hexdigest() != key:
            raise ValueError('Invalid snapshot fact content key')
        fact_sizes[key] = len(encoded)
    expanded = sum(reference['bytes'] for reference in references)
    time_sizes = [len(canonical_bytes(value)) for value in times]
    logical_base = _json_size(header) + len(b'"nodes":') + len(b'"edges":') + 4 + (2 if header else 1)
    logical_limit = min(MAX_EXPANDED_BYTES, manifest['logicalBytes'])
    if logical_base > logical_limit:
        raise ValueError('Snapshot reconstructed length exceeds budget')
    if projection is not None:
        projection.bind(manifest["nodes"], times, header)
    nodes, node_bytes = [], 0
    for row in _read_collection(root, manifest['nodes'], edges=False):
        if (not isinstance(row, list) or len(row) not in {1, 2} or not isinstance(row[0], dict)
                or 'codeProjectFacts' in row[0]):
            raise ValueError('Invalid snapshot node row')
        node = dict(row[0])
        extras = row[1] if len(row) == 2 else {}
        if not isinstance(extras, dict) or set(extras) - {'projectFact', 'healthMeasuredAt'}:
            raise ValueError('Invalid snapshot node extras')
        if 'projectFact' in extras:
            index = extras['projectFact']
            if not isinstance(index, str) or index not in facts:
                raise ValueError('Invalid snapshot fact reference')
            expanded += fact_sizes[index]
            if expanded > MAX_EXPANDED_BYTES:
                raise ValueError('Snapshot fact expansion exceeds budget')
            # Fact values are response-owned: one mutation must not affect a peer.
            node['codeProjectFacts'] = facts[index] if projection is not None else copy_json(facts[index])
        if 'healthMeasuredAt' in extras:
            index = extras['healthMeasuredAt']
            if (type(index) is not int or not 0 <= index < len(times)
                    or not isinstance(node.get('health'), dict) or 'measuredAt' in node['health']):
                raise ValueError('Invalid snapshot health timestamp')
            expanded += time_sizes[index]
            if expanded > MAX_EXPANDED_BYTES:
                raise ValueError('Snapshot timestamp expansion exceeds budget')
            node['health'] = {**node['health'], 'measuredAt': copy_json(times[index])}
        node_bytes += _json_size(node) + (1 if nodes else 0)
        if logical_base + node_bytes > logical_limit:
            raise ValueError('Snapshot node expansion exceeds budget')
        if projection is not None:
            projection.reduce_node(node)
        nodes.append(node)
    edges, edge_bytes = [], 0
    for edge, row_size in _read_collection(root, manifest['edges'], edges=True):
        edge_bytes += row_size + (1 if edges else 0)
        if logical_base + node_bytes + edge_bytes > logical_limit:
            raise ValueError('Snapshot edge expansion exceeds budget')
        edges.append(edge)
    # The exact length can be checked from independently bounded records. Avoid
    # allocating and sorting a second full-graph JSON string solely for counting.
    logical_bytes = logical_base + node_bytes + edge_bytes
    result = {**header, 'nodes': nodes, 'edges': edges}
    if logical_bytes != manifest['logicalBytes']:
        raise ValueError('Snapshot reconstructed length mismatch')
    return result


# Retain a single bounded verification plan, never the manifest order tables or file stats.
_stamp_lock = Lock()
_stamp_plan = None


def _verification_plan(content):
    """Reuse only content-identical metadata, including across copies of an immutable manifest."""
    global _stamp_plan
    key = sha256(content).digest()
    with _stamp_lock:
        if _stamp_plan is not None and _stamp_plan[0] == key:
            return _stamp_plan[1]
    manifest = _manifest(json.loads(content))
    if manifest is None:
        raise ValueError('Invalid snapshot manifest marker')
    hashes = []
    prefixes = []
    size = 0
    for reference in _references(manifest):
        prefix = b'[' + canonical_bytes(reference) + b','
        prefixes.append(prefix)
        hashes.append(reference.get('hash'))
        size += len(prefix)
    plan = sha256(canonical_bytes(manifest)), manifest['logicalBytes'], tuple(hashes), tuple(prefixes)
    if len(hashes) <= 48000 and size <= 5 * 1024 * 1024:
        with _stamp_lock:
            _stamp_plan = key, plan
    return plan


def snapshot_source_stamp(path: Path, *, strong=False) -> list[int | None]:
    """
    Bind every manifest reader to the same verified object revisions.

    Args:
        path: Current snapshot document.
        strong: Require reliable file metadata for topology indexes. Ordinary readers
            hash the compressed bytes whenever the filesystem lacks that metadata.
    Returns:
        Revision and logical source size. A strict caller gets no revision for legacy
        JSON or unreliable metadata. Legacy JSON otherwise retains its mtime and size.
    Raises:
        OSError, ValueError: Missing, redirected, invalid or oversized snapshot inputs.
    """
    if path.is_symlink():
        raise ValueError('Snapshot must not be redirected')
    stat = path.stat()
    with path.open('rb') as source:
        prefix = source.read(80)
        if b'"_snapshotManifest"' not in prefix:
            return [None if strong else stat.st_mtime_ns, stat.st_size]
        source.seek(0)
        content = read_snapshot_bytes(source, MAX_MANIFEST_BYTES)
    if content is None:
        raise ValueError('Snapshot manifest exceeds budget')
    seed, logical_bytes, hashes, prefixes = _verification_plan(content)
    digest = seed.copy()
    digest.update(b'atlas-strong-object-revisions-v1\0')
    root = object_root(path)
    for index, revision in enumerate(object_revisions(root, hashes)):
        digest.update(prefixes[index])
        if revision is not None:
            digest.update(b'%d,%d,%d,%d,%d,%d]' % revision)
        elif strong:
            return [None, logical_bytes]
        else:
            # A shared None or a restored mtime would let a stale index mask corruption.
            digest.update(b'gzip:' + compressed_revision(root, hashes[index]) + b']')
    return [int.from_bytes(digest.digest()[:16], 'big'), logical_bytes]
