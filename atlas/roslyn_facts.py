"""Project Roslyn declarations into Graphify 0.9.85's pre-resolution file format."""
from collections import Counter
from hashlib import sha256
from pathlib import Path, PurePosixPath

_TYPES = {'class', 'interface', 'record', 'struct', 'enum', 'delegate'}
_METHODS = {'method', 'constructor', 'operator', 'destructor', 'local_function'}


def _context(context: dict) -> dict:
    """Expose the owning project and target without repeating compiler flags on each symbol."""
    return {'project': context.get('project', ''), 'framework': context.get('framework', '')}


def _include(record: dict, context: dict) -> None:
    """Keep distinct build scopes on a shared declaration or site, preserving input order."""
    scopes = record['metadata']['roslyn']['contexts']
    if context not in scopes:
        scopes.append(context)


def _node(source: str, declaration: dict) -> dict:
    """Keep physical coordinates, exact IDs and signatures, including overloads on one line."""
    kind = declaration['kind']
    details = {key: declaration[key] for key in ('signature', 'qualifiedName', 'endLine', 'column')}
    if kind == 'method':
        details['parameterCount'] = declaration.get('parameterCount')
    details['contexts'] = []
    node = {'id': declaration['id'], 'label': declaration['label'], 'kind': kind,
            'file_type': 'code', 'source_file': source, 'source_location': f"L{declaration['line']}",
            'metadata': {'roslyn': details}}
    if kind in _TYPES or kind in _METHODS:
        node['_callable'] = True
    if kind in _TYPES:
        node['_callable_class'] = True
    return node


def _edge(source: str, target: str, relation: str, path: str, line: int) -> dict:
    """Keep compiler-selected targets distinct from subsequent provider name resolution."""
    evidence = {'contexts': [], 'scope': 'batch-local' if relation == 'calls' else 'syntax'}
    edge = {'source': source, 'target': target, 'relation': relation, 'confidence': 'EXTRACTED',
            'source_file': path, 'source_location': f'L{line}', 'weight': 1.0,
            'metadata': {'roslyn': evidence}}
    if relation == 'calls':
        edge['context'] = 'call'
        evidence['runtimeSelectionKnown'] = False
    return edge


def _unresolved(path: str, site: dict) -> dict:
    """Offer receiver-aware lookups only. Bare unresolved names cannot safely bind corpus-wide."""
    # The shared direct-call pass otherwise turns an arbitrary unique name in a
    # different namespace or language into a call. A missing receiver leaves
    # the site pending for a subsequent scoped analysis.
    return {'caller_nid': site['source'], 'callee': site['name'], 'lang': 'csharp',
            'is_member_call': True, 'receiver': site.get('receiver') or None,
            'source_file': path, 'source_location': f"L{site['line']}",
            'metadata': {'roslyn': {'contexts': [], 'column': site['column'],
                                    'argumentCount': site['argumentCount']}}}


def graphify_facts(root: Path, relative: str, variants: list[tuple[dict, dict]]) -> dict:
    """Merge successful target variants of one file for Graphify's global resolver.

    The caller has already fenced the source hash. Paths are logical POSIX
    coordinates under the absolute checkout root. Inputs remain reusable across
    jobs. A failed or mismatched variant requires file-level provider fallback.
    """
    filename = PurePosixPath(relative)
    if (not variants or not root.is_absolute() or filename.is_absolute() or '..' in filename.parts
            or filename.as_posix() != relative or '\\' in relative or ':' in relative
            or filename.suffix.lower() != '.cs'):
        raise ValueError('Invalid Roslyn file identity')
    path = str(root / filename)
    file_id = 'roslyn-file:' + sha256(relative.encode()).hexdigest()[:32]
    file = {'id': file_id, 'label': filename.name, 'kind': 'file', 'file_type': 'code',
            'source_file': path, 'source_location': 'L1', 'metadata': {'roslyn': {'contexts': []}}}
    nodes, edges, raw = {file_id: file}, {}, {}
    for context, result in variants:
        if result.get('path') != relative or result.get('ok') is not True or not result.get('nodes'):
            raise ValueError('Incomplete Roslyn file variant')
        scope = _context(context)
        _include(file, scope)
        # Send direct references once per file and target. A shared file may
        # have a different reference list in each project or framework.
        if context.get('references'):
            file['metadata']['roslyn'].setdefault('references', []).append(
                {**scope, 'projects': context['references']})
        for declaration in result['nodes']:
            key = declaration['id']
            if key not in nodes:
                nodes[key] = _node(path, declaration)
            _include(nodes[key], scope)
        owned = set()
        occurrences = Counter()
        for item in result['edges']:
            source, target, relation, line = item['source'], item['target'], item['relation'], item['line']
            if relation == 'contains':
                owned.add(target)
            # Distinct calls can share a line. Merge only corresponding occurrences
            # from equivalent framework passes.
            identity = source, target, relation, line
            occurrences[identity] += 1
            key = (*identity, occurrences[identity])
            if key not in edges:
                edges[key] = _edge(source, target, relation, path, line)
            _include(edges[key], scope)
        for declaration in result['nodes']:
            target = declaration['id']
            if target not in owned:
                key = file_id, target
                if key not in edges:
                    edges[key] = _edge(file_id, target, 'contains', path, declaration['line'])
                _include(edges[key], scope)
        for site in result.get('calls', []):
            if site.get('target'):
                continue
            key = (site['source'], site['line'], site['column'], site['name'],
                   site.get('receiver'), site['argumentCount'])
            if key not in raw:
                raw[key] = _unresolved(path, site)
            _include(raw[key], scope)
    _method_ownership(nodes, edges.values())
    return {'nodes': list(nodes.values()), 'edges': list(edges.values()), 'raw_calls': list(raw.values())}


def _method_ownership(nodes, edges):
    """Supply Graphify's method index only for unambiguous owner/name pairs.

    The provider's member resolver stores a single target for a normalized
    method name. An overload set would silently select its last member.
    """
    methods = {}
    counts = Counter()
    for edge in edges:
        if edge['relation'] != 'contains' or nodes[edge['source']]['kind'] not in _TYPES:
            continue
        node = nodes[edge['target']]
        if node['kind'] not in _METHODS:
            continue
        label = ''.join(c.lower() for c in node['label'] if c.isascii() and c.isalnum())
        identity = edge['source'], label
        methods[node['id']] = edge, identity
        counts[identity] += 1
    for edge, identity in methods.values():
        if identity[1] and counts[identity] == 1:
            edge['relation'] = 'method'
        else:
            # Restore ownership once the provider's single-target name index
            # can no longer turn an overload set into a guessed call.
            edge['metadata']['roslyn']['deferredMethod'] = True
