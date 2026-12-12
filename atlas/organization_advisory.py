"""Bounded folder review candidates from observed calls; never a semantic partition proof."""

MAX_FILES = 512
MAX_FOLDER_FILES = 128
MAX_GROUPS = 4
MAX_EXAMPLES = 8


def _folder_groups(graph, names):
    """Walk existing adjacency with one membership set instead of filtered graph views.

    Both edge directions belong to a weak component. Removing queued members
    immediately prevents cycles and high fan-in from duplicating the work list.
    Only members of this folder may enter the traversal.
    """
    remaining = set(names)
    groups = []
    successors, predecessors = graph.succ, graph.pred
    for origin in names:
        if origin not in remaining:
            continue
        remaining.remove(origin)
        pending, component = [origin], []
        while pending:
            current = pending.pop()
            component.append(current)
            for target in successors[current]:
                if target in remaining:
                    remaining.remove(target)
                    pending.append(target)
            for source in predecessors[current]:
                if source in remaining:
                    remaining.remove(source)
                    pending.append(source)
        if len(component) >= 2:
            component.sort()
            groups.append(component)
    return groups


def boundary_evidence(graph, members: list[str]) -> dict:
    """Count observed file edges crossing a candidate without claiming complete imports.

    Work from adjacency of the selected island, not a graph-wide scan per group.
    A candidate can share dependencies outside its direct folder with another
    candidate; these boundaries must be reviewed before choosing new folders.
    """
    selected = set(members)
    incoming_count = outgoing_count = 0
    examples = []
    for filename in members:
        for origin in sorted(graph.predecessors(filename)):
            if origin not in selected:
                incoming_count += 1
                if len(examples) < MAX_EXAMPLES:
                    examples.append({'source': origin, 'target': filename})
        for target in sorted(graph.successors(filename)):
            if target not in selected:
                outgoing_count += 1
                if len(examples) < MAX_EXAMPLES:
                    examples.append({'source': filename, 'target': target})
    return {'incomingFileEdges': incoming_count, 'outgoingFileEdges': outgoing_count,
            'examples': examples, 'examplesTruncated': incoming_count + outgoing_count > len(examples),
            'scope': 'captured confirmed calls; imports, shared state and runtime dispatch not assessed'}


def folder_reviews(graph, folders: dict, *, complete: bool) -> dict:
    """Suggest reviewing disconnected multi-file islands within direct folders.

    Isolated files do not become one-file modules. Missing call facts can split
    observed components, so even complete captured evidence requires an owner
    to confirm responsibilities and imports before moving files.
    """
    members = {}
    for filename in graph:
        members.setdefault(folders[filename], []).append(filename)
    reviews = {}
    for parent, names in members.items():
        review = {'version': 'folder-review-v1', 'status': 'advisory',
                  'scope': 'selected-files; observed calls only', 'groups': [],
                  'semanticCohesion': 'unknown', 'requiresOwnerReview': True,
                  'evidenceComplete': complete,
                  'reviewQuestions': ['Which responsibility and public API does each group own?',
                                      'Which imports, shared state and callers must move or stay?']}
        reviews[parent] = review
        if len(graph) > MAX_FILES or len(names) > MAX_FOLDER_FILES:
            review.update(status='unavailable', reason='folder-review-budget', truncated=True)
            continue
        groups = _folder_groups(graph, names)
        groups.sort(key=lambda group: (-len(group), group))
        review['observedGroupCount'] = len(groups)
        review['unassignedFileCount'] = len(names) - sum(len(group) for group in groups)
        review['truncated'] = len(groups) > MAX_GROUPS
        if len(groups) < 2:
            review['reason'] = 'no-multiple-connected-islands'
            continue
        review['reason'] = 'multiple-observed-call-islands'
        for group in groups[:MAX_GROUPS]:
            review['groups'].append({'files': group[:MAX_EXAMPLES], 'fileCount': len(group),
                                     'filesTruncated': len(group) > MAX_EXAMPLES,
                                     'targetFolder': None, 'boundary': boundary_evidence(graph, group)})
    return reviews
