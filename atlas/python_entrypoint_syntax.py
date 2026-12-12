"""Static Python receiver bindings for library decorators; analyzed modules are never imported."""
import ast
from collections import ChainMap
from dataclasses import dataclass
from itertools import chain
from pathlib import PurePosixPath

FACTORIES = {
    'fastapi.FastAPI': ('python-fastapi-v1', False),
    'fastapi.applications.FastAPI': ('python-fastapi-v1', False),
    'fastapi.APIRouter': ('python-fastapi-v1', True),
    'fastapi.routing.APIRouter': ('python-fastapi-v1', True),
    'mcp.server.fastmcp.FastMCP': ('python-fastmcp-v1', False),
    'mcp.server.fastmcp.server.FastMCP': ('python-fastmcp-v1', False),
    'fastmcp.FastMCP': ('python-fastmcp-v1', False),
}


@dataclass(frozen=True)
class Receiver:
    """A lexical framework instance, not a live app, configured transport or mounted router."""
    strategy: str
    router: bool = False
    prefix: str | None = ''


def qualified(expression, environment):
    """Resolve imported aliases and attributes without guessing unknown object types."""
    if isinstance(expression, ast.Name):
        return environment.get(expression.id)
    if isinstance(expression, ast.Attribute):
        owner = qualified(expression.value, environment)
        if isinstance(owner, str):
            return owner + '.' + expression.attr
    if isinstance(expression, ast.Constant) and isinstance(expression.value, str):
        return environment.get(expression.value)
    return None


def literal(expression):
    """Only a bounded string literal is a known route/name; expressions stay opaque."""
    if isinstance(expression, ast.Constant) and isinstance(expression.value, str) and len(expression.value) <= 500:
        return expression.value
    return None


def local_nodes(body):
    """Walk one lexical scope, keeping nested function/class bodies separate."""
    pending = list(reversed(body))
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            pending.extend(reversed(list(ast.iter_child_nodes(node))))


def _imports(nodes, module, is_package):
    """Resolve absolute and relative imports to names only; no source module executes."""
    bindings = {}
    package = module.split('.') if is_package else module.split('.')[:-1]
    for node in nodes:
        if isinstance(node, ast.Import):
            for item in node.names:
                bindings[item.asname or item.name.split('.')[0]] = item.name if item.asname else item.name.split('.')[0]
        elif isinstance(node, ast.ImportFrom):
            prefix = package[:len(package) - node.level + 1] if node.level else []
            owner = '.'.join([*prefix, *([node.module] if node.module else [])])
            for item in node.names:
                if item.name != '*':
                    bindings[item.asname or item.name] = owner + '.' + item.name
    return bindings


def _receiver(expression, environment):
    """Recognize explicit library construction or a previously resolved lexical instance."""
    if not isinstance(expression, ast.Call):
        value = qualified(expression, environment)
        return value if isinstance(value, Receiver) else None
    factory = qualified(expression.func, environment)
    if not isinstance(factory, str) or factory not in FACTORIES:
        return None
    strategy, router = FACTORIES[factory]
    prefix = ''
    for keyword in expression.keywords:
        if keyword.arg == 'prefix':
            prefix = literal(keyword.value)
    return Receiver(strategy, router, prefix)


def _argument_name(expression):
    """Keep only references qualified() could resolve to a Receiver after propagation."""
    if isinstance(expression, ast.Name):
        return expression.id
    if isinstance(expression, ast.Constant) and isinstance(expression.value, str):
        return expression.value
    return None


def _forwarded_calls(nodes, environment):
    """Retain argument names for cross-file binding, without holding call trees."""
    for node in nodes:
        if not isinstance(node, ast.Call) or not (node.args or node.keywords):
            continue
        key = qualified(node.func, environment)
        if not isinstance(key, str):
            continue
        # Positions must survive opaque arguments so later receivers bind correctly.
        args = tuple(_argument_name(arg) for arg in node.args)
        keywords = tuple((item.arg, _argument_name(item.value)) for item in node.keywords if item.arg)
        if any(args) or any(value for _, value in keywords):
            yield key, args, keywords


def _route_constants(body):
    """Match direct decorators to preceding local path literals without evaluating code.

    Only a local name (optionally plus one literal suffix) in a straight-line
    block is eligible. Unknown statements invalidate earlier assignments.
    """
    prefixes, routes = {}, {}
    for statement in body:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1 and isinstance(statement.targets[0], ast.Name):
            path = literal(statement.value)
            if path is not None and path.startswith('/'):
                prefixes[statement.targets[0].id] = (path, statement.lineno)
                continue
        if not isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            prefixes.clear()
            continue
        if not prefixes:
            continue
        prefixes.pop(statement.name, None)
        for decorator in statement.decorator_list:
            if not isinstance(decorator, ast.Call):
                continue
            expr = decorator.args[0] if decorator.args else next(
                (kw.value for kw in decorator.keywords if kw.arg == 'path'), None)
            suffix = ''
            if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
                suffix = literal(expr.right)
                expr = expr.left
            if suffix is None or not isinstance(expr, ast.Name) or expr.id not in prefixes:
                continue
            base, line = prefixes[expr.id]
            if len(base) + len(suffix) <= 500:
                routes[decorator] = (base + suffix, line)
    return routes


