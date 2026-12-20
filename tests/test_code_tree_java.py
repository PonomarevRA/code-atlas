"""Conservative Java recovery from exact CTG sites and matching source bytes."""

from hashlib import sha256

import pytest

from atlas.code_tree_adapter import build_graph
from atlas.code_tree_java import enrich_java_overloads
from atlas.code_tree_projection import project_graph
from test_code_tree_pilot import binary
from test_code_tree_projection import export, site, symbol


SOURCE = """class Codec {
    static String decode(byte[] data) { return ""; }
    static String decode(String text) { return text; }
    static byte[] bytes(int n) { return new byte[n]; }
    static String run(int n) {
        return decode(bytes(n));
    }
}
"""


def _fixture(root, source=SOURCE):
    """
    Write one Java source under root and project its positional CTG records.

    The producer call is resolved and the outer call is marked ambiguous.
    """
    data = source.encode()
    (root / "Codec.java").write_bytes(data)
    lines = source.splitlines()
    nodes = []
    for line, name in enumerate(("decode", "decode", "bytes", "run"), start=2):
        column = lines[line - 1].index(name + "(") + 1
        node = symbol(name, line, signature=f"Codec.{name}(1)", file="Codec.java", column=column)
        node["provider"] = "native-java"
        nodes.append(node)
    inner = site(nodes[3], nodes[2], lines[5].index("bytes(") + 1, "lexical-candidate")
    inner["line"] = 6
    outer = (3, 6, lines[5].index("decode(") + 1, "decode")
    nodes[3]["unresolved"] = [{"reason": "ambiguous"}]
    graph = project_graph(export(nodes, [inner]))
    return graph, root, {"Codec.java": sha256(data).hexdigest()}, [outer]


def test_exact_array_overload_preserves_native_evidence_and_prevents_duplicates(tmp_path):
    """
    Check repeated enrichment of one temporary snapshot under tmp_path.
    """
    fixture = _fixture(tmp_path)
    graph = fixture[0]
    enrich_java_overloads(*fixture)
    assert graph["metadata"]["edgeCount"] == 2
    assert graph["metadata"]["codeTree"]["edges"] == 1
    assert graph["metadata"]["javaOverloads"]["recoveredCalls"] == 1
    assert graph["nodes"][3]["unresolvedCount"] == 1
    original, inferred = graph["edges"]
    assert inferred["source"] == graph["nodes"][3]["id"]
    assert inferred["target"] == graph["nodes"][0]["id"]
    assert (inferred["source_location"], inferred["column"]) == ("L6", 16)
    assert inferred["confidence"] == "INFERRED"
    assert inferred["evidence"] == {
        "kind": "java-static-return-type", "argumentType": "byte[]",
        "innerTarget": original["target"], "runtimeSelectionKnown": False,
    }
    enrich_java_overloads(*fixture)
    assert len(graph["edges"]) == 2


@pytest.mark.parametrize("before, after", [
    ("class Codec", "class Codec extends Base"),
    ("class Codec", "class Codec<T>"),
    ("class Codec", "import static other.Codec.*; class Codec"),
    ("static byte[]", "byte[]"),
    ("static String decode(byte[]", "String decode(byte[]"),
    ("String text", "byte[] text"),
    ("String text", "String... text"),
    ("return decode", "return another.decode"),
    ("decode(bytes(n))", "decode(other.bytes(n))"),
    ("decode(bytes(n))", "decode(bytes(m))"),
    ("decode(bytes(n))", "decode(bytes(1))"),
    ("int n) { return new", "long n) { return new"),
    ("static byte[] bytes", "static byte[][] bytes"),
    ("return decode(bytes(n));", "class Local { String run() { return decode(bytes(n)); } } return null;"),
    ("return decode", "/*Ж*/ return decode"),
])
def test_unsupported_or_ambiguous_forms_abstain(tmp_path, before, after):
    """
    Replace before with after in a tmp_path fixture and require no inferred call.
    """
    fixture = _fixture(tmp_path, SOURCE.replace(before, after))
    enrich_java_overloads(*fixture)
    assert len(fixture[0]["edges"]) == 1


def test_hash_and_native_target_must_both_match(tmp_path):
    """
    Neither stale source in tmp_path nor a wrong inner target can justify an edge.
    """
    fixture = _fixture(tmp_path)
    graph = fixture[0]
    file = tmp_path / "Codec.java"
    file.write_text(SOURCE + " ")
    enrich_java_overloads(*fixture)
    assert graph["metadata"]["javaOverloads"]["checkedFiles"] == 0
    file.write_text(SOURCE)
    graph["edges"][0]["target"] = graph["nodes"][0]["id"]
    enrich_java_overloads(*fixture)
    assert graph["metadata"]["javaOverloads"]["checkedFiles"] == 1
    assert len(graph["edges"]) == 1


def test_ambiguous_site_without_resolved_nested_call_does_not_read_source(tmp_path, monkeypatch):
    """
    Use monkeypatch to catch any read of the unrelated file in tmp_path.
    """
    fixture = _fixture(tmp_path)
    fixture[0]["edges"][0]["source_location"] = "L7"
    monkeypatch.setattr("atlas.code_tree_java._read_regular_file", lambda *_: pytest.fail("unexpected read"))
    enrich_java_overloads(*fixture)
    assert "javaOverloads" not in fixture[0]["metadata"]


@pytest.mark.parametrize("index, field, value", [
    (2, "file", "Other.java"),
    (2, "qualifiedName", "Other.bytes"),
    (1, "qualifiedName", "Other.decode"),
    (1, "signature", "Codec.decode(2)"),
])
def test_nonlocal_or_wrong_arity_sites_do_not_consume_the_file_budget(tmp_path, monkeypatch, index, field, value):
    """
    Change a fixture node at index by assigning value to field.

    Fail on any attempt to parse a tmp_path file before verifying local overloads.
    """
    fixture = _fixture(tmp_path)
    fixture[0]["nodes"][index][field] = value
    monkeypatch.setattr("atlas.code_tree_java._read_regular_file", lambda *_: pytest.fail("unexpected read"))
    enrich_java_overloads(*fixture)
    assert "javaOverloads" not in fixture[0]["metadata"]


def test_budget_limit_abstains_and_reports_truncation(tmp_path, monkeypatch):
    """
    Use monkeypatch to exhaust the site budget before processing the tmp_path file.
    """
    fixture = _fixture(tmp_path)
    monkeypatch.setattr("atlas.code_tree_java._MAX_SITES", 0)
    enrich_java_overloads(*fixture)
    stats = fixture[0]["metadata"]["javaOverloads"]
    assert stats["truncated"]
    assert stats["checkedFiles"] == stats["recoveredCalls"] == 0


def test_pilot_recovers_the_exact_overload_after_native_extraction(binary, tmp_path):
    """
    Exercise the configured binary and ABI reader on a private tmp_path project.
    """
    root = tmp_path / "src"
    root.mkdir()
    (root / "Codec.java").write_text(SOURCE)
    graph = build_graph(root, tmp_path / "output")
    nodes = {node["id"]: node for node in graph["nodes"]}
    calls = [edge for edge in graph["edges"] if edge["relation"] == "calls"]
    assert len(calls) == 2
    targets = {nodes[edge["target"]]["line"]: edge["evidence"]["kind"] for edge in calls}
    assert targets == {4: "lexical-candidate", 2: "java-static-return-type"}
    assert graph["metadata"]["javaOverloads"]["recoveredCalls"] == 1
    assert graph["metadata"]["codeTree"]["unresolved"] >= 1
