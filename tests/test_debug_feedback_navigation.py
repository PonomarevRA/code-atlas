"""Regression checks for a failure-to-source route in a real pinned ProjectStore."""

from hashlib import sha256
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import pytest

from atlas.debug_feedback_api import register_debug_feedback_routes
from atlas.mcp_response_budget import json_bytes
from atlas.store import StoreError, write_json
from test_grouping_cache import legacy_store


URL = "/api/projects/legacy-fixture/debug-feedback"
BASE = {"snapshotId": "first", "reportId": "ci"}
PROGRAM = "def normalize(value):\n    return value.strip()\n"
TEST = "def test_price():\n    assert normalize(None)\n"
ASSERTION = "at Expected.Run() in Expected.cs:line 2"
STACK = r"at Real.Run() in C:\ci\Real.cs:line 8"


def junit(count=2, detail=""):
    """Generate pytest-like parameterizations alongside a reported pass."""
    cases = ['<testcase name="ok"/>']
    for index in range(count):
        cases.append(f'<testcase classname="test_price" name="test_price[{index}]">'
                     f'<failure message="boom">{detail}\n/ci/test_price.py:2: \n'
                     '/ci/service.py:2: AttributeError</failure></testcase>')
    return "<testsuite>" + "".join(cases) + "</testsuite>"


def trx(message, stack):
    """
    Build one TRX failure with separate assertion and optional stack text.
    """
    trace = f"<StackTrace>{stack}</StackTrace>" if stack is not None else ""
    return ('<TestRun><Results><UnitTestResult testName="run" outcome="Failed"><Output><ErrorInfo>'
            f'<Message>{message}</Message>{trace}</ErrorInfo></Output></UnitTestResult></Results></TestRun>')


@pytest.fixture
def navigation(tmp_path):
    """
    Issue real pinned reads for Python and .NET with independently captured file hashes.
    """
    state, _, path, graph = legacy_store(tmp_path)
    graph["nodes"] = []
    hashes = {}
    sources = [("test_price.py", TEST, "test_price"), ("service.py", PROGRAM, "normalize"),
               ("Expected.cs", "class Expected {\n}\n", "expected"),
               ("RealTests.cs", "class RealTests {\n    void Run() {}\n}\n", "real_test"),
               ("Real.cs", "class Real {\n" + "\n" * 6 + "    void Run() {}\n}\n", "real")]
    for file, text, function in sources:
        (tmp_path / file).write_bytes(text.encode())
        hashes[file] = sha256(text.encode()).hexdigest()
        graph["nodes"].append({"id": function, "label": function + "()", "kind": "function",
                               "line": 1, "file": file})
    graph["metadata"].update(sourceFileHashes=hashes, snapshotId="first", buildId="ci-1")
    write_json(path, graph)
    app = FastAPI()
    register_debug_feedback_routes(app, state)

    @app.exception_handler(StoreError)
    async def store_error(request, error):
        """Use the standard Atlas store status for stale revisions."""
        return JSONResponse({"error": str(error)}, status_code=error.status)

    try:
        with TestClient(app) as client:
            yield client
    finally:
        state.close()


def test_pytest_focus_and_repeats_are_exploratory_until_run_is_bound(navigation, tmp_path):
    """Keep method declaration, test assertion and application line distinct."""
    (tmp_path / "results.xml").write_text(junit())
    body = {**BASE, "reportPath": "results.xml", "contextLines": 0}
    result = navigation.post(URL, json=body).json()
    assert result["summary"]["passed"] == 1 and result["summary"]["failure"] == 2
    assert result["navigationBasis"] == "unverified-report" and not result["executionVerified"]
    assert result["repeatedLocations"] == [{"file": "service.py", "line": 2, "caseIndexes": [1, 2]}]
    item = result["items"][0]
    assert item["sourceRefs"] == []
    route = item["navigation"]
    assert route["testLocation"]["nodeId"] == "test_price"
    assert route["testSource"]["line"] == 2
    assert route["focus"]["file"] == "service.py" and route["focus"]["line"] == 2
    assert route["source"]["lines"][0]["text"].strip() == "return value.strip()"
    assert route["nextCall"]["arguments"]["expectedSourceHash"] == sha256(PROGRAM.encode()).hexdigest()
    (tmp_path / "service.py").write_text("raise RuntimeError('changed')\n")
    changed = navigation.post(URL, json=body).json()["items"][0]["navigation"]
    assert changed["source"] == {"status": "changed"} and "nextCall" not in changed
    for conflict in ({"reportedSnapshotId": "old"}, {"reportedBuildId": "ci-2"}):
        stale = navigation.post(URL, json={**body, **conflict}).json()
        assert stale["navigationBasis"] == "withheld-stale" and not stale["repeatedLocations"]
        assert all("navigation" not in record for record in stale["items"])


def test_resume_after_byte_or_diagnostic_budget_without_losing_late_stacks(navigation):
    """Use the original report digest, preserving indexes when output is clipped mid-page."""
    body = {**BASE, "junitXml": junit(27, "ж" * 2300), "contextLines": 1}
    result = navigation.post(URL, json=body).json()
    digest = result["reportHash"]
    indexes = []
    for _ in range(27):
        assert json_bytes(result) <= 64000
        assert result["pagination"]["total"] == 27
        for item in result["items"]:
            indexes.append(item["index"])
            assert item["navigation"]["focus"]["file"] == "service.py"
        offset = result["pagination"]["nextOffset"]
        if offset is None:
            break
        result = navigation.post(URL, json={**body, "offset": offset, "expectedReportHash": digest}).json()
    assert indexes == list(range(1, 28))
    assert navigation.post(URL, json={**body, "offset": 1}).status_code == 400
    changed = {**body, "junitXml": junit(27), "offset": 1, "expectedReportHash": digest}
    assert navigation.post(URL, json=changed).status_code == 409


