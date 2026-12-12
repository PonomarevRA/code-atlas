"""Read-only loopback proxy for optional integration hypotheses, separate from facts."""

from typing import Annotated
from urllib.parse import quote
from mcp.types import ToolAnnotations
from pydantic import Field


def register_integration_shadow_tools(server, request, selected_project, project_id=None, data_map_id=None):
    """Expose stored pages; tool calls never enable a model or train on user code."""
    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    async def read_integration_candidates(
        snapshotId: Annotated[str, Field(min_length=1, max_length=128)],
        projectId: str | None = None,
        offset: Annotated[int, Field(strict=True, ge=0, le=100_000)] = 0,
        limit: Annotated[int, Field(strict=True, ge=1, le=20)] = 20,
    ) -> dict:
        """Read opt-in model hypotheses; scores are uncalibrated and source freshness is captured.

        No result establishes a production integration. Continue through nextOffset;
        verify each candidate's sourceHash/span through existing source navigation.
        """
        project = quote(selected_project(projectId), safe='')
        return await request('POST', '/api/projects/' + project + '/integration-candidates',
                             {'snapshotId': snapshotId, 'offset': offset, 'limit': limit})

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    async def read_checkout_integration_candidates(
        sessionId: Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')],
        snapshotId: Annotated[str, Field(min_length=1, max_length=128)],
        offset: Annotated[int, Field(strict=True, ge=0, le=100_000)] = 0,
        limit: Annotated[int, Field(strict=True, ge=1, le=20)] = 20,
    ) -> dict:
        """Read only this private checkout's stored hypotheses; never select a permanent map."""
        if project_id is not None or data_map_id is not None:
            raise ValueError('Use an unbound Atlas connection for a private checkout.')
        return await request('POST', '/api/checkout-sessions/' + sessionId + '/integration-candidates',
                             {'snapshotId': snapshotId, 'offset': offset, 'limit': limit})
