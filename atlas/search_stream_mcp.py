"""One bounded stream frame per MCP call, using the existing loopback transport."""

from typing import Annotated, Literal
from urllib.parse import quote

from mcp.types import ToolAnnotations
from pydantic import Field, ValidationError

from .mcp_response_budget import MCP_RESPONSE_BYTES, json_bytes
from .search_stream_models import Cancel, Next, SearchKind, Start

Identity = Annotated[str, Field(min_length=1, max_length=128)]
OpaqueId = Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')]
Wait = Annotated[int, Field(strict=True, ge=0, le=5000)]


def _payload(action, snapshot, **options):
    """Apply the shared action contract without sending options from another traversal."""
    body = dict(action=action, snapshotId=snapshot)
    for name, value in options.items():
        if value is not None:
            body[name] = value
    model = {'start': Start, 'next': Next, 'cancel': Cancel}[action]
    try:
        validated = model.model_validate(body)
    except ValidationError as error:
        # Pydantic's full input can contain private questions and local file names.
        raise ValueError(error.errors(include_input=False)[0]['msg']) from None
    if isinstance(validated, (Start, Next)):
        body['waitMs'] = validated.waitMs
    if isinstance(validated, Start):
        body['kind'] = validated.kind
        if validated.kind in ('nodes', 'task'):
            body['limit'] = validated.limit
    return body


def register_search_stream_tool(server, request, selected_project, project_id, data_map_id):
    """Use the same project pinning rules as task search for every frame and cancellation."""
    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
    async def search_stream(
        action: Literal['start', 'next', 'cancel'],
        snapshotId: Identity,
        projectId: Identity | None = None,
        sessionId: OpaqueId | None = None,
        query: Annotated[str, Field(min_length=1, max_length=500)] | None = None,
        kind: SearchKind | None = None,
        limit: Annotated[int, Field(strict=True, ge=1, le=10)] | None = None,
        file: Annotated[str, Field(min_length=1, max_length=4096)] | None = None,
        line: Annotated[int, Field(strict=True, ge=1)] | None = None,
        expectedSourceHash: Annotated[str, Field(pattern=r'^[a-fA-F0-9]{64}$')] | None = None,
        direction: Literal['incoming', 'outgoing', 'both'] | None = None,
        depth: Annotated[int, Field(strict=True, ge=1, le=8)] | None = None,
        view: Literal['compact', 'full'] | None = None,
        maxEdges: Annotated[int, Field(strict=True, ge=1, le=240)] | None = None,
        maxNodes: Annotated[int, Field(strict=True, ge=1, le=120)] | None = None,
        nodeId: Annotated[str, Field(min_length=1, max_length=4096)] | None = None,
        maxDepth: Annotated[int, Field(strict=True, ge=1, le=30)] | None = None,
        streamId: OpaqueId | None = None,
        cursor: Annotated[int, Field(strict=True, ge=0, le=4)] | None = None,
        waitMs: Wait | None = None,
    ) -> dict:
        """Read a long search one frame at a time. Only temporary cursor state changes.

        Keep snapshotId and projectId OR sessionId fixed. For action=start select one kind.
        nodes (default) or task: query and optional limit (default 5).
        position or impact: file, one-based line and optionally depth, expectedSourceHash,
        maxNodes and maxEdges. Position allows direction and view (default compact).
        Impact checks possible callers before editing, always incoming and compact.
        execution: raw nodeId and optionally maxDepth and maxNodes. Paths are static.
        Verify preview nodes or graph result in source. Cancel if sufficient. Otherwise
        send action=next, streamId and the returned cursor after preview or waiting.
        Retry lost next with that same cursor. Respect retryAfterMs. Start and next wait
        up to waitMs (default 1200, max 5000). To stop send action=cancel and streamId.
        Stop on done=true. A final result supersedes previews. Check freshness and limits.
        """
        if data_map_id is not None:
            raise ValueError('Use a code-map connection for streaming search.')
        if sessionId is not None:
            if projectId is not None or project_id is not None:
                raise ValueError('Use sessionId alone on an unbound connection.')
            path = f'/api/checkout-sessions/{sessionId}/search-stream'
            scope = {'checkoutSessionId': sessionId, 'temporary': True}
        else:
            project = selected_project(projectId)
            path = f"/api/projects/{quote(project, safe='')}/search-stream"
            scope = {'projectId': project}
        body = _payload(action, snapshotId, kind=kind, query=query, limit=limit, file=file, line=line,
                        expectedSourceHash=expectedSourceHash, direction=direction, depth=depth, view=view,
                        maxNodes=maxNodes, maxEdges=maxEdges, nodeId=nodeId, maxDepth=maxDepth,
                        waitMs=waitMs, streamId=streamId, cursor=cursor)
        # Each start owns independent cancellation. Sharing an in-flight start would leak its cursor.
        frame = await request('POST', path, body, timeout=10)
        if frame.get('snapshotId') != snapshotId or any(frame.get(k) != v for k, v in scope.items()):
            raise ValueError('Atlas returned a frame from another map or snapshot.')
        if streamId is not None and frame.get('streamId') != streamId:
            raise ValueError('Atlas returned an unexpected streamId.')
        if json_bytes(frame) > MCP_RESPONSE_BYTES:
            raise ValueError('Search frame too large. Reduce the search or traversal budget.')
        return frame
