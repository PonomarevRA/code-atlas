"""Explicit temporary-checkout HTTP scope; permanent ProjectStore is never selected."""

from functools import partial
from typing import Annotated

from fastapi import FastAPI, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .api_models import NodeSearchInput
from .module_blocks import ModuleBlocksInput, read_blocks
from .module_request import run_module_request
from .checkout_file_search import search_checkout_file
from .checkout_coverage_index import add_search_coverage, checkout_status
from .checkout_health_page import compact_checkout_health, compact_checkout_plan, checkout_record_page
from .checkout_comparison_page import CheckoutComparison, comparison_page
from .checkout_node_pages import CURSOR_PATTERN, DescriptionCursorError, checkout_description_page
from .checkout_source import SourceRequest, read_source
from .checkout_logs import LogQuery, on_symbol_miss, search_logs
from .checkout_batch import BatchRequest, read_batch
from .checkout_sections import Sections, describe_sections
from .checkout_maps import CheckoutMapError, CheckoutMaps
from .checkout_maps.errors import CheckoutCapacity, CheckoutMapBuilding
from .checkout_maps.orientation import BriefQuery, TestsQuery, checkout_brief, checkout_tests
from . import early_declarations
from .build_progress import progress_for
from .map_readiness import checkout_progress
from .code_health_comparison import compare_assessments
from .code_health_models import HealthQuery, HealthPlanQuery
from .code_health_planning import plan_changes
from .execution_path import ExecutionPathError
from .mcp_response_budget import json_bytes
from .node_description import build_node_description
from .store import StoreError
from .task_search import TaskQuery, search_task
from .architecture_overview import ArchitectureOverviewInput, build_overview, overview_page
from .worktree_overlays import WorktreeOverlays


SessionId = Annotated[str, Path(pattern=r'^[a-f0-9]{32}$')]
MAX_RESPONSE_BYTES = 64_000


class UnavailableCheckoutMaps:
    """Keep an unsafe temporary namespace unavailable while permanent Atlas stays usable."""

    def start(self):
        """No worker starts for an unsafe or unreadable temporary namespace."""

    def close(self):
        """There are no owned temporary workers to stop."""

    def __getattr__(self, name):
        """Return a stable failure for explicit feature calls without touching unsafe storage."""
        def unavailable(*args, **kwargs):
            raise CheckoutMapError('Temporary checkout maps are unavailable; inspect their storage/settings.',
                                   503, 'checkout_maps_unavailable')
        return unavailable


def create_checkout_maps(data_dir):
    """
    Create the optional private namespace without making it a permanent-store startup gate.

    Args:
        data_dir: Host-owned application data root, never an HTTP-supplied directory.
    Returns:
        CheckoutMaps or an unavailable facade that preserves corrupt metadata for inspection.
    """
    try:
        return CheckoutMaps(data_dir)
    except (CheckoutMapError, OSError, ValueError):
        return UnavailableCheckoutMaps()


class CheckoutEnsureInput(BaseModel):
    """Select an existing checkout and caller task key; TTL is server-owned."""
    model_config = ConfigDict(extra='forbid')
    checkout: str = Field(min_length=1, max_length=4096)
    ownerKey: str = Field(pattern=r'^[A-Za-z0-9_.:-]{1,100}$')
    label: str | None = Field(default=None, max_length=160)
    overlayBase: bool = Field(default=False, strict=True)


class CheckoutSearchInput(NodeSearchInput):
    """Search the current private snapshot or enforce an exact expected revision."""
    compact: bool = Field(default=False, strict=True)


class CheckoutFileSearchInput(BaseModel):
    """Search declarations in one exact relative source path before or after publication."""
    model_config = ConfigDict(extra='forbid')
    path: str = Field(min_length=1, max_length=4096)
    query: str = Field(default='', max_length=500)
    limit: int = Field(default=20, ge=1, le=40, strict=True)


class CheckoutNodeInput(BaseModel):
    """Pin an existing raw node inside one private snapshot."""
    model_config = ConfigDict(extra='forbid')
    snapshotId: str = Field(min_length=1, max_length=128)
    nodeId: str = Field(min_length=1, max_length=4096)


