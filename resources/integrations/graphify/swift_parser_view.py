"""Bounded, line-preserving parser view for one Swift optional-cast grammar bug.

No source file is modified. Explicit grouping gives ``(value as? Type) ?? fallback``
the same meaning while avoiding tree-sitter-swift's accidental ``Type??`` parse.
Parentheses are inserted without removing original whitespace. Byte offsets must
be remapped using the returned insertion positions; line numbers stay unchanged.
Other unsupported syntax and malformed programs remain failures.
"""

import re

POLICY = 'swift-optional-cast-coalescing-v3'
MAX_SOURCE_BYTES = 1024 * 1024
MAX_AST_NODES = 200_000
MAX_EDITS = 64
_SIMPLE_TYPE = re.compile(rb'[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)*')
_EFFECT_EXPRESSIONS = {'try_expression', 'await_expression'}


def _grouping_slots(source, node):
    """Find a plain ``as? Type`` followed by a whitespace-delimited ``??``."""
    expression = node.child_by_field_name('expr')
    cast_type = node.child_by_field_name('name')
    operators = [child for child in node.named_children if child.type == 'as_operator']
    if expression is None or cast_type is None or len(operators) != 1:
        return None
    operator = operators[0]
    if source[operator.start_byte:operator.end_byte] != b'as?':
        return None
    # The affected grammar consumes the coalescing marks as optional-type
    # suffixes. A real optional/generic cast type is deliberately not rewritten.
    while cast_type is not None and cast_type.type == 'optional_type':
        cast_type = cast_type.child_by_field_name('wrapped')
    if cast_type is None or cast_type.type != 'user_type':
        return None
    if _SIMPLE_TYPE.fullmatch(source[cast_type.start_byte:cast_type.end_byte]) is None:
        return None
    opening = expression.start_byte
    coalescing = cast_type.end_byte
    while coalescing < len(source) and source[coalescing] in b' \t\r\n':
        coalescing += 1
    closing = cast_type.end_byte
    if (coalescing <= closing or source[coalescing:coalescing + 2] != b'??'
            or coalescing + 2 >= len(source)
            or source[coalescing + 2] not in b' \t\r\n'):
        return None
    return opening, closing


def normalize(source: bytes, parser):
    """Return a clean parser view and edit spans, or None without weakening validation.

    ``parser`` is the caller's existing Swift tree-sitter Parser. Source, walk
    and edit budgets bound work. ``insertions`` is the sorted list of original
    byte positions: each edit inserts '(' at its start and ')' at its end.
    Actual inserted-byte positions in the view are ``position + list_index``.
    The caller must remap byte coordinates before slicing original source.
    The caller must retain the original source hash and disclose this policy.
    """
    if not isinstance(source, bytes) or len(source) > MAX_SOURCE_BYTES:
        return None
    tree = parser.parse(source)
    if not tree.root_node.has_error:
        return None
    pending = [tree.root_node]
    edits, effects, visited = [], [], 0
    while pending:
        node = pending.pop()
        visited += 1
        if visited > MAX_AST_NODES:
            return None
        pending.extend(node.named_children)
        if node.type in _EFFECT_EXPRESSIONS:
            effects.append((node.start_byte, node.end_byte))
        if node.type != 'as_expression':
            continue
        slots = _grouping_slots(source, node)
        if slots is not None:
            edits.append(slots)
            if len(edits) > MAX_EDITS:
                return None
    if not edits:
        return None
    edits.sort()
    previous_end = -1
    for opening, closing in edits:
        # Nested/overlapping casts need a broader precedence analysis. Avoid
        # guessing their intended grouping from an already erroneous tree.
        if opening <= previous_end:
            return None
        # A try/await can contain the cast, or occur inside its left operand.
        # Explicit parentheses may narrow its effect scope around coalescing;
        # leave those cases to the unmodified parser instead of inferring intent.
        for effect_start, effect_end in effects:
            if effect_start < closing and effect_end > opening:
                return None
        previous_end = closing
    parts, insertions, previous = [], [], 0
    for opening, closing in edits:
        parts.extend((source[previous:opening], b'(', source[opening:closing], b')'))
        insertions.extend((opening, closing))
        previous = closing
    parts.append(source[previous:])
    result = b''.join(parts)
    if parser.parse(result).root_node.has_error:
        return None
    return {'source': result, 'policy': POLICY,
            'edits': [{'startByte': opening, 'endByte': closing}
                      for opening, closing in edits], 'insertions': insertions}
