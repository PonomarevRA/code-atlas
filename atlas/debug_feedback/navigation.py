"""Bounded navigation hints. A frame is a starting point, never proof of a root cause."""

import hashlib
from io import BytesIO, TextIOWrapper
from itertools import islice
from pathlib import Path

from ..source_provenance import _hash
from ..source_viewer import SourceError, _read_regular_file
from .frames import extract_frames
from .junit import diagnostic, safe_path
from .locations import resolve_locations
from .package import build_feedback_package
from .page_budget import fit_page


class _Excerpts:
    """Read at most eight unique snapshot-selected source files per page, once each."""

    def __init__(self, root, radius):
        self.root = root
        self.radius = radius
        self.files = {}

    def preview(self, location):
        """Return numbered, credential-filtered lines only when current bytes match the capture."""
        name, status = safe_path(location.get("file") or "")
        digest = _hash(location.get("sourceHash"))
        line = location.get("line")
        if not digest or status != "relative" or not self.root:
            return {"status": "unverified"}
        if type(line) is not int or line < 1:
            return {"status": "invalid-line"}
        if name not in self.files:
            if len(self.files) >= 8:
                return {"status": "file-budget"}
            try:
                data = _read_regular_file(self.root, Path(name))
                self.files[name] = hashlib.sha256(data).hexdigest(), data
            except SourceError:
                self.files[name] = None
        item = self.files[name]
        if item is None:
            return {"status": "unavailable"}
        if item[0] != digest:
            return {"status": "changed"}
        if b'\0' in item[1]:
            return {"status": "non-text"}
        start = max(1, line - self.radius)
        try:
            # A small file can contain a million short lines. Materialize only the selected window.
            with TextIOWrapper(BytesIO(item[1]), encoding="utf-8-sig") as stream:
                lines = list(islice(stream, start - 1, line + self.radius))
        except UnicodeError:
            return {"status": "non-text"}
        if line - start >= len(lines):
            return {"status": "invalid-line"}
        rows = []
        for number, row in enumerate(lines, start):
            text, clipped = diagnostic(row.rstrip("\n"), 240)
            rows.append({"line": number, "text": text, "truncated": clipped})
        return {"status": "match", "file": name, "line": line, "lines": rows}


def _next_call(result, focus):
    """Preserve the original scope and byte fence when following a reported position."""
    digest = _hash(focus.get("sourceHash"))
    if not digest or not focus.get("line") or not focus.get("file"):
        return None
    args = {"file": focus["file"], "line": focus["line"], "snapshotId": result["snapshotId"],
            "view": "compact", "expectedSourceHash": digest}
    if result.get("checkoutSessionId"):
        args["sessionId"] = result["checkoutSessionId"]
        return {"tool": "get_checkout_position_dependencies", "arguments": args}
    args["projectId"] = result["projectId"]
    return {"tool": "get_position_dependencies", "arguments": args}


def _guide(result, route, excerpts):
    """Enrich one static suggestion, keeping its reported stack and test distinct."""
    focus = route.get("focus")
    if excerpts:
        # For long tests the assertion in the stack is more useful than the method header.
        test = next((row for row in route["stack"] if row.get("isTest")), route.get("testLocation"))
        if test and test != focus:
            route["testSource"] = excerpts.preview(test)
    if not focus:
        return
    if excerpts:
        route["source"] = excerpts.preview(focus)
        if route["source"]["status"] in {"changed", "invalid-line", "unavailable", "non-text"}:
            return
    call = _next_call(result, focus)
    if call:
        route["nextCall"] = call


def _strict_facts(cases, routes, snapshot_id):
    """Only a unique, hashed test declaration may supply a stricter case-specific reference."""
    facts = []
    for case in cases:
        test = routes[case.index]["testLocation"]
        if test and test.get("nodeId") and test.get("sourceHash"):
            # The resolver already checked the owner. Retain the exact report identity
            # separately, so two parameter sets cannot lend each other a match.
            facts.append({"caseIndex": case.index, "name": test["name"], "className": case.class_name,
                          "id": test["nodeId"], "file": test["file"], "line": test["declarationLine"],
                          "snapshotId": snapshot_id, "sourceHash": test["sourceHash"]})
    return facts