class WorktreeOpenInput(BaseModel):
    """Pin one clean base and select a sibling linked checkout."""
    model_config = ConfigDict(extra='forbid')
    checkout: str = Field(min_length=1, max_length=4096)
    baseSessionId: str = Field(pattern=r'^[a-f0-9]{32}$')
    baseSnapshotId: str = Field(pattern=r'^[a-f0-9]{32}$')


class WorktreeSearchInput(BaseModel):
    """Bound overlay search separately from legacy snapshot queries."""
    model_config = ConfigDict(extra='forbid')
    query: str = Field(default='', max_length=500)
    limit: int = Field(default=20, ge=1, le=40, strict=True)
    overlayRevision: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')


class CheckoutDescriptionInput(CheckoutNodeInput):
    """Keep an opaque continuation on the same private node and snapshot."""
    sections: Sections | None = None
    cursor: str | None = Field(default=None, pattern=CURSOR_PATTERN)
    limit: int = Field(default=12, ge=1, le=40, strict=True)


def _bounded(session_id, result, *, on_overflow=None):
    """
    Attach explicit session identity before a read can renew its lifetime.

    Args:
        session_id: Selected opaque temporary session, never a filesystem path.
        result: JSON facts produced by existing Atlas readers in that private store.
        on_overflow: Optional projection for an oversized response including its session fields.
    Returns:
        Response retaining original project/snapshot identities and temporary scope.
    Raises:
        StoreError: More than 64000 encoded bytes; callers must narrow their scope.
    """
    response = {'checkoutSessionId': session_id, 'temporary': True, **result}
    if json_bytes(response) <= MAX_RESPONSE_BYTES:
        return response
    if on_overflow:
        compact = on_overflow(response, budget=MAX_RESPONSE_BYTES)
        if compact is not None and json_bytes(compact) <= MAX_RESPONSE_BYTES:
            return compact
    raise StoreError('Temporary-map response is too large; narrow the query or file scope.', 413)


