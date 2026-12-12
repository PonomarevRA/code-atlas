"""Roslyn IDs must survive the existing C# dispatch and entrypoint passes."""
from atlas.entrypoints import build_entrypoints
from atlas.interface_dispatch import enrich_interface_dispatch
from atlas.interface_source import SourceModel


def test_overloads_keep_ids_and_dispatch_on_one_line(tmp_path):
    """Columns count UTF-16 units after BOM removal, even after non-BMP characters."""
    code = ("/* 🍎 */ interface I { void Run(int x); void Run(string x); } "
            "class C : I { public C() {} int x, y; public void Run(int x) {} public void Run(string x) {} }")
    (tmp_path / "Types.cs").write_bytes(code.encode("utf-8-sig"))
    graph = {"nodes": [], "edges": [], "metadata": {}}

    def add(key, kind, token, owner=None):
        """Locate the fixture token in its owner without using the production AST matcher."""
        start = code.index(token, code.index("class C") if owner == "C" else 0)
        name = token.split("(")[0].split()[0].rstrip(",;")
        label = f".{name}()" if "(" in token else name
        column = len(code[:start].encode("utf-16-le")) // 2 + 1
        graph["nodes"].append({"id": key, "file": "Types.cs", "line": 1, "label": label,
                               "kind": kind, "metadata": {"roslyn": {"column": column}}})
        if owner:
            relation = "method" if kind in {"method", "constructor"} else "contains"
            graph["edges"].append({"source": owner, "target": key, "relation": relation})

    add("I", "interface", "I {")
    add("C", "class", "C :")
    add("ctor", "constructor", "C()", "C")
    add("x", "field", "x,", "C")
    add("y", "field", "y;", "C")
    for owner in ("I", "C"):
        for parameter in ("int", "string"):
            add(owner + parameter, "method", f"Run({parameter} x)", owner)

    result = enrich_interface_dispatch(graph, tmp_path)
    dispatch = {(e["source"], e["target"]) for e in result["edges"] if e["relation"] == "dispatches_to"}
    assert dispatch == {("Iint", "Cint"), ("Istring", "Cstring")}
    members = {n["id"]: n["memberFacts"]["kind"] for n in result["nodes"] if "memberFacts" in n}
    assert members == {"x": "field", "y": "field", "ctor": "constructor", "Iint": "method",
                       "Istring": "method", "Cint": "method", "Cstring": "method"}

    # A missing declaration must not bind to its sibling just because one candidate remains.
    graph["nodes"] = [node for node in graph["nodes"] if node["id"] != "Cstring"]
    model = SourceModel(tmp_path, graph)
    assert [m["id"] for m in model.methods if m["owner"]["id"] == "C"] == ["ctor", "Cint", None]


def test_roslyn_entries_require_correct_kind_and_controller(tmp_path):
    """Only controller actions and consumer types should participate in name matching."""
    (tmp_path / "App.csproj").write_text('<Project Sdk="Microsoft.NET.Sdk.Web"/>')
    (tmp_path / "App.cs").write_text('''namespace Demo;
[Route("api")] class ItemsController {
    [HttpGet] public void Get() {}
}
class OtherController {
    public void Get() {}
    public void Register() {
        void Get() {}
        services.AddPortfolioBatchConsumer<Message,OrdersHandler>(consumerSettings.Orders, options);
        cfg.ReceiveEndpoint("orders", e => { e.ConfigureConsumer<OrdersHandler>(context); });
    }
    int OrdersHandler;
}
class OrdersHandler {}
''')
    nodes = [{"id": "manifest", "file": "App.csproj", "label": "App", "line": 1}]
    for key, kind, qualified, line in (
        ("action", "method", "Demo.ItemsController.Get", 3),
        ("other", "method", "Demo.OtherController.Get", 6),
        ("local", "local_function", "Demo.OtherController.Register.Get", 8),
        ("field", "field", "Demo.OtherController.OrdersHandler", 12),
        ("handler", "class", "Demo.OrdersHandler", 14),
    ):
        label = ".Get()" if qualified.endswith(".Get") else "OrdersHandler"
        nodes.append({"id": key, "file": "App.cs", "line": line, "label": label, "kind": kind,
                      "metadata": {"roslyn": {"qualifiedName": qualified}}})

    graph = {"nodes": nodes, "edges": [], "metadata": {}}
    entries = build_entrypoints(tmp_path, graph, "snapshot")["entries"]
    assert {e["kind"]: e["handlerNodeIds"] for e in entries} == {
        "http": ["action"], "kafka": ["handler"], "rabbit": ["handler"]}

    graph["nodes"] = [n for n in nodes if n["id"] not in {"action", "handler"}]
    unresolved = build_entrypoints(tmp_path, graph, "another")["entries"]
    assert len(unresolved) == 3 and all(not e["handlerNodeIds"] for e in unresolved)
