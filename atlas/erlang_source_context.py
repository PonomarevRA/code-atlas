"""Bounded Erlang and OTP attribute facts from the original source bytes."""

import re

_MAX_BYTES = 1024 * 1024
_MAX_NODES = 200_000
_LIMITS = {'behaviours': 5, 'includes': 8, 'exports': 24, 'callbacks': 10, 'records': 8}
_ATOM = re.compile(rb'[A-Za-z_][a-zA-Z0-9_@.-]{0,63}')
_HEADER = re.compile(rb'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,59}\.hrl')


def _atom(node):
    """Read an ASCII identifier, declining macro expansion and escaped atom text."""
    if not node or node.type != 'atom' or node.end_byte - node.start_byte > 66:
        return None
    value = node.text
    if value.startswith(b"'") and value.endswith(b"'"):
        value = value[1:-1]
    if _ATOM.fullmatch(value):
        return {'name': value.decode('ascii'), 'line': node.start_point.row + 1}
    return None


def _export(node):
    """Keep literal name/arity pairs with an Erlang-compatible decimal arity."""
    fact = _atom(node.child_by_field_name('fun'))
    arity = node.child_by_field_name('arity')
    value = arity.child_by_field_name('value') if arity else None
    if not fact or not value or value.type != 'integer' or value.end_byte - value.start_byte > 3:
        return None
    if not value.text.isdigit() or int(value.text) > 255:
        return None
    return dict(fact, arity=int(value.text))


def _callback(node):
    """Count argument fields in a callback contract, ignoring comments and nested types."""
    fact = _atom(node.child_by_field_name('fun'))
    arities = set()
    for signature in node.children_by_field_name('sigs'):
        args = signature.child_by_field_name('args')
        if not args or args.type != 'expr_args':
            return None
        arguments = args.children_by_field_name('args')
        if any(arg.type == 'macro_call_expr' for arg in arguments):
            return None
        arities.add(len(arguments))
    if not fact or len(arities) != 1 or max(arities) > 255:
        return None
    return dict(fact, arity=arities.pop())


def _include(node):
    """Keep a single literal header basename without following paths or returning directories."""
    files = node.children_by_field_name('file')
    if len(files) != 1 or files[0].type != 'string' or files[0].end_byte - files[0].start_byte > 256:
        return None
    value = files[0].text[1:-1]
    if value.startswith(b'/') or b'\\' in value or b':' in value or b'..' in value.split(b'/'):
        return None
    name = value.rsplit(b'/', 1)[-1]
    if _HEADER.fullmatch(name):
        return {'name': name.decode('ascii'), 'line': node.start_point.row + 1,
                'library': node.type == 'pp_include_lib'}
    return None


def _facts(root):
    """Yield only top-level, syntactically clean attributes, never code-like strings."""
    for node in root.named_children:
        if node.has_error:
            continue
        if node.type == 'module_attribute':
            yield 'module', _atom(node.child_by_field_name('name'))
        elif node.type == 'record_decl':
            yield 'records', _atom(node.child_by_field_name('name'))
        elif node.type == 'behaviour_attribute':
            yield 'behaviours', _atom(node.child_by_field_name('name'))
        elif node.type == 'export_attribute':
            for item in node.children_by_field_name('funs'):
                yield 'exports', _export(item)
        elif node.type == 'callback':
            yield 'callbacks', _callback(node)
        elif node.type in {'pp_include', 'pp_include_lib'}:
            yield 'includes', _include(node)


def analyze(source: bytes) -> dict:
    """Extract line-anchored facts with a 3,200-byte JSON ceiling and explicit gaps."""
    if len(source) > _MAX_BYTES:
        return {'status': 'partial', 'truncated': True}
    try:
        source.decode('utf-8')
    except UnicodeDecodeError:
        return {'status': 'partial', 'truncated': False}
    if b'\0' in source:
        return {'status': 'partial', 'truncated': False}
    try:
        from tree_sitter_language_pack import get_parser
        parser = get_parser('erlang')
    except (ImportError, LookupError, AttributeError, OSError, TypeError, ValueError):
        return {'status': 'unavailable', 'truncated': False}
    root = parser.parse(source).root_node
    if root.descendant_count > _MAX_NODES:
        return {'status': 'partial', 'truncated': True}
    result = {'status': 'partial' if root.has_error else 'complete', 'truncated': False}
    # Reserve space for field names and the module even if it follows includes.
    budget = 2800
    module_seen = False
    for field, fact in _facts(root):
        if field == 'module':
            if module_seen or not fact:
                result.pop('module', None)
                result['status'] = 'partial'
            else:
                result['module'] = fact
            module_seen = True
        elif not fact:
            result['status'] = 'partial'
        else:
            items = result.setdefault(field, [])
            # All values are restricted ASCII names, bounded line numbers and scalars.
            cost = len(fact['name']) + 54
            if len(items) >= _LIMITS[field] or cost > budget:
                result.update(status='partial', truncated=True)
                continue
            items.append(fact)
            budget -= cost
    return result
