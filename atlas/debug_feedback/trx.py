"""Import reported .NET TRX outcomes without reading attachments or output streams."""

from .junit import (
    MAX_CASES, MAX_DEPTH, MAX_DETAIL_CHARS, MAX_NODES,
    FeedbackError, JUnitReport, TestCase, _DiagnosticBudget, _parse_report, diagnostic,
)

_OUTCOMES = {
    "Passed": "passed", "Failed": "failure", "Error": "error", "Timeout": "error",
    "Aborted": "error", "NotExecuted": "skipped", "Skipped": "skipped",
}
_RESULT = ("TestRun", "Results", "UnitTestResult")
_ERROR = _RESULT + ("Output", "ErrorInfo")


class _TrxReader:
    """Collect direct TRX test results and only their own error messages and stacks."""

    def __init__(self, diagnostic_offset):
        """
        Start an empty result list with the requested failure offset.
        """
        self.path = []
        self.nodes = 0
        self.cases = []
        self.budget = _DiagnosticBudget(diagnostic_offset)

    def start(self, raw_name, attributes):
        """
        Check the element path and reject embedded results or oversized identities.

        A result nested in a log or in a producer-specific aggregate cannot be
        safely counted as a standalone test in this profile.
        """
        name = raw_name.rsplit("}", 1)[-1]
        self.nodes += 1
        self.path.append(name)
        if len(self.path) > MAX_DEPTH or self.nodes > MAX_NODES or len(attributes) > 32:
            raise FeedbackError("report_limit", "TRX structure exceeds limits", 413)
        if len(self.path) == 1 and name != "TestRun":
            raise FeedbackError("unsupported_report", "Expected TRX TestRun root")
        if name == "UnitTestResult":
            if tuple(self.path) != _RESULT:
                raise FeedbackError("unsupported_report", "Expected a direct TRX test result")
            if len(self.cases) >= MAX_CASES or any(len(s) > 512 for s in attributes.values()):
                raise FeedbackError("report_limit", "TRX test results exceed limits", 413)
            self.name = attributes.get("testName", "")
            self.status = _OUTCOMES.get(attributes.get("outcome"), "unknown")
            self.fields = {"Message": "", "StackTrace": ""}
        elif tuple(self.path) == _ERROR and self.status == "passed":
            self.status = "unknown"

    def characters(self, value):
        """
        Keep only text directly inside ErrorInfo/Message and ErrorInfo/StackTrace.

        Limit the two buffers separately so a long assertion cannot displace
        the stack before we know how many characters it needs.
        """
        if len(self.path) != len(_ERROR) + 1 or tuple(self.path[:-1]) != _ERROR:
            return
        field = self.path[-1]
        if field not in self.fields:
            return
        # A single extra character lets diagnostic() detect a cut coordinate.
        room = MAX_DETAIL_CHARS + 1 - len(self.fields[field])
        if room:
            self.fields[field] += value[:room]

    def end(self, raw_name):
        """
        Finalize each test with masked diagnostics inside both retained text limits.

        The display name and stack are reported metadata. Never derive a source
        path, class or method identity by splitting a display name.
        Record the stack boundary after masking and clipping. An omitted
        diagnostic retains neither field, including on a resumed page.
        """
        if self.path.pop() != "UnitTestResult":
            return
        stack, stack_clipped = diagnostic(self.fields["StackTrace"], MAX_DETAIL_CHARS)
        message_room = MAX_DETAIL_CHARS - len(stack) - 1 if stack else MAX_DETAIL_CHARS
        message, message_clipped = diagnostic(self.fields["Message"], max(0, message_room))
        if stack_clipped:
            stack = stack[:-1] + "…"
        if message_clipped and message:
            message = message[:-1] + "…"
        details = "\n".join(part for part in (message, stack) if part)
        retained = self.budget.retain(self.status, details)
        self.cases.append(TestCase(
            index=len(self.cases), name=self.name, class_name="", file=None,
            path_status="missing", line=None, status=self.status, details=retained,
            details_truncated=message_clipped or stack_clipped or details != retained,
            outcome_note="unsupported-trx-outcome" if self.status == "unknown" else None,
            trx_stack_start=len(retained) - len(stack) if retained else 0,
        ))


def parse_trx_report(data: bytes, report_id: str, snapshot_id: str | None = None,
                     build_id: str | None = None, *, diagnostic_offset: int = 0) -> JUnitReport:
    """
    Import a bounded UTF-8 TRX document into the shared immutable case model.

    The report_id, optional snapshot_id and build_id are caller declarations.
    diagnostic_offset skips earlier failure diagnostics without changing counts.
    Unknown outcomes remain explicit. Invalid identities, unsafe XML and limit
    violations raise FeedbackError without returning any of the input bytes.
    """
    return _parse_report(data, report_id, snapshot_id, build_id, _TrxReader(diagnostic_offset), "trx")
