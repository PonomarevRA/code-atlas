"""Contract checks for optional compact checkout search."""
import asyncio
import copy

import pytest

from atlas.checkout_maps_mcp import register_checkout_tools
from atlas.checkout_compact import compact_checkout_search
from atlas.agent_mcp import create_mcp
from atlas.mcp_transport import LoopbackTransport


class Registry:
    """Capture registered tools without replacing their implementation."""
    def __init__(self):
        self.tools = {}

    def tool(self, **kwargs):
        """Save each actual tool under its public name."""
        def register(function):
            self.tools[function.__name__] = function
            return function
        return register


def test_compact_preserves_identity_coverage_and_node_order():
    """Compact mode omits large details but preserves IDs, limits and snapshot."""
    registry = Registry()
    raw = {"snapshotId": "snap", "checkoutSessionId": "a" * 32, "temporary": True,
           "analysisStatus": "partial", "errorCount": 2, "truncated": True, "total": 42,
           "coverage": {"failedFileCount": 2},
           "analysisContext": {"fingerprint": "abc", "mods": ["x" * 70000]},
           "nodes": [{"id": "id1", "file": "a.py", "line": 3, "analysisFacts": {"x": "y"}},
                     {"id": "id2", "file": "b.py", "line": 4}]}
    original = copy.deepcopy(raw)

    async def request(method, path, body):
        return raw

    register_checkout_tools(registry, request)
    tool = registry.tools["search_checkout_nodes"]
    result = asyncio.run(tool("a" * 32, snapshotId="snap", compact=True))
    assert result["snapshotId"] == "snap"
    assert result["analysisStatus"] == "partial" and result["truncated"] is True
    assert result["total"] == 42 and result["coverage"]["failedFileCount"] == 2
    assert [node["id"] for node in result["nodes"]] == ["id1", "id2"]
    assert "analysisFacts" not in result["nodes"][0]
    assert result["analysisContext"]["detailsOmitted"] is True
    assert result["projection"]["nodeDetailsOmitted"] is True
    assert raw == original
    with pytest.raises(ValueError, match="exceeds"):
        asyncio.run(tool("a" * 32, snapshotId="snap"))


def test_default_result_unchanged():
    """Default mode preserves the complete existing API result."""
    registry = Registry()
    raw = {"snapshotId": "snap", "nodes": [{"id": "n", "analysisFacts": {"a": 1}}]}

    async def request(method, path, body):
        return raw

    register_checkout_tools(registry, request)
    result = asyncio.run(registry.tools["search_checkout_nodes"]("a" * 32))
    assert result == raw


def test_unknown_success_payload_is_not_silently_replaced():
    """A future or error payload without nodes remains visible to the caller."""
    raw = {"status": "unknown", "message": "diagnostic"}
    assert compact_checkout_search(raw) == raw


def test_permanent_search_compact_is_opt_in_and_preserves_identity(monkeypatch):
    """Permanent-map compact search preserves identity and exposes the detail tool."""
    raw = {"snapshotId": "snap", "analysisStatus": "partial", "total": 2,
           "truncated": True, "coverage": {"failedFileCount": 1}, "warning": "partial",
           "nodes": [{"id": "n", "file": "a.py", "line": 3, "analysisFacts": {"x": 1}}]}
    original = copy.deepcopy(raw)

    async def request(self, method, path, body=None, timeout=30):
        assert path == "/api/projects/project/search-nodes"
        return raw

    monkeypatch.setattr(LoopbackTransport, "request", request)
    server = create_mcp()
    tool = server._tool_manager.get_tool("search_nodes").fn
    full = asyncio.run(tool("term", projectId="project"))
    compact = asyncio.run(tool("term", projectId="project", compact=True))
    assert full == original and raw == original
    assert compact["snapshotId"] == "snap" and compact["warning"] == "partial"
    assert compact["truncated"] is True and compact["coverage"]["failedFileCount"] == 1
    assert compact["nodes"] == [{"id": "n", "file": "a.py", "line": 3}]
    assert compact["projection"]["next"] == "describe_node"
