"""Read-only test reports bound to an explicit project or checkout snapshot."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .checkout_maps_api import SessionId
from .debug_feedback import FeedbackError, parse_junit_report
from .debug_feedback.junit import MAX_CASES, MAX_REPORT_BYTES, safe_path
from .debug_feedback.navigation import prepare_page
from .debug_feedback.package import MAX_PACKAGE_CASES
from .debug_feedback.trx import parse_trx_report
from .source_viewer import SourceError, _read_regular_file
from .store import ProjectStore


class DebugFeedbackInput(BaseModel):
    """Choose one input. A continuation must identify the same immutable report bytes."""

    model_config = ConfigDict(extra="forbid")
    snapshotId: str = Field(min_length=1, max_length=128)
    reportId: str = Field(min_length=1, max_length=128)
    junitXml: str | None = Field(default=None, min_length=1, max_length=500000)
    trxXml: str | None = Field(default=None, min_length=1, max_length=500000)
    reportPath: str | None = Field(default=None, min_length=1, max_length=512)
    reportedSnapshotId: str | None = Field(default=None, min_length=1, max_length=128)
    reportedBuildId: str | None = Field(default=None, min_length=1, max_length=128)
    offset: int = Field(default=0, ge=0, le=MAX_CASES, strict=True)
    limit: int = Field(default=MAX_PACKAGE_CASES, ge=1, le=MAX_PACKAGE_CASES, strict=True)
    expectedReportHash: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')
    contextLines: int | None = Field(default=None, ge=0, le=3, strict=True)


def _read_report(store, project_id, body):
    """Read only an explicitly selected local XML/TRX file or supplied XML, never a stack path."""
    if sum(value is not None for value in (body.reportPath, body.junitXml, body.trxXml)) != 1:
        raise FeedbackError("report_input", "Supply exactly one of reportPath, junitXml or trxXml.")
    if body.offset and not body.expectedReportHash:
        raise FeedbackError("missing_report_hash", "Continue with expectedReportHash from reportHash.")
    if body.reportPath is not None:
        relative, status = safe_path(body.reportPath)
        if status != "relative" or not relative.lower().endswith((".xml", ".trx")):
            raise FeedbackError("report_path", "Use a project-relative .xml or .trx file.")
        root = store.source_scope(project_id, body.snapshotId)
        try:
            data = _read_regular_file(root, Path(relative), MAX_REPORT_BYTES)
        except SourceError as exc:
            raise FeedbackError("report_unavailable", "Cannot read this report within the project limits.",
                                exc.status) from None
        trx = relative.lower().endswith(".trx")
    else:
        data = (body.junitXml or body.trxXml).encode("utf-8")
        trx = body.trxXml is not None
    parse = parse_trx_report if trx else parse_junit_report
    report = parse(data, body.reportId, body.reportedSnapshotId, body.reportedBuildId,
                   diagnostic_offset=body.offset)
    if body.expectedReportHash and report.report_hash != body.expectedReportHash:
        raise FeedbackError("report_changed", "Report changed. Restart at offset 0.", 409)
    return report


def _prepare(store, project_id, body, session_id=None):
    """Pin the analysis, avoiding a full graph copy and keeping caller XML outside the store."""
    store.assert_snapshot(project_id, body.snapshotId)
    report = _read_report(store, project_id, body)

    def analyze(root, graph):
        """Use only immutable graph facts and the selected page of reported failures."""
        return prepare_page(report, root, graph, project_id, session_id, body.snapshotId,
                            offset=body.offset, limit=body.limit, context_lines=body.contextLines)

    if type(store) is ProjectStore:
        return store._read_snapshot_analysis(project_id, body.snapshotId, analyze)
    root, graph = store.comparison_snapshot(project_id)
    store.assert_snapshot(project_id, body.snapshotId)
    result = analyze(root, graph)
    store.assert_snapshot(project_id, body.snapshotId)
    return result


def register_debug_feedback_routes(app: FastAPI, store, sessions=None) -> None:
    """Import one bounded report without persistence or test execution."""
    @app.exception_handler(FeedbackError)
    async def feedback_error(request, error):
        """Keep stable failures without reflecting XML or stack traces."""
        return JSONResponse({"error": str(error), "code": error.code}, status_code=error.status)

    @app.post("/api/projects/{project_id}/debug-feedback")
    def prepare_feedback(project_id: str, body: DebugFeedbackInput):
        """Use the host's permanent project, never a caller-provided graph."""
        return _prepare(store, project_id, body)

    if sessions is not None:
        @app.post("/api/checkout-sessions/{session_id}/debug-feedback")
        def checkout_feedback(session_id: SessionId, body: DebugFeedbackInput):
            """Keep all report and source reads inside this exact checkout lease."""
            with sessions.access(session_id) as entry:
                return _prepare(entry.store, entry.project_id, body, session_id)
