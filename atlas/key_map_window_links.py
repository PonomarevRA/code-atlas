"""Bounded connection geometry for the full map's buffered window."""

from .key_node_map import _STRUCTURAL


BOUNDARY_LIMIT = 120


def block_boundary_links(db, level, blocks):
    """Return actual aggregate links touching one local block and minimal peer geometry."""
    if not blocks:
        return [], []
    local = {block['id'] for block in blocks}
    marks = ','.join('?' for _ in local)
    links = []
    for endpoint, peer in (('source', 'target'), ('target', 'source')):
        rows = db.execute(f"""
            SELECT source,target,weight FROM links WHERE level=?
            AND {endpoint} IN ({marks}) AND {peer} NOT IN ({marks})
            LIMIT ?
        """, (level, *local, *local, BOUNDARY_LIMIT // 2))
        links.extend({'source': source, 'target': target, 'weight': weight} for source, target, weight in rows)
    anchors = set()
    for link in links:
        source, target = link['source'], link['target']
        anchors.add(target if source in local else source)
    if not anchors:
        return links, []
    marks = ','.join('?' for _ in anchors)
    geometry = [{'id': identifier, 'x': x, 'y': y, 'width': width, 'height': height}
                for identifier, x, y, width, height in db.execute(f"""
                    SELECT id,x,y,right-x,bottom-y FROM blocks WHERE id IN ({marks})
                """, tuple(anchors))]
    return links, geometry


def symbol_boundary_links(db, nodes, reached, *, include_incoming):
    """Keep offscreen symbol endpoints as coordinates, without hydrating or rendering their cards."""
    if not nodes:
        return [], []
    local = {node['ord']: node['id'] for node in nodes}
    marks = ','.join('?' for _ in local)
    candidates = []
    directions = [('source', 'target')]
    if include_incoming:
        directions.append(('target', 'source'))
    for endpoint, peer in directions:
        # Look for distant peers in the compact covering index, fetching payloads only after the limit.
        candidates.extend(db.execute(f"""
            SELECT e.source,e.target,json_extract(e.data,'$.relation') FROM (
                SELECT ord FROM preview.edges INDEXED BY edges_by_endpoints
                WHERE {endpoint} IN ({marks}) AND {peer} NOT IN ({marks}) LIMIT ?
            ) AS candidates CROSS JOIN preview.edges e ON e.ord=candidates.ord
        """, (*local, *local, BOUNDARY_LIMIT // 2)))
    anchors = {target if source in local else source for source, target, _ in candidates}
    if not anchors:
        return [], []
    marks = ','.join('?' for _ in anchors)
    remote = {ordinal: {'id': identifier, 'x': x, 'y': y}
              for ordinal, identifier, x, y in db.execute(f"""
                  SELECT p.ord,n.id,p.x,p.y FROM positions p JOIN preview.nodes n ON n.ord=p.ord
                  WHERE p.ord IN ({marks})
              """, tuple(anchors))}
    ids = {**local, **{ordinal: node['id'] for ordinal, node in remote.items()}}
    links = []
    for source, target, relation in candidates:
        if source not in ids or target not in ids:
            continue
        link = {'source': ids[source], 'target': ids[target], 'relation': str(relation or '')[:100]}
        if reached is not None:
            link['focused'] = bool(reached[source] and reached[target] and relation not in _STRUCTURAL)
        links.append(link)
    return links, list(remote.values())
