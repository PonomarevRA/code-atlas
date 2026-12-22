"""Bounded, local dependency maps centered on well-connected entities."""
from collections import defaultdict
from heapq import heappush, heapreplace
import json


CENTER_COUNT = 6
NEIGHBOR_COUNT = 6
_CANDIDATE_COUNT = 48
_STRUCTURAL = (
    'contains', 'defines', 'method', 'field', 'property', 'case_of', 'has_attribute',
    'has_parameter_attribute', 'test_case', 'test_fixture', 'test_hook', 'has_pad',
    'parameter', 'scope_contains',
)
_NON_ENTITIES = ('file', 'folder', 'directory', 'project', 'external', 'diagnostic', 'query')
_DATA_KINDS = ('table', 'view', 'materialized-view', 'materialized_view', 'collection',
               'embedded:sql:table', 'embedded:sql:view')
_FILE = "replace(coalesce(nullif(json_extract(data, '$.file'), ''), json_extract(data, '$.source_file')), char(92), '/')"
_KIND = "json_extract(data, '$.kind')"
_RELATION = "json_extract(e.data, '$.relation')"


def _placeholders(values):
    """Make a placeholder list for application-generated tuples."""
    return ','.join('?' for _ in values)


def _scope(project, folder):
    """Return parameterized membership predicates for the captured nodes only."""
    terms = []
    values = []
    if project:
        terms.append('project = ?')
        values.append(project)
    if folder:
        prefix = folder + '/'
        terms.append(f'substr({_FILE}, 1, ?) = ?')
        values.extend((len(prefix), prefix))
    return ' AND '.join(terms) or '1', values


def _folders(db, project, folder):
    """List immediate descendants through snapshot paths without accessing the checkout."""
    predicate, values = _scope(project, folder)
    start = len(folder) + 2 if folder else 1
    rows = db.execute(f'''
        WITH paths AS (
            SELECT substr({_FILE}, ?) AS tail FROM nodes
            WHERE {predicate}
        )
        SELECT DISTINCT substr(tail, 1, instr(tail, '/') - 1) AS child
        FROM paths WHERE instr(tail, '/') > 1 ORDER BY child
    ''', (start, *values))
    return [f'{folder}/{child}' if folder else child for (child,) in rows]


def _projects(db):
    """Read only the visible project labels from the published overview."""
    return [{'id': project, 'label': label, 'path': path} for project, label, path in db.execute('''
        SELECT json_extract(p.value, '$.id'), json_extract(p.value, '$.label'), json_extract(p.value, '$.path')
        FROM overview, json_each(overview.data, '$.codeProjects') AS p
        ORDER BY 2, 3, 1
    ''') if project]


def _candidate_rows(db, project, folder, data_only):
    """Stream scored candidate adjacency in neighbor order from the snapshot index."""
    predicate, scoped_values = _scope(project, folder)
    scoped = bool(project or folder)
    membership = f'scope AS MATERIALIZED (SELECT ord FROM nodes WHERE {predicate}),' if scoped else ''
    scope_join = 'JOIN scope s ON s.ord=e.source JOIN scope t ON t.ord=e.target' if scoped else ''
    operator, kinds = ('IN', _DATA_KINDS) if data_only else ('NOT IN', _NON_ENTITIES)
    return db.execute(f'''
        WITH {membership}
        pairs AS MATERIALIZED (
            SELECT DISTINCT min(e.source, e.target) AS a, max(e.source, e.target) AS b
            FROM edges e {scope_join}
            WHERE e.source != e.target AND {_RELATION} NOT IN ({_placeholders(_STRUCTURAL)})
        ),
        adjacent AS NOT MATERIALIZED (
            SELECT a AS node, b AS neighbor FROM pairs
            UNION ALL SELECT b, a FROM pairs
        ),
        degrees AS MATERIALIZED (
            SELECT node, count(*) AS degree FROM adjacent GROUP BY node
        ),
        candidates AS MATERIALIZED (
            SELECT d.node, d.degree FROM degrees d JOIN nodes n ON n.ord=d.node
            WHERE {_KIND} {operator} ({_placeholders(kinds)})
            ORDER BY d.degree DESC, n.id LIMIT ?
        )
        SELECT c.node, c.degree, a.neighbor, d.degree
        FROM adjacent a CROSS JOIN candidates c ON c.node=a.node
        CROSS JOIN degrees d ON d.node=a.neighbor
        WHERE a.node IN (SELECT node FROM candidates)
        ORDER BY a.neighbor, c.node
    ''', (*scoped_values, *_STRUCTURAL, *kinds, _CANDIDATE_COUNT))


