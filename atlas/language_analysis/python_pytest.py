"""Read pytest decorator evidence without importing tests, plugins or conftest."""

import ast


def _reference(node, aliases):
    """Match only short dotted names rooted at a direct, unshadowed import."""
    parts = []
    while isinstance(node, ast.Attribute) and len(parts) < 3:
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name) and node.id in aliases:
        return '.'.join((aliases[node.id], *reversed(parts)))
    return ''


def _identifier(node):
    """Do not publish arbitrary literals from user-supplied decorators."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        if len(node.value) <= 128 and node.value.isidentifier():
            return node.value
    return None


def _keyword(call, name):
    """Return a literal keyword expression without resolving dictionary expansions."""
    return next((arg.value for arg in call.keywords if arg.arg == name), None)


def _parameter_names(expr):
    """A single string name treats even a tuple as one value in pytest."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str) and len(expr.value) <= 4096:
        names = [name.strip() for name in expr.value.split(',') if name.strip()]
        if all(len(name) <= 128 and name.isidentifier() for name in names):
            return names, len(names) == 1
    elif isinstance(expr, (ast.List, ast.Tuple)):
        names = [_identifier(item) for item in expr.elts]
        if all(names):
            return names, False
    return [], False


def _arity_mismatch(rows, names, single, aliases):
    """Prove wrong arity only for explicit vectors without unpacked arguments."""
    if not isinstance(rows, (ast.List, ast.Tuple)):
        return None
    for row in rows.elts:
        if isinstance(row, ast.Call) and _reference(row.func, aliases) == 'pytest.param':
            values = row.args
        elif not single and isinstance(row, (ast.List, ast.Tuple)):
            values = row.elts
        else:
            continue
        if len(values) != len(names) and not any(isinstance(v, ast.Starred) for v in values):
            return row.lineno
    return None


def _parameters(call, aliases, report):
    """Capture direct parameters separately from fixture requests."""
    expr = call.args[0] if call.args else _keyword(call, 'argnames')
    names, single = _parameter_names(expr)
    if not names:
        return []
    rows = call.args[1] if len(call.args) > 1 else _keyword(call, 'argvalues')
    mismatch = _arity_mismatch(rows, names, single, aliases)
    if mismatch:
        report('pytest.param-count', mismatch, 'error',
               'Match the number of values in this case to the names in parametrize.')
    if len(set(names)) != len(names):
        report('pytest.duplicate-parameter', call.lineno, 'error',
               'Give each parameter a unique name in this parametrize mark.')
    indirect = _keyword(call, 'indirect')
    if indirect is None or isinstance(indirect, ast.Constant) and indirect.value is False:
        return names
    # Indirect parameters are still fixture requests.
    if isinstance(indirect, (ast.List, ast.Tuple)):
        fixtures = {_identifier(item) for item in indirect.elts}
        return [name for name in names if name not in fixtures]
    return []


def _required_args(node, method):
    """Collect required, keyword-addressable arguments, excluding bound receivers."""
    args = node.args
    offset = int(method and not args.posonlyargs)
    result = [arg.arg for arg in args.args[offset:max(0, len(args.args) - len(args.defaults))]]
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        if default is None:
            result.append(arg.arg)
    return result


def _marks(node, aliases, report):
    """Resolve class or function marks once, including aliases for pytest.mark."""
    requests = []
    parameters = []
    for decorator in node.decorator_list:
        if not isinstance(decorator, ast.Call):
            continue
        ref = _reference(decorator.func, aliases)
        if ref == 'pytest.mark.parametrize':
            parameters.extend(_parameters(decorator, aliases, report))
        elif ref == 'pytest.mark.usefixtures':
            for arg in decorator.args:
                if value := _identifier(arg):
                    requests.append(value)
    return parameters, requests


def class_marks(node, aliases, report):
    """Keep class-level inputs small when a suite contains many individual tests."""
    parameters, requests = _marks(node, aliases, report)
    if len(parameters) > 32 or len(requests) > 32:
        raise OverflowError
    return parameters, requests


def candidate(node, qualified, aliases, report, inherited, test_file):
    """Describe a conventional test or explicit fixture, without claiming discovery or execution."""
    fixture = False
    method = inherited is not None
    name = node.name
    for decorator in node.decorator_list:
        call = decorator if isinstance(decorator, ast.Call) else None
        expr = call.func if call else decorator
        if _reference(expr, aliases) in {'pytest.fixture', 'pytest_asyncio.fixture'}:
            fixture = True
            if call:
                name = _identifier(_keyword(call, 'name')) or name
        elif isinstance(expr, ast.Name) and expr.id == 'staticmethod':
            method = False
    if not fixture and not (test_file and node.name.startswith('test')):
        return None
    parameters, requests = [], []
    if not fixture:
        parameters, requests = _marks(node, aliases, report)
        if inherited is not None:
            parameters.extend(inherited[0])
            requests.extend(inherited[1])
    direct = set(parameters)
    for arg in _required_args(node, method):
        if arg not in direct:
            requests.append(arg)
    return {'name': name, 'qualifiedName': qualified, 'line': node.lineno,
            'role': 'fixture' if fixture else 'test', 'fixtures': list(dict.fromkeys(requests)),
            'parameters': parameters}