@dataclass(frozen=True)
class DecoratedHandler:
    """Retain decorator syntax and coordinates without retaining function bodies."""
    name: str
    lineno: int
    decorator_list: tuple


class PythonUnit:
    """One safely read file with bounded AST and independently tracked lexical scopes."""
    def __init__(self, filename, text, byte_hash, tree, source_roots=()):
        """Use an already parsed, budget-checked tree; retain source hash for captured evidence."""
        self.filename, self.byte_hash = filename, byte_hash
        path = PurePosixPath(filename)
        parts = path.with_suffix('').parts
        start = 0
        for marker in source_roots:
            expected = PurePosixPath(marker).parts
            for index in range(len(parts) - len(expected)):
                if parts[index:index + len(expected)] == expected:
                    start = max(start, index + len(expected))
        self.module = '.'.join(parts[start:])
        is_package = path.name == '__init__.py'
        if is_package:
            self.module = self.module.removesuffix('.__init__')
        self.scopes = []
        self._scope(tree, '', ChainMap(), is_package, None)
        # Evidence slicing uses UTF-8 byte columns without rescanning large files per decorator.
        self.lines = []
        if any(scope['declaration'] is not None for scope in self.scopes):
            self.lines = text.encode('utf-8').splitlines(keepends=True)

    def evidence(self, decorator):
        """Slice a lexical decorator using AST byte columns, bounded to 600 characters."""
        start, end = decorator.lineno - 1, decorator.end_lineno - 1
        if start == end:
            return self.lines[start][decorator.col_offset:decorator.end_col_offset].decode('utf-8')[:600]
        parts = [self.lines[start][decorator.col_offset:]]
        parts.extend(self.lines[start + 1:min(start + 600, end)])
        if end < start + 600:
            parts.append(self.lines[end][:decorator.end_col_offset])
        return b''.join(parts).decode('utf-8')[:600]

    def _scope(self, declaration, name, inherited, is_package, parent):
        """Resolve local assignments and parameter annotations; shadowing clears inherited values."""
        nodes = list(local_nodes(declaration.body))
        environment = inherited.new_child(_imports(nodes, self.module, is_package))
        assigned = set()
        parameters, positional = [], ()
        if isinstance(declaration, (ast.FunctionDef, ast.AsyncFunctionDef)):
            parameters = [*declaration.args.posonlyargs, *declaration.args.args]
            positional = tuple(p.arg for p in parameters)
            parameters.extend(declaration.args.kwonlyargs)
            for parameter in parameters:
                annotation = qualified(parameter.annotation, environment)
                environment[parameter.arg] = Receiver(*FACTORIES[annotation]) if isinstance(annotation, str) and annotation in FACTORIES else None
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                suffix = '.'.join(filter(None, [name, node.name]))
                environment[node.name] = self.module + '.' + suffix
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                value = _receiver(node.value, environment)
                for target in targets:
                    if isinstance(target, ast.Name):
                        environment[target.id] = value
                        assigned.add(target.id)
        # Retain just decorators and function coordinates. Nested bodies and module
        # statements are released as soon as the current file finishes.
        decorated = None
        if isinstance(declaration, (ast.FunctionDef, ast.AsyncFunctionDef)) and declaration.decorator_list:
            decorated = DecoratedHandler(declaration.name, declaration.lineno, tuple(declaration.decorator_list))
        routes = _route_constants(declaration.body) if assigned else {}
        scope = {'declaration': decorated, 'name': name, 'routes': routes,
                 'key': '.'.join(filter(None, [self.module, name])), 'env': environment,
                 'parameters': {p.arg for p in parameters} - assigned, 'positional': positional,
                 'calls': tuple(_forwarded_calls(nodes, environment)), 'parent': parent}
        self.scopes.append(scope)
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self._scope(node, '.'.join(filter(None, [name, node.name])), environment, is_package, scope)


def bind_registration_parameters(units):
    """Bind app parameters across the compact file summaries, allowing up to three hops.

    Duplicate declarations and conflicting framework arguments stay unknown.
    Scope environments inherit their parents' bindings unless locally shadowed.
    """
    targets, callers = {}, []
    for unit in units:
        for scope in unit.scopes:
            key = scope['key']
            targets[key] = None if key in targets else scope
            if scope['calls']:
                callers.append(scope)
    for _ in range(3):
        claims = {}
        for scope in callers:
            for key, args, keywords in scope['calls']:
                target = targets.get(key)
                if not target or not target['parameters']:
                    continue
                for name, argument in chain(zip(target['positional'], args), keywords):
                    if argument is None or name not in target['parameters']:
                        continue
                    value = scope['env'].get(argument)
                    if isinstance(value, Receiver):
                        claims.setdefault((key, name), set()).add(value)
        changed = False
        for (key, name), values in claims.items():
            value = next(iter(values)) if len(values) == 1 else None
            if targets[key]['env'].get(name) != value:
                targets[key]['env'][name] = value
                changed = True
        if not changed:
            break
