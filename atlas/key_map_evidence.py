"""Attach optional static evidence to adjacent pairs in a shortest path."""

from itertools import pairwise
import json

from .key_map_source import CallSites
from .key_node_map import _STRUCTURAL


MAX_EDGES_PER_STEP = 32
MAX_EDGE_BYTES = 2048


def _pair_edges(db, pairs):
    """Use one bounded index seek per route pair in a single statement.

    The per-pair limit includes a sentinel. A dense pair must not consume the
    budget of the next step. Only the number of placeholders varies with the path.
    """
    if not pairs:
        return
    query = f"""
        SELECT * FROM (
            SELECT source,target,ord,CASE WHEN length(CAST(data AS BLOB)) <= {MAX_EDGE_BYTES} THEN data END
            FROM edges INDEXED BY edges_by_endpoints
            WHERE source=? AND target=? ORDER BY ord LIMIT {MAX_EDGES_PER_STEP + 1}
        )
    """
    parameters = [endpoint for pair in pairs for endpoint in pair]
    yield from db.execute(' UNION ALL '.join([query] * len(pairs)), parameters)


def _relation(name, confidence):
    """Describe one snapshot relation without implying runtime selection.

    An unrecognized or absent confidence is conservative. Only calls can
    receive verified locations, independently of their binding confidence.
    """
    return {'relation': name, 'confidence': confidence, 'origin': 'snapshot',
            'candidate': confidence != 'EXTRACTED' or name == 'dispatches_to',
            'status': 'unknown' if name == 'calls' else 'not-call',
            'locations': [], 'truncated': False}


def _relations(rows, calls, source, target):
    """Group indexed rows for the directed source and target.

    Return the relation groups and an evidence-limit flag. Preserve missing
    sites separately when another occurrence in the same group is usable.
    """
    groups = {}
    incomplete = len(rows) > MAX_EDGES_PER_STEP
    for ordinal, data in rows[:MAX_EDGES_PER_STEP]:
        if not data:
            incomplete = True
            continue
        edge = json.loads(data)
        name = edge.get('relation')
        if not isinstance(name, str) or not name or name in _STRUCTURAL:
            continue
        if len(name) > 128:
            incomplete = True
            continue
        confidence = edge.get('confidence')
        if not isinstance(confidence, str) or len(confidence) > 128:
            confidence = None
        # A candidate must not acquire the confidence of a parallel extracted edge.
        key = name, confidence
        if key not in groups:
            groups[key] = _relation(name, confidence)
        if name != 'calls':
            continue
        group = groups[key]
        if source['file'].endswith('.c'):
            # A syntactically verified C identifier could still be resolved by a macro.
            group['candidate'] = True
        status, location = calls.locate(source, target, ordinal, confidence)
        if location:
            if all(site['line'] != location['line'] for site in group['locations']):
                group['locations'].append(location)
            group['status'] = 'available'
        else:
            group.setdefault('unverified', []).append(status)
            if status == 'limit':
                group['truncated'] = True
                incomplete = True
            if not group['locations'] and group['status'] == 'unknown':
                group['status'] = status
    return list(groups.values()), incomplete


def path_evidence(db, metadata, service, project, nodes, direction):
    """Explain the ordered path nodes in a single, pinned preview.

    Incoming walks reverse each pair for the index lookup only. The result
    retains traversal order and keeps snapshot coverage separate from any
    additional limits encountered while verifying this route.
    """
    by_ord = {node['ord']: node for node in nodes}
    pairs = {}
    for a, b in pairwise(nodes):
        pair = (b['ord'], a['ord']) if direction == 'incoming' else (a['ord'], b['ord'])
        pairs[pair] = []
    for a, b, ordinal, data in _pair_edges(db, pairs):
        pairs[a, b].append((ordinal, data))
    calls = CallSites(service, project, metadata['snapshotId'])
    steps = []
    for (a, b), rows in pairs.items():
        source, target = by_ord[a], by_ord[b]
        relations, limited = _relations(rows, calls, source, target)
        status = 'available' if relations else 'unknown'
        steps.append({'source': source['id'], 'target': target['id'], 'direction': direction,
                      'relations': relations, 'truncated': limited, 'status': 'limit' if limited else status})
    analysis = {'status': metadata.get('analysisStatus', 'unknown'),
                'omittedEdges': metadata.get('omittedEdges', 0),
                'truncated': any(step['truncated'] for step in steps)}
    return {'steps': steps, 'analysis': analysis}
