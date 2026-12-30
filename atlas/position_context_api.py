"""File/line context over existing permanent or explicitly leased temporary snapshots."""

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .checkout_maps_api import SessionId
from .mcp_response_budget import json_bytes
from .position_context import PositionContextError, PositionContextInput, build_position_context
from .position_context.graph import bound
from .position_context.models import VERSION
from .store import ProjectStore, StoreError


MAX_RESPONSE_BYTES = 64_000


def read_position_context(store, project_id, body, *, session_id=None, paths_only=False):
    """Read one pinned host snapshot; publication and final envelope are checked after analysis.

    The store and optional session are selected by the host, never by request graph
    data. A private caller must hold its access lease until this function returns.
    Source and graph freshness are separate: the engine reports source uncertainty,
    while any publication race rejects the whole response with the existing 409.
    """
    store.assert_snapshot(project_id, body.snapshotId)
    def analyze(root, graph):
        """Keep the original graph read-only and return only bounded position evidence."""
        if graph.get('metadata', {}).get('snapshotId') != body.snapshotId:
            raise StoreError('Карта обновилась. Повторите запрос с актуальным snapshotId.', 409)
        if paths_only:
            from .position_context.service import build
            return build(root, graph, body, paths_only=True)
        return build_position_context(root, graph, body)

    if type(store) is ProjectStore:
        # Concurrent calls may share only identical projections of the same position.
        key = ('paths:' if paths_only else '') + body.model_dump_json()
        result = store._read_snapshot_analysis(project_id, body.snapshotId, analyze,
                                               position_key=key, position_index=True)
    else:
        result = analyze(*store.comparison_snapshot(project_id))
    store.assert_snapshot(project_id, body.snapshotId)
    response = {**result, 'projectId': project_id}
    if session_id is not None:
        response.update(checkoutSessionId=session_id, temporary=True)
    if response.get('version') == VERSION:
        # The core cannot know the project/session envelope. Refit whole records,
        # keeping the verified anchor and all mandatory IDs intact.
        return bound(response)
    if json_bytes(response) > MAX_RESPONSE_BYTES:
        raise StoreError('Position context exceeds 64000 bytes; reduce depth/maxNodes/maxEdges.', 413)
    return response


def register_position_context_routes(app: FastAPI, store, sessions, editors=None) -> None:
    """Expose the same position contract in two scopes without creating or rebuilding maps."""
    @app.exception_handler(PositionContextError)
    async def position_error(request, error):
        """Keep controlled selection/source/budget failures explicit at the HTTP boundary."""
        return JSONResponse({'error': str(error), 'code': error.code}, status_code=error.status)

    @app.post('/api/projects/{project_id}/position-dependencies')
    def permanent(project_id: str, body: PositionContextInput, request: Request):
        """Read the explicit permanent project; never change its grouping or source files."""
        from .editor_graph import editor_request
        if editors is None or not editor_request(request):
            return read_position_context(store, project_id, body)
        if body.snapshotId.startswith('editor-'):
            return editors.position(project_id, body)
        with editors.published_read(project_id, body.snapshotId):
            try:
                return read_position_context(store, project_id, body)
            except PositionContextError as error:
                if body.view != 'compact' or error.code != 'position_graph_budget':
                    raise
                return editors.position(project_id, body)

    @app.post('/api/checkout-sessions/{session_id}/position-dependencies')
    def temporary(session_id: SessionId, body: PositionContextInput):
        """Pin this private store; only a fully bounded successful read renews its TTL."""
        with sessions.access(session_id) as entry:
            return read_position_context(entry.store, entry.project_id, body, session_id=session_id)
