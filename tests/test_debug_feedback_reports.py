"""Contract tests for bounded report diagnostics independent of graph resolution."""

from hashlib import sha256
import json

import pytest

from atlas.debug_feedback.frames import extract_frames
from atlas.debug_feedback.junit import FeedbackError, parse_junit_report
from atlas.debug_feedback.locations import resolve_locations
from atlas.debug_feedback.trx import parse_trx_report


def _trx(results: str) -> bytes:
    """
    Wrap results in the namespaced TRX container emitted by .NET test runners.
    """
    return ('<TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010">'
            f'<Results>{results}</Results></TestRun>').encode()


def test_traceback_and_pytest_locations_keep_reported_order_and_first_duplicate():
    """
    Keep the first copy of an identified line across Python and pytest renderings.
    """
    details = '''
Traceback (most recent call last):
  File "/ci/project/tests/test_order.py", line 16, in test_order
    assert total(items) == 9
src/checkout.py:82: in total
    return price(items)
src/checkout.py:82: AssertionError
src/price.py:11: ValueError: missing price
'''
    data = f'<testsuite><testcase name="t"><failure>{details}</failure></testcase></testsuite>'
    case = parse_junit_report(data.encode(), "pytest").cases[0]
    assert extract_frames(case.details) == [
        {"file": "/ci/project/tests/test_order.py", "line": 16, "function": "test_order", "format": "python"},
        {"file": "src/checkout.py", "line": 82, "function": "total", "format": "pytest"},
        {"file": "src/price.py", "line": 11, "format": "pytest"},
    ]


def test_pytest_long_form_intermediate_location_and_terminal_error():
    """
    The default pytest traceback shows an empty suffix on its intermediate frame.
    """
    details = ">   assert normalize(value)\n\ntest_service.py:6: \n_ _ _ _ _\n"
    details += ">   return price.strip()\nE   AttributeError: no strip\n\nservice.py:2: AttributeError"
    assert extract_frames(details) == [
        {"file": "test_service.py", "line": 6, "format": "pytest"},
        {"file": "service.py", "line": 2, "format": "pytest"},
    ]


def test_truncated_pytest_detail_retains_only_a_complete_final_frame():
    """
    A long assertion keeps the failing location without importing a partial path or a log.
    """
    location = "src/service.py:2: AttributeError"
    prefix = "password=secret " + "x" * 3000
    for suffix, expected in [
        ("\n" + location, [{"file": "src/service.py", "line": 2, "format": "pytest"}]),
        ("no-line-break/" + location, []),
        ("\n<system-out>" + location + "</system-out>", []),
    ]:
        xml = f'<testsuite><testcase name="test"><failure>{prefix}{suffix}</failure></testcase></testsuite>'
        case, = parse_junit_report(xml.encode(), "r").cases
        assert case.details_truncated and len(case.details) <= 2048
        assert "secret" not in case.details
        assert extract_frames(case.details) == expected


def test_jvm_and_javascript_frames_keep_columns_and_qualified_functions():
    """
    Recognize Java and Kotlin stack entries plus V8 named and anonymous sites.
    """
    details = """
    at demo.cart.Total.sum(Total.java:17)
    at demo.cart.MainKt.run(Main.kt:32)
    at async Object.run (/ci/job dir/src/cart.ts:28:7)
    at tests/cart.test.js:17:11
    at tests/cart.test.js:17:14
    """
    assert extract_frames(details) == [
        {"file": "Total.java", "line": 17, "function": "demo.cart.Total.sum", "format": "jvm"},
        {"file": "Main.kt", "line": 32, "function": "demo.cart.MainKt.run", "format": "jvm"},
        {"file": "/ci/job dir/src/cart.ts", "line": 28, "column": 7, "function": "Object.run", "format": "javascript"},
        {"file": "tests/cart.test.js", "line": 17, "column": 11, "format": "javascript"},
        {"file": "tests/cart.test.js", "line": 17, "column": 14, "format": "javascript"},
    ]


