"""Serve bounded regions of the complete Key Nodes layout for one saved snapshot."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from threading import Lock
from uuid import uuid4

from .key_map_dependencies import read_dependencies
from .key_map_layout import CELL, attach_preview, build_layout
from .key_map_overview import read_pattern_focus, read_pattern_overview
from .key_map_window_links import BOUNDARY_LIMIT, block_boundary_links, symbol_boundary_links
from .key_node_map import _STRUCTURAL
from .map_storage import KEY_MAP_INDEX, checked_path
from .progressive_map import _read_connection


ROW_LIMIT = 480
EDGE_LIMIT = 900
FILE_LANDMARK_LIMIT = 48


def _layout_metadata(path, identity):
    """Treat absent, obsolete or damaged sidecars as misses."""
    if path.is_file():
        try:
            with _read_connection(path) as db:
                row = db.execute('SELECT data FROM layout WHERE identity=?', (identity,)).fetchone()
                if row:
                    return json.loads(row[0])
        except (OSError, ValueError, sqlite3.Error):
            pass
    return None


def _block_rows(db, level, window):
    """Return blocks intersecting a view, in importance order when it is dense."""
    x, y, right, bottom = window
    return db.execute("""
        SELECT id,level,label,path,x,y,right-x,bottom-y,total,score,parent FROM blocks
        WHERE level=? AND x<=? AND right>=? AND y<=? AND bottom>=?
        ORDER BY score DESC,id LIMIT ?
    """, (level, right, x, bottom, y, ROW_LIMIT + 1)).fetchall()


def _blocks(rows):
    """Expose screen-independent geometry and shorten labels from large snapshots."""
    return [{'id': identifier, 'level': level, 'label': label[:220], 'file': path[:2048],
             'group': parent if level == 2 else identifier,
             'x': x, 'y': y, 'width': width, 'height': height, 'total': total, 'degree': degree}
            for identifier, level, label, path, x, y, width, height, total, degree, parent in rows]


def _file_landmarks(db, window, bounds):
    """Return the strongest file anchors whose centers fall inside the overview window."""
    x, y, right, bottom = window
    # At full width a sequential scan avoids visiting the same table pages in index order.
    full_width = x <= bounds['x'] and right >= bounds['x'] + bounds['width']
    table = 'blocks NOT INDEXED' if full_width else 'blocks'
    return _blocks(db.execute(f"""
        SELECT id,level,label,path,x,y,right-x,bottom-y,total,score,parent FROM {table}
        WHERE level=2 AND x<=?
          AND (x+right) BETWEEN ? AND ? AND (y+bottom) BETWEEN ? AND ? AND path<>'' AND score>0
        ORDER BY score DESC,total DESC,id LIMIT ?
    """, (right, 2 * x, 2 * right, 2 * y, 2 * bottom, FILE_LANDMARK_LIMIT)))


def _add_block_roots(db, blocks):
    """Attach the key symbol and its captured project identity to returned blocks."""
    if not blocks:
        return
    by_id = {block['id']: block for block in blocks}
    marks = ','.join('?' for _ in by_id)
    rows = db.execute(f"""
        SELECT r.block,p.x,p.y,
               coalesce(nullif(json_extract(n.data,'$.label'),''),n.id),f.parent,n.project,owner.label,
               json_extract(n.data,'$.kind')
        FROM block_roots r JOIN positions p ON p.ord=r.ordinal
        JOIN preview.nodes n ON n.ord=r.ordinal JOIN blocks f ON f.id=p.file
        JOIN blocks area ON area.id=f.parent JOIN blocks owner ON owner.id=area.parent
        WHERE r.block IN ({marks})
    """, tuple(by_id))
    for identifier, x, y, label, group, project_id, project_label, kind in rows:
        ownership = {'codeProjectId': project_id, 'colorProject': project_label}
        block = by_id[identifier]
        block.update(ownership)
        block['root'] = {'x': x, 'y': y, 'label': label[:220], 'kind': kind, 'group': group, **ownership}


def _overview_points(db, window, bounds, reached_blocks):
    """Sample one real file per viewport bin to keep the low-zoom points bounded."""
    x, y, right, bottom = window
    columns, rows = 28, 18
    table = 'blocks NOT INDEXED' if x <= bounds['x'] and right >= bounds['x'] + bounds['width'] else 'blocks'
    samples = db.execute(f"""
        WITH candidates AS (
            SELECT id,(x+right)*.5 AS cx,(y+bottom)*.5 AS cy FROM {table}
            WHERE level=2 AND path<>'' AND x<=? AND right>=? AND y<=? AND bottom>=?
        ), bins AS (
            SELECT min(id) AS id FROM candidates WHERE cx BETWEEN ? AND ? AND cy BETWEEN ? AND ?
            GROUP BY min({columns - 1},CAST((cx-?)*? AS INTEGER)),
                     min({rows - 1},CAST((cy-?)*? AS INTEGER))
        )
        SELECT b.id,(b.x+b.right)*.5,(b.y+b.bottom)*.5,b.parent,n.project,owner.label
        FROM bins JOIN blocks b ON b.id=bins.id
        JOIN blocks area ON area.id=b.parent JOIN blocks owner ON owner.id=area.parent
        JOIN block_roots r ON r.block=b.id JOIN preview.nodes n ON n.ord=r.ordinal
        ORDER BY b.id
    """, (right, x, bottom, y, x, right, y, bottom,
          x, columns / (right - x), y, rows / (bottom - y)))
    return [{'x': cx, 'y': cy, 'group': parent, 'codeProjectId': project_id, 'colorProject': project_label,
             'focused': identifier in reached_blocks}
            for identifier, cx, cy, parent, project_id, project_label in samples]


def _node(row):
    """Decode only the short fields needed for a visible point or code card."""
    ordinal, identifier, x, y, degree, center, payload, group, project_id, project_label = row
    data = json.loads(payload)
    return {'ord': ordinal, 'id': identifier, 'x': x, 'y': y, 'degree': degree, 'center': bool(center),
            'group': group, 'codeProjectId': project_id, 'colorProject': project_label,
            'label': str(data.get('label') or identifier)[:220], 'kind': str(data.get('kind') or '')[:100],
            'file': str(data.get('file') or data.get('source_file') or '')[:2048], 'line': data.get('line')}


_NODE_COLUMNS = 'p.ord,n.id,p.x,p.y,p.score,p.center,n.data,f.parent,n.project,owner.label'
_NODE_TABLES = """positions p JOIN preview.nodes n ON p.ord=n.ord JOIN blocks f ON f.id=p.file
                  JOIN blocks area ON area.id=f.parent JOIN blocks owner ON owner.id=area.parent"""


def _block_links(db, level, blocks):
    """Read the strongest aggregate links between the visible blocks."""
    if not blocks:
        return []
    ids = [block['id'] for block in blocks]
    marks = ','.join('?' for _ in ids)
    return [{'source': s, 'target': t, 'weight': weight} for s, t, weight in db.execute(f"""
        SELECT source,target,weight FROM links WHERE level=? AND source IN ({marks}) AND target IN ({marks})
        ORDER BY weight DESC,source,target LIMIT 300
    """, (level, *ids, *ids))]


def _connections(db, level, blocks, reached):
    """Combine ranked local links with a small set of real outward connections."""
    links = _block_links(db, level, blocks)
    boundary, anchors = block_boundary_links(db, level, blocks)
    links.extend(boundary)
    if reached is not None:
        for link in links:
            link['focused'] = link['source'] in reached and link['target'] in reached
    return links, anchors


def _visible_edges(db, nodes, focused):
    """Read direct edges only when both endpoints are in the returned window."""
    if not nodes:
        return [], False
    ids = {node['ord']: node['id'] for node in nodes}
    marks = ','.join('?' for _ in ids)
    if focused:
        exclusions = ','.join('?' for _ in _STRUCTURAL)
        order = f'ORDER BY (atlas_reached(source) AND atlas_reached(target) AND relation NOT IN ({exclusions})) DESC,ord'
    else:
        order = ''
    rows = db.execute(f"""
        SELECT source,target,json_extract(data,'$.relation') AS relation FROM preview.edges
        WHERE source IN ({marks}) AND target IN ({marks}) {order} LIMIT ?
    """, (*ids, *ids, *(_STRUCTURAL if focused else ()), EDGE_LIMIT + 1)).fetchall()
    return [{'source': ids[s], 'target': ids[t], 'relation': str(relation or '')[:100]}
            for s, t, relation in rows[:EDGE_LIMIT]], len(rows) > EDGE_LIMIT


def _density(db, table, where, parameters, window):
    """Summarize excess elements in bounded bins so a dense window still represents every area."""
    x, y, right, bottom = window
    step_x, step_y = (right - x) / 24, (bottom - y) / 18
    return [{'x': x + (ix + .5) * step_x, 'y': y + (iy + .5) * step_y, 'count': total}
            for ix, iy, total in db.execute(f"""
                SELECT CAST((x-?)/? AS INTEGER),CAST((y-?)/? AS INTEGER),count(*)
                FROM {table} WHERE {where} GROUP BY 1,2
            """, (x, step_x, y, step_y, *parameters))]


def read_window(db, level, window, cards, bounds, focus=None):
    """Read ranked points or visible code cards and the enclosing expert area outlines."""
    x, y, right, bottom = window
    level = ('projects', 'areas', 'files', 'symbols').index(level)
    surroundings = []
    for parent in range(min(level, 2)):
        frames = _blocks(_block_rows(db, parent, window)[:ROW_LIMIT])
        _add_block_roots(db, frames)
        surroundings.extend(frames)
    response = {'blocks': [], 'context': surroundings, 'nodes': [], 'edges': [], 'density': [], 'blockLinks': [],
                'fileLandmarks': [],
                'truncated': False, 'edgesTruncated': False}
    reached_blocks = focus[1] if focus else set()
    if focus:
        response['dependencyCount'] = focus[2]
    if level < 3:
        rows = _block_rows(db, level, window)
        response.update(blocks=_blocks(rows[:ROW_LIMIT]), truncated=len(rows) > ROW_LIMIT)
        _add_block_roots(db, response['blocks'])
        focus_blocks = reached_blocks if focus else None
        response['blockLinks'], response['blockEdgeAnchors'] = _connections(
            db, level, response['blocks'], focus_blocks)
        if level < 2:
            response['fileLandmarks'] = _file_landmarks(db, window, bounds)
            _add_block_roots(db, response['fileLandmarks'])
            response['landmarkLinks'], response['landmarkEdgeAnchors'] = _connections(
                db, 2, response['fileLandmarks'], focus_blocks)
            response['overviewPoints'] = _overview_points(db, window, bounds, reached_blocks)
        if focus:
            for block in (*response['blocks'], *response['fileLandmarks']):
                block['focused'] = block['id'] in reached_blocks
        if response['truncated']:
            response['density'] = _density(db, 'blocks', 'level=? AND x BETWEEN ? AND ? AND y BETWEEN ? AND ?',
                                           (level, x, right, y, bottom), window)
        return response
    # The point index also finds cards whose centers are just outside the screen.
    margin = CELL / 2 if cards else 0
    priority = ''
    if focus:
        reached = focus[0]
        db.create_function('atlas_reached', 1, lambda ordinal: reached[ordinal], deterministic=True)
        priority = 'atlas_reached(p.ord) DESC,'
    rows = db.execute(f"""
        SELECT {_NODE_COLUMNS} FROM {_NODE_TABLES}
        WHERE p.x BETWEEN ? AND ? AND p.y BETWEEN ? AND ?
        ORDER BY {priority} p.center DESC,p.score DESC,p.ord LIMIT ?
    """, (x - margin, right + margin, y - margin, bottom + margin, ROW_LIMIT + 1)).fetchall()
    nodes = [_node(row) for row in rows[:ROW_LIMIT]]
    edges, edges_truncated = _visible_edges(db, nodes, focus is not None)
    # Dense windows already carry incident edges from nearby nodes. A reverse search over
    # the full snapshot is reserved for sparse views, where an offscreen peer can be the only link.
    boundary_edges, anchors = symbol_boundary_links(db, nodes, focus[0] if focus else None,
                                                     include_incoming=len(edges) < BOUNDARY_LIMIT)
    if focus:
        members = {node['id'] for node in nodes if reached[node['ord']]}
        for node in nodes:
            node['focused'] = node['id'] in members
        for edge in edges:
            edge['focused'] = (edge['source'] in members and edge['target'] in members
                               and edge['relation'] not in _STRUCTURAL)
    response.update(nodes=nodes, edges=edges, boundaryEdges=boundary_edges, symbolEdgeAnchors=anchors,
                    truncated=len(rows) > ROW_LIMIT, edgesTruncated=edges_truncated)
    if response['truncated']:
        response['density'] = _density(db, 'positions', 'x BETWEEN ? AND ? AND y BETWEEN ? AND ?',
                                       (x, right, y, bottom), window)
    return response


def _neighbors(db, ordinal):
    """Find direct peers even when they are outside the visible window."""
    peers = []
    truncated = False
    for local, remote, direction in (('source', 'target', 'outgoing'), ('target', 'source', 'incoming')):
        rows = db.execute(f"""
            SELECT {remote},json_extract(data,'$.relation') FROM preview.edges
            WHERE {local}=? AND {remote}<>? LIMIT 41
        """, (ordinal, ordinal)).fetchall()
        truncated |= len(rows) > 40
        for peer, relation in rows[:40]:
            peers.append((peer, str(relation or '')[:100], direction))
    unique = dict.fromkeys(peer for peer, _, _ in peers)
    unique[ordinal] = None
    marks = ','.join('?' for _ in unique)
    by_ord = {row[0]: _node(row) for row in db.execute(f"""
        SELECT {_NODE_COLUMNS} FROM {_NODE_TABLES}
        WHERE p.ord IN ({marks})
    """, tuple(unique))}
    return {'node': by_ord.get(ordinal),
            'neighbors': [{'node': by_ord[peer], 'relation': relation, 'direction': direction}
                          for peer, relation, direction in peers if peer in by_ord],
            'truncated': truncated}


class KeyMapView:
    """Publish one layout per preview identity, keeping preparation off the registry lock."""

    def __init__(self, service):
        """Serialize sidecar preparation while leaving existing layouts readable."""
        self.service = service
        self.lock = Lock()
        self.focus_lock = Lock()

    def read(self, project, snapshot, *, level=None, window=None, cards=False, ordinal=None, root=None, pattern=False):
        """Resolve the canonical revision before opening any layout or window data."""
        return self.service.read_index(project, snapshot, lambda db, metadata, identity:
                                       self._view(db, metadata, identity, level, window, cards, ordinal, root, pattern))

    def _view(self, preview_db, metadata, identity, level, window, cards, ordinal, root, pattern):
        """Reuse the published layout or stage it atomically from the verified preview."""
        preview = Path(preview_db.execute('PRAGMA database_list').fetchone()[2])
        identity = f'{identity}:patterns-2'
        path = checked_path(preview.parent, KEY_MAP_INDEX, directory=False)
        layout = _layout_metadata(path, identity)
        if layout is None:
            with self.lock:
                layout = _layout_metadata(path, identity)
                if layout is None:
                    temporary = path.with_name(f'.{path.name}.{uuid4().hex}.tmp')
                    try:
                        with closing(sqlite3.connect(temporary, uri=True)) as db:
                            build_layout(db, preview, identity, metadata)
                        os.replace(temporary, path)
                    finally:
                        temporary.unlink(missing_ok=True)
                    layout = _layout_metadata(path, identity)
        if layout is None:
            raise ValueError('Key map layout unavailable')
        if level is None and ordinal is None and not pattern:
            return layout
        with _read_connection(path) as db:
            focus = None
            if root is not None:
                with self.focus_lock:
                    focus = read_dependencies(path, preview, identity, root)
            if pattern:
                result = read_pattern_overview(db) if focus is None else read_pattern_focus(db, focus, root)
                return {'snapshotId': metadata['snapshotId'], **result}
            attach_preview(db, preview)
            if ordinal is not None:
                result = _neighbors(db, ordinal)
            else:
                result = read_window(db, level, window, cards, layout['bounds'], focus)
            return {'snapshotId': metadata['snapshotId'], **result}
