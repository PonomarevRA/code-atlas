"""Observed call locality for change review, independent of the numeric health policy."""

from networkx.utils import UnionFind

MAX_METHODS_PER_FILE = 512
MAX_FILES_SHOWN = 3


class LocalGroups:
    """Track only nontrivial local call components, without retaining a second edge list."""

    def __init__(self, records, selected):
        """Only files with four distinct declarations could contain two nontrivial groups."""
        self.eligible = {}
        self.components = {}
        for path, methods in records.items():
            if path in selected and 4 <= len(methods) <= MAX_METHODS_PER_FILE:
                self.eligible[path] = {node.get('healthIdentity') or node['id'] for node in methods}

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
        if path not in self.components:
            self.components[path] = UnionFind()
        self.components[path].union(source, target)

    def observations(self, path, methods):
        """Keep two short navigation examples only where several groups warrant review."""
        if not methods or len(methods) > MAX_METHODS_PER_FILE:
            return {'multipleCallGroups': None}
        components = self.components.get(path)
        if components is None:
            return {'multipleCallGroups': False}
        groups = {}
        for node in methods:
            key = node.get('healthIdentity') or node['id']
            if key not in components.parents:
                continue
            members = groups.setdefault(components[key], [])
            if len(members) < 3:
                members.append(str(node.get('name') or node.get('label') or key)[:80])
        if len(groups) < 2:
            return {'multipleCallGroups': False}
        return {'multipleCallGroups': True, 'localGroupCount': len(groups),
                'groupExamples': list(groups.values())[:2]}


def decomposition_review(rows):
    """Summarize directed pairs across the entire selection, including known targets outside it.

    Old snapshots lack boundary counters. Missing evidence must never look like zero
    cross-folder traffic or an estimate of whether two future branches conflict.
    """
    cross = within = mixed = observed = skipped = 0
    examples = []
    complete = True
    for row in rows:
        metrics = row.get('metrics') or {}
        if 'crossFolderEdges' not in metrics or not (metrics['declarations'] or metrics['outgoingFiles']):
            continue
        observed += 1
        complete &= row.get('status') == 'complete'
        cross += metrics['crossFolderEdges']
        within += metrics['outgoingFiles'] - metrics['crossFolderEdges']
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
    return {'version': 'change-boundaries-v1', 'status': status, 'mergeRisk': 'unknown',
            'scope': 'Distinct directed file pairs from selected sources, including known outside targets. Local groups use only same-file calls.',
            'scoreImpact': 'none', 'withinFolderEdges': within if observed else None,
            'crossFolderEdges': cross if observed else None, 'filesWithMultipleGroups': mixed if observed > skipped else None,
            'filesWithoutGroupEvidence': len(rows) - observed + skipped, 'files': examples,
            'examplesTruncated': mixed > len(examples),
            'review': 'Check shared state, contracts, tests and overlapping changes against a common base before moving code.',
            'patternIds': ['change-boundaries', 'feature-module'] if observed else []}