@pytest.mark.parametrize("text", [
    "E   AssertionError: see tests/test_a.py:123: AssertionError", "log tests/a.py:35: in helper",
    "src/a.py:7: arbitrary log", "expected 'at run (foo.js:1:2)'", 'assert "src/a.py:9"',
    "at Logger.debug(Unknown Source)", "at run (node:process:1:2)", "file.py:12",
    "at run (file:///fixtures/a.mjs:1:2)", "at run (https://untrusted/a.ts:1:2)",
    r"at X.Test() in C:\src\..\private.cs:line 12", "at X.Test() in /ci/../a.cs:line 2",
    'File "//network/fake.py", line 1', 'File "a/\x00x.py", line 7', 'File "a/\tx.py", line 7',
    'File "a/\u202ex.py", line 7', "a/%2e%2e/x.py:9: in run", "a.py:0: in run",
    "at run (a.ts:12:0)", "at run (a.ts:1:2) trailing log", "a.py:1234567890: in run",
    "a" * 513 + ".py:9: in run", "x" * 2048 + "\nat run (a.ts:12:1)",
])
def test_diagnostic_noise_and_unsafe_frame_locations_are_ignored(text):
    """
    Reject text containing unsafe or invalid coordinates and quoted source snippets.
    """
    assert extract_frames(text) == []


@pytest.mark.parametrize("pattern", [
    "at Service.Run() in src/Service.cs:line {}",
    "at demo.cart.Total.sum(Total.java:{})",
    "at run (src/cart.ts:{}:7)",
])
def test_innermost_first_formats_keep_the_first_eight_distinct_frames(pattern):
    """
    The .NET, JVM and JavaScript formats report the exception site first.
    """
    lines = [pattern.format(line) for line in range(1, 18)]
    frames = extract_frames("\r\n".join([lines[0]] * 12 + lines))
    assert [frame["line"] for frame in frames] == list(range(1, 9))


@pytest.mark.parametrize("pattern", ['File "src/f{n}.py", line {n}, in call', 'src/f{n}.py:{n}: in call'])
@pytest.mark.parametrize("long_assert", [False, True])
def test_python_frame_limit_keeps_the_exception_site_for_focus(pattern, long_assert):
    """
    Keep the outer caller and nearest seven distinct frames in reported order.
    A long assertion before the last location must not change the suggested line.
    """
    lines = [pattern.format(n=n) for n in range(1, 11)]
    if long_assert:
        lines.insert(-1, "assert " + "x" * 3000)
        if lines[-1].startswith("File"):
            lines.extend(["    raise ValueError()", "ValueError: bad value"])
    xml = '<testsuite><testcase name="t"><failure>' + "\n".join(lines) + '</failure></testcase></testsuite>'
    case, = parse_junit_report(xml.encode(), "r").cases
    assert case.details_truncated is long_assert
    frames = extract_frames(case.details)
    assert [frame["line"] for frame in frames] == [1, 4, 5, 6, 7, 8, 9, 10]
    nodes = [{"file": f"src/f{n}.py", "line": n, "label": "call"} for n in range(1, 11)]
    route = resolve_locations(nodes, [case], {case.index: frames})[case.index]
    assert route["focus"]["file"] == "src/f10.py"
    assert route["focus"]["line"] == 10


def test_recursion_keeps_repeated_python_exception_site_last():
    """
    Re-entering a frame should not make an earlier caller look like the failure.
    """
    trace = "src/a.py:2: in call\nsrc/b.py:7: in helper\nsrc/a.py:2: ValueError"
    frames = extract_frames(trace)
    assert [frame["line"] for frame in frames] == [7, 2]
    assert frames[-1]["function"] == "call"


def test_node_junit_direct_root_results_and_cjs_stack():
    """
    Node's built-in JUnit reporter writes cases directly under the root testsuites.
    """
    xml = b"""<testsuites>
      <testcase name="missing" classname="test" failure="missing">
        <failure type="testCodeFailure" message="missing">
          at normalize (/ci/src/service.cjs:2:18)
          at TestContext.&lt;anonymous&gt; (/ci/src/service.test.cjs:4:5)
          at Test.run (node:internal/test_runner/test:1081:25)
        </failure>
      </testcase>
      <testcase name="valid" classname="test"/>
    </testsuites>"""
    failed, passed = parse_junit_report(xml, "node").cases
    assert (failed.status, passed.status) == ("failure", "passed")
    assert extract_frames(failed.details) == [
        {"file": "/ci/src/service.cjs", "line": 2, "column": 18, "format": "javascript", "function": "normalize"},
        {"file": "/ci/src/service.test.cjs", "line": 4, "column": 5, "format": "javascript",
         "function": "TestContext.<anonymous>"},
    ]


@pytest.mark.parametrize("wrapper", ["testsuites", "properties", "system-out", "system-err"])
def test_node_junit_root_exception_does_not_allow_nested_containers(wrapper):
    """
    Only the root may contain a direct test outside the classic testsuite hierarchy.
    """
    xml = f'<testsuites><{wrapper}><testcase name="fake"/></{wrapper}></testsuites>'
    with pytest.raises(FeedbackError) as exc:
        parse_junit_report(xml.encode(), "r")
    assert exc.value.code == "unsupported_report"


