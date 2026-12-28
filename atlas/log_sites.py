"""Find literal and exception sites in syntax trees without returning source or evaluating expressions."""

import ast
from pathlib import Path
import re

from .checkout_spans import SpanError, _declaration, _syntax
from .log_candidates import normalize
from .log_causes import handler_leads
from .log_emitters import EMITTERS, message_arguments

_MAX_NODES = 80_000


def _literal_match(value, needle):
    """Prefer a whole literal and allow messages containing complete words."""
    folded = normalize(value)
    if folded == needle:
        return 'literal'
    if needle in folded and re.search(r'(?<!\w)' + re.escape(needle) + r'(?!\w)', folded):
        return 'message'
    return None


def _qualified(node):
    """Copy bounded Python names only, never arbitrary argument expressions."""
    parts = []
    while isinstance(node, ast.Attribute) and len(parts) < 6:
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return '.'.join(reversed(parts))[:160]


def _handler(node):
    """Return the caught types and handler location as static evidence."""
    types = node.type.elts if isinstance(node.type, ast.Tuple) else [node.type]
    return {'line': node.lineno, 'types': [name for item in types[:8] if (name := _qualified(item))]}


def _python_site(node, ancestors, needle):
    """Classify an exact name, an exception reference or a string in its enclosing call."""
    parent = ancestors[-1] if ancestors else None
    call = parent if isinstance(parent, ast.Call) else None
    if isinstance(parent, ast.keyword):
        call = ancestors[-2] if len(ancestors) > 1 and isinstance(ancestors[-2], ast.Call) else None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        if isinstance(parent, ast.Expr):  # standalone text includes docstrings
            return None
        kind = _literal_match(node.value, needle)
    elif isinstance(node, (ast.Name, ast.Attribute)):
        name = node.id if isinstance(node, ast.Name) else node.attr
        if normalize(name) != needle or not name.endswith(('Error', 'Exception', 'Failure')):
            return None
        kind = 'exception'
    else:
        return None
    if not kind:
        return None
    row = dict(matchKind=kind, matchLine=node.lineno, matchColumn=node.col_offset + 1)
    if call:
        name = _qualified(call.func)
        if name:
            row['callee'] = name
            emitter = name.split('.')[-1].lower()
            if kind != 'exception' and node in message_arguments(call, emitter):
                row['matchKind'] = 'event'
    for outer in reversed(ancestors):
        if isinstance(outer, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            row['owner'] = outer.name
            row['ownerLine'] = outer.lineno
            break
        if isinstance(outer, ast.ExceptHandler) and 'handler' not in row:
            row['handler'] = _handler(outer)
        if isinstance(outer, ast.Raise):
            row['raiseLine'] = outer.lineno
        if isinstance(outer, ast.If) and 'conditionLine' not in row:
            row['conditionLine'] = outer.lineno
    return row


def _python_sites(data, needle, reason):
    """Traverse iteratively so even deep expressions cannot overflow the Python visitor."""
    tree = ast.parse(data.decode('utf-8-sig'))
    stack = [(tree, False)]
    ancestors = []
    leads = {}
    count = 0
    while stack:
        node, done = stack.pop()
        if done:
            ancestors.pop()
            continue
        count += 1
        if count > _MAX_NODES:
            raise SpanError('syntax_budget')
        if isinstance(node, (ast.Constant, ast.Name, ast.Attribute)):
            row = _python_site(node, ancestors, needle)
            if row:
                if reason and 'handler' in row and row['matchKind'] == 'event':
                    line = row['handler']['line']
                    if line not in leads:
                        leads[line] = handler_leads(ancestors, reason)
                    if leads[line]:
                        row['possibleCauses'] = [dict(item) for item in leads[line]]
                yield row
        ancestors.append(node)
        stack.append((node, True))
        for child in reversed(list(ast.iter_child_nodes(node))):
            stack.append((child, False))


def _string_kind(node, data, needle):
    """Never interpret variable names or source expressions inside interpolation as log text."""
    if node.type in ('template_string', 'interpolated_string_expression'):
        for child in node.named_children:
            if child.type in ('string_fragment', 'string_content'):
                match = _literal_match(data[child.start_byte:child.end_byte].decode(), needle)
                if match:
                    return match
        return None
    raw = data[node.start_byte:node.end_byte].decode()
    return _literal_match(raw.lstrip('@$').strip('"\'`'), needle)


def _message_argument(node, call, name, data):
    """Match direct message arguments. Metadata nested inside a call is only a literal."""
    argument = node.parent if node.parent.type == 'argument' else node
    args = call.child_by_field_name('arguments')
    if args is None or argument.parent != args:
        return False
    if argument.type == 'argument':
        key = argument.child_by_field_name('name')
        if key:
            return data[key.start_byte:key.end_byte] in (b'message', b'msg', b'eventName')
    # Skip comments between the open parenthesis and the actual arguments.
    first = []
    for child in args.named_children:
        if child.type != 'comment':
            first.append(child)
        if len(first) == 2:
            break
    if first and first[0] == argument:
        return True
    if len(first) != 2 or first[1] != argument:
        return False
    if name in ('stage', 'log'):
        return True
    # The common C# overload is LogError(exception, message, ...).
    return name in ('logerror', 'logwarning', 'loginformation') and first[0].type == 'argument' and (
        first[0].named_child_count == 1 and first[0].named_child(0).type == 'identifier')


def _other_site(node, data, language, needle):
    """Match JS/TS and C# tokens, then walk lexical parents to the actual declaration."""
    if node.type == 'identifier':
        raw = data[node.start_byte:node.end_byte].decode()
        if not raw.endswith(('Error', 'Exception', 'Failure')) or normalize(raw) != needle:
            return None
        kind = 'exception'
    else:
        kind = _string_kind(node, data, needle)
        if not kind:
            return None
    row = dict(matchKind=kind, matchLine=node.start_point.row + 1, matchColumn=node.start_point.column + 1)
    outer = node.parent
    while outer:
        if outer.type in ('call_expression', 'invocation_expression') and 'callee' not in row:
            func = outer.child_by_field_name('function')
            if func and func.end_byte - func.start_byte <= 160:
                name = data[func.start_byte:func.end_byte].decode()
                if re.fullmatch(r'[\w.]+', name):
                    row['callee'] = name
                    emitter = name.split('.')[-1].lower()
                    if kind != 'exception' and emitter in EMITTERS and _message_argument(node, outer, emitter, data):
                        row['matchKind'] = 'event'
        if outer.type in ('throw_statement', 'throw_expression'):
            row['raiseLine'] = outer.start_point.row + 1
        declaration = _declaration(outer, language)
        if declaration:
            wrapper, name = declaration
            row['owner'] = data[name.start_byte:name.end_byte].decode()[:256]
            row['ownerLine'] = name.start_point.row + 1
            row['declarationLine'] = wrapper.start_point.row + 1
            break
        outer = outer.parent
    return row


def syntax_sites(path, data, needle, reason=None):
    """Return candidate locations only after a successful parse of the verified bytes."""
    if Path(path).suffix.lower() == '.py':
        yield from _python_sites(data, needle, reason)
        return
    tree, language = _syntax(path, data)
    stack = [tree]
    count = 0
    while stack:
        node = stack.pop()
        count += 1
        if count > _MAX_NODES:
            raise SpanError('syntax_budget')
        if node.type in ('string', 'string_literal', 'template_string', 'verbatim_string_literal',
                         'interpolated_string_expression', 'identifier'):
            site = _other_site(node, data, language, needle)
            if site:
                yield site
        else:
            stack.extend(reversed(node.named_children))
