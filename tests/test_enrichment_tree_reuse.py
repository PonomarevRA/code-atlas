"""Shared syntax never transfers a binding, source approval, or budget between passes."""

from copy import deepcopy
from hashlib import sha256
from pathlib import Path

import pytest
from tree_sitter import Language, Parser, Range
import tree_sitter_c_sharp
import tree_sitter_java

from atlas import enrichment_chunks, interface_source
from atlas.enrichment_chunks import EnrichmentTrees, parse_tree
from atlas.enrichment_pipeline import enrich_snapshot
from atlas.interface_source import SourceModel
from atlas.java_annotations import parse_java
from atlas.source_viewer import SnapshotSourceChanged, pin_source_reads
from test_dotnet_test_discovery import project as dotnet_project, rules as dotnet_rules
from test_java_test_discovery import project as java_project, rules as java_rules


def _without_clocks(graph):
    """Strip wall clocks from a private comparison copy, retaining every diagnostic."""
    result = deepcopy(graph)
    metadata = result["metadata"]
    for key in ("interfaceDispatch", "delegateDispatch", "attributeGraph"):
        del metadata[key]["capturedAt"]
    del metadata["codeHealth"]["measuredAt"]
    for node in result["nodes"]:
        if "health" in node:
            node["health"].pop("measuredAt", None)
    return result


@pytest.mark.parametrize("consume", [False, True])
@pytest.mark.parametrize("budget, parsed, hits", [(1, 7, 0), (1024 * 1024, 2, 5)])
def test_compatible_syntax_reused_in_real_mixed_pipeline(tmp_path, consume, budget, parsed, hits):
    """Compare all graph facts with and without space for the two source trees."""
    graph = dotnet_project(tmp_path, {"Specs.cs": "using Xunit; class Specs { [Fact] public void X() {} }"},
                           captured=False)
    java = java_project(tmp_path, {"Case.java": "import org.junit.jupiter.api.Test; class Case { @Test void run() {} }"})
    graph["nodes"].extend(java["nodes"])
    graph["edges"].extend(java["edges"])
    graph["metadata"]["provider"] = "Code Tree"
    rules = java_rules()
    rules["testFrameworks"].extend(dotnet_rules("xunit")["testFrameworks"])
    expected = enrich_snapshot(graph, tmp_path, analysis_rules=rules)
    source = deepcopy(graph)
    trees = EnrichmentTrees(budget)
    trees.start(tmp_path)
    actual = enrich_snapshot(source, tmp_path, analysis_rules=rules, consume=consume, trees=trees)
    counters = actual["metadata"]["atlasFeatures"].pop("syntaxReuse")
    assert (counters["parsed"], counters["hits"]) == (parsed, hits)
    assert trees.size <= budget
    assert [entry["label"] for entry in actual["metadata"]["testDiscovery"]["entries"]] == ["run", "X"]
    assert _without_clocks(actual) == _without_clocks(expected)
    if not consume:
        assert source == graph


def test_csharp_rebinds_nodes_and_charges_each_models_own_budget(tmp_path, monkeypatch):
    """New graph IDs, a smaller AST budget and same-length edits cannot reuse earlier facts."""
    path = tmp_path / "A.cs"
    path.write_bytes(b"class A {}")
    graph = {"nodes": [{"file": path.name, "id": "first", "label": "A", "line": 1}], "edges": []}
    trees = EnrichmentTrees()
    trees.start(tmp_path)
    first = SourceModel(tmp_path, graph, focus_indexed_receivers=True, trees=trees)
    assert first.types[0]["id"] == "first"
    graph["nodes"][0]["id"] = "second"
    second = SourceModel(tmp_path, graph, trees=trees)
    assert second.types[0]["id"] == "second" and first.types[0]["id"] == "first"
    assert second.capture_stats() == first.capture_stats()
    with monkeypatch.context() as limits:
        limits.setattr(interface_source, "MAX_AST_NODES", first.ast_nodes - 1)
        limited = SourceModel(tmp_path, graph, trees=trees)
        assert limited.truncated and not limited.types and limited.ast_nodes == 0
    assert (trees.parsed, trees.hits) == (1, 2)
    path.write_bytes(b"class B {}")
    changed = SourceModel(tmp_path, graph, trees=trees)
    assert changed.types[0]["name"] == "B" and changed.types[0]["id"] is None
    assert changed.fingerprint != first.fingerprint and trees.parsed == 2
    with pytest.raises(SnapshotSourceChanged):
        with pin_source_reads(tmp_path, {path.name: sha256(b"class A {}").hexdigest()}):
            SourceModel(tmp_path, graph, trees=trees)


def test_java_reuses_syntax_only_and_rebuilds_mutable_declarations():
    """Per-analyzer bindings and partial-walk diagnostics remain independent."""
    trees = EnrichmentTrees()
    source = b"class A { void example() {} }"
    first = parse_java(source, "A.java", set(), trees=trees)
    first.declarations[0]["nodeId"] = "old"
    first.declarations.clear()
    second = parse_java(source, "A.java", {"other.A"}, trees=trees)
    assert [item["name"] for item in second.declarations] == ["A", "example"]
    assert all(item["nodeId"] is None for item in second.declarations)
    limited = parse_java(source, "A.java", set(), max_ast_nodes=1, trees=trees)
    assert limited.truncated and limited.inspected_nodes == 1 and not limited.declarations
    assert (trees.parsed, trees.hits) == (1, 2)


def test_private_tree_handles_and_actual_parser_settings():
    """An edit or a grammar label collision cannot lend another pass the wrong tree."""
    trees = EnrichmentTrees()
    java = Parser(Language(tree_sitter_java.language()))
    csharp = Parser(Language(tree_sitter_c_sharp.language()))
    source = b"class A {} class B {}"
    first = parse_tree(trees, "file", "shared", source, java)
    first.edit(0, 0, 1, (0, 0), (0, 0), (0, 1))
    other = parse_tree(trees, "file", "shared", source, java)
    assert other.root_node.text == source and not other.root_node.has_changes
    assert parse_tree(trees, "file", "shared", source, csharp).language == csharp.language
    csharp.included_ranges = [Range((0, 0), (0, 10), 0, 10)]
    partial = parse_tree(trees, "file", "shared", source, csharp)
    assert partial.root_node.end_byte == 10
    assert (trees.parsed, trees.hits) == (3, 1)


def test_reused_source_still_checks_the_active_snapshot(tmp_path, monkeypatch):
    """A stable file identity alone cannot authorize bytes for a new pinned snapshot."""
    trees = EnrichmentTrees()
    trees.start(tmp_path)
    parser = Parser(Language(tree_sitter_c_sharp.language()))
    identity = (1, 2, 3, 10, 5, 6)
    monkeypatch.setattr(enrichment_chunks, "source_identity", lambda root, relative: identity)
    parse_tree(trees, "A.cs", "csharp", b"class A {}", parser, identity=identity)
    with pytest.raises(SnapshotSourceChanged):
        with pin_source_reads(tmp_path, {"A.cs": "0" * 64}):
            trees.source(tmp_path.resolve(), Path("A.cs"), "A.cs", "csharp")
    assert trees.source_hits == 0
