"""Directed folder dependencies from captured imports and local header inclusions."""

from collections import defaultdict
import re

from ..code_health_calls import confirmed_call_edge
from .areas import refine_areas
from .models import ModuleAnalysisError, digest, project_path

# File dependencies keep references to the captured evidence without copying the graph.
MAX_NODES, MAX_EDGES, MAX_IMPORTS = 1_000_000, 4_000_000, 200_000
IMPORTS = frozenset({'imports', 'imports_from', 're_exports', 'dynamic_import', 'import', 'python-import'})


def _check_cancel(event, index=0):
    """Check between batches so a superseded request releases its snapshot promptly."""
    if index % 1024 == 0 and event is not None and event.is_set():
        raise ModuleAnalysisError('Import analysis cancelled', code='module_analysis_cancelled', status=499)


def _line(item):
    """Keep unknown locations null; never take digits from a filename."""
    evidence = item.get('evidence')
    line = item.get('line') or (evidence.get('line') if isinstance(evidence, dict) else None)
    if type(line) is int and line > 0:
        return line
    match = re.fullmatch(r'L?([1-9][0-9]{0,8})(?:-L?[0-9]+)?', str(item.get('source_location') or ''))
    return int(match[1]) if match else None


def _interface(node, file, imported):
    """Distinguish observed cross-block use from an explicit language export."""
    member = node.get('memberFacts') or {}
    declaration = node.get('declarationFacts') or {}
    name = member.get('name') or declaration.get('name') or node.get('name') or node.get('label')
    if (not isinstance(name, str) or not name or name == file or file.endswith('/' + name)
            or node.get('kind') in ('file', 'module', 'note', 'external')):
        return None
    visibility = member.get('visibility') or declaration.get('visibility') or node.get('visibility')
    if visibility in ('private', 'protected', 'internal', 'fileprivate', 'package-private'):
        return None
    public = visibility == 'public' and member.get('visibilityKind') != 'naming-convention'
    # JavaScript member visibility is not module export visibility.
    if member.get('language') in ('javascript', 'typescript') or file.endswith(('.js', '.mjs', '.cjs', '.ts', '.tsx', '.jsx')):
        public = False
    if public or node.get('exported') is True or declaration.get('exported') is True:
        basis = 'declared-public'
    elif imported:
        basis = 'imported-symbol'
    else:
        return None
    return {'name': name, 'file': file, 'line': _line(node), 'nodeId': node['id'], 'basis': basis}


def _local_source(node, hashes):
    """Ignore synthetic notes and Graphify module placeholders lacking a source file."""
    if node.get('kind') == 'external' or node.get('external') or node.get('file_type') == 'rationale':
        return False
    # Graphify can call an unresolved module specifier a file, e.g. import("playwright").
    # Only apply this guard to its bare AST placeholders, not other providers' files.
    filename = node.get('file')
    if (hashes and node.get('_origin') == 'ast' and node.get('kind') == 'symbol'
            and not node.get('line') and not node.get('source_location')
            and isinstance(filename, str) and filename and filename not in hashes):
        return False
    return True


def _index(nodes, depth, hashes, coverage, cancel_event):
    """Assign a folder prefix once per file, ignoring external stubs and rationale text."""
    by_id, blocks, paths = {}, {}, {}
    for i, node in enumerate(nodes):
        _check_cancel(cancel_event, i)
        if not isinstance(node, dict) or not isinstance(node.get('id'), str) or not node['id']:
            raise ModuleAnalysisError('Expected a node with a string id')
        if node['id'] in by_id:
            raise ModuleAnalysisError('Duplicate raw node ID')
        for key in ('memberFacts', 'declarationFacts', 'complexity'):
            if node.get(key) is not None and not isinstance(node[key], dict):
                raise ModuleAnalysisError(f'{key} must be an object')
        file = None
        if _local_source(node, hashes):
            raw = node.get('file') or node.get('source_file')
            if isinstance(raw, str) and raw in paths:
                file = paths[raw]
            else:
                try:
                    file = project_path(raw)
                except ModuleAnalysisError:
                    coverage['unknownNodes'] += 1
                else:
                    paths[raw] = file
                    folder = '/'.join(file.split('/')[:-1][:depth]) or '.'
                    blocks[file] = folder
        by_id[node['id']] = node, file
    return by_id, blocks


