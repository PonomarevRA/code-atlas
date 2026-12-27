"""Reuse the default layout when a revision leaves its grouping inputs intact."""

from array import array
from hashlib import sha256
import json

from .snapshot_object_store import canonical_bytes


class GroupingReuse:
    """Keep one compact layout per writer, without retaining a previous graph."""

    def __init__(self, budget=32 * 1024 * 1024):
        """Allocate only when retaining completed placements."""
        self.budget = budget
        self.saved = None
        self.local = {}

    def signature(self, nodes, edges, version):
        """Hash placement inputs in small batches, excluding evidence and source positions."""
        digest = sha256(version.encode())
        for count, rows, keys in (
            (len(nodes), nodes, ('id', 'file', 'source_file', 'kind', 'label')),
            (len(edges), edges, ('source', 'target', 'relation')),
        ):
            digest.update(count.to_bytes(8, 'little'))
            for start in range(0, count, 1024):
                block = [tuple(row.get(key) for key in keys) for row in rows[start:start + 1024]]
                digest.update(canonical_bytes(block))
        return digest.digest()

    def restore(self, key, nodes):
        """Attach prior coordinates to fresh rows only for an identical ordered topology."""
        saved = self.saved
        if saved is None or key != saved[0]:
            return None
        _, groups, coordinates, summary = saved
        communities, edges = json.loads(summary)
        for index, node in enumerate(nodes):
            node['community'] = communities[groups[index]]['id']
            node['x'] = coordinates[index * 2]
            node['y'] = coordinates[index * 2 + 1]
        return communities, edges

    def retain(self, key, nodes, communities, edges):
        """Persist only compact placement and bounded community rows in memory."""
        self.saved = None
        if 20 * len(nodes) + 100 * (len(communities) + len(edges)) > self.budget:
            return
        summary = canonical_bytes([communities, edges])
        if 20 * len(nodes) + len(summary) > self.budget:
            return
        by_id = {group['id']: index for index, group in enumerate(communities)}
        groups = array('I')
        coordinates = array('d')
        for node in nodes:
            group = by_id.get(node.get('community'))
            if group is None or 'x' not in node or 'y' not in node:
                return
            groups.append(group)
            coordinates.extend((node['x'], node['y']))
        self.saved = key, groups, coordinates, summary

    def position(self, graph, members, community, pending, compute):
        """Save spring coordinates for unchanged weighted subgraphs across repartitioning."""
        if not 2 <= len(members) <= 120:
            return compute(graph, members, spring_limit=120)
        weighted_edges = sorted((min(a, b), max(a, b), data.get('weight', 1))
                                for a, b, data in graph.edges(data=True))
        stamp = sha256(canonical_bytes((members, weighted_edges))).digest()
        old = self.local.get(community)
        if old is not None and old[0] == stamp:
            positions = old[1]
        else:
            positions = compute(graph, members, spring_limit=120)
        if len(pending) < 256:
            pending[community] = stamp, positions
        return positions

    def clear(self):
        """Release both saved layouts when the owning graph store closes."""
        self.saved = None
        self.local.clear()
