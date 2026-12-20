"""Atlas projection contracts independent of the optional Code Tree executable."""

from copy import deepcopy

import pytest

from atlas.code_tree_projection import project_graph
from atlas.interface_source import SourceModel


def symbol(name, line, kind="method", signature=None, *, file="Calculator.cs", column=5):
    """Match Code Tree's positional IDs and one-based declaration locations."""
    return {
        "id": f"{file}:{line}:{column}", "line": line, "column": column,
        "file": file, "name": name, "kind": kind,
        "signature": signature or name, "provider": "native-csharp",
    }


def site(source, target, column, reason="native-candidate", relation="calls"):
    """One edge per source occurrence, including multiple calls to the same target."""
    return {
        "source": source["id"], "target": target["id"], "line": source["line"],
        "column": column, "relation": relation, "name": target["name"],
        "evidence": source["provider"], "reason": reason,
    }


def export(nodes, links=()):
    """Build a minimal directed CTG1 export with its own manifest counts."""
    return {
        "directed": True, "multigraph": True, "nodes": nodes, "links": list(links),
        "metadata": {"format": "CTG1", "nodes": len(nodes), "edges": len(links)},
    }


def test_real_atlas_source_model_and_parallel_edges(source_project):
    """The C# AST must reuse the projected declaration IDs, including owner methods."""
    anchor = symbol("Calculator.cs", 1, "module", column=1)
    owner = symbol("Calculator", 2, "class", "Example.Calculator", column=14)
    normalize = symbol("Normalize", 3, signature="Example.Calculator.Normalize(int)", column=16)
    calculate = symbol("Calculate", 4, signature="Example.Calculator.Calculate(int)", column=16)
    raw = export([normalize, calculate, owner, anchor],
                 [site(calculate, normalize, 40), site(calculate, normalize, 59)])
    original = deepcopy(raw)
    graph = project_graph(raw)
    assert raw == original
    first, second, declaring_type, file = graph["nodes"]
    assert file["kind"] == "file" and file["label"] == "Calculator.cs"
    assert first["qualifiedName"] == "Example.Calculator.Normalize"
    assert first["column"] == 16 and first["line"] == 3
    model = SourceModel(source_project, graph)
    assert [m["id"] for m in model.methods] == [first["id"], second["id"]]
    assert model.types[0]["id"] == declaring_type["id"]
    calls = [e for e in graph["edges"] if e["relation"] == "calls"]
    assert [e["column"] for e in calls] == [40, 59]
    for call in calls:
        assert (call["source"], call["target"]) == (second["id"], first["id"])
        assert call["confidence"] == "INFERRED"
        assert call["evidence"]["runtimeSelectionKnown"] is False
        assert call["source_location"] == "L4"
    assert graph["metadata"]["ownershipEdges"] == 3


def test_identifiers_survive_line_shifts_but_distinguish_overloads_and_repeated_signatures():
    """Only identical declarations need an occurrence number for a unique identity."""
    signatures = ("T.Read(int)", "T.Read(string)", "T.Read(int)")
    results = []
    for start in (3, 101):
        nodes = [symbol("Read", start + i, signature=s) for i, s in enumerate(signatures)]
        results.append([n["id"] for n in project_graph(export(nodes))["nodes"]])
    assert results[0] == results[1]
    assert len(set(results[0])) == 3


def test_native_containment_and_unresolved_are_not_reinterpreted():
    """No guessed call to a same-name symbol and no duplicate synthesized ownership."""
    owner = symbol("Counter", 1, "class")
    run = symbol("Run", 2, signature="Counter.Run()")
    run["unresolved"] = [{"line": 4, "column": 3, "name": "Run", "reason": "ambiguous"}]
    link = site(owner, run, 9, reason="contains", relation="contains")
    graph = project_graph(export([owner, run], [link]))
    assert graph["nodes"][1]["unresolvedCount"] == 1
    assert [edge["relation"] for edge in graph["edges"]] == ["contains"]
    assert graph["metadata"]["implicitNodes"] == 0
    assert graph["metadata"]["edgeCount"] == 1


def test_ambiguous_enclosing_type_does_not_claim_method():
    """Duplicate partial declarations cannot resolve an owner by name alone."""
    types = [symbol("Thing", line, "class", "Example.Thing") for line in (1, 4)]
    method = symbol("Run", 5, signature="Example.Thing.Run()")
    graph = project_graph(export([*types, method]))
    assert graph["edges"] == []


