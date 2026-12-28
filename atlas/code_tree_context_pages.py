"""Bounded restoration of exact Code Tree rows from verified Atlas page objects."""

from bisect import bisect_right
from itertools import accumulate, groupby
import json

from .health_payload_codec import FIELDS, MARKER, decode_health_payloads
from .snapshot_objects import object_root, read_object, read_snapshot
from .snapshot_pages import VERSION
from .snapshot_row_index import RowIndex
from .snapshot_blocks import select_blocks


class UnsupportedLayout(Exception):
    """The canonical store must handle this snapshot without a paged projection."""


def is_paged(path):
    """Cheap hint for the canonical sorted JSON writer. read_snapshot still validates the manifest."""
    suffix = ('"version":"' + VERSION + '"}}').encode()
    with path.open('rb') as source:
        if not source.read(80).startswith(b'{"_snapshotManifest":'):
            return False
        source.seek(-len(suffix), 2)
        return source.read() == suffix


def _health_references(batch):
    """Preserve the complete codec reference stream for the aggregate expansion budget."""
    for node in batch:
        health = node.get('health')
        if isinstance(health, dict):
            refs = {}
            for field in FIELDS:
                value = health.get(field)
                if isinstance(value, dict) and '$healthPayload' in value:
                    refs[field] = value
            if refs:
                yield {'health': refs}


class PageDirectory:
    """Keep page references and cumulative row counts, never the decoded graph or header."""

    def __init__(self, path, topology=None, *, manifest=None, pinned=False):
        """Use a verified saved topology or validate every object when opening an older map."""
        self.root = object_root(path)
        self.snapshot_id = path.parent.name
        self._row_index = RowIndex()
        self._pinned = pinned
        self.manifest = manifest

        def consume(manifest, header, key, batch):
            """Reduce each checked page before it is appended to the temporary projection."""
            if self.manifest is None:
                metadata = header.get('metadata')
                if not isinstance(metadata, dict) or metadata.get('provider') != 'Code Tree':
                    raise UnsupportedLayout()
                self.manifest = manifest
            if key == 'nodes':
                topology.nodes(batch)
                batch[:] = list(_health_references(batch)) if MARKER in header else []
            else:
                topology.edges(batch)
                batch.clear()

        if manifest is None:
            graph = read_snapshot(path, project_page=consume)
            if self.manifest is None:
                raise UnsupportedLayout()
            decode_health_payloads(graph, read_only=True)
        self.ends = {}
        for key in ('nodes', 'edges'):
            self.ends[key] = list(accumulate(page['count'] for page in self.manifest[key]))

    def rows(self, key, ordinals):
        """Read sorted ordinals a page at a time, including short pages split by byte limits."""
        result = []
        ends = self.ends[key]
        for page, rows in groupby(ordinals, key=lambda row: bisect_right(ends, row)):
            ref = self.manifest[key][page]
            identity = {'hash': ref['hash'], 'bytes': ref['bytes']}
            start = ends[page - 1] if page else 0
            indices = [row - start for row in rows]
            if indices[0] < 0:
                raise ValueError('Invalid snapshot row')
            # Tiny pages and dense reads are cheaper to decode in a single call.
            if ref['bytes'] >= 16384 and len(indices) * 2 < ref['count']:
                values = None
                if self._pinned:
                    values = select_blocks(self.root, identity, ref['count'], indices, self._row_index)
                if values is None:
                    values = self._row_index.select(self.root, identity, ref['count'], indices)
                result.extend(values)
            else:
                batch = read_object(self.root, identity)
                if (not isinstance(batch, list) or len(batch) != ref['count']
                        or any(not isinstance(row, dict) for row in batch)):
                    raise ValueError('Invalid snapshot page contents')
                result.extend(batch[i] for i in indices)
        return result

    def restore(self, nodes, peers, edges):
        """Rehydrate the validated header and unique selected nodes using the standard codec."""
        fragments = (read_object(self.root, ref) for ref in self.manifest['parts'])
        graph = json.loads(''.join(fragments))
        if graph['metadata'].get('provider') != 'Code Tree':
            raise ValueError('Unexpected provider for Code Tree page selection')
        graph['metadata']['snapshotId'] = self.snapshot_id
        graph['nodes'] = nodes + self.rows('nodes', peers)
        graph['edges'] = self.rows('edges', edges)
        return decode_health_payloads(graph, read_only=True)
