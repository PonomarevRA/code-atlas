"""Return only bounded graph evidence backed by matching checkout bytes."""

from datetime import datetime, timezone
from hashlib import sha256
import re

from ..source_provenance import source_provenance
from ..source_viewer import SourceError, _read_regular_file, _source_path
from .call_evidence import call_coverage, python_call_sites
from .graph import traverse
from .source import relative_name


MAX_NEIGHBOR_FILES = 4
MAX_NEIGHBOR_BYTES = 1024 * 1024
NODE_FIELDS = ('id', 'label', 'kind', 'file', 'source_file', 'line', 'endLine', 'metadataTruncated')
EDGE_FIELDS = ('source', 'target', 'relation', 'source_file', 'file',
               'source_location', 'line', 'confidence', '_origin', 'edgeHash', 'metadataTruncated')
CALL_LINE = re.compile(r'L?([1-9][0-9]*)(?:[:\-].*)?')


def check_sources(graph, nodes, selected, edges, analysis, anchor_source, snapshot):
    """Verify every retained endpoint and reject calls attributed to another source file.

    The anchor parser already read the selected file. Other files are re-read
    once per canonical path under a separate four-file/one-MiB budget.
    Trim only the detached traversal result in place when that budget runs out.
    """
    filename = anchor_source['file']
    files = {filename: {'file': filename, 'sourceKind': 'working-tree',
                        'sourceByteHash': anchor_source['currentSourceHash'],
                        'sourceReadAt': anchor_source['currentReadAt']}}
    remaining = MAX_NEIGHBOR_BYTES
    endpoint_files = {}
    limited = False
    for index, item in enumerate(selected):
        raw_node = nodes[item['id']]
        try:
            root, relative = _source_path(analysis.root, raw_node)
            name = relative.as_posix()
            endpoint_files[item['id']] = name
            if name not in files:
                if len(files) > MAX_NEIGHBOR_FILES or not remaining:
                    # BFS inserts each child after its parent. Keep a connected
                    # prefix, then verify every edge in that prefix as usual.
                    del selected[index:]
                    retained = {node['id'] for node in selected}
                    edges[:] = [edge for edge in edges
                                if edge['source'] in retained and edge['target'] in retained]
                    limited = True
                    break
                content = _read_regular_file(root, relative, remaining)
                remaining -= len(content)
                files[name] = {'file': name, 'sourceKind': 'working-tree',
                               'sourceByteHash': sha256(content).hexdigest(),
                               'sourceReadAt': datetime.now(timezone.utc).isoformat()}
        except SourceError:
            return {'status': 'unknown', 'reason': 'neighbor-source-unavailable'}
        provenance = source_provenance(graph, raw_node, files[name], snapshot)
        if provenance['status'] != 'match':
            return provenance

    issue = check_call_sites(nodes, edges, endpoint_files, files, analysis)
    if issue is not None:
        return issue
    return {'status': 'match', 'verifiedFiles': len(files), 'neighborSourceLimitReached': limited}


def expected_line(edge):
    """Return a positive graph call-site line, or None for absent/invalid coordinates."""
    value = edge.get('source_location') or edge.get('line')
    if value is None or value == '':
        return None
    match = CALL_LINE.fullmatch(str(value))
    return int(match[1]) if match else None


def check_call_sites(nodes, edges, endpoint_files, files, analysis):
    """Require a current lexical occurrence for each candidate, within existing AST limits.

    Graph extraction and node enrichment can observe different bytes. Node hashes
    alone cannot certify that a retained call still exists. The lexical check
    does not resolve overloads, virtual dispatch or other semantic bindings.
    """
    descriptions, lexical_sites = {}, {}
    for edge in edges:
        source, target = edge['source'], edge['target']
        name = endpoint_files[source]
        site = edge.get('source_file') or edge.get('file')
        if site and relative_name(analysis.root, site) != name:
            return {'status': 'unknown', 'reason': 'edge-source-file-unverified'}
        if edge['relation'] != 'calls':
            return {'status': 'unknown', 'reason': 'edge-binding-unverified'}
        line = expected_line(edge)
        if line is None:
            return {'status': 'unknown', 'reason': 'edge-call-site-unverified', 'file': name}
        if source not in descriptions:
            descriptions[source] = analysis.describe(dict(nodes[source], file=name))
        description = descriptions[source]
        target_node = nodes[target]
        label = (target_node.get('memberFacts') or {}).get('name')
        if not label:
            label = str(target_node.get('label', '')).strip('.').split('(', 1)[0].rsplit('.', 1)[-1]
        if (not isinstance(label, str) or description.get('sourceStatus') != 'parsed'
                or description.get('sourceByteHash') != files[name]['sourceByteHash']):
            return {'status': 'unknown', 'reason': 'edge-call-site-unverified', 'file': name}
        if name.lower().endswith('.py'):
            if source not in lexical_sites:
                lexical_sites[source] = python_call_sites(analysis.files[name], nodes[source])
            count = lexical_sites[source][line, label]
        else:
            count = sum(event.get('callee') == label and event.get('kind') in {'call', 'log', 'span'}
                        and event.get('line') == line for event in description.get('events', []))
        if count != 1:
            return {'status': 'unknown', 'reason': 'edge-call-site-unverified', 'file': name}
    return None


def compact_context(graph, nodes, selection, analysis, body):
    """Project current static facts and withhold the graph if any source cannot be verified."""
    status = selection['status']
    provenance = selection['sourceProvenance']
    anchor = selection['anchorId']
    freshness = {'status': provenance['status'], 'reason': provenance['reason']}
    if status != 'resolved' or not anchor or provenance['status'] != 'match':
        anchor = None

    selected, edges, sections, coverage = traverse(graph, nodes, anchor, body)
    if anchor:
        freshness = check_sources(graph, nodes, selected, edges, analysis, provenance, body.snapshotId)
        if freshness['status'] != 'match':
            status, anchor = 'unknown', None
            selected, edges = [], []

    coverage['calls'] = call_coverage(selection, analysis, nodes, anchor)
    truncated = (freshness.get('neighborSourceLimitReached', False)
                 or selection['descriptionLimitReached'] or selection['astCandidatesTruncated']
                 or any(selection['analysisTruncation'].values())
                 or any(section['truncated'] for section in sections.values()))
    return {
        'version': 'atlas-position-dependencies/compact-v1',
        'view': 'compact',
        'snapshotId': body.snapshotId,
        'position': {'file': selection['file'], 'line': body.line},
        'status': status,
        'anchorId': anchor,
        'sourceProvenance': provenance,
        'dependencyFreshness': freshness,
        'candidates': [{'id': item['id'], 'line': item['line'], 'endLine': item['endLine'],
                        'sourceStatus': item['sourceProvenance']['status']}
                       for item in selection['candidates']],
        'candidatesTruncated': selection['descriptionLimitReached'],
        'nodes': [{key: item[key] for key in NODE_FIELDS if key in item} for item in selected],
        'edges': [{**{key: item[key] for key in EDGE_FIELDS if key in item},
                   'bindingStatus': 'snapshot-candidate', 'callSiteStatus': 'lexical-match'} for item in edges],
        'direction': body.direction,
        'depth': body.depth,
        'coverage': {'graphAnalysisStatus': (graph.get('metadata') or {}).get('analysisStatus', 'unknown'),
                     **coverage},
        'truncated': truncated,
        'interpretation': 'The current lexical call exists; the target is a static snapshot candidate. '
                          'Runtime binding and absence of other dependencies are unproven.',
    }
