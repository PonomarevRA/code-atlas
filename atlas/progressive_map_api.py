"""HTTP routes for the default grouping's compact map projections."""
from typing import Literal

from fastapi import Query

from .call_map import CallMap
from .grouping_providers import DEFAULT_ALGORITHM
from .key_map_dependencies import DependencyDirection
from .key_map_capture import JourneyInput, save_journey
from .key_map_source import CallSourceInput, call_source
from .key_map_walk import MAX_DEPTH
from .key_map_view import KeyMapView
from .key_node_map import read_key_node_map
from .progressive_map import ProgressiveMap
from .store import StoreError


def register_progressive_map_routes(app, store):
    """Register a snapshot-pinned overview and scoped node pages."""
    service = ProgressiveMap(store)
    key_map = KeyMapView(service)

    def check_algorithm(algorithm):
        """Reject grouping variants handled by the existing full map."""
        if algorithm != DEFAULT_ALGORITHM:
            raise StoreError('Обзор доступен для стандартной группировки.', 400)

    @app.get('/api/projects/{project_id}/map-overview')
    def map_overview(project_id: str, snapshotId: str = Query(min_length=1, max_length=128),
                     algorithm: str = DEFAULT_ALGORITHM):
        """Read the project and group overview for the current exact revision."""
        check_algorithm(algorithm)
        return service.read(project_id, snapshotId)

    @app.get('/api/projects/{project_id}/map-group')
    def map_group(project_id: str, snapshotId: str = Query(min_length=1, max_length=128),
                  algorithm: str = DEFAULT_ALGORITHM,
                  groupId: str | None = Query(default=None, min_length=1, max_length=512),
                  projectScope: str | None = Query(default=None, min_length=1, max_length=512),
                  offset: int = Query(default=0, ge=0, le=2_000_000),
                  limit: int = Query(default=100, ge=1, le=200)):
        """Read a bounded page from a group or subproject of that revision."""
        check_algorithm(algorithm)
        if groupId is None and projectScope is None:
            raise StoreError('Укажите группу или подпроект.', 400)
        return service.read(project_id, snapshotId, (groupId, projectScope, offset, limit))

    @app.get('/api/projects/{project_id}/map-centers')
    def map_centers(project_id: str, snapshotId: str = Query(min_length=1, max_length=128),
                    projectScope: str = Query(default='', max_length=512),
                    folder: str = Query(default='', max_length=1024), dataOnly: bool = False):
        """Return well-connected entities inside a captured project or folder."""
        if folder and any(part in ('', '.', '..') or '\\' in part for part in folder.split('/')):
            raise StoreError('Укажите путь папки относительно репозитория.', 400)
        return service.read_index(project_id, snapshotId, lambda db, _metadata, _identity:
                                  read_key_node_map(db, snapshotId, projectScope, folder, dataOnly))

    @app.get('/api/projects/{project_id}/map-key-layout')
    def map_key_layout(project_id: str, snapshotId: str = Query(min_length=1, max_length=128)):
        """Prepare the complete spatial index and return its bounds for camera fitting."""
        return key_map.read(project_id, snapshotId)

    @app.get('/api/projects/{project_id}/map-key-path')
    def map_key_path(
        project_id: str, snapshotId: str = Query(min_length=1, max_length=128),
        dependencyRoot: int = Query(ge=0, le=2**53-1),
        dependencyTarget: int = Query(ge=0, le=2**53-1),
        dependencyDirection: DependencyDirection = 'outgoing',
        dependencyDepth: int | None = Query(default=None, ge=0, le=MAX_DEPTH),
        includeSteps: bool = False,
    ):
        """Find a shortest chain between two ordinals in the selected snapshot.

        Set includeSteps to add directed relations and verified static call sites.
        A depth or traversal budget stop remains distinct from a disconnected graph.
        """
        return key_map.read(project_id, snapshotId, root=dependencyRoot, direction=dependencyDirection,
                            depth=dependencyDepth, target=dependencyTarget, include_steps=includeSteps)

    @app.post('/api/projects/{project_id}/map-key-source')
    def map_key_source(project_id: str, body: CallSourceInput):
        """Read a small excerpt for a previously returned static call location.

        Supply the snapshot, edge ordinal, caller ID, line and file hash. The API
        rejects stale coordinates and never takes a client-supplied file path.
        """
        return call_source(service, project_id, body)

    @app.post('/api/projects/{project_id}/map-key-view')
    def map_key_view(project_id: str, body: JourneyInput):
        """Save an independently readable chain or neighborhood from a current snapshot."""
        return {'view': save_journey(store, app.state.agent_views, key_map, project_id, body)}

    @app.get('/api/projects/{project_id}/map-key-pattern')
    def map_key_pattern(
        project_id: str, snapshotId: str = Query(min_length=1, max_length=128),
        dependencyRoot: int | None = Query(default=None, ge=0, le=2**53-1),
        dependencyDirection: DependencyDirection = 'outgoing',
        dependencyDepth: int | None = Query(default=None, ge=0, le=MAX_DEPTH),
        dependencyTarget: int | None = Query(default=None, ge=0, le=2**53-1),
    ):
        """
        Return the file scene for project_id at snapshotId, or focus its existing particles.

        With a dependencyRoot ordinal, dependencyDirection selects outgoing dependencies
        or incoming dependents. The count excludes the root. A stale snapshot returns 409.
        """
        return key_map.read(project_id, snapshotId, pattern=True, root=dependencyRoot, direction=dependencyDirection,
                            depth=dependencyDepth, target=dependencyTarget)

    @app.get('/api/projects/{project_id}/map-key-window')
    def map_key_window(
        project_id: str, snapshotId: str = Query(min_length=1, max_length=128), *,
        level: Literal['projects', 'areas', 'files', 'symbols'],
        x: float = Query(ge=-1e9, le=1e9), y: float = Query(ge=-1e9, le=1e9),
        right: float = Query(ge=-1e9, le=1e9), bottom: float = Query(ge=-1e9, le=1e9),
        cards: bool = False,
        dependencyRoot: int | None = Query(default=None, ge=0, le=2**53-1),
        dependencyDirection: DependencyDirection = 'outgoing',
        dependencyDepth: int | None = Query(default=None, ge=0, le=MAX_DEPTH),
        dependencyTarget: int | None = Query(default=None, ge=0, le=2**53-1),
    ):
        """
        Return one level of project_id at snapshotId within (x, y, right, bottom) in world units.

        Set cards to include overlapping symbols. With a dependencyRoot ordinal,
        dependencyDirection selects outgoing dependencies or incoming dependents
        across the entire snapshot. Invalid bounds return 400 and a stale snapshot returns 409.
        """
        if right - x < 1e-4 or bottom - y < 1e-4:
            raise StoreError('Некорректная область карты.', 400)
        return key_map.read(project_id, snapshotId, level=level, window=(x, y, right, bottom),
                            cards=cards, root=dependencyRoot, direction=dependencyDirection,
                            depth=dependencyDepth, target=dependencyTarget)

    @app.get('/api/projects/{project_id}/map-key-neighbors')
    def map_key_neighbors(project_id: str, snapshotId: str = Query(min_length=1, max_length=128),
                          ordinal: int = Query(ge=0, le=2**53-1)):
        """
        Return up to 40 direct links per direction for ordinal in project_id at snapshotId.

        truncatedDirections names the sides with more rows. A stale snapshot returns 409.
        """
        return key_map.read(project_id, snapshotId, ordinal=ordinal)

    @app.get('/api/projects/{project_id}/map-calls')
    def map_calls(
        project_id: str, snapshotId: str = Query(min_length=1, max_length=128),
        ordinal: int | None = Query(default=None, ge=0, le=2**53-1),
        query: str = Query(default='', max_length=160),
        offset: int = Query(default=0, ge=0, le=2**31-1),
        incoming: int = Query(default=0, ge=0, le=2**31-1),
        outgoing: int = Query(default=0, ge=0, le=2**31-1),
        direction: Literal['both', 'incoming', 'outgoing'] = 'both',
        explain: bool = False,
    ):
        """Read static callers and callees, or search call endpoints by literal name or path.

        Omit ordinal for entry points. Offsets count distinct symbols, starting at zero.
        Set explain to include the plan and elapsed time within the verified call projection.
        Each result is pinned to snapshotId. A changed snapshot returns 409.
        """
        return key_map.read(project_id, snapshotId,
                            calls=CallMap(ordinal, query, offset, incoming, outgoing, direction, explain))
