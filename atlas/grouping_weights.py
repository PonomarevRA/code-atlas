"""Ordered numeric pairs shared by NetworkX and the isolated grouping worker."""

from array import array
import ctypes
from dataclasses import dataclass
import math
import os

import networkx as nx

from .native_graph import load_library
from .snapshot_pages import MAX_EDGES, MAX_NODES


STRUCTURAL_RELATIONS = {"contains", "defines", "method", "case_of"}
_TENTHS = dict.fromkeys(STRUCTURAL_RELATIONS, 20)
_TENTHS.update(references=6, imports=6)
TARGET_MASK = (1 << 32) - 1


@dataclass
class WeightedTopology:
    """Use rank in sorted labels as node ID. Each pair stores two 32-bit ranks."""

    labels: list[str]
    pairs: array
    weights: array

    def networkx(self) -> nx.Graph:
        """Restore the provider's graph in canonical node and edge insertion order."""
        graph = nx.Graph()
        labels = self.labels
        graph.add_nodes_from(labels)
        for key, weight in zip(self.pairs, self.weights):
            graph.add_edge(labels[key >> 32], labels[key & TARGET_MASK], weight=weight)
        return graph

    def json_payload(self) -> dict:
        """Recover the legacy wire format directly if temporary storage is unavailable."""
        edges = []
        for key, weight in zip(self.pairs, self.weights):
            edges.append([self.labels[key >> 32], self.labels[key & TARGET_MASK], weight])
        return {"nodes": self.labels, "edges": edges}


def _kernel():
    """Resolve the versioned C ABI only for compatible local array layouts."""
    if os.environ.get("ATLAS_NATIVE_GROUPING") == "0":
        return None
    if array("Q").itemsize != 8 or array("d").itemsize != 8:
        return None
    function = getattr(load_library(), "atlas_grouping_weights_v1", None)
    if function is not None:
        function.argtypes = [
            ctypes.POINTER(ctypes.c_uint64), ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_uint8), ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_double), ctypes.c_size_t,
        ]
        function.restype = ctypes.c_int64
    return function


def _native_weights(labels, ranks, external, edges, kernel):
    """Pack valid pairs into private buffers. Discard partial output on native failure."""
    packed = array("Q")
    for edge in edges:
        left, right = ranks.get(edge["source"]), ranks.get(edge["target"])
        if left is None or right is None or left == right:
            continue
        if left > right:
            left, right = right, left
        # The target fits in 27 bits under MAX_NODES. Five bits hold integer tenths.
        packed.append((left << 32) | (right << 5) | _TENTHS.get(edge.get("relation"), 10))
    count = len(packed)
    weights = array("d", [0.0]) * count
    if not count:
        return WeightedTopology(labels, packed, weights)
    size = kernel(
        (ctypes.c_uint64 * count).from_buffer(packed), count,
        (ctypes.c_uint8 * len(labels)).from_buffer(external), len(labels),
        (ctypes.c_double * count).from_buffer(weights), count,
    )
    if not 0 < size <= count:
        return None
    del packed[size:]
    del weights[size:]
    return WeightedTopology(labels, packed, weights)


def _python_weights(labels, ranks, external, edges):
    """Aggregate integer tenths before computing unique-neighbor hub attenuation."""
    totals = {}
    for edge in edges:
        left, right = ranks.get(edge["source"]), ranks.get(edge["target"])
        if left is None or right is None or left == right:
            continue
        if left > right:
            left, right = right, left
        key = (left << 32) | right
        totals[key] = totals.get(key, 0) + _TENTHS.get(edge.get("relation"), 10)
    degree = [0] * len(labels)
    for key in totals:
        degree[key >> 32] += 1
        degree[key & TARGET_MASK] += 1
    # Weaken shared dependencies such as System, but preserve internal hubs.
    factors = [1.0] * len(labels)
    for rank, count in enumerate(degree):
        if external[rank] and count > 20:
            factors[rank] = math.sqrt(20 / count)
    pairs = array("Q", sorted(totals))
    weights = array("d")
    for key in pairs:
        factor = min(factors[key >> 32], factors[key & TARGET_MASK])
        weights.append(totals[key] / 10 * factor)
    return WeightedTopology(labels, pairs, weights)


def weighted_topology(nodes: list[dict], edges: list[dict]) -> WeightedTopology:
    """
    Preserve sorted node IDs, isolates and the last kind for duplicate IDs.

    Direction and multiplicity are folded only for clustering. Missing endpoints
    and loops are skipped. The caller retains all original facts for summaries.
    """
    kinds = {node["id"]: node.get("kind") for node in nodes}
    labels = sorted(kinds)
    external = bytearray(kinds[label] == "external" for label in labels)
    del kinds
    ranks = {label: index for index, label in enumerate(labels)}
    if len(labels) <= MAX_NODES and len(edges) <= MAX_EDGES:
        kernel = _kernel()
        if kernel is not None:
            result = _native_weights(labels, ranks, external, edges, kernel)
            if result is not None:
                return result
    return _python_weights(labels, ranks, external, edges)


class LocalLayout:
    """Retain degrees for naming and only the edges needed by the spring solver."""

    def __init__(self, topology: WeightedTopology, partitions, spring_limit: int):
        """
        Index each eligible group by member while scanning the sorted pairs once.

        Singleton and large groups use radial positions. Cross-group edges still
        count toward total degree, as they do in the full NetworkX graph.
        """
        self._topology = topology
        self._internal = {}
        for members in partitions:
            if 2 <= len(members) <= spring_limit:
                positions = array("I")
                for member in members:
                    self._internal[member] = positions
        labels = topology.labels
        self.degree = dict.fromkeys(labels, 0)
        for index, key in enumerate(topology.pairs):
            left, right = labels[key >> 32], labels[key & TARGET_MASK]
            self.degree[left] += 1
            self.degree[right] += 1
            positions = self._internal.get(left)
            if positions is not None and positions is self._internal.get(right):
                positions.append(index)

    def subgraph(self, members: list[str]) -> nx.Graph:
        """Materialize at most one small community for positions and layout reuse."""
        graph = nx.Graph()
        positions = self._internal.get(members[0])
        if positions is None:
            return graph
        graph.add_nodes_from(members)
        topology = self._topology
        labels = topology.labels
        for index in positions:
            key = topology.pairs[index]
            graph.add_edge(labels[key >> 32], labels[key & TARGET_MASK], weight=topology.weights[index])
        return graph
