"""C# generic-call inference must depend on source bytes and exact native sites."""

from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys

import pytest

from atlas.code_tree_adapter import build_graph
from atlas.code_tree_csharp import enrich_csharp_generics
from atlas.code_tree_projection import project_graph
from test_code_tree_pilot import binary
from test_code_tree_projection import export, symbol


SOURCE = """class Router {
    static void Run(int n) {
        var local = new Left();
        Apply(n, local, Helper.Create(n));
    }
    private static void Apply<T>(int n, ILeft<T> left, IRight<T> right) {}
}
"""


def _fixture(root, text=SOURCE):
    """Capture an unresolved native site and its same-file generic candidate."""
    data = text.encode()
    (root / "Router.cs").write_bytes(data)
    lines = text.splitlines()
    caller = symbol("Run", 2, signature="Router.Run(int)", file="Router.cs", column=lines[1].index("Run(") + 1)
    target = symbol("Apply", 6, signature="Router.Apply<T>(int,ILeft<T>,IRight<T>)",
                    file="Router.cs", column=lines[5].index("Apply") + 1)
    caller["unresolved"] = [{"reason": "unresolved"}]
    graph = project_graph(export([caller, target]))
    return graph, root, {"Router.cs": sha256(data).hexdigest()}, [(0, 4, lines[3].index("Apply") + 1, 1)]


def test_native_implicit_generic_keeps_original_counts(tmp_path, binary):
    """A concrete class implementing a generic interface defeats the native type filter."""
    root = tmp_path / "src"
    root.mkdir()
    (root / "Router.cs").write_text(SOURCE)
    (root / "Helper.cs").write_text(
        "class Left: ILeft<int> {} interface ILeft<T> {} interface IRight<T> {} class Right: IRight<int> {} "
        "class Helper { public static Right Create(int n){ return new Right(); } }"
    )
    graph = build_graph(root, tmp_path / "out")
    meta = graph["metadata"]
    folder = Path(meta["rawGraphPath"]).parent
    raw = json.loads(subprocess.check_output([binary, "export", folder]))
    caller = next(node for node in raw["nodes"] if node["name"] == "Run")
    assert any(site["name"] == "Apply" and site["reason"] == "unresolved" for site in caller["unresolved"])
    assert meta["codeTree"] == raw["metadata"]
    assert meta["csharpGenerics"]["recoveredCalls"] == 1
    nodes = {node["name"]: node for node in graph["nodes"]}
    assert nodes["Run"]["unresolvedCount"] == len(caller["unresolved"])
    edges = [e for e in graph["edges"] if e["source"] == nodes["Run"]["id"] and e["target"] == nodes["Apply"]["id"]]
    assert len(edges) == 1
    edge = edges[0]
    assert (edge["relation"], edge["source_location"], edge["column"]) == ("calls", "L4", 9)
    assert edge["confidence"] == "INFERRED"
    assert edge["evidence"] == {"kind": "csharp-static-generic", "argumentCount": 3, "runtimeSelectionKnown": False}


@pytest.mark.parametrize("before, after", [
    ("class Router", "class Router : Base"),
    ("class Router", "partial class Router"),
    ("static void Run", "void Run"),
    ("static void Apply", "void Apply"),
    ("Apply<T>", "Apply"),
    ("Apply<T>", "Apply<T,U>"),
    ("Apply(n", "Other.Apply(n"),
    ("Apply(n, local", "Apply(local"),
    ("int n) {", "int n, Action Apply) {"),
    ("var local", "void Apply(int n, Left l, Right r) {} var local"),
    ("var local", "Action @Apply = null; var local"),
    ("var local", "dynamic local"),
    ("class Router {", "class Router { static void Apply(int n, Left l, Right r) {}"),
    ("IRight<T> right", "IRight<T> right = null"),
    ("Apply(n", "/*я*/ Apply(n"),
])
def test_unsupported_or_shadowed_call_is_not_recovered(tmp_path, before, after):
    """Ambiguous forms and unsupported syntax must not introduce a call edge."""
    args = _fixture(tmp_path, SOURCE.replace(before, after))
    enrich_csharp_generics(*args)
    assert not args[0]["edges"]


def test_source_and_native_positions_are_required(tmp_path):
    """An edited source or wrong declaration position cannot support an inferred edge."""
    graph, root, hashes, sites = _fixture(tmp_path)
    enrich_csharp_generics(graph, root, {}, sites)
    assert not graph["edges"]
    graph["nodes"][1]["column"] += 1
    enrich_csharp_generics(graph, root, hashes, sites)
    assert not graph["edges"]
    graph["nodes"][1]["column"] -= 1
    enrich_csharp_generics(graph, root, hashes, sites * 2)
    enrich_csharp_generics(graph, root, hashes, sites)
    assert len(graph["edges"]) == 1


def test_optional_parser_unavailable(tmp_path, monkeypatch):
    """The pilot must retain the unresolved site without its optional C# parser."""
    args = _fixture(tmp_path)
    monkeypatch.setitem(sys.modules, "tree_sitter_c_sharp", None)
    enrich_csharp_generics(*args)
    assert not args[0]["edges"]
    assert args[0]["metadata"]["csharpGenerics"]["parserUnavailable"]
