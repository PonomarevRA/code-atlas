"""Keep optional position indexes tied to the exact published snapshot and overlays."""

import hashlib
import json

from ..code_tree_context_pages import is_paged
from ..code_tree_topology_storage import _totals
from ..snapshot_object_store import canonical_bytes
from ..snapshot_pages import VERSION as PAGES_VERSION
from ..snapshot_objects import MAX_MANIFEST_BYTES, _manifest, _read_document, snapshot_source_stamp
from .graph import MAX_SCAN_EDGES, MAX_SCAN_NODES, check_scan_budget
from .mapped import MappedIndexError, read_index, write_index
from .models import PositionContextError
from .paged import OrdinalBuilder, read_ordinals


INDEX_NAME = 'atlas-position-v1.bin'
PAGED_NAME = 'atlas-position-pages-v1.bin'
MIN_NODES = 1024


def _identity(snapshot, stamp):
    """Bind the full manifest revision to its immutable snapshot directory."""
    data = json.dumps([snapshot.parent.name, stamp], separators=(',', ':'))
    return hashlib.sha256(data.encode()).hexdigest()


def _large(nodes, edges):
    """Only a verified, selectively readable directory may exceed raw scan limits."""
    return nodes > MAX_SCAN_NODES or edges > MAX_SCAN_EDGES


def _page_edge(edge):
    """Reproduce recursive key ordering before traversal applies its field budget."""
    return json.loads(canonical_bytes(edge))


def _chunk_edge(edge):
    """The file-owned codec restores interned endpoints before the sorted remainder."""
    return {'source': edge['source'], 'target': edge['target'], **_page_edge(edge)}


def publish_position_index(snapshot, root, graph, manifest):
    """Publish a recoverable derivative of a freshly written base graph."""
    if len(graph['nodes']) < MIN_NODES and not _large(len(graph['nodes']), len(graph['edges'])):
        return False
    try:
        revision, size = snapshot_source_stamp(snapshot, strong=True)
        if revision is None:
            return False
        # The builder owns the base snapshot, never subsequent overlay facts.
        identity = _identity(snapshot, (revision, size, 0, 0, (0, 0)))
        if _large(len(graph['nodes']), len(graph['edges'])):
            if not is_paged(snapshot):
                return False
            builder = OrdinalBuilder(manifest, root)
            builder.add_nodes(graph['nodes'])
            builder.add_edges(graph['edges'])
            builder.publish(snapshot.with_name(PAGED_NAME), graph, identity)
            return True
        prepare_edge = _page_edge if manifest['version'] == PAGES_VERSION else _chunk_edge
        return write_index(snapshot.with_name(INDEX_NAME), root, graph, identity, prepare_edge=prepare_edge)
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return False


def _page_manifest(snapshot):
    """A failed read after acquiring a revision is a conflict, never a cache hit."""
    try:
        if not is_paged(snapshot):
            return None
        if snapshot.stat().st_size > MAX_MANIFEST_BYTES:
            raise ValueError('Invalid page manifest')
        manifest = _manifest(_read_document(snapshot))
        if manifest is None:
            raise ValueError('Missing page manifest')
        return manifest
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise PositionContextError('Position snapshot changed', 409, 'position_snapshot_changed') from error


def try_position_index(snapshot, root, stamp, updated, reader):
    """Consume the visited rows only. Never fall back to a multi-GB raw allocation."""
    path = snapshot.with_name(INDEX_NAME)
    ordinal = snapshot.with_name(PAGED_NAME)
    identity = _identity(snapshot, stamp)
    manifest = None
    try:
        if path.is_file():
            context = read_index(path, root, identity)
        else:
            manifest = _page_manifest(snapshot)
            if manifest is None:
                return None
            context = read_ordinals(ordinal, root, identity, snapshot, manifest)
        with context as graph:
            graph['metadata'] = {**graph['metadata'], 'graphUpdatedAt': updated}
            return reader(root, graph)
    except MappedIndexError:
        manifest = manifest or _page_manifest(snapshot)
    if manifest is not None:
        check_scan_budget(*_totals(manifest))
    return None
