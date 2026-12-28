"""Read a bounded dependency scene and link each particle to the complete spatial index."""

from json import dumps


POINT_LIMIT = 1024
EDGE_LIMIT = 8192
PROJECT_LIMIT = 128


def capture_pattern_files(db):
    """Rank the file sample once per layout so a click never reranks the repository."""
    db.execute('CREATE TABLE pattern_files (position INTEGER PRIMARY KEY, block INTEGER, owner INTEGER, rank INTEGER)')
    # One extra row detects a truncated sample. Preserve the same order for the
    # simulation, dependency projections and files split across several areas.
    db.execute("""
        INSERT INTO pattern_files (block,owner,rank)
        WITH fragments AS (
            SELECT b.id,b.path,b.total,b.score,b.parent,a.parent AS project,
                   row_number() OVER (PARTITION BY a.parent,b.path ORDER BY b.score DESC,b.total DESC,b.id) AS fragment
            FROM blocks b JOIN blocks a ON a.id=b.parent
            WHERE b.level=2
        ), ranked AS (
            SELECT *,
                   row_number() OVER (PARTITION BY project ORDER BY path<>'' DESC,score DESC,total DESC,id) AS rank,
                   row_number() OVER (PARTITION BY parent ORDER BY path<>'' DESC,score DESC,total DESC,id) AS area_rank
            FROM fragments WHERE fragment=1
        ), spread AS (
            SELECT *,row_number() OVER (ORDER BY area_rank,rank,score DESC,total DESC,id) AS sample
            FROM ranked
        )
        SELECT id,project,rank FROM spread
        ORDER BY rank<>1,sample>?,score DESC,total DESC,id LIMIT ?
    """, (POINT_LIMIT // 3, POINT_LIMIT + 1))


def read_pattern_overview(db):
    """Capture bounded particles, their indexed roots and dependencies for simulation."""
    rows = db.execute("""
        SELECT b.id,b.level,b.label,b.path,b.x,b.y,b.right-b.x,b.bottom-b.y,b.total,b.score,
               p.owner,owner.label,p.rank,r.ordinal
        FROM pattern_files p JOIN blocks b ON b.id=p.block JOIN blocks owner ON owner.id=p.owner
        JOIN block_roots r ON r.block=b.id ORDER BY p.position
    """).fetchall()
    files, groups, indexes = [], [], {}
    for row in rows[:POINT_LIMIT]:
        identifier, level, name, path, x, y, width, height, total, score, project, label, rank, ordinal = row
        # The physics engine keeps one pigment grid per project. Preserve ownership in each point.
        key = project if project in indexes or len(groups) < PROJECT_LIMIT - 1 else 0
        if key not in indexes:
            indexes[key] = len(groups)
            groups.append({'id': str(key), 'label': label[:220] if key else 'Другие проекты'})
        block = {'id': identifier, 'level': level, 'label': name[:220], 'file': path[:2048], 'rootOrdinal': ordinal,
                 'x': x, 'y': y, 'width': width, 'height': height, 'total': total, 'degree': score}
        files.append({'g': indexes[key], 'block': block, 'project': label[:220], 'root': rank == 1})
    file_indexes = {file['block']['id']: index for index, file in enumerate(files)}
    if not file_indexes:
        return {'files': [], 'groups': [], 'edges': [], 'links': [], 'truncated': False}
    edges = db.execute("""
        WITH selected AS MATERIALIZED (SELECT value FROM json_each(?))
        SELECT source,target,weight FROM links
        WHERE level=2 AND source IN selected AND target IN selected
        ORDER BY weight DESC,source,target LIMIT ?
    """, (dumps(list(file_indexes)), EDGE_LIMIT + 1)).fetchall()
    # Project chemistry also sees dependencies between files omitted from the overview.
    links = {}
    for source, target, weight in db.execute('SELECT source,target,weight FROM links WHERE level=0'):
        a, b = indexes.get(source, indexes.get(0)), indexes.get(target, indexes.get(0))
        if a is None or b is None or a == b:
            continue
        pair = (min(a, b), max(a, b))
        links[pair] = links.get(pair, 0) + weight
    return {'files': files, 'groups': groups,
            'edges': [[file_indexes[a], file_indexes[b], weight] for a, b, weight in edges[:EDGE_LIMIT]],
            'links': [[a, b, weight] for (a, b), weight in sorted(links.items(), key=lambda item: (-item[1], item[0]))],
            'truncated': len(rows) > POINT_LIMIT or len(edges) > EDGE_LIMIT}


def read_pattern_focus(db, focus, ordinal):
    """Project reached file fragments onto the existing particles without sending new geometry."""
    reached, count = focus.blocks, focus.count
    if not reached:
        return {'focusedFiles': [], 'dependencyCount': count}
    sample = {(owner, path): block for owner, path, block in db.execute("""
        SELECT p.owner,b.path,p.block FROM pattern_files p JOIN blocks b ON b.id=p.block
        WHERE p.position <= ?
    """, (POINT_LIMIT,))}
    rows = db.execute("""
        SELECT b.id,a.parent,b.path FROM json_each(?) AS r
        JOIN blocks b ON b.id=r.value AND b.level=2 JOIN blocks a ON a.id=b.parent
    """, (dumps(list(reached)),))
    projected = {file: sample[(owner, path)] for file, owner, path in rows if (owner, path) in sample}
    source = db.execute("""
        SELECT a.parent,b.path FROM positions p
        JOIN blocks b ON b.id=p.file JOIN blocks a ON a.id=b.parent WHERE p.ord=?
    """, (ordinal,)).fetchone()
    result = {'focusedFiles': sorted(set(projected.values())), 'dependencyCount': count, 'rootFile': sample.get(source)}
    if focus.block_pairs is not None:
        # Different layout fragments may refer to the same overview particle.
        edges = set()
        for a, b in focus.block_pairs:
            if a in projected and b in projected and projected[a] != projected[b]:
                edges.add(tuple(sorted((projected[a], projected[b]))))
        result['focusedFileEdges'] = sorted(edges)
    return result
