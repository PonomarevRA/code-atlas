"""Cross-check numeric clustering inputs against the pre-optimization contract."""

from collections import Counter
from copy import deepcopy
import ctypes
import math
import os
from random import Random
import shutil
import sys

import networkx as nx
import pytest

from atlas import grouping, grouping_weights as weights, natural_grouping
from scripts.build_atlas_graph import build
from test_grouping import two_modules


@pytest.fixture(scope="module")
def compiled(tmp_path_factory):
    """Build the real shared graph library independently of local checkout binaries."""
    default = "cl" if sys.platform == "win32" else "c++"
    if not shutil.which(os.environ.get("CXX") or default):
        pytest.skip("C++17 compiler unavailable")
    library = build(tmp_path_factory.mktemp("cluster-kernel"))
    return ctypes.CDLL(str(library))


@pytest.fixture(params=["python", "native"])
def backend(request, monkeypatch):
    """Exercise each path, forbidding hidden fallback when native execution is expected."""
    monkeypatch.delenv("ATLAS_NATIVE_GROUPING", raising=False)
    library = request.getfixturevalue("compiled") if request.param == "native" else None
    monkeypatch.setattr(weights, "load_library", lambda: library)
    if library is not None:
        monkeypatch.setattr(weights, "_python_weights", lambda *_: pytest.fail("unexpected fallback"))


def _reference(nodes, edges):
    """Use string keys and NetworkX degrees as an independent reference implementation."""
    by_id = {node["id"]: node for node in nodes}
    graph = nx.Graph()
    graph.add_nodes_from(sorted(by_id))
    totals = Counter()
    for edge in edges:
        a, b = edge["source"], edge["target"]
        if a == b or a not in by_id or b not in by_id:
            continue
        relation = edge.get("relation")
        cost = 10
        if relation in {"contains", "defines", "method", "case_of"}:
            cost = 20
        elif relation in {"references", "imports"}:
            cost = 6
        totals[tuple(sorted((a, b)))] += cost
    for (a, b), total in sorted(totals.items()):
        graph.add_edge(a, b, weight=total / 10)
    for a, b, data in graph.edges(data=True):
        factor = 1
        for label in (a, b):
            if graph.degree[label] > 20 and by_id[label].get("kind") == "external":
                factor = min(factor, math.sqrt(20 / graph.degree[label]))
        data["weight"] *= factor
    return graph


def test_exact_weights_order_degree_threshold_and_last_kind(backend):
    """Check opposite edges, duplicate facts, two hubs, isolates, bad endpoints and 20 vs 21."""
    rng = Random(535)
    labels = ["я", "α", "🙂", "a"] + [str(i) for i in range(30)]
    nodes = [{"id": label} for label in labels + ["alone"]]
    nodes.extend({"id": label, "kind": "external"} for label in labels[:3])
    edges = []
    for i, count in enumerate((20, 21, 29, 26)):
        for target in labels[4:4 + count]:
            edges.append({"source": labels[i], "target": target, "relation": "imports"})
            edges.append({"source": target, "target": labels[i], "relation": "contains"})
    edges += [{"source": "α", "target": "🙂"}, {"source": "я", "target": "я"},
              {"source": "unknown", "target": "a"}, {"source": "a", "target": "missing"}]
    for _ in range(1000):
        edges.append({"source": rng.choice(labels[4:]), "target": rng.choice(labels[4:]),
                      "relation": rng.choice(["defines", "case_of", "method", "references", None, "other"])})
    expected = _reference(nodes, edges)
    for _ in range(3):
        rng.shuffle(edges)
        before = deepcopy((nodes, edges))
        result = grouping._weighted_graph(nodes, edges)
        assert (nodes, edges) == before
        assert list(result) == list(expected)
        assert list(result.edges(data=True)) == list(expected.edges(data=True))
        for node in expected:
            assert list(result[node]) == list(expected[node])


