"""Ordered, independently verified pages for maps too large for file-owner indexes."""
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path

from .build_progress import publication_rows
from .snapshot_blocks import page_groups, publish_group
from .snapshot_object_store import MAX_OBJECT_BYTES, canonical_bytes, read_object, write_object

VERSION = 'atlas-snapshot-pages-v1'
PAGE_ROWS = 1024
HEADER_CHARS = 1024 * 1024
MAX_HEADER_BYTES = 128 * 1024 * 1024
MAX_TOTAL_BYTES = 3 * 1024 * 1024 * 1024
# Atlas enrichment can add declarations and relations to a large native graph.
# The independent expanded-byte limit still applies to the resulting pages.
MAX_NODES = 3_000_000
MAX_EDGES = 8_000_000


def _projection(header):
    """Keep the existing small integration-shadow reader independent of the full header."""
    metadata = header.get('metadata')
    if isinstance(metadata, dict) and 'integrationShadow' in metadata:
        return {'metadata': {'integrationShadow': metadata['integrationShadow']}}
    return {}


def _write_header(root, header, parts, verified):
    """Release header text before processing pages. Count UTF-8 bytes one part at a time."""
    text = json.dumps(header, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    size = 0
    for offset in range(0, len(text), HEADER_CHARS):
        fragment = text[offset:offset + HEADER_CHARS]
        size += len(fragment.encode('utf-8'))
        if size > MAX_HEADER_BYTES:
            raise ValueError('Snapshot header exceeds page budget')
        parts.append(write_object(root, fragment, verified=verified))
    return size


def _logical_size(header, manifest, *, written_bytes=None):
    """Compute compact JSON length from array lengths, removing adjacent page brackets."""
    if written_bytes is None:
        size = len(canonical_bytes({**header, 'nodes': [], 'edges': []}))
    else:
        # Account for the comma after existing members, but not for a bare {}.
        size = written_bytes + len(b'"edges":[],"nodes":[]') + bool(header)
    for key in ('nodes', 'edges'):
        pages = manifest[key]
        if pages:
            size += sum(page['bytes'] - 1 for page in pages) - 1
    return size


def _write_collection(root, key, rows, refs, verified):
    """Overlap JSON encoding with one writer, keeping page order and a bounded queue.

    Only the writer touches the verification cache. Join it before scheduling the
    next publication, so cancellation on the build thread leaves no queued writes.
    """
    total = len(rows)
    done = 0
    pending = None

    def record(ref):
        """Report progress only after an immutable object has been published."""
        nonlocal done
        refs.append(ref)
        done += ref['count']
        publication_rows('paged-' + key, done, total)

    writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix='atlas-gzip') if total >= 8192 else nullcontext()
    with writer as executor:
        for offset in range(0, total, PAGE_ROWS):
            for parts in page_groups(rows[offset:offset + PAGE_ROWS], MAX_OBJECT_BYTES):
                if executor is None:
                    record(publish_group(root, parts, verified))
                    continue
                if pending is not None:
                    record(pending.result())
                pending = executor.submit(publish_group, root, parts, verified)
        if pending is not None:
            record(pending.result())


def write_pages(root: Path, header: dict, payload: dict, *, verified=None) -> dict:
    """
    Write bounded pages in graph order, leaving publication to the atomic manifest writer.

    Report completed batches only. BuildCancelled exits before returning a
    manifest, including when a large row batch required multiple objects.
    """
    manifest = {'version': VERSION, 'header': write_object(root, _projection(header), verified=verified),
                'parts': [], 'nodes': [], 'edges': []}
    header_bytes = _write_header(root, header, manifest['parts'], verified)
    for key in ('nodes', 'edges'):
        _write_collection(root, key, payload[key], manifest[key], verified)
    manifest['logicalBytes'] = _logical_size(header, manifest, written_bytes=header_bytes)
    validate(manifest)
    return manifest


def references(manifest: dict):
    """Enumerate all objects, including the small projection used by metadata-only reads."""
    yield manifest['header']
    yield from manifest['parts']
    for key in ('nodes', 'edges'):
        for page in manifest[key]:
            yield {'hash': page['hash'], 'bytes': page['bytes']}


def validate(manifest: dict):
    """Reject malformed or oversized collections before decompressing any object."""
    if (set(manifest) != {'version', 'header', 'parts', 'nodes', 'edges', 'logicalBytes'}
            or manifest['version'] != VERSION or type(manifest['logicalBytes']) is not int
            or not 0 < manifest['logicalBytes'] <= MAX_TOTAL_BYTES
            or not isinstance(manifest['parts'], list) or not manifest['parts']):
        raise ValueError('Invalid paged snapshot')
    for key, limit in (('nodes', MAX_NODES), ('edges', MAX_EDGES)):
        if not isinstance(manifest[key], list):
            raise ValueError('Invalid snapshot pages')
        count = 0
        for page in manifest[key]:
            if (not isinstance(page, dict) or set(page) != {'hash', 'bytes', 'count'}
                    or type(page['count']) is not int or not 0 < page['count'] <= PAGE_ROWS):
                raise ValueError('Invalid snapshot page count')
            count += page['count']
        if count > limit:
            raise ValueError('Too many paged snapshot records')
    total = 0
    for ref in references(manifest):
        if (not isinstance(ref, dict) or set(ref) != {'hash', 'bytes'}
                or type(ref['bytes']) is not int or not 0 < ref['bytes'] <= MAX_OBJECT_BYTES
                or not isinstance(ref['hash'], str) or len(ref['hash']) != 64):
            raise ValueError('Invalid snapshot page reference')
        total += ref['bytes']
    if total > MAX_TOTAL_BYTES or sum(part['bytes'] for part in manifest['parts']) > 2 * MAX_HEADER_BYTES:
        raise ValueError('Snapshot pages exceed expanded budget')


def read_pages(root: Path, manifest: dict, *, project_page=None) -> dict:
    """Verify every page before passing its rows to an optional internal projection.

    The projection can discard cold fields, never pages. Canonical readers keep
    the original order, full rows and independently validated header.
    """
    fragments = []
    length = 0
    for ref in manifest['parts']:
        fragment = read_object(root, ref)
        if not isinstance(fragment, str) or len(fragment) > HEADER_CHARS:
            raise ValueError('Invalid snapshot header fragment')
        length += len(fragment.encode('utf-8'))
        if length > MAX_HEADER_BYTES:
            raise ValueError('Snapshot header exceeds page budget')
        fragments.append(fragment)
    header = json.loads(''.join(fragments))
    if (not isinstance(header, dict) or 'nodes' in header or 'edges' in header
            or read_object(root, manifest['header']) != _projection(header)
            or _logical_size(header, manifest) != manifest['logicalBytes']):
        raise ValueError('Inconsistent paged snapshot header or size')
    result = dict(header)
    for key in ('nodes', 'edges'):
        rows = []
        for page in manifest[key]:
            batch = read_object(root, {'hash': page['hash'], 'bytes': page['bytes']})
            if (not isinstance(batch, list) or len(batch) != page['count']
                    or any(not isinstance(row, dict) for row in batch)):
                raise ValueError('Invalid snapshot page contents')
            if project_page is not None:
                project_page(manifest, header, key, batch)
            rows.extend(batch)
        result[key] = rows
    return result
