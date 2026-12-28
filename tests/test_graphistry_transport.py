"""Exercise the compact transport across the real Graphistry process boundary."""

from array import array
from copy import deepcopy
from hashlib import sha256
import json
import math
from pathlib import Path
import subprocess
import sys

import networkx as nx
import pytest

from atlas import graphistry_provider as provider
from atlas import graphistry_transport as transport
from atlas import grouping
from atlas.grouping_reuse import GroupingReuse
from atlas.grouping_weights import LocalLayout, WeightedTopology, weighted_topology
from test_grouping import two_modules
from test_structure_grouping import structure_fixture


@pytest.fixture(autouse=True)
def enable_mmap(monkeypatch):
    """Exercise this protocol even when the outer suite opts out by default."""
    monkeypatch.setenv("ATLAS_GROUPING_MMAP", "1")


def _sample():
    """Two distinct ranks and one isolated rank, with no strings stored in the file."""
    return WeightedTopology(["alpha", "β", "🙂"], array("Q", [1]), array("d", [0.6]))


@pytest.mark.parametrize("algorithm", ["graphistry", "graphistry-structure"])
def test_real_worker_preserves_all_enrichment_fields(monkeypatch, algorithm):
    """Cover the real SDK, nested scopes, labels with separators, isolates and layout reuse."""
    source = structure_fixture() if algorithm == "graphistry-structure" else two_modules()
    source["nodes"].extend([{"id": "isolated"}, {"id": "α\n🙂", "kind": "external"}])
    source["edges"].extend(deepcopy(source["edges"][:3]))
    source["edges"].append({"source": "α\n🙂", "target": source["nodes"][0]["id"]})
    before = deepcopy(source)
    monkeypatch.setenv("ATLAS_GROUPING_MMAP", "0")
    monkeypatch.setenv("ATLAS_NATIVE_GROUPING", "0")
    expected = grouping.enrich_graph(source, algorithm, reuse=GroupingReuse())
    monkeypatch.setenv("ATLAS_GROUPING_MMAP", "1")
    monkeypatch.delenv("ATLAS_NATIVE_GROUPING")
    calls = []
    original = provider.subprocess.run

    def observed(command, **kwargs):
        """Confirm the actual transport and ensure it never serializes source names."""
        request = json.loads(kwargs["input"])
        path = Path(request["mmap"]["path"])
        assert request["mmap"]["bytes"] == path.stat().st_size
        assert "isolated" not in kwargs["input"]
        assert "atlas.offline_runner" in command and "atlas.graphistry_worker" in command
        calls.append(path)
        return original(command, **kwargs)

    monkeypatch.setattr(provider.subprocess, "run", observed)
    if algorithm == "graphistry":
        monkeypatch.setattr(WeightedTopology, "networkx", lambda _: pytest.fail("full NetworkX copy"))
    reuse = GroupingReuse()
    assert grouping.enrich_graph(source, algorithm, reuse=reuse) == expected
    assert source == before and len(calls) == 1
    assert not calls[0].parent.exists()
    if algorithm == "graphistry":
        source["nodes"][0]["line"] = 1000
        cached = grouping.enrich_graph(source, algorithm, reuse=reuse)
        assert cached["metadata"]["groupingReused"] and len(calls) == 1
        assert cached["communities"] == expected["communities"]


def test_local_layout_preserves_global_degrees_and_radial_cutoff():
    """Large groups remain radial. Cross-community facts still influence names."""
    nodes = [{"id": str(i)} for i in range(125)]
    edges = [{"source": "0", "target": str(i)} for i in range(1, 124)]
    topology = weighted_topology(nodes, edges)
    groups = [{"0", "1", "2"}, {str(i) for i in range(3, 124)}, {"124"}]
    layout = LocalLayout(topology, groups, spring_limit=120)
    assert layout.degree == dict(topology.networkx().degree)
    assert set(layout.subgraph(["0", "1", "2"]).edges) == {("0", "1"), ("0", "2")}
    assert not layout.subgraph(sorted(groups[1]))
    assert not layout.subgraph(["124"])


@pytest.mark.parametrize("failure", ["timeout", "os", "bad-status", "bad-json", "bad-rank"])
def test_mapped_request_cleanup_and_no_worker_retry(monkeypatch, failure):
    """Each failure releases the private directory after exactly one process attempt."""
    paths = []

    def failed(command, **kwargs):
        """Observe the live file and simulate a failure at the selected boundary."""
        path = Path(json.loads(kwargs["input"])["mmap"]["path"])
        assert path.exists()
        paths.append(path)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, timeout=1)
        if failure == "os":
            raise OSError("worker unavailable")
        if failure == "bad-status":
            return subprocess.CompletedProcess(command, 1, "", "failed")
        stdout = "not-json" if failure == "bad-json" else "[[0,1,-1]]"
        return subprocess.CompletedProcess(command, 0, stdout, "")

    monkeypatch.setattr(provider.subprocess, "run", failed)
    with pytest.raises(provider.GraphistryError):
        provider.partitions_compact(_sample())
    assert len(paths) == 1 and not paths[0].parent.exists()


