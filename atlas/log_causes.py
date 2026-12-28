"""Bounded, one-hop lexical leads for Python diagnostic events inside exception handlers."""

import ast

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_BOUNDARIES = (*_FUNCTIONS, ast.ClassDef, ast.Lambda)
_MAX_VISITS = 16_000


def _matching_raise(node, reason):
    """Match a raised exception by its short class name, without executing imports."""
    target = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
    return (isinstance(target, ast.Name) and target.id == reason
            or isinstance(target, ast.Attribute) and target.attr == reason)


def _target(call, methods, functions):
    """Only consider a unique local function or a lexical self/cls call."""
    name = call.func
    if isinstance(name, ast.Name):
        return functions.get(name.id)
    if isinstance(name, ast.Attribute) and isinstance(name.value, ast.Name) and name.value.id in ('self', 'cls'):
        return methods.get(name.attr)
    return None


def _definitions(scope):
    """Ignore overloads and duplicate definitions rather than choosing an arbitrary body."""
    result = {}
    for item in scope.body:
        if isinstance(item, _FUNCTIONS):
            result[item.name] = None if item.name in result else item
    return result


def _inspect(body, reason, budget, callees=None, methods=None, functions=None):
    """Scan a protected body or a direct callee, skipping nested declarations."""
    stack = [(item, None) for item in reversed(body)]
    evidence = {}
    while stack and budget[0] > 0:
        node, guard = stack.pop()
        budget[0] -= 1
        if isinstance(node, _BOUNDARIES):
            continue
        if isinstance(node, ast.Raise) and _matching_raise(node, reason):
            evidence.setdefault('raiseLines', []).append(node.lineno)
            if guard:
                evidence.setdefault('conditionLines', []).append(guard)
        if isinstance(node, ast.Call):
            if reason == 'TimeoutError' and any(kw.arg == 'timeout' for kw in node.keywords):
                evidence.setdefault('timeoutCallLines', []).append(node.lineno)
            if callees is not None:
                target = _target(node, methods, functions)
                if target:
                    callees.setdefault(target, []).append(node.lineno)
        if isinstance(node, ast.If):
            stack.append((node.test, guard))
            stack.extend((child, node.lineno) for child in node.body)
            stack.extend((child, guard) for child in node.orelse)
        else:
            stack.extend((child, guard) for child in ast.iter_child_nodes(node))
    return {key: sorted(set(lines))[:6] for key, lines in evidence.items()}


def handler_leads(ancestors, reason):
    """Return possible raises or timeout calls, never a claim about execution or dispatch."""
    handler = next((x for x in reversed(ancestors) if isinstance(x, ast.ExceptHandler)), None)
    if not handler:
        return []
    outer = ancestors[:ancestors.index(handler)]
    function = next((x for x in reversed(outer) if isinstance(x, _FUNCTIONS)), None)
    if not function:
        return []
    scope = outer[outer.index(function) - 1]
    methods = _definitions(scope) if isinstance(scope, ast.ClassDef) else {}
    calls = {}
    budget = [_MAX_VISITS]
    details = _inspect(outer[-1].body, reason, budget, calls, methods, _definitions(outer[0]))
    candidates = []
    if details:
        candidates.append(dict(owner=function.name, ownerLine=function.lineno, **details))
    for target, lines in calls.items():
        if not budget[0] or len(candidates) >= 4:
            break
        details = _inspect(target.body, reason, budget)
        if details:
            candidates.append(dict(owner=target.name, ownerLine=target.lineno,
                                   callLines=sorted(set(lines))[:6], **details))
    return candidates
