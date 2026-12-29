"""Lexical C calls in one verified function, without preprocessing or runtime claims."""

import re

from .flow_languages.cpp_support.declarations import MAX_AST, function_declarator
from .flow_languages.parsed_source import parsed_tree


def _parse(content):
    """Keep the exact captured byte positions, even if unrelated macros cause parse errors."""
    from tree_sitter import Language, Parser
    import tree_sitter_c
    return Parser(Language(tree_sitter_c.language())).parse(content)


def _owner(root, lines, node):
    """Locate the function name on its declared line, never a preceding or enclosing sibling."""
    line = node['line']
    if type(line) is not int or not 1 <= line <= len(lines):
        return None
    name = node['label'].split('(', 1)[0]
    text = lines[line - 1]
    match = re.search(r'\b' + re.escape(name) + r'\b', text)
    if not name or match is None:
        return None
    point = line - 1, len(text[:match.start()].encode('utf-8'))
    token = root.named_descendant_for_point_range(point, point)
    if token is None or token.type != 'identifier' or token.text.decode() != name:
        return None
    owner = token.parent
    while owner and owner.type != 'function_definition':
        owner = owner.parent
    declarator = function_declarator(owner) if owner else None
    if not declarator or declarator.has_error or declarator.child_by_field_name('declarator') != token:
        return None
    return owner.child_by_field_name('body')


def c_call_sites(source, node, *, max_events):
    """Return direct C identifier invocations in a bounded declaration or an unknown status.

    Keep a clean local call even if unrelated macro syntax elsewhere in the file
    is unresolved. Code Tree uses one-based UTF-16 columns, unlike Tree-sitter.
    """
    root = parsed_tree(source, 'key-map-c', _parse).root_node
    lines = source['text'].split('\n')
    body = _owner(root, lines, node)
    if body is None:
        return {'sourceStatus': 'unresolved'}
    if body.descendant_count > MAX_AST:
        return {'sourceStatus': 'unresolved', 'methodFlow': {'reason': 'body-ast-budget'}}
    events = []
    pending = [body]
    while pending:
        call = pending.pop()
        # A nested definition owns its calls. Syntax recovery nodes cannot prove a site.
        if call.type in ('ERROR', 'function_definition'):
            continue
        pending.extend(reversed(call.named_children))
        if call.type != 'call_expression' or call.has_error:
            continue
        identifier = call.child_by_field_name('function')
        if not identifier or identifier.type != 'identifier':
            continue
        row, byte = identifier.start_point
        prefix = lines[row].encode('utf-8')[:byte].decode('utf-8')
        events.append({'kind': 'call', 'callee': identifier.text.decode(), 'line': row + 1,
                       'column': len(prefix.encode('utf-16-le')) // 2 + 1})
        if len(events) > max_events:
            return {'sourceStatus': 'parsed', 'events': [], 'eventsTruncated': True}
    return {'sourceStatus': 'parsed', 'events': events}
