"""Small private-checkout projections shared by HTTP and MCP."""

from hashlib import sha256
from threading import BoundedSemaphore
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..analysis_diagnostics import issue_sample
from ..source_provenance import source_provenance
from ..source_viewer import SourceError, _read_regular_file, _source_path
from ..store import StoreError
from ..test_coverage import TestCoverageError, analyze_test_coverage
from ..test_coverage_mcp import project_test_coverage


class Locator(BaseModel):
    """Client coordinates are assertions only. The snapshot chooses the actual source path."""
    model_config = ConfigDict(extra='forbid', strict=True)
    nodeId: str = Field(min_length=1, max_length=1024)
    file: str = Field(min_length=1, max_length=2000)
    line: int = Field(ge=1)
    sourceHash: str = Field(pattern=r'^[a-f0-9]{64}$')


class ReadingRoute(BaseModel):
    """Explicit reader selection in display order. A sequence does not imply calls."""
    model_config = ConfigDict(extra='forbid', strict=True)
    version: Literal[1]
    projectId: str = Field(min_length=1, max_length=128)
    snapshotId: str = Field(min_length=1, max_length=128)
    steps: list[Locator] = Field(min_length=1, max_length=8)


class BriefQuery(BaseModel):
    """Pin one page or validate an explicit handoff against the destination revision."""
    model_config = ConfigDict(extra='forbid', strict=True)
    snapshotId: str = Field(min_length=1, max_length=128)
    offset: int = Field(default=0, ge=0, le=100000)
    route: ReadingRoute | None = None


class TestsQuery(BaseModel):
    """Request a read-only page of static evidence, with optional report counters."""
    model_config = ConfigDict(extra='forbid', strict=True)
    snapshotId: str = Field(min_length=1, max_length=128)
    nodeId: str | None = Field(default=None, min_length=1, max_length=1024)
    section: Literal['summary', 'tests', 'conditions', 'candidates'] = 'summary'
    query: str = Field(default='', max_length=500)
    offset: int = Field(default=0, ge=0, le=100000)
    limit: int = Field(default=12, ge=1, le=40)
    analysisId: str | None = Field(default=None, min_length=1, max_length=128)


def _verify_steps(root, graph, route, revision):
    """Match all locators or reject the route. Read at most eight unique 1 MiB sources."""
    wanted = {step.nodeId for step in route.steps}
    selected = {}
    for node in graph['nodes']:
        identifier = node['id']
        if identifier in wanted:
            if identifier in selected:
                raise StoreError('Ambiguous route node.', 409)
            selected[identifier] = node
    hashes = {}
    steps = []
    for step in route.steps:
        node = selected.get(step.nodeId)
        if not node or node.get('line') != step.line or (node.get('file') or node.get('source_file')) != step.file:
            raise StoreError('Route location changed. Reopen the source map.', 409)
        try:
            base, relative = _source_path(root, node)
            if relative.as_posix() != step.file:
                raise StoreError('Route file mismatch.', 409)
            if step.file not in hashes:
                hashes[step.file] = sha256(_read_regular_file(base, relative)).hexdigest()
        except SourceError as error:
            raise StoreError('Cannot verify route source.', 409) from error
        digest = hashes[step.file]
        provenance = source_provenance(graph, node, {'sourceByteHash': digest}, revision)
        if digest != step.sourceHash or provenance['status'] != 'match':
            raise StoreError('Route source changed or lacks a captured hash.', 409)
        steps.append({**step.model_dump(), 'label': str(node.get('label', ''))[:180]})
    return {'originSnapshotId': route.snapshotId, 'destinationSnapshotId': revision,
            'revisionChanged': route.snapshotId != revision, 'steps': steps,
            'status': 'verified-locations', 'order': 'reader-selection', 'runtimeStatus': 'unknown'}


def checkout_brief(entry, body):
    """Return bounded navigation facts from this private store, never a permanent map."""
    project = entry.project_id
    if body.route and body.route.projectId != project:
        raise StoreError('Route belongs to a different project.', 409)
    data = entry.store.project_overview(project, body.snapshotId)
    if not data['snapshot']['available']:
        raise StoreError('Snapshot unavailable. Check get_checkout_map.', 409)
    areas = data['areas'] + data.get('moreAreas', [])
    page = []
    for area in areas[body.offset:body.offset + 8]:
        page.append({key: area[key] for key in ('title', 'role', 'responsibility', 'nodeCount', 'fileCount', 'path')
                     if key in area})
    end = body.offset + len(page)
    result = {key: data[key] for key in ('projectId', 'snapshotId', 'analysisStatus', 'purpose',
              'coverage', 'suggestedStarts', 'readingNotes', 'integrationShadow', 'languageAnalysis', 'entrypointDiscovery', 'limitations') if key in data}
    result['coverage'] = {**result.get('coverage', {}), **issue_sample(data.get('diagnostics') or {})}
    result.update(areas=page, offset=body.offset, nextOffset=end if end < len(areas) else None,
                  availableAreas=len(areas), sourceKind='snapshot', runtimeStatus='unknown',
                  nextTools=['search_checkout_nodes', 'describe_checkout_node',
                             'get_checkout_position_dependencies', 'get_checkout_test_coverage',
                             'prepare_checkout_test_feedback'])
    if result.get('languageAnalysis'):
        result['nextTools'].append('search_checkout_file')
    if result.get('integrationShadow', {}).get('hypothesisCount'):
        result['nextTools'].append('read_checkout_integration_candidates')
    if body.route:
        def verify(root, graph):
            """Re-check even identical revision IDs against live file bytes."""
            return _verify_steps(root, graph, body.route, body.snapshotId)
        result['route'] = entry.store._read_snapshot_analysis(project, body.snapshotId, verify)
    entry.store.assert_snapshot(project, body.snapshotId)
    return result


_COVERAGE_SLOTS = BoundedSemaphore(2)


def checkout_tests(entry, body):
    """Analyze the private checkout only. Report links and test declarations are distinct."""
    if body.offset and not body.analysisId:
        raise StoreError('Continue with the original analysisId.', 409)
    if not _COVERAGE_SLOTS.acquire(blocking=False):
        raise StoreError('Two coverage analyses are running. Retry shortly.', 429)
    try:
        def project_page(root, graph):
            """Limit the result before detaching it from the pinned graph."""
            if body.section == 'candidates':
                from .test_locations import candidate_page
                return candidate_page(entry.project_id, graph, body)
            data = analyze_test_coverage(root, graph, body.snapshotId, body.nodeId)
            data['projectId'] = entry.project_id
            filters = body.model_dump(exclude={'snapshotId', 'nodeId'})
            page = project_test_coverage(data, filters, 'http://127.0.0.1')
            # The permanent coverage page cannot read a private session.
            page.pop('coverageUrl', None)
            return page
        return entry.store._read_snapshot_analysis(entry.project_id, body.snapshotId, project_page)
    except TestCoverageError as error:
        raise StoreError(str(error), error.status) from error
    except ValueError as error:
        raise StoreError(str(error), 409) from error
    finally:
        _COVERAGE_SLOTS.release()
