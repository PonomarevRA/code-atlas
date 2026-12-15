"""Observed call locality for change review, independent of the numeric health policy."""

from .organization_bridges import MAX_PAIRS, bridge_budget, bridge_groups

MAX_METHODS_PER_FILE = 512
MAX_FILES_SHOWN = 3


class LocalGroups:
    """Track same-file components and retain a bounded sample for bridge review."""

    def __init__(self, records, selected):
        """Only files with four distinct declarations could contain two nontrivial groups."""
        self.eligible = {}
        for path, methods in records.items():
            if path in selected and 4 <= len(methods) <= MAX_METHODS_PER_FILE:
                self.eligible[path] = dict.fromkeys(node.get('healthIdentity') or node['id'] for node in methods)
        self.pairs = bridge_budget(records, self.eligible)

    @staticmethod
    def _root(parents, key):
        """Use one parent table for both measured identities and call components.

        None denotes a declaration with no confirmed calls. Path halving keeps
        repeated lookups short without sorting or allocating sets per edge.
        """
        if parents[key] is None:
            parents[key] = key
        while parents[key] != key:
            parents[key] = parents[parents[key]]
            key = parents[key]
        return key

    def connect(self, path, source, target):
        """Consume an already verified local edge. Self calls and unmeasured endpoints do not count."""
        ids = self.eligible.get(path)
        if not ids:
            return
        # Multiple graph nodes may refer to a single captured declaration.
        source = source.get('healthIdentity') or source['id']
        target = target.get('healthIdentity') or target['id']
        if source == target or source not in ids or target not in ids:
            return
        source_root = self._root(ids, source)
        ids[source_root] = self._root(ids, target)
        pairs = self.pairs.get(path)
        if pairs is not None and (target, source) not in pairs:
            pairs.add((source, target))
            if len(pairs) > MAX_PAIRS:
                del self.pairs[path]

    def observations(self, path, methods, *, local_complete=True):
        """Keep two short navigation examples only where several groups warrant review."""
        if not methods or len(methods) > MAX_METHODS_PER_FILE:
            return {'multipleCallGroups': None}
        components = self.eligible.get(path)
        if components is None:
            return {'multipleCallGroups': False}
        groups = {}
        participating = 0
        for node in methods:
            key = node.get('healthIdentity') or node['id']
            if components[key] is None:
                continue
            participating += 1
            root = self._root(components, key)
            if root not in groups:
                groups[root] = []
            members = groups[root]
            if len(members) < 3:
                members.append(str(node.get('name') or node.get('label') or key)[:80])
        if len(groups) < 2:
            result = {'multipleCallGroups': False}
            pairs = self.pairs.get(path)
            # Two cycles linked by a bridge need at least one more pair than vertices.
            if local_complete and pairs and participating >= 6 and len(pairs) > participating:
                candidate = bridge_groups(pairs, methods)
                if candidate:
                    result['bridgeCandidate'] = candidate
            return result
        return {'multipleCallGroups': True, 'localGroupCount': len(groups),
                'groupExamples': list(groups.values())[:2]}


def decomposition_review(rows):
    """Summarize directed pairs across the entire selection, including known targets outside it.

    Old snapshots lack boundary counters. Missing evidence must never look like zero
    cross-folder traffic or an estimate of whether two future branches conflict.
    """
    cross = within = mixed = observed = skipped = 0
    examples = []
    bridges = []
    complete = True
    for row in rows:
        metrics = row.get('metrics') or {}
        if 'crossFolderEdges' not in metrics or not (metrics['declarations'] or metrics['outgoingFiles']):
            continue
        observed += 1
        complete &= row.get('status') == 'complete'
        cross += metrics['crossFolderEdges']
        within += metrics['outgoingFiles'] - metrics['crossFolderEdges']
        if metrics.get('bridgeCandidate'):
            bridges.append(row)
        if metrics.get('multipleCallGroups') is None:
            skipped += 1
        elif metrics['multipleCallGroups']:
            mixed += 1
            if len(examples) < MAX_FILES_SHOWN:
                examples.append({'file': row['file'], 'groups': metrics['localGroupCount'],
                                 'examples': metrics['groupExamples']})
    status = 'unavailable'
    if observed:
        status = 'complete' if complete and observed == len(rows) and not skipped else 'partial'
    result = {
        'version': 'change-boundaries-v1', 'status': status, 'mergeRisk': 'unknown',
        'scope': 'Distinct directed file pairs from selected sources, including known outside targets. Local groups use only same-file calls.',
        'scoreImpact': 'none', 'withinFolderEdges': within if observed else None,
        'crossFolderEdges': cross if observed else None, 'filesWithMultipleGroups': mixed if observed > skipped else None,
        'filesWithoutGroupEvidence': len(rows) - observed + skipped, 'files': examples,
        'examplesTruncated': mixed > len(examples),
        'review': 'Check shared state, contracts, tests and overlapping changes against a common base before moving code.',
        'patternIds': ['change-boundaries', 'feature-module'] if observed else [],
    }
    if bridges:
        bridges.sort(key=lambda row: (-row['metrics']['statements'], row['file']))
        result['bridgeCandidates'] = [
            {'file': row['file'], 'callCoverage': row['coverage']['outgoing']['status'],
             **row['metrics']['bridgeCandidate']} for row in bridges[:MAX_FILES_SHOWN]]
    return result
