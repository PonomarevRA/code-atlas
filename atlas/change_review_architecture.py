"""Capture bounded architecture observations during review and compare them offline."""

from collections import Counter, defaultdict
from pathlib import PurePosixPath
import re

from .architecture_overview import build_overview
from .architecture_snapshot import project_architecture_source
from .change_review_excerpt import capture_excerpts
from .execution_path import ExecutionPathError
from .source_viewer import SourceError
from .store import StoreError
from .analysis_diagnostics import diagnostic_summary


MAX_NODES = 64
MAX_EDGES = 96
MAX_REFERENCES = 3
_DIGEST = re.compile(r'[0-9a-f]{64}\Z')
_UNSAFE = re.compile(r'://|\b(?:password|passwd|token|secret|connectionstring|uid|user\s*id)\s*[:=]', re.I)
_NODE_FIELDS = ('kind', 'label', 'resourceKind', 'ownerId', 'identityScope', 'status',
                'logicalName', 'configurationBindingKnown')
_EDGE_FIELDS = ('relation', 'status', 'weight', 'operation')
_INFERRED_COMPONENT_KINDS = {'project', 'external-project', 'code-scope'}
_PROOF_FIELDS = ('file', 'line', 'sourceHash', 'type', 'confidence', 'verified')


def _text(value, limit=160):
    """Keep bounded public identifiers and labels, with no URLs or control characters."""
    if not isinstance(value, str) or len(value) > limit or _UNSAFE.search(value):
        return None
    if value.startswith(('/', '\\')) or any(ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    return value


def _file(value):
    """Accept exact repository-relative evidence addresses only."""
    if not _text(value, 220) or '\\' in value or ':' in value:
        return None
    path = PurePosixPath(value)
    if str(path) != value or path == PurePosixPath('.') or '..' in path.parts:
        return None
    return value


def _known_hashes(graph, functions):
    """Read immutable source hashes from declarations and captured project manifests."""
    candidates = defaultdict(set)
    for function in functions.values():
        candidates[function['file']].add(function['sourceHash'])
    for node in graph.get('nodes', []):
        fact = node.get('codeProjectFacts') or {}
        file, digest = _file(fact.get('manifest')), fact.get('sourceHash')
        if file and fact.get('sourceKind') == 'snapshot-captured-source' and isinstance(digest, str):
            candidates[file].add(digest)
    result = {}
    for file, values in candidates.items():
        if len(values) == 1:
            digest = next(iter(values))
            if isinstance(digest, str) and _DIGEST.fullmatch(digest):
                result[file] = digest
    return result


def _reference(item, known, topology):
    """Distinguish snapshot-bound evidence from observations of unpinned files."""
    filename = _file(item.get('file'))
    if not filename:
        return None
    expected = known.get(filename)
    digest = item.get('sourceHash')
    verified = bool(expected and (topology or digest == expected))
    line = item.get('line')
    return {'file': filename, 'line': line if type(line) is int and 0 < line <= 10_000_000 else None,
            'sourceHash': expected if verified else None, 'type': _text(item.get('type'), 64),
            'confidence': _text(item.get('confidence'), 64), 'verified': verified}


def _public_fields(item, fields):
    """Project documented scalar fields without copying raw configuration or source."""
    result = {}
    for field in fields:
        value = item.get(field)
        if type(value) is bool or (field == 'weight' and type(value) is int):
            result[field] = value
        else:
            safe = _text(value)
            if safe is not None:
                result[field] = safe
    return result


def _architecture_edges(view, known):
    """Group facts by exact directed endpoints and relation, excluding line-based IDs."""
    grouped = {}
    for edge in view['edges']:
        source, target = _text(edge.get('source'), 100), _text(edge.get('target'), 100)
        relation = _text(edge.get('relation'), 64)
        if not source or not target or not relation:
            continue
        key = (source, target, relation)
        topology = relation == 'code-dependency'
        public = _public_fields(edge, _EDGE_FIELDS)
        group = grouped.setdefault(key, {'source': source, 'target': target, 'relation': relation,
                                       'facts': set(), 'evidence': [], 'verified': True, 'weight': 0})
        group['facts'].add((public.get('status', ''), public.get('operation', '')))
        group['weight'] += public.get('weight', 1)
        references = [_reference(item, known, topology)
                      for item in edge.get('evidence', ())]
        references = [item for item in references if item is not None]
        verified = topology or (
            bool(references) and all(item['verified'] for item in references)
            and not edge.get('evidenceTruncated')
        )
        group['verified'] &= verified
        for item in references:
            if item not in group['evidence'] and len(group['evidence']) < MAX_REFERENCES:
                group['evidence'].append(item)
    for group in grouped.values():
        group['facts'] = sorted(group['facts'])
    return grouped


def capture_architecture(root, graph, project_id, snapshot_id, functions):
    """Materialize bounded facts while the review owns this exact pinned snapshot."""
    repository = {'id': project_id, 'name': root.name, 'path': root,
                  'snapshotId': snapshot_id, 'graph': project_architecture_source(graph)}
    try:
        view = build_overview([repository], snapshot_id, [], project_id)
    except (ExecutionPathError, StoreError, SourceError, ImportError):
        # Existing function review can still be valid when optional providers fail.
        return {'status': 'unavailable', 'snapshotId': snapshot_id}

    known = _known_hashes(graph, functions)
    grouped = _architecture_edges(view, known)
    source_nodes = {node['id']: node for node in view['nodes'] if _text(node.get('id'), 100)}
    nodes, edges = {}, []
    for key in sorted(grouped):
        edge = grouped[key]
        endpoints = {edge['source'], edge['target']}
        if not endpoints <= source_nodes.keys() or len(nodes.keys() | endpoints) > MAX_NODES:
            continue
        for identifier in sorted(endpoints - nodes.keys()):
            nodes[identifier] = {'id': identifier, **_public_fields(source_nodes[identifier], _NODE_FIELDS)}
        edges.append(edge)
        if len(edges) == MAX_EDGES:
            break
    for identifier in sorted(source_nodes.keys() - nodes.keys())[:MAX_NODES - len(nodes)]:
        nodes[identifier] = {'id': identifier, **_public_fields(source_nodes[identifier], _NODE_FIELDS)}

    capture_excerpts(root, edges)
    diagnostics = diagnostic_summary(graph)
    truncated = len(edges) < len(grouped) or len(nodes) < len(source_nodes)
    source_coverage = view.get('coverage', {})
    coverage = {
        'complete': bool(source_coverage.get('complete')) and not truncated
        and diagnostics['analysisStatus'] == 'complete',
        'analysisStatus': diagnostics['analysisStatus'], 'truncated': truncated,
        'nodes': len(nodes), 'edges': len(edges), 'totalNodes': len(source_nodes),
        'totalEdges': len(grouped), 'unverifiedEdges': sum(not edge['verified'] for edge in edges),
    }
    return {'status': 'captured', 'snapshotId': snapshot_id, 'coverage': coverage,
            'nodes': list(nodes.values()), 'edges': edges}


def _snapshot(side):
    """Return revision and coverage even for old records without architecture capture."""
    if side is None:
        return None
    capture = side.get('architecture') or {}
    return {'snapshotId': side['snapshotId'], 'coverage': capture.get('coverage')}


def _edge_key(edge):
    """Use semantic endpoints and direction, not provider IDs derived from positions."""
    return edge['source'], edge['target'], edge['relation']


def _ambiguous_nodes(left, right, left_edges, right_edges):
    """Flag possible component renames using unchanged neighbours on both sides."""
    shared = left.keys() & right.keys()

    def signatures(nodes, missing, edges):
        """Identify comparable roles using directed links to exact shared neighbours."""
        signatures = defaultdict(set)
        for edge in edges:
            for own, peer, direction in ((edge['source'], edge['target'], 'out'),
                                         (edge['target'], edge['source'], 'in')):
                if own in missing and peer in shared:
                    signatures[own].add((direction, peer, edge['relation']))
        groups = defaultdict(set)
        for identifier, links in signatures.items():
            node = nodes[identifier]
            kind = node.get('kind')
            # The topology cannot match renamed components. Different literal resources have exact identities.
            if kind not in _INFERRED_COMPONENT_KINDS:
                continue
            signature = (kind, node.get('ownerId'), frozenset(links))
            groups[signature].add(identifier)
        return groups

    old = signatures(left, left.keys() - right.keys(), left_edges)
    new = signatures(right, right.keys() - left.keys(), right_edges)
    return {identifier for key in old.keys() & new.keys() for identifier in old[key] | new[key]}


def _presence(before, after, left_complete, right_complete, uncertain=False):
    """Only assert addition/removal when the opposite scope was covered."""
    if uncertain:
        return 'unknown'
    if before is None:
        return 'added' if left_complete else 'unknown'
    if after is None:
        return 'removed' if right_complete else 'unknown'
    return 'unchanged'


def _differences(before, after):
    """Keep semantic counts apart from where the proof was found and drawn."""
    if before is None or after is None:
        return False, False
    semantic = (before['facts'], before['weight']) != (after['facts'], after['weight'])
    old_addresses, new_addresses = (
        [tuple(proof.get(field) for field in _PROOF_FIELDS) for proof in side['evidence']]
        for side in (before, after)
    )
    return semantic, old_addresses != new_addresses


def compare_review_architecture(before, after):
    """Build the same-scope before/after DTO without checking out or re-reading source."""
    left = (before or {}).get('architecture') or {}
    right = (after or {}).get('architecture') or {}
    result = {'status': 'unavailable', 'scope': 'checkout', 'before': _snapshot(before),
              'after': _snapshot(after), 'nodes': [], 'edges': [], 'counts': {}}
    if left.get('status') != 'captured' or (after and right.get('status') != 'captured'):
        return result
    result['status'] = 'complete' if after else 'baseline'
    old_nodes = {node['id']: node for node in left['nodes']}
    new_nodes = {node['id']: node for node in right.get('nodes', [])}
    old_edges = {_edge_key(edge): edge for edge in left['edges']}
    new_edges = {_edge_key(edge): edge for edge in right.get('edges', [])}
    left_complete = left['coverage']['complete']
    right_complete = right.get('coverage', {}).get('complete', False)
    ambiguous = _ambiguous_nodes(old_nodes, new_nodes, old_edges.values(), new_edges.values())
    unverified_nodes = set()
    for edge in (*old_edges.values(), *new_edges.values()):
        if not edge['verified']:
            unverified_nodes.update((edge['source'], edge['target']))

    for identifier in sorted(old_nodes.keys() | new_nodes.keys()):
        old, new = old_nodes.get(identifier), new_nodes.get(identifier)
        uncertain = identifier in ambiguous or ((old is None or new is None) and identifier in unverified_nodes)
        state = _presence(old, new, left_complete, right_complete, uncertain) if after else 'unchanged'
        if old and new and any(old.get(field) != new.get(field) for field in _NODE_FIELDS):
            state = 'modified'
        result['nodes'].append({'id': identifier, 'status': state, 'before': old, 'after': new})

    counts = Counter()
    for key in sorted(old_edges.keys() | new_edges.keys()):
        old, new = old_edges.get(key), new_edges.get(key)
        semantic, evidence = _differences(old, new)
        uncertain = any(item is not None and not item['verified'] for item in (old, new))
        uncertain |= bool({key[0], key[1]} & ambiguous)
        # A stable observed edge remains visible even if only its proof is incomplete.
        if old and new and not semantic:
            uncertain = False
        state = _presence(old, new, left_complete, right_complete, uncertain) if after else 'unchanged'
        if semantic and not uncertain:
            state = 'modified'
        result['edges'].append({'source': key[0], 'target': key[1], 'relation': key[2],
                                'status': state, 'evidenceChanged': evidence, 'before': old, 'after': new})
        counts[state] += 1
        counts['evidenceChanged'] += int(evidence)
    result['counts'] = dict(counts)
    return result
