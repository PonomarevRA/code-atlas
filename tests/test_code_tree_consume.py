"""Ownership transfer in the pilot must preserve the normal enrichment results."""

from copy import deepcopy

import pytest

from atlas.attribute_graph import enrich_attribute_graph
from atlas.delegate_dispatch import enrich_delegate_dispatch
from atlas.member_graph import enrich_member_graph
from atlas.test_discovery import enrich_test_discovery
from test_attribute_graph import project as csharp_project
from test_delegate_dispatch import callback_fixture
from test_java_test_discovery import project as java_project, rules


def _source_graph(root):
    """
    Build a fresh mixed-language snapshot under root with two parallel raw calls.
    """
    graph = callback_fixture(root)
    csharp, _ = csharp_project(root, "[Type] class Sample { [Flag, Flag] void Go() {} }")
    java = java_project(root, {"Check.java": """import org.junit.jupiter.api.Test;
class Check {
    int count;
    @Test void run() { count++; }
}"""})
    for extra in (csharp, java):
        graph["nodes"].extend(extra["nodes"])
        graph["edges"].extend(extra["edges"])
    for column in (7, 23):
        graph["edges"].append({"source": "Strategy.Run", "target": "Formula.Calculate",
                               "relation": "calls", "column": column})
    return graph


def _without_times(graph):
    """
    Ignore only the two wall-clock timestamps on a private copy of graph.
    """
    copy = deepcopy(graph)
    for key in ("delegateDispatch", "attributeGraph"):
        copy["metadata"].get(key, {}).pop("capturedAt", None)
    return copy


@pytest.mark.parametrize("transform", [
    enrich_delegate_dispatch, enrich_member_graph, enrich_attribute_graph, enrich_test_discovery,
])
def test_exclusive_graph_matches_default_and_reuses_rows(tmp_path, transform):
    """
    Compare both modes of transform on identical sources in tmp_path.
    """
    graph = _source_graph(tmp_path)
    original = deepcopy(graph)
    extra = (rules(),) if transform is enrich_test_discovery else ()
    expected = transform(graph, tmp_path, *extra)
    assert graph == original
    nodes, edges = list(graph["nodes"]), list(graph["edges"])
    metadata = graph["metadata"]
    result = transform(graph, tmp_path, *extra, consume=True)
    assert result["metadata"] is metadata
    assert all(result["nodes"][i] is node for i, node in enumerate(nodes))
    assert all(result["edges"][i] is edge for i, edge in enumerate(edges))
    assert _without_times(result) == _without_times(expected)
    if transform is enrich_delegate_dispatch:
        assert metadata["delegateDispatch"]["derivedDispatch"] == 1
    elif transform is enrich_member_graph:
        assert metadata["memberGraph"]["fields"] == 1
    elif transform is enrich_attribute_graph:
        assert metadata["attributeGraph"]["occurrences"] == 3
    else:
        assert metadata["testDiscovery"]["coverage"]["testEntries"] == 1


@pytest.mark.parametrize("disabled", [False, True])
def test_repeated_capture_filters_only_previous_derived_rows(tmp_path, disabled):
    """
    Replay both captures in tmp_path, including removal of Java test facts when disabled.
    """
    graph = enrich_attribute_graph(_source_graph(tmp_path), tmp_path)
    graph = enrich_test_discovery(graph, tmp_path, rules())
    config = {} if disabled else rules()
    expected = enrich_attribute_graph(graph, tmp_path)
    expected = enrich_test_discovery(expected, tmp_path, config)
    result = enrich_attribute_graph(graph, tmp_path, consume=True)
    result = enrich_test_discovery(result, tmp_path, config, consume=True)
    assert _without_times(result) == _without_times(expected)
    assert [e["column"] for e in result["edges"] if e["relation"] == "calls"] == [7, 23]
    assert result["metadata"]["testDiscovery"]["coverage"]["testEntries"] == (0 if disabled else 1)
