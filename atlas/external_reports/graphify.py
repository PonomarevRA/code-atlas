"""Read Graphify node-link exports as a separate, attributed graph."""

import re

from .limits import MAX_RECORDS, ReportError, coordinate, identifier, records, text
from .paths import SourcePaths


def _origin(item: dict, paths: SourcePaths) -> dict:
    """
    Preserve the Graphify extraction method and source position for a node or edge.

    The L42 and L42-L50 forms identify a start line. Unknown forms remain unbound.
    """
    location = text(item.get('source_location'))
    match = re.fullmatch(r'L?(\d{1,9})(?:-L?\d{1,9})?', location)
    line = coordinate(int(match[1])) if match else 0
    return {'provenance': 'graphify', 'origin': text(item.get('_origin')),
            'confidence': text(item.get('confidence')),
            'file': paths.resolve({'uri': item.get('source_file')}), 'line': line}


def read_graph(graph: dict, source_root: str) -> dict:
    """
    Import a graph.json object without creating analyzer findings or Atlas call edges.

    Args:
        graph: Graphify export with string node IDs and edges or links.
        source_root: Authorized lexical prefix for absolute source paths.
    Returns:
        All nodes and edges in source order, including distinct parallel edges.
    Raises:
        ReportError: Invalid IDs, unresolved endpoints, unsupported or excessive data.
    """
    if 'edges' in graph and 'links' in graph:
        raise ReportError("Ambiguous graph edge arrays")
    if records(graph, 'hyperedges'):
        raise ReportError("Graphify hyperedges are unsupported")
    raw_nodes = records(graph, 'nodes', required=True)
    raw_edges = records(graph, 'links' if 'links' in graph else 'edges', required=True)
    if len(raw_nodes) + len(raw_edges) > MAX_RECORDS:
        raise ReportError("Too many graph records")
    paths = SourcePaths(source_root, {})
    nodes, edges, ids = [], [], set()
    for node in raw_nodes:
        key = identifier(node.get('id'))
        if key in ids:
            raise ReportError("Duplicate graph node ID")
        ids.add(key)
        nodes.append({'id': key, 'label': text(node.get('label')) or key,
                      'type': text(node.get('type') or node.get('file_type')),
                      **_origin(node, paths)})
    for edge in raw_edges:
        source, target = identifier(edge.get('source')), identifier(edge.get('target'))
        if source not in ids or target not in ids:
            raise ReportError("Missing Graphify edge endpoint")
        edges.append({'source': source, 'target': target, 'relation': identifier(edge.get('relation')),
                      **_origin(edge, paths)})
    return {'format': 'graphify', 'nodes': nodes, 'edges': edges, 'findings': [],
            'metadata': {'runs': [], 'provenance': 'graphify', 'version': text(graph.get('version'))}}
