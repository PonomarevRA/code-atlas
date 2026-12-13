"""Short cursor exchanges for tool clients and one NDJSON response for HTTP consumers."""
import asyncio
import json
from contextlib import suppress
from typing import Annotated

from fastapi import Body, Request
from fastapi.responses import StreamingResponse

from .checkout_maps import CheckoutMapError
from .checkout_maps_api import SessionId
from .search_stream import Scope
from .search_stream_models import Cancel, Next, Start
from .store import StoreError


Action = Annotated[Start | Next | Cancel, Body(discriminator='action')]


async def _lines(streams, scope, identifier, wait_ms):
    """Stream complete JSON records and release the cursor on disconnect or end of response."""
    cursor = 0
    try:
        while True:
            try:
                frame = await asyncio.to_thread(streams.read, scope, identifier, cursor, max(wait_ms, 250))
            except (StoreError, CheckoutMapError) as error:
                # The HTTP status is already committed once the streaming response starts.
                frame = dict(streamId=identifier, snapshotId=scope.snapshot, cursor=cursor,
                             stage='error', status=error.status, code='search_failed', done=True)
            yield json.dumps(frame, ensure_ascii=False, separators=(',', ':')) + '\n'
            if frame['done']:
                return
            cursor = frame['cursor']
    finally:
        with suppress(StoreError):
            streams.cancel(scope, identifier)


def _respond(streams, scope, body, request):
    """HTTP consumers opt into continuous delivery. Default JSON reads exactly one event."""
    if isinstance(body, Cancel):
        return streams.cancel(scope, body.streamId)
    if isinstance(body, Next):
        return streams.read(scope, body.streamId, body.cursor, body.waitMs)
    identifier = streams.start(scope, body)
    if request.headers.get('accept', '').split(';', 1)[0].strip().lower() == 'application/x-ndjson':
        return StreamingResponse(_lines(streams, scope, identifier, body.waitMs),
                                 media_type='application/x-ndjson', headers={'X-Accel-Buffering': 'no'})
    try:
        return streams.read(scope, identifier, 0, body.waitMs)
    except Exception:
        with suppress(StoreError):
            streams.cancel(scope, identifier)
        raise


def register_stream_routes(app, streams):
    """Route both kinds of map without falling back from an expired lease to another project."""
    @app.post('/api/projects/{project_id}/search-stream')
    def project_stream(project_id: str, body: Action, request: Request):
        """Read a saved project identified by its explicit route."""
        return _respond(streams, Scope(False, project_id, body.snapshotId), body, request)

    @app.post('/api/checkout-sessions/{session_id}/search-stream')
    def checkout_stream(session_id: SessionId, body: Action, request: Request):
        """Use only the original private temporary session."""
        return _respond(streams, Scope(True, session_id, body.snapshotId), body, request)