def _consistent(node, captured, edge, evidence, field):
    """Missing hashes stay unknown; any contradiction rules out this endpoint."""
    known = captured
    for value in (node.get('sourceByteHash'), node.get('sourceHash'),
                  (node.get('complexity') or {}).get('sourceHash'),
                  edge.get(field), evidence.get(field)):
        if not value:
            continue
        if known and known != value:
            return False
        known = value
    return True


def verified_dependency(edge, source, file, target, target_file, hashes):
    """Reject stale source and target evidence before attributing imports or calls."""
    evidence = edge.get('evidence') or {}
    if not isinstance(evidence, dict) or not confirmed_call_edge(edge, source):
        return False
    recorded = edge.get('source_file')
    if recorded and (not isinstance(recorded, str) or recorded.replace('\\', '/') != file):
        return False
    return (_consistent(source, hashes.get(file), edge, evidence, 'sourceHash')
            and _consistent(target, hashes.get(target_file), edge, evidence, 'targetHash'))


class HeaderSites:
    """Keep a single local file binding per captured #include, independently of imports."""

    def __init__(self, hashes):
        """Use the snapshot manifest when present; never resolve headers against disk."""
        if not isinstance(hashes, dict):
            raise ModuleAnalysisError('Expected a file hash map')
        self.hashes = hashes
        self.sites = {}
        self.coverage = dict(raw=0, duplicates=0, external=0, unresolved=0, uncertain=0, ambiguous=0)

    def add(self, edge, source, target):
        """Retain observed provider and confidence. Conflicting targets invalidate the entire line."""
        counts = self.coverage
        counts['raw'] += 1
        if counts['raw'] > MAX_IMPORTS:
            raise ModuleAnalysisError('Header fact budget exceeded', code='module_analysis_budget', status=413)
        if not source or not target:
            counts['unresolved'] += 1
            return
        if not _local_source(source, self.hashes) or not _local_source(target, self.hashes):
            counts['external'] += 1
            return
        try:
            file = project_path(source.get('file') or source.get('source_file'))
            header = project_path(target.get('file') or target.get('source_file'))
        except ModuleAnalysisError:
            counts['unresolved'] += 1
            return
        if self.hashes and (file not in self.hashes or header not in self.hashes):
            counts['unresolved'] += 1
            return
        if not verified_dependency(edge, source, file, target, header, self.hashes):
            counts['uncertain'] += 1
            return
        line = _line(edge)
        # A preprocessor line names one header. Without a line, deduplicate by file pair only.
        key = file, line or 0, '' if line else header
        if key in self.sites:
            previous = self.sites[key]
            if previous is None:
                return
            if previous[0]['targetFile'] != header:
                self.sites[key] = None
                counts['ambiguous'] += 1
                return
            counts['duplicates'] += 1
            # Equivalent facts can carry different IDs. Pick a stable witness across graph order.
            if digest(previous[1]) <= digest(edge):
                return
        evidence = edge.get('evidence') or {}
        site = {'file': file, 'targetFile': header, 'line': line, 'relation': 'includes',
                'sourceNodeId': source['id'], 'targetNodeId': target['id'],
                'provider': edge.get('provider') or source.get('provider') or 'unknown',
                'confidence': edge.get('confidence') or evidence.get('confidence') or 'unknown'}
        self.sites[key] = site, edge

    def accepted(self):
        """Yield only unambiguous local sites with the original edge for raw provenance."""
        for value in self.sites.values():
            if value is not None:
                yield value

    def group(self, owners, cancel_event):
        """Keep same-block headers pageable and show inter-block evidence first."""
        sites, grouped = [], defaultdict(list)
        for index, (site, _) in enumerate(self.accepted()):
            _check_cancel(cancel_event, index)
            source, target = owners[site['file']], owners[site['targetFile']]
            site.update(sourceBlock=source, targetBlock=target)
            sites.append(site)
        sites.sort(key=lambda s: (s['sourceBlock'] == s['targetBlock'], s['file'], s['line'] or 0, s['targetFile']))
        for index, site in enumerate(sites):
            _check_cancel(cancel_event, index)
            if site['sourceBlock'] != site['targetBlock']:
                grouped[site['sourceBlock'], site['targetBlock']].append(site)
        edges = []
        for source, target in sorted(grouped):
            rows = grouped[source, target]
            edges.append({'source': source, 'target': target, 'relation': 'includes',
                          'count': len(rows), 'evidence': rows})
        return sites, edges


