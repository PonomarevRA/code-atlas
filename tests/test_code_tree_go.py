"""Go declaration recovery must not turn a returned closure into a caller."""

from hashlib import sha256

import pytest

from atlas.code_tree_adapter import build_graph
from atlas.code_tree_go import enrich_go_factories, may_have_go_factories
from atlas.code_tree_projection import project_graph
from atlas.member_graph import enrich_member_graph
from test_code_tree_pilot import binary
from test_code_tree_projection import export, symbol


GO = """package p
func factory(n int) func() int { return func() int { return n } }
func run() { factory(1); factory(2) }
"""


def _fixture(root, source):
    """
    Place source under root and model the missing declaration in native input.
    """
    data = source.encode()
    (root / "p.go").write_bytes(data)
    nodes = [symbol("p.go", 1, "module", file="p.go", column=1),
             symbol("run", 3, "function", file="p.go", column=6)]
    for node in nodes:
        node["provider"] = "native-go"
    return project_graph(export(nodes)), root, {"p.go": sha256(data).hexdigest()}, ["p.go"]


def test_native_pilot_and_member_capture_share_one_factory_id(binary, tmp_path):
    """
    Feed a real source under tmp_path to the configured binary and member parser.
    """
    root = tmp_path / "src"
    root.mkdir()
    (root / "p.go").write_text(GO)
    graph = build_graph(root, tmp_path / "cache")
    factory, = [n for n in graph["nodes"] if n["label"] == "factory()"]
    caller, = [n for n in graph["nodes"] if n["label"] == "run()"]
    assert graph["metadata"]["goFactories"]["addedNodes"] == 1
    assert graph["metadata"]["goFactories"]["recoveredCalls"] == 2
    enriched = enrich_member_graph(graph, root)
    member, = [n for n in enriched["nodes"] if n["label"] == "factory()"]
    assert member["id"] == factory["id"]
    assert member["memberFacts"]["name"] == "factory"
    calls = [e for e in enriched["edges"] if e["relation"] == "calls"]
    assert [e["column"] for e in calls] == [14, 26]
    for edge in calls:
        assert edge["source"] == caller["id"] and edge["target"] == factory["id"]
        assert edge["confidence"] == "INFERRED"
        assert edge["evidence"]["runtimeSelectionKnown"] is False


@pytest.mark.parametrize("caller", [
    "func run(factory func(int)) { factory(1) }",
    "func run() { factory := func(n int) {}; factory(1) }",
    "func run() { obj.factory(1) }",
    "func run() { go func() { factory(1) }() }",
    "func run() { factory() }",
    "func run() { println(\"factory(1)\") }",
])
def test_shadowing_qualified_calls_and_closures_abstain(tmp_path, caller):
    """
    Replace the caller in tmp_path and check no candidate is attributed to run.
    """
    fixture = _fixture(tmp_path, GO.replace(GO.splitlines()[2], caller))
    enrich_go_factories(*fixture)
    assert fixture[0]["metadata"]["goFactories"]["addedNodes"] == 1
    assert not any(edge["relation"] == "calls" for edge in fixture[0]["edges"])


def test_wrapped_declaration_and_shifted_lines_keep_stable_identity(tmp_path):
    """
    Parse an unchanged wrapped signature at two positions under tmp_path.
    """
    source = GO.replace("factory(n int)", "factory(\n n int,\n)")
    assert may_have_go_factories(source.encode())
    ids = []
    for prefix in ("", "// header\n"):
        fixture = _fixture(tmp_path, prefix + source)
        enrich_go_factories(*fixture)
        factory, = [n for n in fixture[0]["nodes"] if n["name"] == "factory"]
        ids.append(factory["id"])
    assert ids[0] == ids[1]


def test_duplicate_sites_and_source_drift(tmp_path):
    """
    Reject stale bytes under tmp_path and preserve a previously occupied native site.
    """
    fixture = _fixture(tmp_path, GO)
    graph = fixture[0]
    (tmp_path / "p.go").write_text(GO + " ")
    enrich_go_factories(*fixture)
    assert len(graph["nodes"]) == 2
    (tmp_path / "p.go").write_text(GO)
    graph["edges"].append({"relation": "calls", "source_file": "p.go", "column": 14, "source_location": "L3"})
    enrich_go_factories(*fixture)
    enrich_go_factories(*fixture)
    assert len(graph["nodes"]) == 3
    assert [e["column"] for e in graph["edges"] if e["relation"] == "calls"] == [14, 26]


def test_budget_exhaustion_never_approves_a_prefix(tmp_path, monkeypatch):
    """
    Use monkeypatch to exhaust the per-caller limit on the two calls in tmp_path.
    """
    fixture = _fixture(tmp_path, GO)
    monkeypatch.setattr("atlas.code_tree_go._MAX_CALLS", 1)
    enrich_go_factories(*fixture)
    stats = fixture[0]["metadata"]["goFactories"]
    assert stats["truncated"] and stats["recoveredCalls"] == 0


def test_header_in_a_comment_does_not_add_a_factory(tmp_path):
    """
    Require AST evidence even when the fast byte filter matches a comment in tmp_path.
    """
    source = GO.replace("package p", "package p\n/*").replace("func run()", "*/\nfunc run()")
    assert may_have_go_factories(source.encode())
    fixture = _fixture(tmp_path, source)
    enrich_go_factories(*fixture)
    assert fixture[0]["metadata"]["goFactories"]["addedNodes"] == 0
