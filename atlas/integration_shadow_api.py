"""Snapshot-pinned shadow pages for permanent projects and private checkout maps."""

from fastapi import Path
from pydantic import BaseModel, ConfigDict, Field


class IntegrationShadowInput(BaseModel):
    """Read stored candidates only; callers cannot select model/source filesystem paths."""
    model_config = ConfigDict(extra='forbid')
    snapshotId: str = Field(min_length=1, max_length=128)
    offset: int = Field(default=0, ge=0, le=100_000, strict=True)
    limit: int = Field(default=20, ge=1, le=20, strict=True)


def register_integration_shadow_routes(app, store, sessions):
    """Reuse store maintenance boundaries and checkout leases; start no new workers."""
    @app.post('/api/projects/{project_id}/integration-candidates')
    def permanent(project_id: str, body: IntegrationShadowInput):
        """Return one snapshot page from the selected permanent registry."""
        return store.integration_candidates(project_id, body.snapshotId, body.offset, body.limit)

    @app.post('/api/checkout-sessions/{session_id}/integration-candidates')
    def temporary(body: IntegrationShadowInput,
                  session_id: str = Path(pattern=r'^[a-f0-9]{32}$')):
        """Keep the private store alive only while reading its own selected snapshot."""
        with sessions.access(session_id) as entry:
            result = entry.store.integration_candidates(entry.project_id, body.snapshotId, body.offset, body.limit)
            return {'checkoutSessionId': session_id, 'temporary': True, **result}
