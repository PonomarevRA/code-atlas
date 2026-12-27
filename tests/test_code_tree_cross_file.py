"""Exercise source-backed cross-file targets through the Atlas C API adapter."""

from collections import Counter
import os
from pathlib import Path

import pytest

from atlas.code_tree_adapter import build_graph
from atlas.enrichment_pipeline import enrich_snapshot


@pytest.fixture
def native_cli(monkeypatch):
    """Use the existing native test build if the caller did not set a CLI."""
    if "ATLAS_CODE_TREE_BIN" not in os.environ:
        default = Path(__file__).resolve().parents[2] / "code-tree/out/native/code-tree"
        if not default.is_file():
            pytest.skip("Set ATLAS_CODE_TREE_BIN for cross-file integration checks")
        monkeypatch.setenv("ATLAS_CODE_TREE_BIN", str(default))


CASES = {
    "typescript": (
        {
            "api.ts": "export abstract class Base { abstract run(x: number): number; }",
            "impl.ts": "import { Base } from './api'; export class Child extends Base { run(x: number) { return x; } }",
            "call.ts": "import { Base } from './api'; export function invoke(p: Base) { return p.run(1); }",
            "unrelated.ts": "export class Unrelated { run(x: number) { return x; } }",
        },
        {("call.ts", "calls", "api.ts"): 1, ("call.ts", "dispatches_to", "impl.ts"): 1,
         ("impl.ts", "inherits", "api.ts"): 1},
    ),
    "java": (
        {
            "control/Base.java": "package control; public abstract class Base { public abstract int run(int x); }",
            "control/Child.java": "package control; public class Child extends Base { public int run(int x) { return x; } }",
            "consumer/Caller.java": "package consumer; import control.Base; class Caller { int invoke(Base p) { return p.run(1); } }",
            "control/Unrelated.java": "package control; class Unrelated { public int run(int x) { return x; } }",
        },
        {("consumer/Caller.java", "calls", "control/Base.java"): 1,
         ("consumer/Caller.java", "dispatches_to", "control/Child.java"): 1,
         ("control/Child.java", "inherits", "control/Base.java"): 1},
    ),
    "cpp": (
        {
            "api.hpp": "struct Base { virtual int run(int)=0; }; struct Child : Base { int run(int x) override; };",
            "impl.cpp": '#include "api.hpp"\nint Child::run(int x) { return x; }\n',
            "call.cpp": '#include "api.hpp"\nint invoke(Base& p) { return p.run(1); }\n',
            "unrelated.cpp": "struct Unrelated { int run(int x) { return x; } };",
        },
        {("call.cpp", "calls", "api.hpp"): 1, ("call.cpp", "dispatches_to", "impl.cpp"): 1,
         ("api.hpp", "inherits", "api.hpp"): 1},
    ),
}


def build_case(tmp_path, files):
    """Write a disposable source tree and extract through the normal pilot entry point."""
    root = tmp_path / "source"
    for path, source in files.items():
        destination = root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(source, encoding="utf-8")
    return root, build_graph(root, tmp_path / "output")


@pytest.mark.parametrize("case", CASES)
def test_cross_file_call_inheritance_and_virtual_candidate(tmp_path, native_cli, case):
    """Retain the static target and possible override while excluding unrelated types."""
    files, expected = CASES[case]
    _, graph = build_case(tmp_path, files)
    nodes = {node["id"]: node for node in graph["nodes"]}
    relations = Counter()
    for edge in graph["edges"]:
        relation = edge["relation"]
        if relation not in {"calls", "inherits", "dispatches_to"}:
            continue
        source, target = (nodes[edge[key]] for key in ("source", "target"))
        relations[source["file"], relation, target["file"]] += 1
        if relation == "inherits":
            assert (source["name"], target["name"]) == ("Child", "Base")
        else:
            assert (source["name"], target["name"]) == ("invoke", "run")
            assert target["qualifiedName"].rsplit(".", 2)[-2] == ("Child" if relation == "dispatches_to" else "Base")
            assert edge["confidence"] == "INFERRED"
            assert edge["evidence"]["runtimeSelectionKnown"] is False
    assert relations == expected


def test_csharp_cross_file_call_and_published_class_hierarchy(tmp_path, native_cli):
    """Publish the base target, distinct override and direct hierarchy without false candidates."""
    root, graph = build_case(tmp_path, {
        "Base.cs": "namespace Control; public abstract class Base { public abstract int Run(int x); }",
        "Child.cs": "namespace Control; public sealed class Child : Base { public override int Run(int x) => x; }",
        "Caller.cs": "using Control; namespace Consumer; class Caller { int Invoke(Base p) { return p.Run(1); } }",
        "Unrelated.cs": "namespace Control; class Unrelated { public int Run(int x) => x; }",
    })
    def relations(snapshot):
        """Resolve the edges through Atlas IDs and verify dispatch confidence."""
        nodes = {node["id"]: node for node in snapshot["nodes"]}
        result = Counter()
        for edge in snapshot["edges"]:
            relation = edge["relation"]
            if relation not in {"calls", "inherits", "dispatches_to"}:
                continue
            if relation == "dispatches_to":
                assert edge["confidence"] == "INFERRED"
                assert edge["evidence"]["runtimeSelectionKnown"] is False
            source, target = (nodes[edge[key]]["qualifiedName"] for key in ("source", "target"))
            result[source, relation, target] += 1
        return result

    expected = Counter({("Consumer.Caller.Invoke", "calls", "Control.Base.Run"): 1,
                        ("Control.Child", "inherits", "Control.Base"): 1})
    if graph["metadata"]["integration"]["index"] in {"CTI012", "CTI013", "CTI014", "CTI019", "CTI020", "CTI021"}:
        expected["Consumer.Caller.Invoke", "dispatches_to", "Control.Child.Run"] = 1
        assert relations(graph) == expected
    assert relations(enrich_snapshot(graph, root)) == expected
