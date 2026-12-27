"""Exercise the disabled package through Atlas, and the explicit proof check through Lean."""

from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from atlas.grouping import enrich_graph
from atlas.mod_grouping import catalog, provider_id, resolve
from atlas.mod_store import ModError, ModStore

PACKAGE = Path(__file__).resolve().parents[1] / "mods" / "lean-analogues"
PAIR = """namespace AtlasFixture
theorem leftSupport (n : Nat) : n ≤ n := Nat.le_refl _
theorem rightSupport (n : Nat) : n = n := rfl
theorem first (n : Nat) : n ≤ n ∧ n = n := ⟨leftSupport n, rightSupport n⟩
theorem second (k : Nat) : k ≤ k ∧ k = k := And.intro (leftSupport k) (rightSupport k)
theorem swapped (k : Nat) : k = k ∧ k ≤ k := ⟨rightSupport k, leftSupport k⟩
theorem swapProof (k : Nat) : (k ≤ k ∧ k = k) ↔ (k = k ∧ k ≤ k) := and_comm
theorem mismatch : True := trivial
end AtlasFixture
"""


def package_store(tmp_path):
    """Copy the actual package to an isolated catalog, with no other enabled packages."""
    state = tmp_path / "state"
    shutil.copytree(PACKAGE, state / "mods" / PACKAGE.name)
    store = ModStore(state, tmp_path / "empty")
    item, = store.catalog()["mods"]
    assert item["status"] == "disabled" and not catalog(store)
    assert item["manifest"]["wiki"]["pages"][0]["path"] == "wiki/Usage.md"
    store.enable(item["id"], item["fingerprint"], True)
    return store, provider_id(item, item["manifest"]["grouping"][0])


def test_partition_lifecycle(tmp_path):
    """A shared namespace, a repeated edge or one shared helper alone must not group nodes."""
    store, key = package_store(tmp_path)
    kinds = {"a": "lean-theorem", "b": "lean-theorem", "c": "lean-theorem",
             "d": "lean-theorem", "x": "lean-definition", "y": "lean-axiom",
             "ns": "lean-namespace", "other": "method", "z": "file"}
    nodes = [{"id": name, "kind": kind, "label": "same", "file": "Lib.lean"}
             for name, kind in kinds.items()]
    edges = [{"source": a, "target": b, "relation": "uses"} for a, b in
             [("a", "x"), ("a", "y"), ("y", "b"), ("b", "x"), ("c", "x"),
              ("c", "x"), ("d", "x"), ("other", "x"), ("other", "y")]]
    edges += [{"source": "ns", "target": key, "relation": "contains"} for key in "abcd"]
    graph = {"nodes": nodes, "edges": edges}
    saved = deepcopy(graph)
    worker = resolve(store, key)
    result = enrich_graph(graph, key, provider_override=worker)
    assert graph == saved and result["edges"] == edges
    membership = {n["id"]: n["community"] for n in result["nodes"]}
    assert set(membership) == set(kinds)
    assert membership["a"] == membership["b"]
    assert len(set(membership.values())) == len(kinds) - 1
    store.enable(PACKAGE.name, None, False)
    with pytest.raises(ModError):
        resolve(store, key)
    store.enable(PACKAGE.name, store.catalog()["mods"][0]["fingerprint"], True)
    assert resolve(store, key)
    (store.directory / PACKAGE.name / "grouping.py").write_text("raise AssertionError()")
    assert not catalog(store)
    with pytest.raises(ModError):
        resolve(store, key)


def test_native_proof_grouping(tmp_path, monkeypatch):
    """Use native Lean declarations and edges, including distinct statements in the same group."""
    from atlas import code_tree_adapter as adapter

    binary = Path(os.getenv("ATLAS_CODE_TREE_BIN", PACKAGE.parents[2] / "code-tree/out/native/code-tree"))
    if not binary.is_file():
        pytest.skip("Set ATLAS_CODE_TREE_BIN to run native projection tests")
    monkeypatch.setenv("ATLAS_CODE_TREE_BIN", str(binary))
    source = tmp_path / "src"
    source.mkdir()
    (source / "Pair.lean").write_text(PAIR)
    graph = adapter.build_graph(source, tmp_path / "snapshot")
    store, key = package_store(tmp_path)
    result = enrich_graph(graph, key, provider_override=resolve(store, key))
    groups = {node["label"]: node["community"] for node in result["nodes"]}
    assert groups["first"] == groups["second"] == groups["swapped"]
    assert groups["mismatch"] != groups["first"]
    assert result["edges"] == graph["edges"]


def test_check_compiled_statements(tmp_path):
    """Prove both positive modes, and reject an unrelated proof, sorry and a custom axiom."""
    lean = os.environ.get("ATLAS_TEST_LEAN") or shutil.which("lean")
    if not lean:
        pytest.skip("Set ATLAS_TEST_LEAN to exercise the independent Lean verifier")
    source = tmp_path / "Pair.lean"
    source.write_text(PAIR + """
theorem unfinished (n : Nat) : n ≤ n ∧ n = n := by sorry
axiom fake : ∀ n : Nat, n ≤ n ∧ n = n
theorem depends : ∀ n : Nat, n ≤ n ∧ n = n := fake
def P : Prop := True
def Q : Prop := True
def R : Prop := False
""")
    env = dict(os.environ, LEAN_PATH=str(tmp_path))
    subprocess.run([lean, "-o", "Pair.olean", "Pair.lean"], env=env, cwd=tmp_path,
                   timeout=60, check=True)

    def compare(*names, code=0):
        """Read a result only when the explicit tool invocation returned the expected status."""
        run = subprocess.run([lean, "--run", str(PACKAGE / "Equivalence.lean"), "Pair", *names],
                             env=env, cwd=tmp_path, timeout=60, capture_output=True, text=True)
        assert run.returncode == code, (run.stdout, run.stderr)
        if code == 1:
            assert "unsupported axiom" in run.stderr
            return
        report = json.loads(run.stdout)
        assert [report["left"], report["right"]] == list(names[:2])
        return report["status"]

    first, second, swapped, witness = ("AtlasFixture." + name for name in
                                       ("first", "second", "swapped", "swapProof"))
    search = subprocess.run([lean, "--run", str(PACKAGE / "Equivalence.lean"), "Pair", first],
                            env=env, cwd=tmp_path, timeout=60, capture_output=True,
                            text=True, check=True)
    report = json.loads(search.stdout)
    assert report["definitionallyEqual"] == [second]
    assert not report["truncated"] and report["rejected"] == 2
    assert compare(first, second) == "definitionally-equal"
    assert compare(first, swapped, code=2) == "unknown"
    assert compare(first, swapped, witness) == "proved-iff"
    assert compare(swapped, first, witness) == "proved-iff"
    assert compare(first, second, witness, code=2) == "unknown"
    assert compare("P", "Q") == "definitionally-equal"
    assert compare("P", "R", code=2) == "unknown"
    compare(first, "unfinished", code=1)
    compare(first, "depends", code=1)
