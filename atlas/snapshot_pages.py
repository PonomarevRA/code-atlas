"""Ordered, independently verified pages for maps too large for file-owner indexes."""
import json
from pathlib import Path

from .build_progress import publication_rows
from .snapshot_object_store import MAX_OBJECT_BYTES, canonical_bytes, read_object, write_object, write_encoded_object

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


def _page(root, rows, verified):
    """Bisect unusually wide batches until each fits one ordinary immutable object."""
    encoded = canonical_bytes(rows)
    if len(rows) > 1 and len(encoded) > MAX_OBJECT_BYTES:
        middle = len(rows) // 2
        del encoded
        yield from _page(root, rows[:middle], verified)
        yield from _page(root, rows[middle:], verified)
        return
    yield {**write_encoded_object(root, encoded, verified=verified), 'count': len(rows)}


def _logical_size(header, manifest):
    """Compute compact JSON length from array lengths, removing adjacent page brackets."""
    size = len(canonical_bytes({**header, 'nodes': [], 'edges': []}))
    for key in ('nodes', 'edges'):
        pages = manifest[key]
        if pages:
            size += sum(page['bytes'] - 1 for page in pages) - 1
    return size


def write_pages(root: Path, header: dict, payload: dict, *, verified=None) -> dict:
    """
    Write bounded pages in graph order, leaving publication to the atomic manifest writer.

    Report completed batches only. BuildCancelled exits before returning a
    manifest, including when a large row batch required multiple objects.
    """
    encoded = canonical_bytes(header)
    if len(encoded) > MAX_HEADER_BYTES:
        raise ValueError('Snapshot header exceeds page budget')
    text = encoded.decode('utf-8')
    manifest = {'version': VERSION, 'header': write_object(root, _projection(header), verified=verified),
                'parts': [], 'nodes': [], 'edges': []}
    for offset in range(0, len(text), HEADER_CHARS):
        manifest['parts'].append(write_object(root, text[offset:offset + HEADER_CHARS], verified=verified))
    for key in ('nodes', 'edges'):
        rows = payload[key]
        for offset in range(0, len(rows), PAGE_ROWS):
            manifest[key].extend(_page(root, rows[offset:offset + PAGE_ROWS], verified))
            publication_rows('paged-' + key, min(offset + PAGE_ROWS, len(rows)), len(rows))
    manifest['logicalBytes'] = _logical_size(header, manifest)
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
