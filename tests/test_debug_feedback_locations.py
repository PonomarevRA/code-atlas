"""Navigation candidates must have independent path, declaration and hash evidence."""

from copy import deepcopy
from dataclasses import replace
import json

import pytest

from atlas.debug_feedback import FeedbackError, parse_junit_report
from atlas.debug_feedback import locations
from atlas.debug_feedback.frames import extract_frames
from atlas.debug_feedback.locations import resolve_locations

DIGEST = "a" * 64
OTHER = "b" * 64
CASE = parse_junit_report(
    b'<testsuite><testcase classname="tests.test_price" name="test_price[42]"><failure/></testcase></testsuite>',
    "prices",
).cases[0]


def method(file="src/price.py", **fields):
    """
    Create a graph row with inclusive method bounds and an independently captured digest.
    """
    return {"kind": "method", "file": file, "id": "price", "label": ".price()",
            "line": 5, "endLine": 10, "sourceHash": DIGEST, **fields}


def route(nodes, trace="", case=CASE, **options):
    """
    Resolve one isolated failure using the same stack parser as the MCP request.
    """
    frames = {case.index: extract_frames(trace)}
    return resolve_locations(nodes, [case], frames, **options)[case.index]


def test_pytest_parameterized_module_and_innermost_application_frame():
    """
    Two reports may share a test declaration. Preserve the original stack and indices.
    """
    graph = [
        method("tests/test_price.py", label="test_price()", id="test", line=2),
        method("src/service.py", label="call()", id="outer"),
        method(),
    ]
    before = deepcopy(graph)
    cases = [replace(CASE, index=12), replace(CASE, index=20, name="test_price[None]")]
    frames = extract_frames('tests/test_price.py:8: in test_price\n'
                            'src/service.py:9: in call\n/private/ci/job/src/price.py:7: ValueError')
    results = resolve_locations(iter(graph), cases, {case.index: frames for case in cases})
    assert list(results) == [12, 20]
    for result in results.values():
        assert result["testLocation"]["nodeId"] == "test"
        assert [item["nodeId"] for item in result["stack"]] == ["test", "outer", "price"]
        assert result["focus"] == result["stack"][-1]
        assert result["focusReason"] == "non_test_frame"
        assert result["focus"]["line"] == 7
        assert result["focus"]["declarationLine"] == 5
        assert "/private" not in json.dumps(result)
    assert graph == before


@pytest.mark.parametrize("trace", [
    r"at Core.Price.Calculate() in C:\build\app\SRC\Price.cs:line 8",
    "at Core.Price.Calculate(Price.java:8)",
    "at Calculate (/agent/src/Price.js:8:9)",
])
def test_exception_first_formats_and_windows_suffix(trace):
    """
    Prefer the first project frame, preserving JavaScript columns and Windows case rules.
    """
    ext = extract_frames(trace)[0]["file"].rsplit(".", 1)[1]
    file = "src/Price." + ext
    graph = [method(file, label=".Calculate()", callableFacts={"declaringType": "Core.Price"}),
             method("src/Caller." + ext, label="call()", id="caller")]
    result = route(graph, trace + "\n" + trace.replace("Price", "Caller").replace("Calculate", "call"))
    assert len(result["stack"]) == 2
    assert result["focus"] == result["stack"][0]
    assert result["focus"]["file"] == file and result["focus"]["nodeId"] == "price"
    if ext == "js":
        assert result["focus"]["column"] == 9


def test_suffix_components_and_ambiguous_basenames_include_root():
    """
    Never pick a root file by accident when the only reported evidence is a basename.
    """
    graph = [method("price.py", id="root"), method(), method("old/src/price.py", id="old")]
    result = route(graph, 'price.py:5: ValueError\nsrc/price.py:7: ValueError\n'
                          '/job/old/src/price.py:8: ValueError\nmissing.py:5: ValueError')
    bare, exact, full, missing = result["stack"]
    assert bare["status"] == "ambiguous" and "file" not in bare
    assert exact["nodeId"] == "price" and full["nodeId"] == "old"
    assert missing["status"] == "unmatched" and "file" not in missing
    assert route(graph, "/ci/price.py:6: ValueError")["stack"][0]["status"] == "ambiguous"
    assert route([method()], "/job/notsrc/price.py:6: ValueError")["focus"] is None
    assert route([method("pkg/src/price.py")], "src/price.py:6: ValueError")["focus"]["file"] == "pkg/src/price.py"


