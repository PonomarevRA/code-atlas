"""Local-only report ingestion and snapshot-scoped pages for the map and agents."""

from fastapi import Query, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from ..mcp_response_budget import json_bytes
from ..store import StoreError
from .explain import explain
from .history import change_history
from .presentation import public_report
from .storage import Layers


class Scope(BaseModel):
    """Only persisted project snapshots can own reports."""

    model_config = ConfigDict(extra='forbid')
    snapshotId: str = Field(pattern=r'^[0-9a-f]{32}$')


class Report(Scope):
    """Report identities include the path mapping used during import."""

    reportId: str = Field(pattern=r'^[0-9a-f]{64}$')


class Page(Report):
    """Use exact relative files and a bounded page size."""

    file: str | None = Field(default=None, min_length=1, max_length=4096)
    offset: int = Field(default=0, ge=0, le=100000, strict=True)
    limit: int = Field(default=15, ge=1, le=30, strict=True)


class Explanation(Report):
    """A finding or external node, with optional native value flow."""

    itemId: str = Field(min_length=1, max_length=4096)
    depth: int = Field(default=3, ge=1, le=5, strict=True)
    includeValue: bool = Field(default=False, strict=True)


class History(Scope):
    """Bound the history window, which can differ from the source snapshot date."""

    file: str = Field(min_length=1, max_length=1024)
    commits: int = Field(default=200, ge=1, le=500, strict=True)
    limit: int = Field(default=5, ge=1, le=15, strict=True)


def _output(store, project, snapshot, result, offset=0):
    """Check the publication again and enforce a bounded envelope on both transports."""
    store.assert_snapshot(project, snapshot)
    response = {**result, 'projectId': project, 'snapshotId': snapshot}
    response = public_report(response, offset)
    if json_bytes(response) > 64_000:
        raise StoreError('Слишком большой ответ. Уменьшите глубину или размер страницы.', 413)
    return response


def _storage(store, project, snapshot):
    """Refuse a stale snapshot before reading layer metadata."""
    store.assert_snapshot(project, snapshot)
    return Layers(store.data_dir, project, snapshot)


def _import(store, project, snapshot, data, root):
    """Do not hold a registry lock while parsing untrusted, size-bounded data."""
    from ..external_reports import ReportError, parse_report

    source_root = root or str(store.source_scope(project, snapshot))
    try:
        parsed = parse_report(data, source_root=source_root)
    except ReportError as exc:
        raise StoreError(str(exc), 422) from exc
    layers = _storage(store, project, snapshot)
    return _output(store, project, snapshot, layers.save(parsed, source_root))


def register_report_routes(app, store, traces):
    """The UI owns mutations. Agent tools may only page or inspect a selected project."""
    base = '/api/projects/{project_id}/reports'

    @app.post(base + '/history')
    def history(project_id: str, body: History):
        """Rank changes among mapped project files without changing the call graph."""
        result = change_history(store, project_id, body)
        return _output(store, project_id, body.snapshotId, result)

    @app.post(base + '/import')
    async def upload(project_id: str, request: Request,
                     snapshotId: str = Query(pattern=r'^[0-9a-f]{32}$'),
                     sourceRoot: str = Query(default='', max_length=4096)):
        """Read original bytes once, retaining duplicate-key and content-digest semantics."""
        store.assert_snapshot(project_id, snapshotId)
        return await run_in_threadpool(_import, store, project_id, snapshotId,
                                       await request.body(), sourceRoot)

    @app.post(base + '/catalog')
    def catalog(project_id: str, body: Scope):
        """List the layers attached to the current published snapshot."""
        layers = _storage(store, project_id, body.snapshotId)
        return _output(store, project_id, body.snapshotId, {'reports': layers.catalog()})

    @app.post(base + '/remove')
    def remove(project_id: str, body: Report):
        """Discard one imported layer without altering any native node."""
        layers = _storage(store, project_id, body.snapshotId)
        layers.remove(body.reportId)
        return _output(store, project_id, body.snapshotId, {'removed': body.reportId})

    @app.post(base + '/list')
    def page(project_id: str, body: Page):
        """Get a page of findings or external nodes."""
        layers = _storage(store, project_id, body.snapshotId)
        result = layers.page(body.reportId, body.offset, body.limit, body.file)
        return _output(store, project_id, body.snapshotId, result, body.offset)

    @app.post(base + '/explain')
    def explain_item(project_id: str, body: Explanation):
        """Fetch external evidence and resolve it on the selected snapshot only."""
        layers = _storage(store, project_id, body.snapshotId)
        item = layers.detail(body.reportId, body.itemId)
        result = explain(store, project_id, body, item, traces)
        return _output(store, project_id, body.snapshotId, result)