def test_trx_error_info_ignores_logs_and_retains_masked_diagnostics():
    """
    Keep .NET stack coordinates as reported data and preserve the original byte hash.
    """
    data = _trx(r"""
    <UnitTestResult testName="Сумма" outcome="Failed" testId="123">
      <Output>
        <StdOut>private-output</StdOut>
        <StdErr><ErrorInfo><Message>private-error</Message></ErrorInfo></StdErr>
        <ErrorInfo>
          <Message>password=secret<StdOut>private-nested</StdOut></Message>
          <StackTrace>   at Demo.Total.Sum(Int32 count) in C:\ci job\src\Total.cs:line 42
   at Demo.Tests.Сумма() in /ci/tests/TotalTests.cs:line 19</StackTrace>
        </ErrorInfo>
        <TextMessages><Message>private-log</Message></TextMessages>
      </Output>
    </UnitTestResult>""")
    report = parse_trx_report(data, "r", "s", "b")
    result = report.to_dict()
    assert result["sourceKind"] == "imported-trx-xml"
    assert result["schemaVersion"] == "atlas-trx-report/v1"
    assert result["reportHash"] == sha256(data).hexdigest()
    assert (report.report_id, report.snapshot_id, report.build_id) == ("r", "s", "b")
    assert result["executionVerified"] is False
    case, = report.cases
    assert case.name == "Сумма" and case.file is None and case.line is None
    assert "password=[redacted]" in case.details
    assert "secret" not in case.details and "private-" not in json.dumps(result)
    assert extract_frames(case.details) == [
        {"file": r"C:\ci job\src\Total.cs", "line": 42, "function": "Demo.Total.Sum", "format": "dotnet"},
        {"file": "/ci/tests/TotalTests.cs", "line": 19, "function": "Demo.Tests.Сумма", "format": "dotnet"},
    ]


def test_trx_outcomes_are_explicit_and_ambiguous_names_survive():
    """
    Unsupported, missing or conflicting outcomes never become passing tests.
    """
    outcomes = ["Passed", "Failed", "Error", "Timeout", "Aborted", "NotExecuted", "Skipped",
                "Inconclusive", "PassedButRunAborted", "NewStatus"]
    rows = [f'<UnitTestResult testName="test" outcome="{outcome}"/>' for outcome in outcomes]
    rows.append('<UnitTestResult/>')
    rows.append('<UnitTestResult outcome="Passed"><Output><ErrorInfo/></Output></UnitTestResult>')
    report = parse_trx_report(_trx("".join(rows)), "r")
    assert report.summary() == {"passed": 1, "failure": 1, "error": 3, "skipped": 2, "unknown": 5}
    assert all(case.ambiguous for case in report.cases)
    assert all(case.outcome_note for case in report.cases if case.status == "unknown")
    assert not parse_trx_report(_trx(""), "r").to_dict()["resultsPresent"]


@pytest.mark.parametrize("data,code", [
    (b'<!DOCTYPE TestRun SYSTEM "file:///etc/passwd"><TestRun/>', "unsafe_xml"),
    (b'<!DOCTYPE TestRun [<!ENTITY injected "secret">]><TestRun/>', "unsafe_xml"),
    (b'<?xml version="1.0" encoding="UTF-16"?><TestRun/>', "unsupported_encoding"),
    ("<TestRun/>".encode("utf-16-le"), "unsupported_encoding"),
    (b"<TestRun>\xff</TestRun>", "unsupported_encoding"),
    (b"<TestRun>secret", "invalid_xml"),
    (b"<testsuite/>", "unsupported_report"),
    (_trx('<StdOut><UnitTestResult testName="fake"/></StdOut>'), "unsupported_report"),
    (_trx('<UnitTestResult><InnerResults><UnitTestResult/></InnerResults></UnitTestResult>'), "unsupported_report"),
    (_trx("<nested>" * 32 + "</nested>" * 32), "report_limit"),
    (_trx('<UnitTestResult testName="' + "a" * 513 + '"/>'), "report_limit"),
    (_trx("<UnitTestResult/>" * 513), "report_limit"),
    (_trx("<n/>" * 10_000), "report_limit"),
    (b"x" * (1024 * 1024 + 1), "report_limit"),
], ids=[
    "external-dtd", "entity", "encoding", "utf16", "non-utf8", "malformed", "wrong-root",
    "log", "aggregate", "depth", "identity", "cases", "nodes", "size",
])
def test_invalid_or_oversized_trx_input_fails_without_echoing_content(data, code):
    """
    All report formats share the same hard byte, encoding and declaration checks.
    """
    with pytest.raises(FeedbackError) as exc:
        parse_trx_report(data, "r")
    assert exc.value.code == code
    assert "secret" not in str(exc.value)
    if code == "report_limit":
        assert exc.value.status == 413