@pytest.mark.parametrize("path", [
    "../src/price.py", "C:src/price.py", "//host/src/price.py", "file:///src/price.py",
    "/private/../src/price.py", "/private/\0/src/price.py", "/private/%2e%2e/src/price.py",
])
def test_unsafe_report_path_never_enters_output(path):
    """
    The resolver also guards unsafe raw coordinates from a nonstandard frame producer.
    """
    frame = {"file": path, "line": 5, "format": "python"}
    result = resolve_locations([method()], [CASE], {0: [frame]})[0]
    assert result["stack"][0]["status"] == "unsafe"
    assert "file" not in result["stack"][0] and result["focus"] is None
    assert result["focusReason"] == "none"


@pytest.mark.parametrize("line, expected", [(4, False), (5, True), (10, True), (11, False)])
def test_only_explicit_inclusive_method_range_owns_line(line, expected):
    """
    Reject a named but out-of-bounds method and ignore the containing class.
    """
    graph = [method(kind="class", line=1, endLine=40, id="container"), method()]
    result = route(graph, f'File "src/price.py", line {line}, in price')
    assert result["focus"]["line"] == line
    assert ("nodeId" in result["focus"]) is expected


def test_distinct_declaring_type_disambiguates_same_name_without_nearest_guess():
    """
    Only a matching qualified function can disambiguate two unbounded siblings.
    """
    graph = [method("src/Price.cs", label=".Quote()", endLine=None, callableFacts={"declaringType": "Foo.A"}),
             method("src/Price.cs", label=".Quote()", line=12, endLine=None,
                    callableFacts={"declaringType": "Foo.B"}, id="nearer")]
    for owner, expected in (("Foo.A.", "price"), ("Foo.B.", "nearer"), ("", None), ("Wrong.A.", None)):
        focus = route(graph, f"at {owner}Quote() in /ci/src/Price.cs:line 13")["focus"]
        assert focus.get("nodeId") == expected
    assert "nodeId" not in route([method(endLine=None)], "src/price.py:8: ValueError")["focus"]


@pytest.mark.parametrize(("file", "trace", "prefix"), [
    ("src/F.java", "at X.a(F.java:{line})", "X."),
    ("src/f.py", 'File "src/f.py", line {line}, in a', ""),
])
@pytest.mark.parametrize("end", [18, None])
def test_named_frame_without_end_cannot_cross_a_sibling(file, trace, prefix, end):
    """
    A matching function name stops being sufficient at the next declaration.
    """
    graph = [method(file, label=prefix + "b()", line=8, endLine=end, id="b"),
             method(file, label=prefix + "a()", line=5, endLine=None, id="a")]
    assert route(graph, trace.format(line=7))["focus"]["nodeId"] == "a"
    for line in (8, 16, 19):
        focus = route(graph, trace.format(line=line))["focus"]
        assert focus["file"] == file and focus["line"] == line
        assert "nodeId" not in focus and "declarationLine" not in focus


def test_unbounded_overload_is_not_selected_by_proximity():
    """
    A later namesake does not resolve an ambiguous overload to the nearest declaration.
    """
    graph = [method("src/F.java", label="X.a()", line=line, endLine=None, id=str(line)) for line in (5, 8)]
    assert "nodeId" not in route(graph, "at X.a(F.java:16)")["focus"]


def test_captured_review_range_and_collapsed_declarations():
    """
    Capture decorator-inclusive ranges but never bind a collapsed raw identity.
    """
    review = {"file": "src/price.py", "line": 4, "endLine": 13, "sourceKind": "snapshot-captured-source",
              "sourceHash": DIGEST}
    node = method(reviewDeclaration=review, endLine=None, sourceHash=None)
    focus = route([node], "src/price.py:12: ValueError")["focus"]
    assert focus["nodeId"] == "price" and focus["declarationLine"] == 5
    review["ambiguousIdentities"] = ["first", "second"]
    assert "nodeId" not in route([node], "src/price.py:12: ValueError")["focus"]