def _sites(edges, by_id, hashes, coverage, cancel_event, headers):
    """Join file and symbol facts from the same import site without inflating edge weights."""
    sites = defaultdict(set)
    for i, edge in enumerate(edges):
        _check_cancel(cancel_event, i)
        if not isinstance(edge, dict):
            raise ModuleAnalysisError('Expected an edge object')
        relation = edge.get('relation') or edge.get('type')
        if relation == 'includes':
            if not isinstance(edge.get('source'), str) or not isinstance(edge.get('target'), str):
                raise ModuleAnalysisError('Expected string header endpoints')
            headers.add(edge, by_id.get(edge['source'], (None,))[0], by_id.get(edge['target'], (None,))[0])
            continue
        if not isinstance(relation, str) or relation not in IMPORTS:
            continue
        coverage['rawImports'] += 1
        if coverage['rawImports'] > MAX_IMPORTS:
            raise ModuleAnalysisError('Import fact budget exceeded', code='module_analysis_budget', status=413)
        if not isinstance(edge.get('source'), str) or not isinstance(edge.get('target'), str):
            raise ModuleAnalysisError('Expected string import endpoints')
        source, file = by_id.get(edge.get('source'), (None, None))
        target, target_file = by_id.get(edge.get('target'), (None, None))
        if target and (target.get('kind') == 'external' or target.get('external')):
            coverage['external'] += 1
            continue
        if not file or not target_file:
            coverage['unresolved'] += 1
            continue
        if not verified_dependency(edge, source, file, target, target_file, hashes):
            coverage['uncertain'] += 1
            continue
        key = file, target_file, _line(edge) or 0
        facts = sites[key]
        deferred = relation == 'dynamic_import' or edge.get('deferred') is True
        fact = relation, source['id'], target['id'], deferred
        if fact in facts:
            coverage['duplicates'] += 1
            continue
        facts.add(fact)
    return sites


def _aggregate(sites, owners, cancel_event):
    """Expose every file dependency, including internal sites, and only cross-block arrows."""
    imports, grouped, imported = [], defaultdict(list), set()
    for i, key in enumerate(sorted(sites)):
        _check_cancel(cancel_event, i)
        file, target, line = key
        facts = [{'relation': rel, 'sourceNodeId': src, 'targetNodeId': dst, 'deferred': lazy}
                 for rel, src, dst, lazy in sorted(sites[key])]
        site = {'file': file, 'targetFile': target, 'line': line or None, **facts[0], 'facts': facts}
        imports.append(site)
        if owners[file] != owners[target]:
            grouped[owners[file], owners[target]].append(site)
            imported.update(f['targetNodeId'] for f in facts)
    edges = []
    for i, (src, dst) in enumerate(sorted(grouped)):
        _check_cancel(cancel_event, i)
        evidence = grouped[src, dst]
        edges.append({'source': src, 'target': dst, 'count': len(evidence), 'evidence': evidence})
    return imports, edges, imported


