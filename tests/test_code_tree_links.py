"""Regression tests for native stream parity and C# generic ownership."""

import pytest

from atlas.code_tree_projection import project_graph, project_rows
from scripts.benchmark_code_tree_links import Choice, compare, evaluate
from test_code_tree_projection import export, site, symbol


def test_generic_ownership_preserves_overloads_and_does_not_parse_attributes_as_arguments():
    """
    Bind ordinary and attributed type parameters to the same unique declaring class.
    """
    owner = symbol("Context", 2, "class", "App.Context")
    methods = [
        symbol("Find", 4, signature="App.Context.Find<T>(int)"),
        symbol("Find", 7, signature="App.Context.Find<[Attr(Type.Flags)]T>(int)"),
        symbol("Find", 9, signature="App.Context.Find(IEnumerable<object>)"),
    ]
    graph = project_graph(export([owner, *methods]))
    parent, *children = graph["nodes"]
    assert [n["signature"] for n in children] == [m["signature"] for m in methods]
    assert len({n["id"] for n in children}) == 3
    assert {n["qualifiedName"] for n in children} == {"App.Context.Find"}
    assert [e["target"] for e in graph["edges"]] == [n["id"] for n in children]
    for edge in graph["edges"]:
        assert edge["source"] == parent["id"]
        assert edge["relation"] == "method"
        assert edge["confidence"] == "INFERRED"
        assert edge["evidence"]["kind"] == "code-tree-signature"


def test_generic_method_ownership_requires_matching_name_and_unambiguous_type():
    """
    A nested owner, a partial type or a mismatched method cannot justify a new edge.
    """
    owner = symbol("Context", 2, "class", "App.Context")
    method = symbol("Find", 4, signature="App.Context.Find<T>(int)")
    duplicate = symbol("Context", 7, "class", "App.Context")
    assert not project_graph(export([owner, duplicate, method]))["edges"]
    for signature in ("App.Context.Other<T>(int)", "App.Context.Inner.Find<T>(int)"):
        other = symbol("Find", 4, signature=signature)
        assert not project_graph(export([owner, other]))["edges"]


def test_one_pass_projection_keeps_native_order_and_parallel_occurrences():
    """
    The ordinal used for unresolved counts must still identify the original caller.
    """
    owner = symbol("Context", 2, "class", "App.Context")
    caller = symbol("Read", 12, signature="App.Context.Read()")
    target = symbol("Find", 4, signature="App.Context.Find<T>(int)")
    raw = export([caller, target, owner], [site(caller, target, 9), site(caller, target, 21)])
    graph = project_rows(iter(raw["nodes"]), iter(raw["links"]), raw["metadata"])
    assert graph == project_graph(raw)
    assert [n["codeTreeId"] for n in graph["nodes"]] == [n["id"] for n in raw["nodes"]]
    assert [e["column"] for e in graph["edges"] if e["relation"] == "calls"] == [9, 21]
    assert graph["metadata"]["ownershipEdges"] == 2


@pytest.mark.parametrize("field, count", [("nodes", 0), ("nodes", 2), ("edges", 0), ("edges", 2),
                                          ("nodes", True), ("edges", 1.0)])
def test_one_pass_projection_rejects_bad_manifest_counts(field, count):
    """
    Reject a mismatched or non-integer count in the given manifest field.
    """
    caller = symbol("Read", 4)
    raw = export([caller], [site(caller, caller, 9)])
    raw["metadata"][field] = count
    with pytest.raises(ValueError, match="Inconsistent Code Tree"):
        project_rows(iter(raw["nodes"]), iter(raw["links"]), raw["metadata"])


def test_choice_counts_wrong_target_and_missing_overload_separately():
    """
    Preserve the distinction between a collapsed overload and a resolved call.
    """
    caller = symbol("Save", 4, signature="App.Context.Save()")
    target = symbol("Save", 7, signature="App.Context.Save(bool)")
    choice = Choice(("Calculator.cs", 4, "Save"), 4, ("Calculator.cs", 7, "Save"), 4)
    collapsed = project_graph(export([caller], [site(caller, caller, 9)]))
    result = evaluate(collapsed, [choice])["results"][0]
    assert result["callerPresent"] and result["excludedPresent"]
    assert result["excludedCall"] and not result["expectedCall"]
    assert not result["targetPresent"]
    both = project_graph(export([caller, target], [site(caller, target, 9), site(caller, caller, 12)]))
    result = evaluate(both, [choice])["results"][0]
    assert result["targetPresent"] and result["expectedCall"] and result["excludedCall"]


def test_choices_reject_source_drift(tmp_path):
    """
    Simulate a changed research file in tmp_path before launching either provider.
    """
    (tmp_path / "Demo.cs").write_text("public class Demo {}")
    with pytest.raises(ValueError, match="Review call controls"):
        compare(tmp_path, (".", ["Demo.cs"], "stale", []))