def test_snapshot_metadata_file_nodes_nested_facts_and_conflicts():
    """
    Bare nodes inherit a full file hash only if all captured evidence agrees.
    """
    node = method(sourceHash=None)
    file = {"kind": "file", "file": "src/price.py", "id": "file", "line": 1, "sourceByteHash": DIGEST}
    facts = {"sourceKind": "snapshot-captured-ast", "sourceHash": DIGEST}
    trace = "src/price.py:9: ValueError"
    for graph, hashes in (([file, node], {}), ([node], {"src/price.py": DIGEST.upper()}),
                          ([dict(node, callableFacts=facts)], {})):
        focus = route(graph, trace, file_hashes=hashes)["focus"]
        assert focus["nodeId"] == "price" and focus["sourceHash"] == DIGEST
    for graph, hashes in (([node], {}), ([node], {"src/price.py": "bad"}),
                          ([file, node], {"src/price.py": OTHER}),
                          ([dict(node, sourceFacts=facts, sourceHash=OTHER)], {}),
                          ([dict(node, sourceFacts=facts, health=dict(facts, sourceHash=OTHER))], {})):
        focus = route(graph, trace, file_hashes=hashes)["focus"]
        assert focus["status"] == "matched" and "nodeId" not in focus and "sourceHash" not in focus


def test_dotted_python_owner_rejects_unrelated_classes_and_duplicate_reports():
    """
    A pytest class-qualified test requires the captured module and class to agree.
    """
    case = replace(CASE, class_name="tests.test_price.TestPrice")
    node = method("tests/test_price.py", label=".test_price()", callableFacts={"declaringType": "TestPrice"})
    result = route([node], case=case)
    assert result["focusReason"] == "test_declaration" and result["testLocation"]["nodeId"] == "price"
    assert route([node], case=replace(case, ambiguous=True))["testLocation"] is None
    assert route([node], case=replace(case, path_status="invalid"))["testLocation"] is None
    assert route([node], case=replace(case, class_name="other.test_price.TestPrice"))["testLocation"] is None
    assert route([node, dict(node, id="duplicate")], case=case)["testLocation"] is None
    assert route([node], case=replace(case, class_name="", name="TestPrice.test_price"))["testLocation"] is None


def test_assertion_frame_precedes_test_declaration():
    """
    Keep the assertion line as the fallback when there is no application frame.
    """
    node = method("tests/test_price.py", label=".test_price()")
    result = route([node], "tests/test_price.py:8: ValueError")
    assert result["focusReason"] == "test_frame" and result["focus"]["line"] == 8
    assert result["testLocation"]["line"] == 5


def test_file_test_uses_declaration_not_unverified_report_line():
    """
    A zero-based producer line must not select a different method at that coordinate.
    """
    case = replace(CASE, file="tests/test_price.py", path_status="relative", line=4)
    graph = [method(case.file, label="test_other()", id="other", line=4),
             method(case.file, label="test_price()", line=None, source_location="L5")]
    test = route(graph, case=case)["testLocation"]
    assert test["nodeId"] == "price" and test["line"] == 5
    assert route(graph, case=replace(case, name="Other.test_price"))["testLocation"] is None
    graph[1]["reviewDeclaration"] = {"ambiguousIdentities": ["price", "other"]}
    assert route(graph, case=case)["testLocation"] is None


def test_untrusted_graph_coordinates_cannot_export_absolute_paths_or_invalid_line_ids():
    """
    A safe path match never permits an absolute graph ID or a boolean declaration line.
    """
    graph = [method("/ci/src/price.py"), method(id="/ci/private/price.py")]
    result = route(graph, 'File "/ci/src/price.py", line 8, in price')
    assert "nodeId" not in result["focus"] and "/ci/" not in json.dumps(result)
    assert "nodeId" not in route([method(line=True)], "src/price.py:5: ValueError")["focus"]


def test_large_graph_avoids_unrelated_nested_hashes_and_incomplete_uniqueness(monkeypatch):
    """
    An unrelated large prefix is allowed. An oversized candidate set must fail closed.
    """
    def unrelated():
        """Yield rows without any requested source name."""
        for _ in range(100_001):
            yield {"kind": "file", "file": "other.py"}
        yield method()

    assert route(unrelated(), "src/price.py:9: ValueError")["focus"]["nodeId"] == "price"
    monkeypatch.setattr(locations, "MAX_SOURCE_FACTS", 1)
    with pytest.raises(FeedbackError, match="candidates"):
        route([method(), method("other/price.py")], "price.py:9: ValueError")
    monkeypatch.setattr(locations, "MAX_GRAPH_ROWS", 1)
    with pytest.raises(FeedbackError, match="graph"):
        route(iter([method(), method("other/price.py")]), "price.py:9: ValueError")
