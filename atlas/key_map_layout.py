"""Prepare spatial coordinates for a complete saved map from its compact preview."""

from collections import defaultdict
from math import ceil, isqrt
from pathlib import Path

from .key_node_map import _STRUCTURAL
from .key_map_overview import capture_pattern_files
from .key_map_patterns import project_offsets
from .progressive_map import _encode

CELL = 240


def _pack(items, gap):
    """Place ranked rectangles in rows, using their combined area to set the row width."""
    if not items:
        return 1, 1, []
    width = max(max(w for _, w, _ in items), ceil(sum((w + gap) * (h + gap) for _, w, h in items) ** .5))
    x = y = height = used = 0
    placed = []
    for item, w, h in items:
        if x and x + w > width:
            x, y, height = 0, y + height + gap, 0
        placed.append((item, x, y, w, h))
        height = max(height, h)
        used = max(used, x + w)
        x += w + gap
    return used, y + height, placed


def _spiral(index):
    """Map a rank to an integer cell, starting at the center and filling square rings."""
    if index == 0:
        return 0, 0
    ring = (isqrt(index) + 1) // 2
    offset = index - (2 * ring - 1) ** 2
    side, step = divmod(offset, 2 * ring)
    return ((ring, 1 - ring + step), (ring - 1 - step, ring),
            (-ring, ring - 1 - step), (-ring + 1 + step, -ring))[side]


def _folder_owner(path, depth):
    """Use a relative folder as a layout key only. Never infer ownership from a host path."""
    if not path or path.startswith('/') or ':' in path or '\x00' in path:
        return 'unknown'
    parts = path.split('/')
    if '..' in parts:
        return 'unknown'
    parts = [part for part in parts if part and part != '.']
    if not parts:
        return 'unknown'
    return 'folder:' + '/'.join(parts[:-1][:depth]) if len(parts) > 1 else 'root'


