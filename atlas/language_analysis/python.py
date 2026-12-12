"""Static CPython pass for declarations, compile errors and local review hints."""

import ast
from pathlib import PurePosixPath
import re
from threading import Lock
import warnings

from .python_pytest import candidate, class_marks

_MAX_BYTES = 1024 * 1024
_MAX_NODES = 65_536
_MAX_DECLARATIONS = 512
_MAX_DIAGNOSTICS = 64
_MAX_TESTS = 256
_MAX_NAME = 512
_COLLECTION_BUILTINS = {'any', 'all', 'sum', 'min', 'max'}
_COOKIE = re.compile(r'^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)', re.ASCII)
_COMPILE_LOCK = Lock()


def _decode(content):
    """Only decode UTF-8 locally. Never resolve a codec selected by the source file."""
    source = content.decode('utf-8-sig')
    if source.lstrip(' \t\f\r\n').startswith('#'):
        for line in source.split('\n', 2)[:2]:
            if line.strip() and not line.lstrip().startswith('#'):
                break
            cookie = _COOKIE.match(line)
            if cookie and cookie[1].lower().replace('_', '-') not in {'utf-8', 'utf8', 'utf-8-sig'}:
                raise ValueError('Unsupported source encoding')
    return source


def _compile(source, flags=0):
    """Compile decoded text or a checked tree without executing code or logging source fragments."""
    # Python 3.12 and 3.13 share warning filters across threads. Serialize the
    # compiler spans so concurrent scans cannot restore each other's filters.
    with _COMPILE_LOCK, warnings.catch_warnings():
        warnings.simplefilter('ignore', SyntaxWarning)
        return compile(source, '<atlas-python>', 'exec', flags=flags, dont_inherit=True, optimize=0)


def _bindings(tree):
    """Suppress hints involving a builtin or module alias if the file rebinds it."""
    aliases = {}
    bound = set()
    rebound = set()
    candidates = {}
    for index, node in enumerate(ast.walk(tree)):
        if index >= _MAX_NODES:
            raise OverflowError
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            rebound.add(node.id)
        elif isinstance(node, ast.arg):
            rebound.add(node.arg)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if (isinstance(node, ast.AsyncFunctionDef) and node.col_offset == 0
                    and not node.decorator_list and node.name not in candidates):
                candidates[node.name] = node
                continue
            rebound.add(node.name)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            rebound.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            rebound.add(node.rest)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for item in node.names:
                alias = item.asname or item.name.split('.')[0]
                if alias not in bound and node.col_offset == 0:
                    if isinstance(node, ast.Import):
                        aliases[alias] = item.name
                    elif not node.level and node.module:
                        aliases[alias] = node.module + '.' + item.name
                else:
                    aliases.pop(alias, None)
                bound.add(alias)
    # ast.walk sees many direct imports before later assignments, so clear
    # ambiguous names independently of traversal order.
    for name in rebound:
        aliases.pop(name, None)
    names = bound | rebound | candidates.keys()
    if '*' in bound:
        return {}, names, set()
    # Only inspect disjoint module-level bodies after the file-wide node budget passed.
    coroutines = set()
    for name in candidates.keys() - bound - rebound:
        if not any(isinstance(child, (ast.Yield, ast.YieldFrom)) for child in ast.walk(candidates[name])):
            coroutines.add(name)
    return aliases, names, coroutines


def _compile_message(exc):
    """Explain common compiler errors without echoing tokens or literal values."""
    if exc.msg.startswith('duplicate argument'):
        return 'Remove the duplicate argument name from this function signature.'
    if 'outside' in exc.msg:
        return 'Move this statement into the appropriate function or loop. Check the indentation.'
    if 'nonlocal' in exc.msg:
        return 'Check that nonlocal refers to a binding in an enclosing function.'
    if '__future__' in exc.msg:
        return 'Check the feature name and place future imports before ordinary statements.'
    return 'Check argument names, scope and statement placement with the target Python compiler.'


def _sleep_call(expr, aliases):
    """Require evidence of a direct time.sleep import instead of matching a method name."""
    if isinstance(expr, ast.Name):
        return aliases.get(expr.id) == 'time.sleep'
    return (isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name)
            and expr.attr == 'sleep' and aliases.get(expr.value.id) == 'time')


def _eager_list(call, bound, async_body):
    """An async generator cannot replace a list consumed by a synchronous builtin."""
    if not isinstance(call.func, ast.Name) or call.func.id not in _COLLECTION_BUILTINS:
        return False
    if call.func.id in bound or '*' in bound or len(call.args) != 1:
        return False
    arg = call.args[0]
    if not isinstance(arg, ast.ListComp) or any(generator.is_async for generator in arg.generators):
        return False
    if async_body:
        for node in ast.walk(arg):
            if isinstance(node, ast.Await) or isinstance(node, ast.comprehension) and node.is_async:
                return False
    return True