def _blocks(by_id, owners, imported, cancel_event):
    """Keep isolated files visible; list public declarations and observed interfaces by location."""
    files, interfaces = defaultdict(list), defaultdict(list)
    for i, file in enumerate(sorted(owners)):
        _check_cancel(cancel_event, i)
        files[owners[file]].append(file)
    for i, (node, file) in enumerate(by_id.values()):
        _check_cancel(cancel_event, i)
        if file:
            interface = _interface(node, file, node['id'] in imported)
            if interface:
                interfaces[owners[file]].append(interface)
    blocks = []
    for i, folder in enumerate(sorted(files)):
        _check_cancel(cancel_event, i)
        interfaces[folder].sort(key=lambda d: (d['file'], d['line'] or 0, d['nodeId']))
        blocks.append({'id': folder, 'files': files[folder], 'interfaces': interfaces[folder]})
    return blocks


def build_import_graph(graph: dict, *, depth: int = 2, cancel_event=None, functional=False) -> dict:
    """Project a pinned Atlas graph by its first depth folder segments, preserving site evidence.

    No code is executed. Missing import locations are grouped by file pair. Coverage describes
    captured static evidence only, never dynamic reachability or the whole runtime API.
    """
    _check_cancel(cancel_event)
    if type(depth) is not int or not 1 <= depth <= 32:
        raise ModuleAnalysisError('Expected folder depth from 1 to 32')
    if not isinstance(graph, dict) or not all(isinstance(graph.get(k), list) for k in ('nodes', 'edges')):
        raise ModuleAnalysisError('Expected snapshot node and edge arrays')
    if len(graph['nodes']) > MAX_NODES or len(graph['edges']) > MAX_EDGES:
        raise ModuleAnalysisError('Import graph budget exceeded', code='module_analysis_budget', status=413)
    metadata = graph.get('metadata') or {}
    if not isinstance(metadata, dict):
        raise ModuleAnalysisError('Expected snapshot metadata')
    diagnostics = metadata.get('analysisDiagnostics') or {}
    hashes = metadata.get('sourceFileHashes') or {}
    if not isinstance(diagnostics, dict) or not isinstance(hashes, dict):
        raise ModuleAnalysisError('Expected analysis diagnostics and file hash maps')
    state = graph.get('analysisStatus') or metadata.get('analysisStatus') or diagnostics.get('analysisStatus') or 'unknown'
    coverage = {'sourceAnalysisStatus': state, 'rawImports': 0, 'duplicates': 0, 'external': 0,
                'unknownNodes': 0, 'uncertain': 0, 'unresolved': 0}
    by_id, owners = _index(graph['nodes'], depth, hashes, coverage, cancel_event)
    headers = HeaderSites(hashes)
    sites = _sites(graph['edges'], by_id, hashes, coverage, cancel_event, headers)
    if functional:
        refine_areas(owners, sites, cancel_event, _check_cancel)
    imports, edges, imported = _aggregate(sites, owners, cancel_event)
    includes, include_edges = headers.group(owners, cancel_event)
    blocks = _blocks(by_id, owners, imported, cancel_event)
    reasons = []
    if state != 'complete' or graph.get('truncated') or metadata.get('truncated') or diagnostics.get('truncated'):
        reasons.append('source-analysis-not-confirmed-complete')
    if coverage['unknownNodes']:
        reasons.append('ownership-incomplete')
    if coverage['unresolved'] or coverage['uncertain'] or coverage['external']:
        reasons.append('dependency-binding-incomplete')
    if any(headers.coverage[key] for key in ('external', 'unresolved', 'uncertain', 'ambiguous')):
        reasons.append('header-binding-incomplete')
    if not coverage['rawImports']:
        reasons.append('no-import-evidence')
    coverage.update(files=len(owners), blocks=len(blocks), imports=len(imports), includes=len(includes),
                    includeCoverage=headers.coverage, crossBlockIncludes=sum(edge['count'] for edge in include_edges),
                    partial=bool(reasons), status='partial' if reasons else 'complete', unknownReasons=reasons)
    _check_cancel(cancel_event)
    return {'blocks': blocks, 'edges': edges, 'imports': imports, 'coverage': coverage,
            'includes': includes, 'includeEdges': include_edges}