@pytest.mark.parametrize("path", ["../secret.cs", "/absolute.cs", "folder/../a.cs", "folder\\a.cs", "C:/a.cs"])
def test_reject_escaping_and_noncanonical_paths(path):
    """Do not publish a source location outside Atlas's relative path space."""
    with pytest.raises(ValueError):
        project_graph(export([symbol("Run", 1, file=path)]))


def test_reject_silent_truncation_or_duplicate_raw_identity():
    """Reject an inconsistent export rather than redirecting calls to the wrong node."""
    function = symbol("Run", 1)
    missing = symbol("Other", 2)
    truncated = export([function])
    truncated["metadata"]["nodes"] = 2
    for bad in (truncated, export([function, function]), export([function], [site(function, missing, 5)])):
        with pytest.raises(ValueError):
            project_graph(bad)


def test_go_file_definition_allows_later_ast_receiver_binding(tmp_path):
    """A missing receiver declaration in CTG must not duplicate the method on enrichment."""
    from atlas.member_graph import enrich_member_graph

    project = tmp_path / "go"
    project.mkdir()
    (project / "main.go").write_text("package server\ntype Conn struct{}\nfunc (c *Conn) Poll() {}\n")
    anchor = symbol("main.go", 1, "module", file="main.go", column=1)
    method = symbol("Poll", 3, signature="Conn.Poll(0)", file="main.go", column=16)
    anchor["provider"] = method["provider"] = "native-go"
    raw = project_graph(export([anchor, method]))
    file_id, method_id = [n["id"] for n in raw["nodes"]]
    assert [(e["source"], e["target"], e["relation"]) for e in raw["edges"]] == [
        (file_id, method_id, "defines")
    ]
    enriched = enrich_member_graph(raw, project)
    methods = [n for n in enriched["nodes"] if "Poll" in n["label"]]
    assert [m["id"] for m in methods] == [method_id]
    owner = next(n for n in enriched["nodes"] if n["label"] == "Conn")
    assert methods[0]["memberFacts"]["ownerNodeId"] == owner["id"]


def test_dispatch_and_field_sites_keep_evidence_and_direction():
    """Do not count a dynamic alternative or field access as another call."""
    method = symbol("Read", 2)
    variable = symbol("Value", 5, "field")
    implementation = symbol("Read", 9)
    raw = export([method, variable, implementation], [
        site(method, variable, 17, "reads_field", "reads_field"),
        site(method, implementation, 11, "dispatches_to", "dispatches_to"),
    ])
    graph = project_graph(raw)
    access, dispatch = graph["edges"]
    assert access["relation"] == "reads_field"
    assert access["target"] == graph["nodes"][1]["id"]
    assert dispatch["relation"] == "dispatches_to"
    assert dispatch["target"] == graph["nodes"][2]["id"]
    assert dispatch["confidence"] == "INFERRED"
    assert dispatch["evidence"]["runtimeSelectionKnown"] is False


@pytest.mark.parametrize("encoder", [bytes, bytearray])
def test_compact_decode_preserves_projection_and_repeated_reference_identity(encoder):
    """Dropping unresolved rows during load must leave projected facts unchanged."""
    import json
    from atlas.code_tree_projection import load_export

    caller = symbol("Calculate", 7)
    target = symbol("Normalize", 3)
    caller["unresolved"] = [{"line": 9, "column": 4, "name": "External", "reason": "ambiguous"}] * 17
    raw = export([caller, target], [site(caller, target, 20), site(caller, target, 35)])
    decoded = load_export(encoder(json.dumps(raw).encode()))
    assert project_graph(raw) == project_graph(decoded)
    assert decoded["links"][0]["target"] is decoded["nodes"][1]["id"]
    assert project_graph(decoded)["nodes"][0]["unresolvedCount"] == 17


def test_compact_decode_rejects_invalid_shapes():
    """Malformed input cannot bypass validation by going through the compact decoder."""
    from atlas.code_tree_projection import load_export

    with pytest.raises(ValueError):
        load_export(b"null")
    with pytest.raises(ValueError):
        project_graph(load_export(b'{"directed":true,"nodes":[],"links":[]}'))