def _group_unassigned(db):
    """Refine only a dominant directory, once per distinct path rather than per symbol."""
    db.create_function('folder_owner', 2, _folder_owner, deterministic=True)
    db.executescript("""
        CREATE TEMP TABLE folders (path TEXT PRIMARY KEY, owner TEXT) WITHOUT ROWID;
        INSERT OR IGNORE INTO folders(path) SELECT path FROM subjects WHERE project='';
        UPDATE folders SET owner=folder_owner(path, 1);
    """)
    # A common source prefix should not recreate a single island. Stop at a useful
    # split, or after four levels even when a generated tree has a very long prefix.
    total = db.execute('SELECT count(*) FROM folders').fetchone()[0]
    if not total:
        db.execute('DROP TABLE folders')
        return
    for depth in range(2, 5):
        dominant = db.execute("""
            SELECT owner FROM folders WHERE owner LIKE 'folder:%'
            GROUP BY owner HAVING count(*) > ?
        """, (max(127, total // 2),)).fetchone()
        if not dominant:
            break
        db.execute('UPDATE folders SET owner=folder_owner(path, ?) WHERE owner=?', (depth, dominant[0]))
    db.execute("""
        UPDATE subjects SET project=f.owner FROM folders f
        WHERE subjects.project='' AND subjects.path=f.path
    """)
    db.execute('DROP TABLE folders')


def _owner_title(key, projects):
    """Keep real project titles distinct from fallback folders, including equal names."""
    if key.startswith('project:'):
        project = key.removeprefix('project:')
        return projects.get(project) or project
    if key.startswith('folder:'):
        return key.removeprefix('folder:')[:219] + '/'
    return 'Файлы в корне' if key == 'root' else 'Вне подпроектов'


def _capture_subjects(db):
    """
    Index incoming semantic links and rank distinct neighbors for the layout.

    db stages this snapshot with its preview attached read-only. Only the reverse
    lookup survives publication. The temporary undirected pairs drive layout scores.
    """
    marks = ','.join('?' for _ in _STRUCTURAL)
    # The preview indexes source first. Store only distinct ordinals for reverse walks
    # and reuse the filtered rows so layout preparation decodes each relation once.
    db.execute('CREATE TABLE incoming_edges (target INTEGER, source INTEGER, PRIMARY KEY(target,source)) WITHOUT ROWID')
    db.execute(f"""
        INSERT OR IGNORE INTO incoming_edges SELECT target,source FROM preview.edges
        WHERE source <> target AND json_extract(data, '$.relation') NOT IN ({marks})
    """, _STRUCTURAL)
    db.execute('CREATE TEMP TABLE pairs (a,b,PRIMARY KEY(a,b)) WITHOUT ROWID')
    db.execute("""
        INSERT OR IGNORE INTO pairs SELECT min(source,target),max(source,target) FROM incoming_edges
    """)
    db.execute('CREATE TEMP TABLE degrees (node INTEGER PRIMARY KEY, total INTEGER NOT NULL)')
    db.execute("""
        INSERT INTO degrees
        WITH adjacent AS (
            SELECT a AS node FROM pairs UNION ALL SELECT b FROM pairs
        )
        SELECT node, count(*) FROM adjacent GROUP BY node
    """)
    db.execute("""
        CREATE TEMP TABLE subjects AS
        SELECT n.ord, CASE WHEN coalesce(n.project,'') IN ('', '__unassigned__') THEN ''
                           ELSE 'project:' || n.project END AS project,
               coalesce(n.community, '') AS area,
               replace(coalesce(nullif(json_extract(n.data,'$.file'),''),json_extract(n.data,'$.source_file'),''),
                       char(92), '/') AS path,
               coalesce(d.total,0) AS score
        FROM preview.nodes n LEFT JOIN degrees d ON d.node=n.ord
    """)
    _group_unassigned(db)
    db.executescript("""
        CREATE INDEX subjects_by_file ON subjects(project, area, path, score DESC, ord);
        CREATE TEMP TABLE files AS
        SELECT project, area, path, count(*) AS total, max(score) AS score
        FROM subjects GROUP BY project, area, path;
        CREATE INDEX files_by_area ON files(project, area, score DESC, path);
    """)


def _labels(db, section):
    """Read the existing expert-area labels without loading preview nodes into Python."""
    return dict(db.execute("""
        SELECT json_extract(item.value,'$.id'), json_extract(item.value,'$.label')
        FROM preview.overview, json_each(overview.data, ?) AS item
    """, (f'$.{section}',)))


def _area_plans(db):
    """Measure file rectangles and retain only their positions and identifiers."""
    plans = defaultdict(list)
    db.execute('CREATE TEMP TABLE file_positions (file INTEGER PRIMARY KEY, x, y, width, height)')
    areas = db.execute('SELECT project, area, sum(total), max(score) FROM files GROUP BY project, area')
    for project, area, total, score in areas:
        files = []
        for file_id, count in db.execute(
                'SELECT rowid,total FROM files WHERE project=? AND area=? ORDER BY score DESC,path', (project, area)):
            span = 2 * ((isqrt(count - 1) + 1) // 2) + 1
            files.append((file_id, span + 2, span + 2))
        width, height, boxes = _pack(files, 1)
        db.executemany('INSERT INTO file_positions VALUES (?,?,?,?,?)',
                       ((key, x + 1, y + 2, w, h) for key, x, y, w, h in boxes))
        plans[project].append((area, width + 2, height + 3, total, score))
    return plans


def _block(db, level, parent, label, path, x, y, width, height, total, score):
    """Write one selectable block in the shared world coordinate system."""
    return db.execute('INSERT INTO blocks VALUES (NULL,?,?,?,?,?,?,?,?,?,?)',
                      (level, label, path, x * CELL, y * CELL, (x + width) * CELL,
                       (y + height) * CELL, total, score, parent)).lastrowid


def _place_file(db, project, area, area_id, offset_x, offset_y, row):
    """Place a file's strongest symbol first and spread its remaining symbols around it."""
    path, rel_x, rel_y, width, height, total, score = row
    x, y = offset_x + rel_x, offset_y + rel_y
    label = path.rsplit('/', 1)[-1] if path else 'Без файла'
    file_id = _block(db, 2, area_id, label, path, x, y, width, height, total, score)
    center_x, center_y = (x + width / 2) * CELL, (y + height / 2) * CELL
    scope = (project, area, path)
    center = db.execute("""
        SELECT ord FROM subjects WHERE project=? AND area=? AND path=? ORDER BY score DESC,ord LIMIT 1
    """, scope).fetchone()[0]
    subjects = db.execute("""
        SELECT ord,score,EXISTS(SELECT 1 FROM pairs WHERE a=min(?,ord) AND b=max(?,ord)) AS linked
        FROM subjects WHERE project=? AND area=? AND path=?
        ORDER BY ord=? DESC,
            linked DESC,score DESC,ord
    """, (center, center, *scope, center))
    db.executemany('INSERT INTO positions VALUES (?,?,?,?,?,?)', _symbol_positions(subjects, file_id, center_x, center_y))


def _symbol_positions(subjects, file_id, center_x, center_y):
    """Move direct peers slightly toward the root without crossing neighboring cells."""
    for rank, (ordinal, degree, linked) in enumerate(subjects):
        dx, dy = _spiral(rank)
        if linked:
            fraction = .1 / max(1, abs(dx), abs(dy))
            dx, dy = dx * (1 - fraction), dy * (1 - fraction)
        yield ordinal, file_id, center_x + dx * CELL, center_y + dy * CELL, degree, rank == 0


def _place_blocks(db, plans):
    """Pack project blocks, their expert areas, and each area's file fragments."""
    groups, projects = _labels(db, 'communities'), _labels(db, 'codeProjects')
    layouts = {}
    for project, areas in plans.items():
        areas.sort(key=lambda a: (-a[4], -a[3], a[0]))
        layouts[project] = _pack([(key, w, h) for key, w, h, _, _ in areas], 1)
    project_order = sorted(plans, key=lambda p: (-max(a[4] for a in plans[p]), p))
    width, height, boxes = _pack([(p, layouts[p][0] + 2, layouts[p][1] + 3) for p in project_order], 2)
    for project, x, y, w, h in boxes:
        areas = {a[0]: (a[3], a[4]) for a in plans[project]}
        project_id = _block(
            db, 0, None, _owner_title(project, projects),
            '', x, y, w, h, sum(a[0] for a in areas.values()), max(a[1] for a in areas.values()))
        for area, dx, dy, aw, ah in layouts[project][2]:
            ax, ay = x + dx + 1, y + dy + 2
            area_id = _block(db, 1, project_id, groups.get(area) or area or 'Вне групп', '',
                             ax, ay, aw, ah, *areas[area])
            files = db.execute("""
                SELECT f.path,l.x,l.y,l.width,l.height,f.total,f.score FROM files f
                JOIN file_positions l ON l.file=f.rowid WHERE f.project=? AND f.area=?
            """, (project, area))
            for row in files:
                _place_file(db, project, area, area_id, ax, ay, row)
    return {'x': 0, 'y': 0, 'width': width * CELL, 'height': height * CELL}


def _write_block_links(db):
    """Count distinct connected symbol pairs between files and their containing blocks."""
    db.executescript("""
        CREATE TABLE links (level INTEGER, source INTEGER, target INTEGER, weight INTEGER,
                            PRIMARY KEY(level,source,target)) WITHOUT ROWID;
        INSERT INTO links
        SELECT 2,min(a.file,b.file),max(a.file,b.file),count(*) FROM pairs
        CROSS JOIN positions a ON a.ord=pairs.a CROSS JOIN positions b ON b.ord=pairs.b
        WHERE a.file<>b.file GROUP BY 2,3;
    """)
    for level in (1, 0):
        db.execute("""
            INSERT INTO links
            SELECT ?,min(a.parent,b.parent),max(a.parent,b.parent),sum(l.weight) FROM links l
            JOIN blocks a ON a.id=l.source JOIN blocks b ON b.id=l.target
            WHERE l.level=? AND a.parent<>b.parent GROUP BY 2,3
        """, (level, level + 1))


def _write_block_roots(db):
    """Roll each file's ranked center up to its area and project."""
    db.executescript("""
        CREATE TABLE block_roots (block INTEGER PRIMARY KEY, ordinal INTEGER NOT NULL);
        INSERT INTO block_roots SELECT file,ord FROM positions WHERE center=1;
    """)
    for level in (2, 1):
        db.execute("""
            INSERT INTO block_roots
            SELECT parent,ordinal FROM (
                SELECT b.parent,r.ordinal,row_number() OVER (
                    PARTITION BY b.parent ORDER BY b.score DESC,b.path<>'' DESC,b.total DESC,b.id
                ) AS rank
                FROM blocks b JOIN block_roots r ON b.id=r.block WHERE b.level=?
            ) WHERE rank=1
        """, (level,))


def _interpolate_projects(db, fallback):
    """Apply one translation per island, preserving internal geometry and spatial queries."""
    projects = db.execute("""
        SELECT id,x,y,right-x,bottom-y FROM blocks WHERE level=0
        ORDER BY (right-x)*(bottom-y) DESC,score DESC,id
    """).fetchall()
    if len(projects) < 2:
        return fallback
    links = db.execute('SELECT source,target,weight FROM links WHERE level=0 ORDER BY source,target')
    db.execute('CREATE TEMP TABLE project_shift (id INTEGER PRIMARY KEY, dx, dy)')
    db.executemany('INSERT INTO project_shift VALUES (?,?,?)', project_offsets(projects, links))
    left, top = db.execute("""
        SELECT min(x+dx),min(y+dy) FROM blocks b JOIN project_shift s ON b.id=s.id
    """).fetchone()
    db.execute('UPDATE project_shift SET dx=dx-?, dy=dy-?', (left, top))
    db.executescript("""
        CREATE TEMP TABLE shifts (id INTEGER PRIMARY KEY, dx, dy);
        INSERT INTO shifts SELECT id,dx,dy FROM project_shift;
        INSERT INTO shifts SELECT b.id,s.dx,s.dy FROM blocks b JOIN project_shift s ON b.parent=s.id;
        INSERT INTO shifts SELECT b.id,s.dx,s.dy FROM blocks b JOIN shifts s ON b.parent=s.id WHERE b.level=2;
        UPDATE blocks SET x=x+s.dx, right=right+s.dx, y=y+s.dy, bottom=bottom+s.dy
            FROM shifts s WHERE blocks.id=s.id;
        UPDATE positions SET x=x+s.dx, y=y+s.dy FROM shifts s WHERE positions.file=s.id;
    """)
    right, bottom = db.execute('SELECT max(right),max(bottom) FROM blocks WHERE level=0').fetchone()
    return {'x': 0, 'y': 0, 'width': right, 'height': bottom}


def attach_preview(db, path: Path):
    """Attach the published source without permitting writes to the preview."""
    db.execute('ATTACH DATABASE ? AS preview', (path.as_uri() + '?mode=ro&immutable=1',))


def build_layout(db, preview, identity, metadata):
    """Build a compact sidecar, using SQLite spill files instead of a hydrated graph."""
    attach_preview(db, preview)
    db.executescript("""
        PRAGMA temp_store=FILE;
        PRAGMA cache_size=-8192;
        CREATE TABLE layout (identity TEXT PRIMARY KEY, data TEXT NOT NULL);
        CREATE TABLE blocks (id INTEGER PRIMARY KEY, level, label, path, x, y, right, bottom, total, score, parent);
        CREATE TABLE positions (ord INTEGER PRIMARY KEY, file, x, y, score, center);
    """)
    _capture_subjects(db)
    bounds = _place_blocks(db, _area_plans(db))
    _write_block_links(db)
    _write_block_roots(db)
    capture_pattern_files(db)
    bounds = _interpolate_projects(db, bounds)
    db.executescript("""
        CREATE INDEX blocks_by_window ON blocks(level,x);
        CREATE INDEX positions_by_x ON positions(x,y);
    """)
    data = {'snapshotId': metadata['snapshotId'], 'nodeCount': metadata['nodeCount'], 'bounds': bounds}
    db.execute('INSERT INTO layout VALUES (?,?)', (identity, _encode(data)))
    db.commit()
