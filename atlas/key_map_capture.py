"""Build independent views from bounded selections in an immutable map index."""

from itertools import pairwise
import json
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .key_map_dependencies import DependencyDirection
from .key_map_walk import MAX_DEPTH, VIEW_LIMIT
from .key_node_map import _STRUCTURAL
from .store import StoreError


Ordinal = Annotated[int, Field(strict=True, ge=0, le=2**53-1)]
EDGE_LIMIT = 3000


class JourneyInput(BaseModel):
    """Either a recorded sequence of clicks or a trace recalculated on the captured revision."""

    model_config = ConfigDict(extra='forbid')
    snapshotId: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=200)
    ordinals: list[Ordinal] | None = Field(default=None, min_length=1, max_length=VIEW_LIMIT)
    dependencyRoot: Ordinal | None = None
    dependencyTarget: Ordinal | None = None
    dependencyDirection: DependencyDirection = 'outgoing'
    dependencyDepth: int | None = Field(default=None, strict=True, ge=0, le=MAX_DEPTH)

    @model_validator(mode='after')
    def validate_source(self):
        """Disallow mixed selections so client metadata cannot describe a different traversal."""
        if not self.title.strip():
            raise ValueError('A title is required')
        if self.ordinals is None:
            if self.dependencyRoot is None:
                raise ValueError('A root is required')
        elif self.model_fields_set.intersection({
            'dependencyRoot', 'dependencyTarget', 'dependencyDepth', 'dependencyDirection'
        }):
            raise ValueError('Choose a recorded sequence or a computed traversal')
        return self


def _capture_edges(db, by_ord, order, kind, direction):
    """Fetch real edges only. Manual steps can follow an incoming or a structural link."""
    wanted = set()
    for a, b in pairwise(order):
        if a == b:
            raise StoreError('Выберите разные узлы для каждого перехода.', 400)
        if kind == 'visited':
            wanted.add((min(a, b), max(a, b)))
        elif kind == 'path':
            wanted.add((a, b) if direction == 'outgoing' else (b, a))
    # Restrict a chain to its steps, even if the induced subgraph has shortcuts.
    if kind == 'neighborhood':
        pairs = [(a, b) for a in by_ord for b in by_ord if a != b]
    elif kind == 'visited':
        pairs = sorted(wanted | {(b, a) for a, b in wanted})
    else:
        pairs = sorted(wanted)
    rows = db.execute("""
        SELECT e.source,e.target,e.data FROM json_each(?) p
        CROSS JOIN edges e INDEXED BY edges_by_endpoints
        ON e.source=json_extract(p.value,'$[0]') AND e.target=json_extract(p.value,'$[1]')
    """, (json.dumps(pairs),))
    edges = []
    missing = wanted.copy()
    for a, b, data in rows:
        edge = json.loads(data)
        if kind != 'visited' and edge.get('relation') in _STRUCTURAL:
            continue
        if len(edges) >= EDGE_LIMIT:
            raise StoreError('В представлении слишком много связей. Сократите выборку.', 400)
        missing.discard((min(a, b), max(a, b)) if kind == 'visited' else (a, b))
        edges.append(dict(edge, source=by_ord[a]['id'], target=by_ord[b]['id']))
    if missing:
        raise StoreError('Указанные шаги не соединены в этом снимке.', 400)
    return edges


def _capture(db, metadata, focus, body):
    """Keep the visited order separately from the unique set of cards used by the layout."""
    if body.ordinals is not None:
        kind, order = 'visited', body.ordinals
    else:
        if focus.status != 'found' or not (focus.count or focus.ordinals):
            raise StoreError('Нет подтверждённого пути для сохранения.', 400)
        if focus.count >= VIEW_LIMIT:
            raise StoreError('Вид вмещает до 120 узлов. Уменьшите глубину или выберите цель.', 400)
        kind = 'path' if body.dependencyTarget is not None else 'neighborhood'
        order = focus.ordinals
    unique = list(dict.fromkeys(order))
    rows = db.execute("""
        SELECT ord,id,community,project,data FROM nodes WHERE ord IN (SELECT value FROM json_each(?))
    """, (json.dumps(unique),))
    by_ord = {}
    for ordinal, identifier, community, project, data in rows:
        by_ord[ordinal] = dict(json.loads(data), id=identifier, community=community, codeProjectId=project)
    if len(by_ord) != len(unique):
        raise StoreError('Узел отсутствует в этом снимке.', 404)
    edges = _capture_edges(db, by_ord, order, kind, body.dependencyDirection)
    nodes = [by_ord[o] for o in unique]
    journey = {'kind': kind, 'direction': None if kind == 'visited' else body.dependencyDirection,
               'depth': body.dependencyDepth, 'nodeIds': [by_ord[o]['id'] for o in order]}
    owners = list({n['codeProjectId'] for n in nodes if n['codeProjectId']})
    projects = [json.loads(row[0]) for row in db.execute("""
        SELECT p.value FROM overview o, json_each(o.data,'$.codeProjects') p
        WHERE json_extract(p.value,'$.id') IN (SELECT value FROM json_each(?))
    """, (json.dumps(owners),))]
    return {'nodes': nodes, 'edges': edges, 'codeProjects': projects, 'metadata': metadata}, journey


def save_journey(store, views, key_map, project_id, body):
    """Resolve against the saved preview, then recheck the snapshot while publishing the view."""
    graph, journey = key_map.read(
        project_id, body.snapshotId, root=body.dependencyRoot, direction=body.dependencyDirection,
        depth=body.dependencyDepth, target=body.dependencyTarget,
        capture=lambda db, metadata, focus: _capture(db, metadata, focus, body))
    request = {'snapshotId': body.snapshotId, 'projectId': project_id, 'title': body.title,
               'depth': 0, 'nodeIds': list(dict.fromkeys(journey['nodeIds']))}
    with store.lock:
        store.assert_snapshot(project_id, body.snapshotId)
        project = store._project(project_id)
        path = Path(project.get('path') or project.get('name') or project_id)
        return views.create(path, graph, request, journey=journey)
