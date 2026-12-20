"""Process-local row indexes for Code Tree context reads on immutable Atlas snapshots."""

from array import array
from bisect import bisect_left
from mmap import mmap

_MISSING = 0xffffffff


def _tag(node_id):
    """Use process-local hash bits only to locate candidates. Always compare full IDs."""
    return hash(node_id) & 0xffffffff


class _Topology:
    """Collect endpoints in snapshot order, discarding cold page contents as we go."""

    def __init__(self):
        """Keep ID strings only while resolving endpoint ordinals."""
        self.by_id = {}
        self.size = 0
        self.ends = array('I')

    def nodes(self, rows):
        """Keep the last row of duplicate IDs, matching the canonical context reader."""
        for node in rows:
            key = node.get('id')
            if not isinstance(key, str):
                raise ValueError('Invalid node ID')
            self.by_id[key] = self.size
            self.size += 1

    def edges(self, rows):
        """Include dangling edge slots so later ordinals still match the original pages."""
        for edge in rows:
            for field in ('source', 'target'):
                key = edge.get(field)
                if not isinstance(key, str):
                    raise ValueError('Invalid edge endpoint')
                self.ends.append(self.by_id.get(key, _MISSING))

    def incidences(self, order):
        """Visit both ends of each valid edge, counting loops once and retaining parallel sites."""
        for row in order:
            source = self.ends[2 * row]
            target = self.ends[2 * row + 1]
            if source == _MISSING or target == _MISSING:
                continue
            yield source, row, target
            if source != target:
                yield target, row, source

    def pack(self, *, paged):
        """Map sorted node rows, adjacency offsets and (edge, peer) pairs as unsigned words.

        For paged graphs add sorted tags before the row table, so binary search
        doesn't have to decompress a page per comparison. Only ordinals and
        tags survive construction. Snapshot row limits keep offsets within 32 bits.
        """
        count = len(self.by_id)
        order = range(len(self.ends) // 2)
        rows = count if paged else 0
        offsets = rows + count
        start = offsets + self.size + 1
        region = mmap(-1, 4 * (start + 4 * len(order)))
        with memoryview(region).cast('I') as words:
            for slot, key in enumerate(sorted(self.by_id, key=_tag if paged else None)):
                if paged:
                    words[slot] = _tag(key)
                words[rows + slot] = self.by_id[key]
            # Turn degrees into end offsets, then fill backwards to preserve snapshot order.
            for node, _, _ in self.incidences(order):
                words[offsets + node] += 2
            end = start
            for slot in range(offsets, start):
                end += words[slot]
                words[slot] = end
            for node, edge, peer in self.incidences(reversed(order)):
                words[offsets + node] -= 2
                pos = words[offsets + node]
                words[pos] = edge
                words[pos + 1] = peer
        return region, count


class CompactContext:
    """Keep at most one anonymous mapping under the ProjectStore revision lock."""

    def __init__(self):
        """Start cold without retaining any graph, strings from nodes or mapped pages."""
        self._stamp = self._revision = self._pages = None
        self._region = None
        self._count = 0

    def clear(self):
        """Release mapped pages on replacement or store shutdown."""
        if self._region is not None:
            self._region.close()
        self._stamp = self._revision = self._region = self._pages = None

    def select(self, path, retained, graph, node_id, *, neighbors):
        """Narrow a retained graph, keeping the exact context readers and response budgets.

        Only a neighbor request pays to build this index. Single-node reads reuse
        it when warm. Failed allocation leaves the existing graph traversal in place.
        """
        if retained is None or not isinstance(node_id, str):
            return graph
        snapshot_id, stamp, base = retained
        semantic = graph['metadata'].get('semanticEnrichment')
        revision = semantic.get('revision') if isinstance(semantic, dict) else None
        if graph is not base and not revision:
            return graph
        # Each _retain_published entry owns a fresh stamp list. Its identity
        # distinguishes eviction and reload even when timestamps and sizes match.
        key = (path, snapshot_id, graph is base, revision)
        if self._stamp is not stamp or self._revision != key:
            if not neighbors:
                return graph
            self.clear()
            try:
                topology = _Topology()
                topology.nodes(graph['nodes'])
                topology.edges(graph['edges'])
                self._region, self._count = topology.pack(paged=False)
            except (MemoryError, OSError, OverflowError):
                return graph
            self._stamp = stamp
            self._revision = key
        with memoryview(self._region).cast('I') as words:
            return self._select_rows(words, graph, node_id, neighbors)

    def _select_rows(self, words, graph, node_id, neighbors):
        """Look up one raw ID and expose only incident rows in original edge order."""
        nodes = graph['nodes']
        slot = bisect_left(words, node_id, hi=self._count, key=lambda row: nodes[row]['id'])
        result = {'metadata': graph['metadata'], 'nodes': [], 'edges': []}
        if slot == self._count or nodes[words[slot]]['id'] != node_id:
            return result
        row = words[slot]
        result['nodes'].append(nodes[row])
        if neighbors:
            offset = self._count + row
            for pos in range(words[offset], words[offset + 1], 2):
                result['edges'].append(graph['edges'][words[pos]])
                result['nodes'].append(nodes[words[pos + 1]])
        return result

    def paged(self, path, node_id, *, neighbors, stamp, budget):
        """Read a large immutable base by page. Defer overlays and other formats to the store."""
        from .code_tree_context_pages import PageDirectory, UnsupportedLayout, is_paged

        if not isinstance(node_id, str) or not is_paged(path):
            return None
        before = stamp(path)
        # The canonical reader must apply both health and semantic sidecars.
        health_stamp, semantic_stamp = before[2:4], before[4]
        if before[1] <= budget or health_stamp != (0, 0) or semantic_stamp != (0, 0):
            return None
        key = path, before
        try:
            if self._revision != key:
                self.clear()
                topology = _Topology()
                pages = PageDirectory(path, topology)
                self._region, self._count = topology.pack(paged=True)
                del topology
                self._pages = pages
            with memoryview(self._region).cast('I') as words:
                result = self._read_pages(words, node_id, neighbors)
        except (UnsupportedLayout, MemoryError, OSError, OverflowError):
            self.clear()
            return None
        if before != stamp(path):
            self.clear()
            raise ValueError('Snapshot changed during page selection')
        self._revision = key
        return result

    def _read_pages(self, words, node_id, neighbors):
        """Read the exact candidate and group peers by page regardless of their edge order."""
        tag = _tag(node_id)
        slot = bisect_left(words, tag, hi=self._count)
        while slot < self._count and words[slot] == tag:
            row = words[self._count + slot]
            node = self._pages.rows('nodes', [row])[0]
            if node['id'] == node_id:
                peers, edges = set(), []
                if neighbors:
                    offset = 2 * self._count + row
                    for pos in range(words[offset], words[offset + 1], 2):
                        edges.append(words[pos])
                        peers.add(words[pos + 1])
                peers.discard(row)
                return self._pages.restore([node], sorted(peers), edges)
            slot += 1
        return {'nodes': [], 'edges': [], 'metadata': {}}
