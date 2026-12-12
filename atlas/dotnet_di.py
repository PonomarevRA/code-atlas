"""Recognize bounded registration declarations and attach evidence to existing C# dispatch."""
from collections import defaultdict
from hashlib import sha256

from .interface_source import text, type_parts

_DI = 'Microsoft.Extensions.DependencyInjection'
_COLLECTION = f'{_DI}.IServiceCollection'
_OPERATIONS = {f'{prefix}{lifetime}': (lifetime.lower(), bool(prefix == 'TryAdd'))
               for prefix in ('Add', 'TryAdd') for lifetime in ('Scoped', 'Singleton', 'Transient')}
_MARKERS = tuple(name.encode() for name in _OPERATIONS)
MAX_FACTS = 1024
MAX_PER_METHOD = 32


def _walk_body(root):
    """Walk one body without treating nested delegates as executed registrations."""
    pending = [root]
    while pending:
        node = pending.pop()
        yield node
        if node.type not in {'local_function_statement', 'lambda_expression', 'anonymous_method_expression'}:
            pending.extend(reversed(node.named_children))


def _receivers(model, method):
    """Accept only a parameter explicitly typed as the framework service collection."""
    owner = method['owner']
    receivers = set()
    for parameter in method['parameters']:
        name = parameter['name']
        declared = parameter['type'].removeprefix('global::')
        if declared == _COLLECTION or (declared == 'IServiceCollection' and _DI in owner['usings']
                                       and model.resolve(declared, owner) is None):
            receivers.add(name)
    return receivers


def _direct_declaration(invocation, body):
    """Identify straight-line statements; unmodeled contexts remain conditional."""
    node = invocation.parent
    if node == body and body.type == 'arrow_expression_clause':
        return True
    return bool(node and node.type == 'expression_statement' and node.parent == body)


def _registration(model, method, node, source, receivers, body, digest):
    """Read a direct generic registration and resolve locally known type identities."""
    function = node.child_by_field_name('function')
    if not function or function.type != 'member_access_expression':
        return None
    receiver = function.child_by_field_name('expression')
    generic = function.child_by_field_name('name')
    if not receiver or receiver.type != 'identifier' or text(receiver, source) not in receivers:
        return None
    if not generic or generic.type != 'generic_name' or len(generic.named_children) != 2:
        return None
    token, types = generic.named_children
    operation = text(token, source)
    if operation not in _OPERATIONS or not 1 <= len(types.named_children) <= 2:
        return None
    owner = method['owner']
    service = text(types.named_children[0], source)
    if len(service) > 400:
        return None
    arguments = node.child_by_field_name('arguments')
    params = [child for child in arguments.named_children if child.type == 'argument'] if arguments else []
    implementation = text(types.named_children[-1], source) if arguments and not params else ''
    if len(implementation) > 400:
        return None
    lifetime, try_add = _OPERATIONS[operation]
    mode = 'type' if implementation else 'factory-or-overload'
    service_type = model.resolve(service, owner)
    implementation_type = model.resolve(implementation, owner) if implementation else None
    return {'registrationMethod': operation, 'lifetime': lifetime, 'tryAdd': try_add,
            'mode': mode, 'conditional': not _direct_declaration(node, body),
            'service': service, 'serviceType': service_type if service_type and model.definition(service_type) else None,
            'implementation': implementation or None,
            'implementationType': implementation_type if implementation_type and model.definition(implementation_type) else None,
            'file': owner['file'], 'registrationScope': f"{owner['qualifiedName']}.{method['name']}"[:400],
            'line': node.start_point.row + 1, 'sourceHash': digest,
            'runtimeSelectionKnown': False}


def captured_file_matcher(graph, model):
    """Reuse exact extracted hashes for both declarations and annotated dispatch endpoints."""
    snapshot_hashes = graph.get('metadata', {}).get('sourceFileHashes', {})
    matches = {}

    def matching_hash(file):
        """Hash a file at most once and return the captured identity only when it matches."""
        if file not in matches:
            source = model.files.get(file)
            captured = snapshot_hashes.get(file)
            matches[file] = captured if source is not None and captured == sha256(source).hexdigest() else None
        return matches[file]

    return matching_hash


def _collect(graph, model, eligible_projects, matching_hash):
    """Use the existing C# AST and require exact source hashes before publishing."""
    owners = {node['id']: node.get('codeProjectId') for node in graph.get('nodes', [])}
    marker_files, methods = {}, {}
    total = 0
    truncated = model.truncated
    for method in model.methods:
        if not method['id'] or owners.get(method['id']) not in eligible_projects:
            continue
        file = method['owner']['file']
        source = model.files[file]
        if file not in marker_files:
            marker_files[file] = any(marker in source for marker in _MARKERS)
        if not marker_files[file]:
            continue
        digest = matching_hash(file)
        if not digest:
            truncated = True
            continue
        body = method['ast'].child_by_field_name('body')
        receivers = _receivers(model, method)
        if body is None or not receivers:
            continue
        for node in _walk_body(body):
            if node.type != 'invocation_expression' or node.has_error:
                continue
            fact = _registration(model, method, node, source, receivers, body, digest)
            if fact:
                facts = methods.setdefault(method['id'], [])
                if total >= MAX_FACTS:
                    return methods, True
                if len(facts) >= MAX_PER_METHOD:
                    truncated = True
                    break
                facts.append(fact)
                total += 1
    return methods, truncated


def _dispatch_evidence(edge, services, verified_pairs):
    """Use AST-checked identities even when a provider emitted the dispatch edge first."""
    if edge.get('relation') != 'dispatches_to':
        return edge
    types = verified_pairs.get((edge['source'], edge['target']), ())
    if len(types) != 1:
        return edge
    (service, implementation), = types
    proof = edge.get('evidence') or {}
    candidates = services.get(service, ())
    matches = [item for item in candidates if item['implementationType'] == implementation and implementation]
    if not matches:
        return edge
    result = dict(proof)
    result.setdefault('interfaceType', service)
    result.setdefault('implementationType', implementation)
    result.setdefault('runtimeSelectionKnown', False)
    result.update(diRegistrations=matches[:3], diCandidateCount=len(candidates),
                  diRegistrationsTruncated=len(matches) > 3,
                  diUnresolvedCount=sum(not item['implementationType'] for item in candidates))
    return {**edge, 'evidence': result}


def enrich_dotnet_di(graph, model, eligible_projects, verified_pairs, matching_hash):
    """Add snapshot facts to registration methods and evidence to existing C# transitions."""
    methods, truncated = _collect(graph, model, eligible_projects, matching_hash)
    services = defaultdict(list)
    for facts in methods.values():
        for fact in facts:
            service = fact['serviceType']
            if not service:
                continue
            _, arguments, _ = type_parts(service)
            # Dispatch evidence currently names the generic definition without its arguments.
            if not arguments:
                services[service].append(fact)
    for node in graph['nodes']:
        facts = methods.get(node['id'])
        if facts:
            node['dotnetRegistrations'] = facts
    graph['metadata']['dotnetDI'] = {'registrationCount': sum(map(len, methods.values())),
                                    'truncated': truncated, 'runtimeSelectionKnown': False}
    graph['edges'] = [_dispatch_evidence(edge, services, verified_pairs) for edge in graph['edges']]
    return graph