@pytest.mark.parametrize("value", [None, [], [[0, 1]], [[-1, 0, 1]], [[0, 1, 3]],
                                   [[0, 1, True]], [[0, 1, 2.0]], [[0, 1, "2"]],
                                   [[], [0, 1, 2]], [[0, 0, 1, 2]], [[0, 1], [1, 2]]])
def test_rejects_bad_ranks_and_partial_results(value):
    """Rank coverage is strict, including bool and float values equal to valid integers."""
    with pytest.raises(provider.GraphistryError):
        provider._restore_partition(value, _sample().labels)


@pytest.mark.parametrize("failure", ["size", "shape", "overflow", "truncated", "digest", "format"])
def test_reader_rejects_invalid_descriptor_or_file(failure):
    """Malformed metadata or corrupted files must be rejected before reading columns."""
    with transport.mapped_request([_sample()], batch=False) as request:
        descriptor = request["mmap"]
        path = Path(descriptor["path"])
        if failure == "size":
            descriptor["bytes"] += 1
        elif failure == "shape":
            request["edges"] = True
        elif failure == "overflow":
            request["nodes"] = transport.MAX_NODES + 1
        elif failure == "truncated":
            path.write_bytes(path.read_bytes()[:-1])
        elif failure == "digest":
            path.write_bytes(bytes(descriptor["bytes"]))
        else:
            descriptor["format"] = "other"
        with pytest.raises(ValueError):
            with transport.read_mapping(descriptor, [request]):
                pytest.fail("accepted malformed mapping")
    assert not path.parent.exists()


@pytest.mark.parametrize("pair,weight", [(3, 1), (1 << 32, 1), (1, 0), (1, -1),
                                         (1, math.inf), (1, math.nan)])
def test_checked_bytes_still_require_valid_pairs_and_weights(pair, weight):
    """Validate mapped numerical values even when the file digest is correct."""
    graph = _sample()
    graph.pairs[0] = pair
    graph.weights[0] = weight
    with transport.mapped_request([graph], batch=True) as request:
        descriptor = request["mmap"]
        path = Path(descriptor["path"])
        assert sha256(path.read_bytes()).hexdigest() == descriptor["sha256"]
        with pytest.raises(ValueError):
            with transport.read_mapping(descriptor, request["graphs"]) as data:
                transport.edge_columns(data, 0, 3, 1)
        assert data.closed
    assert not path.parent.exists()


def test_private_file_setup_failure_uses_original_json_once(monkeypatch):
    """Local storage failure does not cause another worker or a different algorithm."""
    attempts = []

    def unavailable(*args, **kwargs):
        """Simulate a read-only temporary directory."""
        raise OSError("cannot write")

    def worker(payload):
        """Verify full labels and unchanged weight on the JSON path."""
        attempts.append(payload)
        return [["alpha", "β"], ["🙂"]]

    monkeypatch.setattr(transport, "_write", unavailable)
    monkeypatch.setattr(provider, "_run_worker", worker)
    assert provider.partitions_compact(_sample()) == [{"alpha", "β"}, {"🙂"}]
    assert attempts == [{"nodes": _sample().labels, "edges": [["alpha", "β", 0.6]]}]


def test_override_keeps_networkx_and_original_attributes():
    """Explicit providers must receive all prior extension attributes and sorted weighted edges."""
    graph = two_modules()
    graph["edges"].append({"source": "identity-0", "target": "billing-0", "relation": "imports"})
    graph["nodes"][0].update(memberFacts={"language": "C#"}, health={"level": "A"})

    def custom(weighted):
        """Validate the provider contract at the extension boundary."""
        assert isinstance(weighted, nx.Graph)
        node = weighted.nodes[graph["nodes"][0]["id"]]
        assert node["language"] == "C#" and node["health.level"] == "A"
        assert weighted["billing-0"]["identity-0"]["weight"] == 1.6
        return [set(weighted)]

    assert len(grouping.enrich_graph(graph, provider_override=custom)["communities"]) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="Creating links requires optional Windows privileges")
def test_redirected_mapping_and_shared_directory_are_rejected():
    """An unchanged digest does not make an unsafe file location acceptable."""
    with transport.mapped_request([_sample()], batch=False) as request:
        descriptor = request["mmap"]
        path = Path(descriptor["path"])
        assert path.stat().st_mode & 0o077 == 0
        path.parent.chmod(0o755)
        with pytest.raises(ValueError, match="private"):
            with transport.read_mapping(descriptor, [request]):
                pytest.fail("accepted shared directory")
        path.parent.chmod(0o700)
        original = path.rename(path.with_suffix(".original"))
        path.symlink_to(original)
        with pytest.raises(ValueError, match="Redirected"):
            with transport.read_mapping(descriptor, [request]):
                pytest.fail("accepted symbolic link")


def test_mapped_deadline_counts_all_scopes():
    """Numeric record counts follow the existing capped timeout formula."""
    shape = {"nodes": 1_900_000, "edges": 3_150_000}
    assert provider._worker_timeout({"mmap": {}, **shape}) == 420
    assert provider._worker_timeout({"mmap": {}, "graphs": [shape] * 4}) == 900
