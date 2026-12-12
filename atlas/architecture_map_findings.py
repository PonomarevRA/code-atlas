"""Project architecture findings onto exact saved-graph owners for map display."""
from collections import defaultdict

from .project_scope_context import ProjectScopeContext
from .system_architecture import _identifier

MAX_FINDING_OWNERS = 16


def finding_scopes(root, graph, project_id, findings):
    """Map evidence paths to unique snapshot owners or exact source-scope IDs.

    Only locations already present in the saved graph are used for component
    assignment. Duplicate paths with conflicting ownership remain unmapped
    to components. The findings and their original proof IDs are unchanged.
    """
    if not findings:
        return []
    context = ProjectScopeContext(root, graph)
    paths = {edge[side] for finding in findings for edge in finding['path'] for side in ('source', 'target')}
    owners = defaultdict(set)
    for node in context.nodes:
        filename = node.get('file') or node.get('source_file')
        if filename in paths and node.get('kind') != 'external':
            owners[filename].add(node.get('codeProjectId'))
    for project in context.projects:
        if project.get('manifest') in paths:
            owners[project['manifest']] = {project['id']}

    projections = []
    for finding in findings:
        project_ids, node_ids = set(), set()
        for edge in finding['path']:
            for file in (edge['source'], edge['target']):
                candidates = owners.get(file)
                if not candidates:
                    continue
                owner = next(iter(candidates)) if len(candidates) == 1 else None
                if owner in context.project_ids:
                    project_ids.add(owner)
                    node_ids.add(_identifier('repository-node', project_id, owner))
                else:
                    node_ids.add(_identifier('architecture-source-scope', project_id, file))
        projections.append({
            'id': finding['id'], 'ruleId': finding['ruleId'], 'kind': finding['kind'],
            'edgeCount': len(finding['path']), 'nodeIds': sorted(node_ids)[:MAX_FINDING_OWNERS],
            'codeProjectIds': sorted(project_ids)[:MAX_FINDING_OWNERS],
            'scopeTruncated': len(node_ids) > MAX_FINDING_OWNERS,
        })
    return projections