class _Analysis(ast.NodeVisitor):
    """Keep declarations in lexical order and diagnose only syntactically evident issues."""

    def __init__(self, path):
        """Keep all mutable analysis state private to one source capture."""
        filename = PurePosixPath(path).name
        self.test_file = filename.endswith('_test.py') or filename.startswith('test_') and filename.endswith('.py')
        self.stub = filename.endswith('.pyi')
        self.result = {'engine': 'cpython-ast', 'status': 'complete',
                       'declarations': [], 'diagnostics': [], 'tests': []}
        self.scope = []
        self.class_marks = None
        self.async_body = False
        self.aliases = {}
        self.coroutines = set()
        self.bound = set()

    def report(self, rule, line, severity, message):
        """Cap advice and retain an explicit incomplete marker if any item was dropped."""
        if len(self.result['diagnostics']) >= _MAX_DIAGNOSTICS:
            self.result.update(status='partial', truncated=True)
            return
        self.result['diagnostics'].append({'rule': rule, 'line': line, 'severity': severity, 'message': message})

    def _declare(self, node, kind):
        """Preserve ownership for repeated method names and nested definitions."""
        qualified = '.'.join([*self.scope, node.name])
        if len(self.result['declarations']) >= _MAX_DECLARATIONS or len(qualified) > _MAX_NAME:
            self.result.update(status='partial', truncated=True)
            return None
        self.result['declarations'].append({'label': node.name, 'kind': kind,
                                            'qualifiedName': qualified, 'line': node.lineno})
        return qualified

    def _visit_scope(self, node):
        """Enter the qualified name while visiting the body and restore the outer scope."""
        previous = self.async_body
        self.async_body = isinstance(node, ast.AsyncFunctionDef)
        self.scope.append(node.name)
        for statement in node.body:
            self.visit(statement)
        self.scope.pop()
        self.async_body = previous

    def visit_Lambda(self, node):
        """A lambda is its own synchronous function even when created inside async code."""
        previous = self.async_body
        self.async_body = False
        self.visit(node.body)
        self.async_body = previous

    def visit_ClassDef(self, node):
        """Capture a type and its nested declarations."""
        self._declare(node, 'type')
        previous = self.class_marks
        if not self.scope and self.test_file and node.name.startswith('Test'):
            self.class_marks = class_marks(node, self.aliases, self.report)
        self._visit_scope(node)
        self.class_marks = previous

    def visit_FunctionDef(self, node):
        """Review defaults once, at definition time, for both sync and async functions."""
        qualified = self._declare(node, 'callable')
        if not self.stub:
            for default in (*node.args.defaults, *node.args.kw_defaults):
                if isinstance(default, (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)):
                    self.report('python.mutable-default', default.lineno, 'warning',
                                'This default is shared across calls. Consider a sentinel and a fresh collection per call.')
            method = len(self.scope) == 1 and self.class_marks is not None
            if qualified and (not self.scope or method):
                self._test(node, qualified)
        self._visit_scope(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def _test(self, node, qualified):
        """Retain bounded pytest candidates without exposing decorator literals."""
        row = candidate(node, qualified, self.aliases, self.report, self.class_marks, self.test_file)
        if not row:
            return
        if len(self.result['tests']) >= _MAX_TESTS:
            self.result.update(status='partial', truncated=True)
            return
        for key in ('parameters', 'fixtures'):
            names = row[key]
            row[key] = [name for name in names[:32] if len(name) <= 128]
            if len(names) != len(row[key]):
                self.result.update(status='partial', truncated=True)
        self.result['tests'].append(row)

    def visit_Expr(self, node):
        """Report a discarded local coroutine only for an unambiguous standalone call."""
        value = node.value
        if (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                and value.func.id in self.coroutines and not self.stub):
            self.report('python.discarded-coroutine', node.lineno, 'warning',
                        'Calling this local async function only creates a coroutine. '
                        'Await it or schedule it explicitly and handle completion.')
        self.generic_visit(node)

    def visit_Assert(self, node):
        """Explain a non-empty tuple condition even when compiler warnings are muted."""
        if isinstance(node.test, ast.Tuple) and any(not isinstance(item, ast.Starred) for item in node.test.elts):
            self.report('python.assert-tuple', node.lineno, 'warning',
                        'A nonempty tuple is always true. Separate the condition and message with a comma.')
        self.generic_visit(node)

    def visit_Call(self, node):
        """Identify unnecessary eager lists without suggesting an unsafe mechanical rewrite."""
        if self.async_body and _sleep_call(node.func, self.aliases):
            self.report('python.blocking-sleep', node.lineno, 'warning',
                        'time.sleep can block the event loop. Consider await asyncio.sleep for a cooperative delay.')
        if _eager_list(node, self.bound, self.async_body):
            self.report('python.eager-list', node.lineno, 'info',
                        'Consider a generator to reduce peak memory. Check evaluation order and side effects first.')
        self.generic_visit(node)


def analyze(path: str, content: bytes) -> dict:
    """Parse and compile one captured source without evaluating or importing any target code."""
    analysis = _Analysis(path)
    try:
        if len(content) > _MAX_BYTES:
            raise OverflowError
        tree = _compile(_decode(content), ast.PyCF_ONLY_AST)
        analysis.aliases, analysis.bound, analysis.coroutines = _bindings(tree)
        try:
            # CPython detects duplicate arguments and misplaced statements after building the AST.
            _compile(tree)
        except SyntaxError as exc:
            analysis.result['status'] = 'partial'
            analysis.report('python.compile', exc.lineno or 1, 'error',
                            _compile_message(exc))
        analysis.visit(tree)
    except (SyntaxError, ValueError) as exc:
        analysis.result['status'] = 'partial'
        analysis.report('python.syntax', getattr(exc, 'lineno', None) or 1, 'error',
                        'Check syntax, indentation and source encoding with the target Python version.')
    except (OverflowError, RecursionError):
        analysis.result.update(status='partial', truncated=True)
        analysis.report('python.limit', 1, 'info', 'Source exceeds local parser limits. Inspect a smaller module.')
    return analysis.result