def test_native_rejects_invalid_buffers_and_encoded_records(compiled, monkeypatch):
    """No out-of-bounds access or writes on invalid counts, aliasing, flags or endpoints."""
    monkeypatch.delenv("ATLAS_NATIVE_GROUPING", raising=False)
    monkeypatch.setattr(weights, "load_library", lambda: compiled)
    kernel = weights._kernel()
    flags = (ctypes.c_uint8 * 2)(0, 1)
    output = (ctypes.c_double * 1)(-1.0)
    valid = (ctypes.c_uint64 * 1)(32 | 6)
    assert kernel(None, 0, None, 0, None, 0) == 0
    assert kernel(valid, 1, flags, 2, output, 0) < 0
    assert kernel(valid, 1, flags, weights.MAX_NODES + 1, output, 1) < 0
    assert kernel(valid, weights.MAX_EDGES + 1, flags, 2, output, weights.MAX_EDGES + 1) < 0
    assert kernel(valid, 1, None, 2, output, 1) < 0
    assert kernel(valid, 1, flags, 2, ctypes.cast(valid, ctypes.POINTER(ctypes.c_double)), 1) < 0
    bad_flags = (ctypes.c_uint8 * 2)(0, 2)
    assert kernel(valid, 1, bad_flags, 2, output, 1) < 0
    for key in [6, 32 | 7, 64 | 6, (1 << 32) | 32 | 6, (1 << 64) - 1]:
        packed = (ctypes.c_uint64 * 1)(key)
        assert kernel(packed, 1, flags, 2, output, 1) < 0
        assert packed[0] == key
    assert output[0] == -1.0
    assert kernel(valid, 1, flags, 2, output, 1) == 1
    assert valid[0] == 1 and output[0] == 0.6


def test_incompatible_disabled_and_failed_kernel_preserve_facts(monkeypatch):
    """Unsupported libraries or a failed reduction never expose partial output."""
    graph = two_modules()
    nodes, edges = graph["nodes"], graph["edges"]
    expected = _reference(nodes, edges)
    monkeypatch.delenv("ATLAS_NATIVE_GROUPING", raising=False)
    monkeypatch.setattr(weights, "load_library", lambda: object())
    assert weights._kernel() is None
    monkeypatch.setenv("ATLAS_NATIVE_GROUPING", "0")
    monkeypatch.setattr(weights, "load_library", lambda: pytest.fail("disabled native lookup"))
    assert weights._kernel() is None

    def failed(pairs, count, *unused):
        """Simulate failure after the kernel has modified some private input words."""
        pairs[0] = 0
        return -3

    monkeypatch.setattr(weights, "_kernel", lambda: failed)
    assert list(grouping._weighted_graph(nodes, edges).edges(data=True)) == list(expected.edges(data=True))


@pytest.mark.parametrize("algorithm", ["louvain", "leiden", "natural", "greedy-modularity"])
def test_networkx_providers_keep_exact_layout_and_statistics(backend, monkeypatch, algorithm):
    """Compare all enriched fields, including visible labels, coordinates and repeated facts."""
    graph = two_modules()
    graph["nodes"].append({"id": "isolated"})
    graph["edges"].extend(graph["edges"][:6])
    result = grouping.enrich_graph(graph, algorithm)
    monkeypatch.setattr(grouping, "_weighted_graph", _reference)
    assert result == grouping.enrich_graph(graph, algorithm)


def test_natural_reuses_only_canonical_networkx_graphs():
    """Sorted nodes alone do not guarantee a deterministic Louvain neighbor order."""
    graph = nx.Graph()
    graph.add_nodes_from(["a", "b", "c"])
    graph.add_edges_from([("a", "c"), ("a", "b")])
    ordered = natural_grouping._ordered_graph(graph)
    assert list(graph["a"]) == ["c", "b"]
    assert list(ordered["a"]) == ["b", "c"]
    assert natural_grouping._ordered_graph(ordered) is ordered