def register_checkout_routes(app: FastAPI, sessions) -> None:
    """
    Register private map lifecycle and existing source/health operations.

    Args:
        app: Host application that already enforces local HTTP boundaries.
        sessions: Lifecycle-owned CheckoutMaps; access leases pin only private stores.
    Returns:
        None. Registration creates no session and triggers no rebuild.
    """
    @app.exception_handler(CheckoutMapError)
    async def checkout_error(request, error):
        """Expose the controlled checkout failure without a traceback."""
        payload = {'error': str(error), 'code': error.code}
        if isinstance(error, CheckoutCapacity):
            payload.update(error.details)
            seconds = error.details['retryAfterMs'] // 1000
            headers = {'Retry-After': str(seconds)} if seconds else {}
            return JSONResponse(payload, status_code=error.status, headers=headers)
        if isinstance(error, CheckoutMapBuilding):
            payload.update(error.details)
            return JSONResponse(payload, status_code=error.status, headers={'Retry-After': '1'})
        return JSONResponse(payload, status_code=error.status)

    overlays = WorktreeOverlays(sessions)

    @app.post('/api/checkout-sessions/overlays')
    def open_overlay(body: WorktreeOpenInput):
        """Bind one worktree to a matching clean base without scheduling a build."""
        return overlays.open(body.checkout, body.baseSessionId, body.baseSnapshotId)

    @app.post('/api/checkout-sessions/overlays/{overlay_id}/refresh')
    def refresh_overlay(overlay_id: SessionId):
        """Capture one verified worktree revision for subsequent bounded searches."""
        return overlays.refresh(overlay_id)

    @app.post('/api/checkout-sessions/overlays/{overlay_id}/search')
    def search_overlay(overlay_id: SessionId, body: WorktreeSearchInput):
        """Search one captured revision, or refresh automatically when none is supplied."""
        return overlays.search(overlay_id, body.query, body.limit, body.overlayRevision)

    @app.post('/api/checkout-sessions', status_code=202)
    def ensure(body: CheckoutEnsureInput):
        """Create or reuse only this owner/checkout's private map; never a permanent registration."""
        return checkout_status(sessions.ensure(
            body.checkout, body.ownerKey, body.label, overlay_base=body.overlayBase))

    @app.post('/api/checkout-sessions/ensure-with-reclaim', status_code=202)
    def ensure_with_reclaim(body: CheckoutEnsureInput):
        """Admit this task and reclaim at most one eligible idle map if full."""
        return checkout_status(sessions.ensure(
            body.checkout, body.ownerKey, body.label, reclaim_idle=True, overlay_base=body.overlayBase))

    @app.get('/api/checkout-sessions')
    def list_sessions():
        """List settings metadata without extending any lifetime."""
        return sessions.list()

    @app.get('/api/checkout-sessions/{session_id}')
    def status(session_id: SessionId):
        """Poll build/deletion progress without keepalive."""
        return checkout_status(sessions.status(session_id))

    @app.get('/api/checkout-sessions/{session_id}/progress')
    def progress(session_id: SessionId):
        """Read only this session's build percentages without extending its lifetime."""
        return checkout_progress(sessions.status(session_id))

    @app.post('/api/checkout-sessions/{session_id}/rebuild', status_code=202)
    def rebuild(session_id: SessionId):
        """Rebuild only this private store; other agents and permanent maps are unchanged."""
        return sessions.rebuild(session_id)

    @app.delete('/api/checkout-sessions/{session_id}')
    def finish(session_id: SessionId):
        """Retire immediately; physical deletion waits for owned readers/builders to drain."""
        return sessions.finish(session_id)

    @app.post('/api/checkout-sessions/{session_id}/search')
    def search(session_id: SessionId, body: CheckoutSearchInput):
        """Pinned reads always use the snapshot. Unpinned builds may expose provisional declarations."""
        with sessions.access(session_id) as entry:
            if body.explore:
                from .map_explore import explore
                result = explore(entry.store, entry.project_id, body.snapshotId, body.query, limit=body.limit,
                                 code_project_id=body.codeProjectId, file=body.file)
                return _bounded(session_id, result)
            if body.snapshotId is None:
                preview = early_declarations.search(entry.store, entry.project_id, body.query, body.limit,
                                                    session_id=session_id)
                if preview is not None:
                    progress = progress_for(entry.store, {'id': preview['jobId']})
                    if progress:
                        preview['buildProgress'] = progress
                    return _bounded(session_id, preview)
                state = entry.store.list_projects()
                project = next(row for row in state['projects'] if row['id'] == entry.project_id)
                job = state.get('activeJob')
                if job and project['status'] in {'queued', 'running'}:
                    pending = CheckoutMapBuilding(session_id, entry.project_id, project['status'], job['id'])
                    if project.get('snapshotAvailable'):
                        pending.details['previousSnapshotId'] = project['snapshotId']
                    progress = progress_for(entry.store, job)
                    if progress:
                        pending.details['buildProgress'] = progress
                    raise pending
            result = entry.store.search_project_nodes(entry.project_id, body.snapshotId,
                                                      body.query, body.limit, None, body.compact)
            on_symbol_miss(entry, result, body.query, body.limit)
            add_search_coverage(entry, result)
            entry.store.assert_snapshot(entry.project_id, result['snapshotId'])
            if body.compact:
                # Trim previews before applying the HTTP byte cap, just as MCP requests.
                from .checkout_compact import compact_checkout_search
                result = compact_checkout_search(result)
            return _bounded(session_id, result)

    @app.post('/api/checkout-sessions/{session_id}/search-task')
    def task_context(session_id: SessionId, body: TaskQuery):
        """Pin the private checkout for this lookup, with no switch to a permanent map."""
        with sessions.access(session_id) as entry:
            result = search_task(entry.store, entry.project_id, body.snapshotId, body.question, body.limit, body.mode)
            return _bounded(session_id, result)

    @app.post('/api/checkout-sessions/{session_id}/file-search')
    def file_search(session_id: SessionId, body: CheckoutFileSearchInput):
        """Return current file declarations independently of the published graph."""
        with sessions.access(session_id) as entry:
            return _bounded(session_id, search_checkout_file(entry, body.path, body.query, body.limit))

    @app.post('/api/checkout-sessions/{session_id}/brief')
    def brief(session_id: SessionId, body: BriefQuery):
        """Keep project orientation and optional handoff verification under one private lease."""
        with sessions.access(session_id) as entry:
            return _bounded(session_id, checkout_brief(entry, body))

    @app.post('/api/checkout-sessions/{session_id}/test-coverage')
    def coverage(session_id: SessionId, body: TestsQuery):
        """Page static test evidence without ever opening the permanent map."""
        with sessions.access(session_id) as entry:
            return _bounded(session_id, checkout_tests(entry, body))

    @app.post('/api/checkout-sessions/{session_id}/trace-log')
    def trace_log(session_id: SessionId, body: LogQuery):
        """Return syntax evidence for one event under an explicit checkout lease."""
        with sessions.access(session_id) as entry:
            return _bounded(session_id, search_logs(entry, body.snapshotId, body.query, body.limit, body.offset))

    @app.post('/api/checkout-sessions/{session_id}/source')
    def source(session_id: SessionId, body: SourceRequest):
        """Pin the private map until the safe source slice and snapshot have been verified."""
        with sessions.access(session_id) as entry:
            key = ('source', body.nodeId, body.model_dump_json())
            return entry.store._read_snapshot_analysis(
                entry.project_id, body.snapshotId, lambda root, graph: read_source(root, graph, session_id, body),
                description=key)

    @app.post('/api/checkout-sessions/{session_id}/sources')
    async def sources(session_id: SessionId, body: BatchRequest, request: Request):
        """Lease one private snapshot through cancellation, publication and final verification."""
        def read(cancelled):
            """Each batch owns its cancellation event, even for otherwise identical calls."""
            with sessions.access(session_id) as entry:
                key = ('sources', tuple(i.nodeId for i in body.items), cancelled)
                return entry.store._read_snapshot_analysis(
                    entry.project_id, body.snapshotId,
                    lambda root, graph: read_batch(root, graph, session_id, body, cancelled),
                    description=key)

        return await run_module_request(request, read)

    @app.post('/api/checkout-sessions/{session_id}/describe')
    def describe(session_id: SessionId, body: CheckoutDescriptionInput):
        """Reuse Atlas node/source evidence and preserve stale-snapshot failures."""
        with sessions.access(session_id) as entry:
            def read_description(root, graph):
                """Keep the audited builder read-only while the session lease pins its store."""
                if body.sections:
                    return describe_sections(root, graph, body.nodeId, body.snapshotId, body.sections)
                return build_node_description(root, graph, body.nodeId, body.snapshotId)

            key = ('checkout', body.nodeId, tuple(body.sections or ()))
            try:
                result = entry.store._read_snapshot_analysis(entry.project_id, body.snapshotId,
                                                             read_description, description=key)
            except ExecutionPathError as error:
                raise StoreError(str(error), error.status) from error
            try:
                return checkout_description_page(result, session_id, body.snapshotId, body.nodeId,
                                                 body.cursor, body.limit)
            except DescriptionCursorError as error:
                raise StoreError(str(error), 409) from error

    @app.post('/api/checkout-sessions/{session_id}/health')
    def health(session_id: SessionId, body: HealthQuery, summaryOnly: bool = False):
        """
        Store the full private assessment before projecting a summary or limiting response size.

        Args:
            session_id: Temporary map owning the assessment and its snapshot.
            body: Source selection and analysis limits for this read.
            summaryOnly: Omit method rows without narrowing the assessment.
        Returns:
            Measured facts with responseTruncated set when delivery omits details.
        """
        with sessions.access(session_id) as entry:
            result = entry.health.assess(entry.project_id, body)
            entry.store.assert_snapshot(entry.project_id, result['snapshotId'])
            if summaryOnly:
                result = {key: value for key, value in result.items() if key != 'nodes'}
                result['responseMode'] = 'summary'
            return _bounded(session_id, result, on_overflow=compact_checkout_health)

    @app.post('/api/checkout-sessions/{session_id}/module-blocks')
    async def module_blocks(session_id: SessionId, body: ModuleBlocksInput, request: Request):
        """Keep the private lease until the worker has released the pinned graph."""
        def read(cancelled):
            """Use the host CPU budget but only the session's private store."""
            with sessions.access(session_id) as entry:
                page = read_blocks(entry.store, entry.project_id, body, cancelled, app.state.module_analysis.slots)
                return _bounded(session_id, page)

        return await run_module_request(request, read)

    @app.post('/api/checkout-sessions/{session_id}/architecture')
    def architecture(session_id: SessionId, body: ArchitectureOverviewInput):
        """Pin this private store while reading the common architecture; no permanent scope leaks."""
        if body.relatedProjectIds:
            raise StoreError('Private architecture cannot select permanent related repositories.', 422)
        with sessions.access(session_id) as entry:
            snapshots = entry.store.federation_snapshots(entry.project_id, body.snapshotId, [], architecture_only=True)
            try:
                view = build_overview(snapshots, body.snapshotId, body.visitedNodeIds,
                                      entry.project_id, body.discovery, code_offset=body.codeOffset,
                                      expected_code_revision=body.expectedCodeRevision)
            except ExecutionPathError as error:
                raise StoreError(str(error), error.status) from error
            entry.store.assert_snapshot(entry.project_id, body.snapshotId)
            return _bounded(session_id, overview_page(view, body))

    @app.get('/api/checkout-sessions/{session_id}/health/records/{record_id}/page')
    def record_page(session_id: SessionId, record_id: SessionId,
                    kind: str = Query(default='assessment', pattern='^(assessment|plan)$'),
                    offset: int = Query(default=0, ge=0, le=100000),
                    limit: int = Query(default=10, ge=1, le=20)):
        """Read only retained facts owned by this session, without a new source assessment."""
        with sessions.access(session_id) as entry:
            record = entry.health.records.read(entry.project_id, record_id, kind)
            return _bounded(session_id, checkout_record_page(session_id, record, record_id, kind, offset, limit))

    @app.post('/api/checkout-sessions/{session_id}/plan')
    def plan(session_id: SessionId, body: HealthPlanQuery):
        """Estimate from this session's baseline and drafts/ranges; never persist drafts to source."""
        with sessions.access(session_id) as entry:
            result = plan_changes(entry.health, entry.project_id, body)
            return _bounded(session_id, result, on_overflow=compact_checkout_plan)

    @app.post('/api/checkout-sessions/{session_id}/compare')
    def compare(session_id: SessionId, body: CheckoutComparison):
        """Compare immutable private assessments, rejecting an unrelated forecast baseline."""
        with sessions.access(session_id) as entry:
            records = entry.health.records
            before = records.read(entry.project_id, body.beforeAssessmentId)
            after = records.read(entry.project_id, body.afterAssessmentId)
            plan = records.read(entry.project_id, body.planId, 'plan') if body.planId else None
            if plan and plan['baselineAssessmentId'] != body.beforeAssessmentId:
                raise StoreError('Plan belongs to another baseline', 409)
            result = compare_assessments(before, after, identity_map=body.identityMap,
                                         plan=plan, locale=body.locale)
            if body.planId:
                result['planId'] = body.planId
                if plan is None:
                    result['planComparisonStatus'] = 'unavailable'
            if result.get('status') == 'unavailable':
                return _bounded(session_id, result)
            result['sourceScopeTruncated'] = bool(before.get('truncated') or after.get('truncated'))
            if body.detailSection:
                result = comparison_page({**result, 'checkoutSessionId': session_id}, body, budget=MAX_RESPONSE_BYTES)
                return _bounded(session_id, result)
            return _bounded(session_id, result, on_overflow=partial(comparison_page, query=body))
