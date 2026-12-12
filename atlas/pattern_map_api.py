"""Read-only pattern-scene and visible-sector HTTP contracts."""
from typing import Annotated

from fastapi import Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .pattern_map import PatternMap, MAX_SECTOR_FILES


class PatternSectorInput(BaseModel):
    """A pinned visible-file selection; it cannot supply filesystem paths or executable content."""

    snapshotId: str = Field(min_length=1, max_length=128)
    sceneToken: str = Field(pattern='^[a-f0-9]{64}$')
    fileIds: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(min_length=1, max_length=MAX_SECTOR_FILES)
    offset: int = Field(default=0, ge=0, le=2_000_000)


def register_pattern_map_routes(app, store):
    """
    Register bounded read-only views without rebuilding canonical maps.

    Args:
        app: Existing FastAPI application with its StoreError handler and maintenance boundary.
        store: Application-owned ProjectStore; the feature owns no worker/executor lifecycle.
    """
    service = PatternMap(store)
    app.state.pattern_map = service

    @app.get('/api/projects/{project_id}/pattern-scene')
    def pattern_scene(project_id: str, snapshotId: str = Query(min_length=1, max_length=128)):
        """Read a compact scene pinned to the requested current snapshot; rich node fields are deferred."""
        return JSONResponse(service.scene(project_id, snapshotId), headers={'Cache-Control': 'no-store'})

    @app.post('/api/projects/{project_id}/pattern-sector')
    def pattern_sector(project_id: str, body: PatternSectorInput):
        """Read only captured symbol metadata in the requested bounded visible sector."""
        return JSONResponse(service.sector(project_id, body.snapshotId, body.sceneToken, body.fileIds, body.offset),
                            headers={'Cache-Control': 'no-store'})
