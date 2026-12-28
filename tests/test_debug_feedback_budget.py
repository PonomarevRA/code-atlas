"""Check report paging against the serialized MCP result, including escaped JSON text."""

import asyncio
from hashlib import sha256
import json

import httpx
from mcp.shared.memory import create_connected_server_and_client_session
import pytest

from atlas.agent_mcp import create_mcp
from atlas.debug_feedback import FeedbackError
from atlas.debug_feedback.page_budget import fit_page
from atlas.debug_feedback_mcp import _encode_feedback
from atlas.mcp_response_budget import json_bytes
from test_position_context_api import position_api


def _junit(count, detail, file="sample.py"):
    """Interleave a passing case so report row IDs differ from pagination offsets."""
    cases = ['<testcase name="passed"/>'] if count < 512 else []
    for index in range(count):
        cases.append(f'<testcase name="t{index}"><failure>{detail}\n{file}:5: ValueError</failure></testcase>')
    return "<testsuite>" + "".join(cases) + "</testsuite>"


def _read_result(response):
    """Measure exactly the UTF-8 representations exposed by the SDK client."""
    assert not response.isError
    block, = response.content
    page = json.loads(block.text)
    assert json_bytes(page) <= 64_000
    assert len(block.text.encode("utf-8")) <= 63_744
    envelope = response.model_dump_json(by_alias=True, exclude_none=True)
    assert len(envelope.encode("utf-8")) <= 63_744
    return page


async def _read_all(sdk, tool, identity, xml, total):
    """Follow only returned continuations, checking report binding, evidence and all row IDs."""
    body = dict(identity, snapshotId="one", reportId="r", junitXml=xml, contextLines=0)
    seen = []
    pages = []
    while len(pages) < total:
        page = _read_result(await sdk.call_tool(tool, body))
        pages.append(page)
        pagination = page["pagination"]
        assert pagination["total"] == total and pagination["offset"] == len(seen)
        assert page["reportHash"] == sha256(xml.encode()).hexdigest()
        indices = [item["index"] for item in page["items"]]
        assert indices
        seen.extend(indices)
        for item in page["items"]:
            route = item["navigation"]
            assert route["focus"]["line"] == 5
            assert route["nextCall"]["arguments"]["file"] == route["focus"]["file"]
        if len(indices) > 1:
            group, = page["repeatedLocations"]
            assert group["caseIndexes"] == indices
        else:
            assert not page["repeatedLocations"]
        if pagination["nextOffset"] is None:
            break
        assert page["truncated"] and pagination["nextOffset"] == len(seen)
        body.update(offset=pagination["nextOffset"], expectedReportHash=page["reportHash"])
    assert pages[-1]["pagination"]["nextOffset"] is None
    first = 1 if total < 512 else 0
    assert seen == list(range(first, first + total))
    return pages


@pytest.mark.parametrize("case,count,detail", [
    ("newlines", 20, "\n" * 1500),
    ("escaped", 20, '"\\\n\t' * 435),
    ("unicode", 20, "📌ёж" * 450),
    ("oversized", 1, "x" * 60_000),
    ("short", 512, "x"),
    ("long-path", 20, "failure"),
    ("small", 3, "failure"),
], ids=["newlines", "escaped", "unicode", "oversized", "short", "long-path", "small"])
def test_feedback_sdk_round_trip(position_api, monkeypatch, case, count, detail):
    """Use actual FastMCP sessions and HTTP endpoints for both registered Atlas scopes."""
    client, published, _, _, sid = position_api
    file = "sample.py"
    if case == "long-path":
        file = "a" * 190 + "/" + "b" * 190 + "/" + "c" * 123 + ".py"
        path = published.root / file
        path.parent.mkdir(parents=True)
        path.write_bytes((published.root / "sample.py").read_bytes())
        for node in published.graph["nodes"]:
            node["file"] = file
    xml = _junit(count, detail, file)
    original = httpx.AsyncClient

    def use_fixture(**options):
        """Keep all requests inside the test application."""
        return original(**options, transport=httpx.ASGITransport(app=client.app))

    monkeypatch.setattr(httpx, "AsyncClient", use_fixture)

    async def check():
        """Compare small pages to HTTP and require complete continuation for large pages."""
        async with create_connected_server_and_client_session(create_mcp()) as sdk:
            for tool, identity in [("prepare_test_feedback", {"projectId": "permanent"}),
                                   ("prepare_checkout_test_feedback", {"sessionId": sid})]:
                pages = await _read_all(sdk, tool, identity, xml, count)
                if case == "oversized":
                    assert pages[0]["items"][0]["detailsTruncated"]
                if case in {"small", "short"}:
                    assert len(pages[0]["items"]) == min(count, 20)
                if case == "small" and "projectId" in identity:
                    direct = client.post("/api/projects/permanent/debug-feedback", json={
                        "snapshotId": "one", "reportId": "r", "junitXml": xml, "contextLines": 0,
                    })
                    assert pages == [direct.json()]

    asyncio.run(check())


def test_compact_json_avoids_unnecessary_page_split():
    """Pretty formatting must yield before a whole diagnostic does."""
    page = {"pagination": {"offset": 0, "total": 20}, "items": [], "truncated": False}
    for index in range(20):
        page["items"].append({"index": index, "details": "x" * 3050, "branches": [1, 2, 3, 4, 5]})
    result = _read_result(fit_page(page, encode=_encode_feedback))
    assert len(result["items"]) == 20 and not result["truncated"]


def test_single_large_route_keeps_failure_and_focus():
    """A repeated source excerpt and long stack must not turn a failure into an empty page."""
    focus = {"file": "service.py", "line": 7}
    call = {"tool": "get_position_dependencies", "arguments": dict(focus)}
    route = {"focus": focus, "nextCall": call, "stack": [{"id": "😀" * 3000}] * 8,
             "source": {"status": "match", "lines": [{"text": "x" * 5000}]}}
    item = {"index": 8, "details": "failure", "navigation": route}
    page = {"pagination": {"offset": 4, "total": 5}, "items": [item]}
    response = _read_result(fit_page(page, encode=_encode_feedback))
    actual, = response["items"]
    nav = actual["navigation"]
    assert actual["details"] == "failure" and actual["index"] == 8
    assert nav["source"]["status"] == "response-budget" and nav["stackTruncated"]
    assert nav["focus"] == focus and nav["nextCall"] == call
    assert response["truncated"] and response["pagination"]["nextOffset"] is None


def test_unrepresentable_mandatory_evidence_never_loops():
    """An impossible response fails explicitly instead of repeating the same continuation."""
    with pytest.raises(FeedbackError, match="budget"):
        fit_page({"pagination": {"offset": 0, "total": 1}, "items": []})
    with pytest.raises(FeedbackError, match="budget"):
        fit_page({"pagination": {"offset": 0, "total": 1}, "items": [{"details": "x" * 70_000}]})
