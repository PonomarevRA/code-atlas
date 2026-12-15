"""Small review hints for call groups connected by bridges in the undirected graph."""

from heapq import nsmallest

MAX_FILES = 3
MAX_DECLARATIONS = 120
MAX_PAIRS = 600
MIN_STATEMENTS = 80
MIN_GROUP_STATEMENTS = 12


def bridge_budget(records, eligible):
    """Sample the three largest substantial files without sorting the whole inventory."""
    def candidates():
        """Order by observed statements and break ties by path, independent of input order."""
        for path in eligible:
            methods = records[path]
            if 6 <= len(methods) <= MAX_DECLARATIONS:
                size = sum(node['complexity'].get('statementCount') or 0 for node in methods)
                if size >= MIN_STATEMENTS:
                    yield -size, path

    return {path: set() for _, path in nsmallest(MAX_FILES, candidates())}


def _visit(key, parent, neighbors, seen, pending, groups):
    """Find components after removing bridges with one bounded depth-first walk.

    The lowest reachable discovery index tells whether a subtree has a second
    route to its parent. Without one, the entering edge is a bridge. The caller
    caps recursion at 120 declarations and has already deduplicated call pairs.
    """
    index = len(seen)
    seen[key] = index
    low = index
    start = len(pending)
    pending.append(key)
    for neighbor in neighbors[key]:
        if neighbor == parent:
            continue
        if neighbor in seen:
            low = min(low, seen[neighbor])
        else:
            child_low = _visit(neighbor, key, neighbors, seen, pending, groups)
            low = min(low, child_low)
    if low == index:
        if len(pending) - start >= 3:
            groups.append(set(pending[start:]))
        del pending[start:]
    return low


def _evidence(members, neighbors, declarations):
    """Count undirected pairs once. Retain groups with substantially more internal calls."""
    internal = crossing = statements = 0
    for member in members:
        statements += declarations[member]['complexity']['statementCount']
        for target in neighbors[member]:
            if target in members:
                internal += 1
            else:
                crossing += 1
    internal //= 2
    if internal < 2 * crossing or statements < MIN_GROUP_STATEMENTS:
        return None
    return {'declarations': len(members), 'statements': statements, 'internalPairs': internal,
            'crossingPairs': crossing, 'examplesTruncated': len(members) > 3}


def bridge_groups(pairs, methods):
    """Return two substantial cyclic groups from one observed component, if present."""
    neighbors = {}
    for source, target in pairs:
        neighbors.setdefault(source, []).append(target)
        neighbors.setdefault(target, []).append(source)
    components = []
    _visit(next(iter(neighbors)), None, neighbors, {}, [], components)
    if len(components) < 2:
        return None
    declarations = {node.get('healthIdentity') or node['id']: node for node in methods}
    groups = []
    for members in components:
        facts = _evidence(members, neighbors, declarations)
        if facts is not None:
            groups.append((facts, members))
    if len(groups) < 2:
        return None
    groups.sort(key=lambda item: (-item[0]['statements'], min(map(str, item[1]))))
    selected = []
    for facts, members in groups[:2]:
        nodes = [declarations[key] for key in members]
        nodes.sort(key=lambda node: (node.get('line') or 0, str(node['id'])))
        facts['examples'] = [{'label': str(node.get('label') or node.get('name') or node['id'])[:80],
                              'line': node.get('line')} for node in nodes[:3]]
        selected.append(facts)
    return {'kind': 'low-crossing-call-groups', 'groupCount': len(groups),
            'groups': selected, 'groupsTruncated': len(groups) > 2}
