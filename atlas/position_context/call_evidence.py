"""Report visible gaps separately from position resolution and raw graph edges."""
import ast
from collections import Counter

from ..flow_languages.parsed_source import parsed_tree, retained_python_context


_SITE_BUDGET = 16
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _scope_items(scope):
    """Walk one function without crossing into nested callables or classes."""
    pending = list(reversed(scope.body))
    while pending:
        item = pending.pop()
        yield item
        if not isinstance(item, (*_FUNCTIONS, ast.ClassDef, ast.Lambda)):
            pending.extend(reversed(list(ast.iter_child_nodes(item))))


def python_call_sites(loaded, node):
    """Count lexical calls in one verified declaration, including opaque flow branches.

    A flow summary can omit calls inside a with statement or after an import.
    Count by line and final identifier without guessing the runtime receiver,
    crossing nested definitions, or admitting two same-name calls on one line.
    """
    from ..flow_languages.python_support.source import declaration_context, resolve
    tree = parsed_tree(loaded, 'python', lambda data: ast.parse(loaded['text']))
    declarations, limited = retained_python_context(loaded, tree, lambda: declaration_context(tree))
    selected = None if limited else resolve(declarations, node)
    sites = Counter()
    if not selected or not isinstance(selected[0], _FUNCTIONS):
        return sites
    for item in _scope_items(selected[0]):
        if not isinstance(item, ast.Call):
            continue
        if isinstance(item.func, ast.Name):
            sites[item.lineno, item.func.id] += 1
        elif isinstance(item.func, ast.Attribute):
            sites[item.lineno, item.func.attr] += 1
    return sites


def _bindings(function, name):
    """Count potential local bindings, including assignments in conditional branches."""
    count = sum(arg.arg == name for arg in ast.walk(function.args) if isinstance(arg, ast.arg))
    for item in _scope_items(function):
        if isinstance(item, ast.Name) and item.id == name and isinstance(item.ctx, (ast.Store, ast.Del)):
            count += 1
        elif isinstance(item, (ast.Nonlocal, ast.Global)) and name in item.names:
            count += 1
        elif isinstance(item, (ast.ClassDef, *_FUNCTIONS, ast.ExceptHandler)) and item.name == name:
            count += 1
        elif isinstance(item, ast.alias) and (item.asname or item.name.split('.')[0]) == name:
            count += 1
        elif isinstance(item, (ast.MatchAs, ast.MatchStar)) and item.name == name:
            count += 1
    return count


def _constructor(outer, function, receiver):
    """Accept only a single direct outer assignment before the nested definition."""
    if not isinstance(outer, _FUNCTIONS) or _bindings(function, receiver) or _bindings(outer, receiver) != 1:
        return None
    for stmt in outer.body:
        if stmt.lineno >= function.lineno:
            break
        if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1:
            continue
        target = stmt.targets[0]
        if (isinstance(target, ast.Name) and target.id == receiver and isinstance(stmt.value, ast.Call)
                and isinstance(stmt.value.func, ast.Name)):
            return stmt.value.func.id, stmt.lineno
    return None


def _python_sites(selection, analysis, missing, calls, budget):
    """Extract lexical closure and callback sites only in the selected current declaration."""
    filename = selection['file']
    loaded = analysis.files.get(filename)
    if not filename.endswith('.py') or not isinstance(loaded, dict) or not selection['astAvailable']:
        return
    tree = parsed_tree(loaded, 'python', lambda data: ast.parse(loaded['text']))
    start = selection['sourceEvidence'].get('line')
    for outer in ast.walk(tree):
        if not isinstance(outer, (ast.ClassDef, *_FUNCTIONS)):
            continue
        for function in outer.body:
            if not isinstance(function, _FUNCTIONS) or function.lineno != start:
                continue
            factories = {}
            for call in _scope_items(function):
                if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                    continue
                method, receiver = call.func.attr, call.func.value
                key = call.lineno, method
                closure = isinstance(receiver, ast.Name) and key in missing and isinstance(outer, _FUNCTIONS)
                callback = method == 'submit' and key in calls and call.args and isinstance(outer, ast.ClassDef)
                if not closure and not callback:
                    continue
                if budget['remaining'] == 0:
                    budget['limited'] = True
                    return
                budget['remaining'] -= 1
                if closure:
                    if receiver.id not in factories:
                        factories[receiver.id] = _constructor(outer, function, receiver.id)
                    factory = factories[receiver.id]
                    if factory:
                        yield 'closure-assignment', factory[0], method, call.lineno, factory[1]
                if callback:
                    target = call.args[0]
                    if (isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)
                            and target.value.id == 'self'):
                        yield 'submitted-callback', outer.name, target.attr, call.lineno, outer.lineno


def call_coverage(selection, analysis, nodes, anchor):
    """Summarize unresolved lexical events and at most four unverified navigation hints.

    An exact source position can have no outgoing edges. Name matches are only
    candidates from the pinned snapshot and never change traversal or binding.
    """
    evidence = selection['sourceEvidence']
    if not anchor or selection['status'] != 'resolved' or evidence.get('sourceStatus') != 'parsed':
        return {'status': 'unknown', 'runtimeStatus': 'unknown'}
    calls = [e for e in evidence.get('events', ()) if e.get('kind') in ('call', 'log', 'span')]
    missing = [e for e in calls if not e.get('targetNodeIds')]
    hints, limited = _navigation_hints(selection, analysis, nodes, calls, missing)
    limited = limited or any((selection.get('analysisTruncation') or {}).values())
    return {'status': 'partial' if missing or limited or hints else 'observed',
            'runtimeStatus': 'unknown', 'observedCalls': len(calls), 'withoutTarget': len(missing),
            'analysisLimited': limited, 'candidates': hints,
            'examples': [{'line': e.get('line'), 'callee': str(e.get('callee') or '')[:120]} for e in missing[:4]]}


def _navigation_hints(selection, analysis, nodes, calls, missing):
    """Inspect only emitted sites and resolve all requested names with one pass over the graph."""
    if not calls:
        return [], False
    budget = {'remaining': _SITE_BUDGET, 'limited': False}
    keys = {(e.get('line'), e['callee']) for e in missing if isinstance(e.get('callee'), str)}
    observed = {(e.get('line'), e['callee']) for e in calls if isinstance(e.get('callee'), str)}
    sites = list(_python_sites(selection, analysis, keys, observed, budget))
    if not sites:
        return [], budget['limited']
    wanted = {(owner, method, kind == 'submitted-callback') for kind, owner, method, _, _ in sites}
    targets = {}
    for node in nodes.values():
        owner = (node.get('callableFacts') or {}).get('declaringType')
        method = (node.get('memberFacts') or {}).get('name')
        if not isinstance(owner, str) or not isinstance(method, str):
            continue
        for local in (False, True):
            key = owner, method, local
            if key in wanted and (not local or node.get('file') == selection['file']):
                targets[key] = None if key in targets else node['id']
    hints = []
    for kind, owner, method, line, basis in sites:
        target = targets.get((owner, method, kind == 'submitted-callback'))
        if not target:
            continue
        if len(hints) >= 4:
            return hints, True
        hints.append({'kind': kind, 'status': 'candidate', 'nodeId': target, 'line': line,
                      'basisLine': basis, 'declaringType': owner[:120], 'method': method[:120]})
    return hints, budget['limited']