def test_trx_uses_the_same_navigation_and_omits_logs(navigation, tmp_path):
    """A scoped .trx file and inline XML should produce identical evidence."""
    text = ('<TestRun><Results><UnitTestResult testName="Checkout" outcome="Failed">'
            '<Output><StdOut>private output</StdOut><ErrorInfo><Message>bad price</Message>'
            '<StackTrace>at App.Price.Run() in C:\\ci\\Price.cs:line 99</StackTrace>'
            '</ErrorInfo></Output></UnitTestResult></Results></TestRun>')
    (tmp_path / "report.trx").write_text(text)
    result = navigation.post(URL, json={**BASE, "reportPath": "report.trx"})
    assert result.status_code == 200 and "private output" not in result.text
    assert result.json() == navigation.post(URL, json={**BASE, "trxXml": text}).json()
    assert result.json()["sourceKind"] == "imported-trx-xml"
    assert result.json()["items"][0]["navigation"]["stack"][0]["status"] == "unmatched"


def test_trx_stack_test_frame_outranks_application_message(navigation):
    """
    Resolve field priority before preferring application code over a test frame.
    """
    stack = "at RealTests.Run() in RealTests.cs:line 2"
    result = navigation.post(URL, json={**BASE, "trxXml": trx(ASSERTION, stack)}).json()
    route = result["items"][0]["navigation"]
    assert route["focusReason"] == "test_frame" and route["focus"]["origin"] == "StackTrace"
    assert route["nextCall"]["arguments"]["file"] == "RealTests.cs"


@pytest.mark.parametrize("stack", [None, "not a frame", "at X.Run() in ../Real.cs:line 8",
                                   "at X.Run() in /foreign/Unavailable.cs:line 8"])
def test_trx_message_is_only_a_hint_without_a_matched_stack(navigation, stack):
    """
    Missing, malformed, unsafe and foreign stacks must never promote an assertion to a frame.
    """
    body = {**BASE, "trxXml": trx(ASSERTION, stack), "reportedSnapshotId": "first", "contextLines": 0}
    result = navigation.post(URL, json=body).json()
    item, = result["items"]
    route = item["navigation"]
    assert route["focusReason"] == "message_heuristic_no_matching_stack"
    focus = route["focus"]
    assert (focus["origin"], focus["status"], focus["file"], focus["line"]) == (
        "Message", "heuristic", "Expected.cs", 2)
    assert all(row["origin"] == "StackTrace" and "file" not in row for row in route["stack"])
    assert not item["sourceRefs"] and not result["executionVerified"]


def test_trx_unknown_source_never_navigates_to_foreign_file(navigation):
    """
    Retain origin and match failure without exposing an external path as a source position.
    """
    stack = "at X.Run() in /foreign/Outside.cs:line 8"
    body = {**BASE, "trxXml": trx("failure", stack), "contextLines": 0}
    route = navigation.post(URL, json=body).json()["items"][0]["navigation"]
    assert route["stack"] == [{"format": "dotnet", "origin": "StackTrace", "status": "unmatched"}]
    assert route["focus"] is None and route["focusReason"] == "no_matching_stack"
    assert "nextCall" not in route and "source" not in route


def test_trx_masking_and_stale_bytes_cannot_redirect_a_stack_to_the_assertion(navigation, tmp_path):
    """
    Preserve the field boundary after redaction and suppress navigation to changed bytes.
    """
    body = {**BASE, "trxXml": trx(ASSERTION + "\n" + "api_key=x " * 400, STACK), "contextLines": 0}
    item = navigation.post(URL, json=body).json()["items"][0]
    assert item["detailsTruncated"] and "api_key=x" not in item["details"]
    route = item["navigation"]
    args = route["nextCall"]["arguments"]
    assert (args["file"], args["line"]) == ("Real.cs", 8)
    (tmp_path / "Real.cs").write_text("changed")
    route = navigation.post(URL, json=body).json()["items"][0]["navigation"]
    assert route["focus"]["origin"] == "StackTrace"
    assert route["source"] == {"status": "changed"} and "nextCall" not in route
    stale = navigation.post(URL, json={**body, "reportedSnapshotId": "old"}).json()
    assert stale["navigationBasis"] == "withheld-stale" and "navigation" not in stale["items"][0]


def test_local_reports_and_excerpts_do_not_follow_external_paths(navigation, tmp_path):
    """A report selector cannot escape the project or open a link even to valid XML."""
    (tmp_path / "out.xml").write_text(junit())
    (tmp_path / "link.xml").symlink_to(tmp_path / "out.xml")
    for path in ("../outside.xml", str(tmp_path / "out.xml"), "link.xml", "service.py"):
        response = navigation.post(URL, json={**BASE, "reportPath": path})
        assert response.status_code in (400, 403, 404), response.text
    for choice in ({}, {"reportPath": "out.xml", "junitXml": junit()}, {"trxXml": "x", "junitXml": junit()}):
        assert navigation.post(URL, json={**BASE, **choice}).status_code == 400
    body = {**BASE, "junitXml": junit()}
    route = navigation.post(URL, json=body).json()["items"][0]["navigation"]
    assert "source" not in route and "testSource" not in route
    (tmp_path / "service.py").rename(tmp_path / "actual.py")
    (tmp_path / "service.py").symlink_to(tmp_path / "actual.py")
    route = navigation.post(URL, json={**body, "contextLines": 1}).json()["items"][0]["navigation"]
    assert route["source"] == {"status": "unavailable"} and "nextCall" not in route