def test_long_assertions_leave_space_for_stack_and_redaction_respects_total_limit():
    """
    Account for masking expansion, per-case bounds and exhaustion of report capacity.
    """
    message = "api_key=x " * 400
    stack = "at Service.Run() in src/Service.cs:line 55"
    row = ('<UnitTestResult outcome="Failed"><Output><ErrorInfo>'
           f'<Message>{message}</Message><StackTrace>{stack}</StackTrace>'
           '</ErrorInfo></Output></UnitTestResult>')
    report = parse_trx_report(_trx(row * 22), "r")
    assert all(case.details_truncated and len(case.details) <= 2048 for case in report.cases)
    assert sum(len(case.details) for case in report.cases) <= 32768
    assert report.cases[0].details.endswith(stack)
    assert "api_key=x" not in report.cases[0].details
    assert not report.cases[-1].details


def test_truncated_coordinate_never_matches_a_different_line():
    """
    A byte budget cutting line 123 after its first digit must not create line 1.
    """
    first_digit = "\nat Service.Run() in src/Service.cs:line 1"
    stack = "x" * (2048 - len(first_digit)) + first_digit + "23"
    assert extract_frames(stack) == []
    data = _trx(f'<UnitTestResult outcome="Error"><Output><ErrorInfo><StackTrace>{stack}</StackTrace>'
                '</ErrorInfo></Output></UnitTestResult>')
    case, = parse_trx_report(data, "r").cases
    assert case.details_truncated and not extract_frames(case.details)


@pytest.mark.parametrize("parse", [parse_trx_report, parse_junit_report])
def test_replay_at_failure_offset_recovers_whole_diagnostics_without_recounting(parse):
    """
    A partial remaining quota omits a whole failure and all later diagnostics.
    The next page skips previous failures without consuming space for their text.
    """
    text = "x" * 1980
    if parse is parse_trx_report:
        row = ('<UnitTestResult outcome="Failed" testName="fail"><Output><ErrorInfo>'
               f'<Message>{text}</Message></ErrorInfo></Output></UnitTestResult>')
        passed = '<UnitTestResult testName="pass" outcome="Passed"/>'
        last = '<UnitTestResult outcome="Error"><Output><ErrorInfo><Message>end</Message></ErrorInfo></Output></UnitTestResult>'
        data = _trx((passed + row) * 17 + last)
    else:
        row = f'<testcase name="fail"><failure>{text}</failure></testcase>'
        passed = '<testcase name="pass"/>'
        last = '<testcase><error>end</error></testcase>'
        data = ('<testsuite>' + (passed + row) * 17 + last + '</testsuite>').encode()
    first = parse(data, "page")
    second = parse(data, "page", diagnostic_offset=16)
    assert first.report_hash == second.report_hash
    assert first.summary() == second.summary()
    assert first.cases[-3].status == "passed"
    assert first.cases[-4].details.strip() == text
    assert all(not case.details and case.details_truncated for case in first.cases[-2:])
    assert all(not case.details and case.details_truncated for case in second.cases[1:-2:2])
    assert second.cases[-2].details.strip() == text and not second.cases[-2].details_truncated
    assert second.cases[-1].details.strip() == "end"
    assert all(sum(len(case.details) for case in page.cases) <= 32768 for page in (first, second))


def test_skip_messages_cannot_starve_first_failure_or_shift_offset():
    """
    Skip reasons share a small allowance and never count as failure positions.
    """
    skipped = '<testcase name="s"><skipped>' + "z" * 2000 + '</skipped></testcase>'
    first = '<testcase name="a" status="unsupported"><failure>uncertain</failure></testcase>'
    last = '<testcase name="b"><failure>final</failure></testcase>'
    data = ("<testsuite>" + skipped * 20 + first + last + "</testsuite>").encode()
    assert parse_junit_report(data, "r").cases[-2].details.strip() == "uncertain"
    next_page = parse_junit_report(data, "r", diagnostic_offset=1)
    assert not next_page.cases[-2].details and next_page.cases[-1].details.strip() == "final"


@pytest.mark.parametrize("offset", [True, -1, 513])
def test_invalid_diagnostic_offset_is_rejected(offset):
    """
    A caller must supply an integer offset within the maximum case count.
    """
    with pytest.raises(FeedbackError, match="offset"):
        parse_trx_report(_trx(""), "r", diagnostic_offset=offset)
