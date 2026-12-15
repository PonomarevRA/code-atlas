"""Coordinate-preserving view of PostgreSQL list iteration macros for static extraction."""

import re

# Only statement macros from pg_list.h / ilist.h. Their arguments remain visible
# for name lookup. This view does not attempt to implement iterator semantics.
_ARITY = {b'foreach': 2, b'foreach_int': 2, b'foreach_oid': 2, b'foreach_xid': 2,
          b'foreach_node': 3, b'foreach_ptr': 3, b'for_each_from': 3, b'for_each_cell': 3,
          b'forboth': 4, b'forthree': 6, b'dlist_foreach': 2, b'dlist_foreach_modify': 2,
          b'slist_foreach': 2, b'slist_foreach_modify': 2}
POLICY = 'c-pg-list-iteration-v1'


def _iterator(missing):
    """Require a standalone call followed by a body, never a general missing terminator."""
    statement = missing.parent
    if not missing.is_missing or missing.type != ';' or not statement or statement.type != 'expression_statement':
        return None
    call = statement.named_child(0)
    if not call or call.type != 'call_expression' or call.has_error or call.end_byte != missing.start_byte:
        return None
    name = call.child_by_field_name('function')
    args = call.child_by_field_name('arguments')
    if not name or name.type != 'identifier' or not args or name.text not in _ARITY:
        return None
    arguments = [n for n in args.named_children if not n.is_extra]
    if len(arguments) != _ARITY[name.text] or sum(n.type == ',' for n in args.children) != len(arguments) - 1:
        return None
    # Token pasting in pg_list.h requires an actual iterator identifier.
    positions = {b'foreach_ptr': (1,), b'foreach_node': (1,), b'forboth': (0, 2),
                 b'forthree': (0, 2, 4)}.get(name.text, (0,))
    if any(arguments[i].type != 'identifier' for i in positions):
        return None
    body = statement.next_named_sibling
    while body and body.type == 'comment':
        body = body.next_named_sibling
    if body and (body.type == 'compound_statement' or body.type.endswith('_statement')):
        return name
    return None


def normalize(source, parser):
    """Admit only known missing semicolons in PostgreSQL units that reparse cleanly."""
    if len(source) > 1024 * 1024 or b'"postgres.h"' not in source:
        return None
    root = parser.parse(source).root_node
    if not any(n.type == 'preproc_include' and n.child_by_field_name('path')
               and n.child_by_field_name('path').text == b'"postgres.h"' for n in root.named_children):
        return None
    redefined = set(re.findall(rb'(?m)^[ \t]*#[ \t]*(?:define|undef)[ \t]+(\w+)', source))
    pending = [root]
    edits = []
    view = bytearray(source)
    while pending:
        node = pending.pop()
        if not node.is_missing and not node.is_error:
            pending.extend(child for child in reversed(node.children) if child.has_error)
            continue
        name = _iterator(node)
        if not name or name.text in redefined or len(edits) >= 128:
            return None
        view[name.start_byte:name.end_byte] = b'while'.ljust(len(name.text))
        edits.append({'startByte': name.start_byte, 'endByte': name.end_byte})
    result = bytes(view)
    if not edits or parser.parse(result).root_node.has_error:
        return None
    return {'policy': POLICY, 'source': result, 'edits': edits}