def _candidates(rows):
    """Keep the strongest nearby entities and exact one- and two-hop conflicts."""
    direct = defaultdict(set)
    nearby = defaultdict(set)
    neighbors = defaultdict(list)
    scores = {}
    previous = None
    shared = []
    quota = NEIGHBOR_COUNT * CENTER_COUNT + CENTER_COUNT
    for node, degree, neighbor, neighbor_degree in rows:
        if neighbor != previous:
            previous = neighbor
            shared.clear()
        # Rows are ordered by neighbor, so the reverse row is already read for a smaller node.
        if node < neighbor and neighbor in scores:
            direct[node].add(neighbor)
            direct[neighbor].add(node)
        for peer in shared:
            nearby[node].add(peer)
            nearby[peer].add(node)
        shared.append(node)
        scores[node] = degree
        heap = neighbors[node]
        ranked = (neighbor_degree, -neighbor)
        if len(heap) < quota:
            heappush(heap, ranked)
        elif ranked > heap[0]:
            heapreplace(heap, ranked)
    return scores, neighbors, direct, nearby


def _centers(ranked, direct, nearby):
    """Choose distant centers first and relax spacing for compact components."""
    chosen = []
    for require_two_hops, require_one_hop in ((True, True), (False, True), (False, False)):
        for node in ranked:
            if node in chosen:
                continue
            if require_one_hop and any(peer in direct[node] for peer in chosen):
                continue
            if require_two_hops and any(peer in nearby[node] for peer in chosen):
                continue
            chosen.append(node)
            if len(chosen) == CENTER_COUNT:
                return chosen
    return chosen


def _visible_graph(db, centers, neighbors, scores):
    """Materialize just the centers and their strongest distinct local neighbors."""
    owners = {node: node for node in centers}
    for center in centers:
        assigned = 0
        for _, neg_neighbor in sorted(neighbors[center], reverse=True):
            neighbor = -neg_neighbor
            if neighbor in owners:
                continue
            owners[neighbor] = center
            assigned += 1
            if assigned == NEIGHBOR_COUNT:
                break
    if not owners:
        return [], [], []
    marks = _placeholders(owners)
    records = {
        ordinal: {'id': node_id, 'codeProjectId': project, **json.loads(data)}
        for ordinal, node_id, project, data in db.execute(
            f'SELECT ord, id, project, data FROM nodes WHERE ord IN ({marks})', tuple(owners))
    }
    nodes = []
    for ordinal, owner in owners.items():
        raw = records[ordinal]
        node = {field: raw[field] for field in ('id', 'label', 'kind', 'file', 'source_file', 'line', 'codeProjectId')
                if field in raw}
        node['centerId'] = records[owner]['id']
        if owner == ordinal:
            node['degree'] = scores[ordinal]
        nodes.append(node)
    edges = [
        {'source': records[source]['id'], 'target': records[target]['id'], 'relation': relation}
        for source, target, relation in db.execute(f'''
            SELECT DISTINCT e.source, e.target, {_RELATION} AS relation
            FROM edges e WHERE e.source IN ({marks}) AND e.target IN ({marks})
              AND e.source != e.target AND relation NOT IN ({_placeholders(_STRUCTURAL)})
            ORDER BY e.source, e.target, relation
        ''', (*owners, *owners, *_STRUCTURAL))
    ]
    return nodes, edges, [records[center]['id'] for center in centers]


def read_key_node_map(db, snapshot_id, project, folder, data_only):
    """Rank local entities and return the visible subgraph and available scopes."""
    scores, neighbors, direct, nearby = _candidates(_candidate_rows(db, project, folder, data_only))
    ranked = sorted(scores, key=lambda node: (-scores[node], node))
    centers = _centers(ranked, direct, nearby)
    nodes, edges, center_ids = _visible_graph(db, centers, neighbors, scores)
    return {'snapshotId': snapshot_id, 'projects': _projects(db), 'folders': _folders(db, project, folder),
            'centerIds': center_ids, 'nodes': nodes, 'edges': edges}