def _trx_frames(text, origin):
    """
    Parse one masked TRX field in isolation and label its bounded candidates.

    The origin is the XML field name, never a value taken from the diagnostic.
    """
    frames = extract_frames(text)
    for frame in frames:
        frame["origin"] = origin
    return frames


def _resolve_page(graph, cases):
    """
    Resolve each failure in cases against the pinned graph, keyed by case index.

    For TRX, only StackTrace consumes the stack budget. Resolve Message hints
    separately when no stack location matched, so even a common filename in
    an assertion cannot expand the graph scan for a usable stack. JUnit keeps
    its original diagnostic order. Either scan raises FeedbackError when its
    graph or candidate count exceeds the configured limit.
    """
    nodes = graph.get("nodes", ())
    hashes = (graph.get("metadata") or {}).get("sourceFileHashes")
    frames = {}
    for case in cases:
        if case.trx_stack_start is None:
            frames[case.index] = extract_frames(case.details)
        else:
            stack = case.details[case.trx_stack_start:]
            frames[case.index] = _trx_frames(stack, "StackTrace")
    routes = resolve_locations(nodes, cases, frames, file_hashes=hashes)
    hints = {}
    missing = []
    for case in cases:
        if case.trx_stack_start is None or routes[case.index]["focus"]:
            continue
        message = case.details[:case.trx_stack_start]
        routes[case.index]["focusReason"] = "no_matching_stack"
        candidates = _trx_frames(message, "Message")
        if candidates:
            missing.append(case)
            hints[case.index] = candidates
    if not missing:
        return routes
    suggestions = resolve_locations(nodes, missing, hints, file_hashes=hashes)
    for index, suggestion in suggestions.items():
        focus = suggestion["focus"]
        if focus:
            routes[index]["focus"] = dict(focus, status="heuristic")
            routes[index]["focusReason"] = "message_heuristic_no_matching_stack"
    return routes


def prepare_page(report, root, graph, project_id, session_id, snapshot_id, *, offset, limit, context_lines):
    """
    Use the same visible failure page for strict references and exploratory navigation.

    The imported report is compared with the graph pinned by project_id and
    snapshot_id, with session_id only for checkout maps. The zero-based offset
    and limit count failures. Read excerpts under root only when context_lines
    supplies a radius, including zero for the selected line alone.

    Return a byte-bounded package. Invalid report metadata or exceeded scan
    and response budgets raise FeedbackError.
    """
    metadata = graph.get("metadata") or {}
    build = metadata.get("buildId")
    if not isinstance(build, str) or not build:
        build = None
    stale = report.snapshot_id not in (None, snapshot_id) or bool(
        report.build_id and build and report.build_id != build)
    failures = [case for case in report.cases if case.status in {"failure", "error", "unknown"}]
    cases = failures[offset:offset + limit]
    # Continue at the first omitted diagnostic, even for stale runs without navigation.
    for index, case in enumerate(cases):
        if index and case.details_truncated and not case.details:
            cases = cases[:index]
            break
    routes, facts = {}, []
    if cases and not stale:
        routes = _resolve_page(graph, cases)
        if report.snapshot_id == snapshot_id:
            facts = _strict_facts(cases, routes, snapshot_id)
    result = build_feedback_package(report, snapshot_id, facts, build, offset=offset, limit=len(cases))
    result.update(projectId=project_id, analysisStatus=metadata.get("analysisStatus") or "unknown")
    if session_id is not None:
        result.update(checkoutSessionId=session_id, temporary=True)
    if stale:
        result["navigationBasis"] = "withheld-stale"
    else:
        result["navigationBasis"] = "declared-snapshot" if report.snapshot_id else "unverified-report"
        excerpts = _Excerpts(root, context_lines) if context_lines is not None else None
        for item in result["items"]:
            route = routes[item["index"]]
            _guide(result, route, excerpts)
            item["navigation"] = route
    result["interpretation"] = ("Reported frames and static candidates. Verify the indicated lines and callers. "
                                "Neither a common cause nor runtime execution is established.")
    return fit_page(result)
