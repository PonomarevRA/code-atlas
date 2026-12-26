"""Run historical extraction and upstream MCP comparisons only with their separate extra."""
from functools import wraps

import pytest

from tools.graphify_comparison import adapter, mcp_bridge

GraphifyError = adapter.GraphifyError
normalize_graph = adapter.normalize_graph


@wraps(adapter.build_graph)
def build_graph(*args, **kwargs):
    """Require the comparison provider only at the boundary that starts its worker."""
    pytest.importorskip('graphify')
    return adapter.build_graph(*args, **kwargs)


def _comparison(operation):
    """Keep pure projection tests available without a vendor stdio server."""
    @wraps(operation)
    async def run(*args, **kwargs):
        """Exercise the original server when installed in the comparison environment."""
        pytest.importorskip('graphify')
        return await operation(*args, **kwargs)
    return run


_call_tools = _comparison(mcp_bridge._call_tools)
describe_node = _comparison(mcp_bridge.describe_node)
query_graph = _comparison(mcp_bridge.query_graph)
