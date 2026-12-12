"""Byte-preserving C11 scalar atomic view for a pinned Tree-sitter grammar gap."""

import re


POLICY = 'c11-atomic-scalar-v1'
MAX_SOURCE_BYTES = 2 * 1024 * 1024
MAX_ATOMIC_SPECIFIERS = 256
_BUILTIN_SCALARS = frozenset({
    '_Bool', 'char', 'signed char', 'unsigned char', 'short', 'short int',
    'signed short', 'signed short int', 'unsigned short', 'unsigned short int',
    'int', 'signed', 'signed int', 'unsigned', 'unsigned int', 'long', 'long int',
    'signed long', 'signed long int', 'unsigned long', 'unsigned long int',
    'long long', 'long long int', 'signed long long', 'signed long long int',
    'unsigned long long', 'unsigned long long int', 'float', 'double', 'long double',
})
_ATOMIC = re.compile(rb'(?<![A-Za-z0-9_])_Atomic\s*\(\s*([A-Za-z_][A-Za-z_ \t\r\n]*?)\s*\)')
_TYPE_OWNERS = frozenset({'declaration', 'field_declaration', 'parameter_declaration',
                          'type_descriptor', 'function_definition', 'type_definition'})


def _atomic_token(tree, start):
    """Admit reserved keywords, including identifiers inside an existing error cascade."""
    token = tree.root_node.descendant_for_byte_range(start, start + 7)
    if token.start_byte != start or token.end_byte != start + 7:
        return False
    if token.type == '_Atomic':
        return True
    if token.type != 'identifier':
        return False
    # A broken atomic return type can make the parser see its parameters as a
    # call expression. Only this reserved token within an ERROR is tentative;
    # the complete normalized type-owner check must still validate it below.
    ancestor = token.parent
    while ancestor is not None:
        if ancestor.is_error:
            return True
        ancestor = ancestor.parent
    return False


def _retains_scalar_type(tree, span):
    """Reject outer type words that normalization could merge into a different scalar.

    For example, invalid ``_Atomic(int) unsigned`` must not become a valid
    ``_Atomic int unsigned`` declaration. A normalized owner's entire base type
    must come from the original atomic operand. Qualifiers, storage classes and
    pointer declarators remain outside that base-type range and are allowed.
    """
    keyword_start, operand_start, operand_end = span
    owner = tree.root_node.descendant_for_byte_range(keyword_start, keyword_start + 7)
    if owner.type != '_Atomic':
        return False
    while owner is not None and owner.type not in _TYPE_OWNERS:
        owner = owner.parent
    if owner is None:
        return False
    base_type = owner.child_by_field_name('type')
    return (base_type is not None and operand_start <= base_type.start_byte
            and base_type.end_byte <= operand_end)


def normalize(source: bytes, parser):
    """Return a clean scalar-atomic parser view or None without changing source bytes.

    The installed C grammar understands ``_Atomic float`` but misparses the
    equivalent C11 scalar spelling ``_Atomic(float)``. Only parentheses around
    explicitly allowed builtin scalar types become spaces; pointer, function,
    array, typedef and qualified types are deliberately not rewritten. Existing
    AST token contexts exclude strings/comments and ordinary identifiers. A complete
    reparse must be clean, so unrelated syntax errors are never hidden.

    Source and edit counts are bounded. The caller must retain the original
    source hash/evidence and use this view only for structural extraction.
    """
    if not isinstance(source, bytes) or len(source) > MAX_SOURCE_BYTES:
        return None
    tree = parser.parse(source)
    if not tree.root_node.has_error:
        return None
    view = None
    edits = []
    operands = []
    specifiers = 0
    for match in _ATOMIC.finditer(source):
        # A regex match inside a comment/string is not a language keyword.
        if not _atomic_token(tree, match.start()):
            continue
        scalar = ' '.join(match.group(1).decode('ascii').split())
        if scalar not in _BUILTIN_SCALARS:
            continue
        specifiers += 1
        if specifiers > MAX_ATOMIC_SPECIFIERS:
            return None
        if view is None:
            view = bytearray(source)
        opening = source.index(b'(', match.start(), match.end())
        closing = match.end() - 1
        view[opening] = view[closing] = ord(' ')
        edits.append({'startByte': opening, 'endByte': opening + 1})
        edits.append({'startByte': closing, 'endByte': closing + 1})
        operands.append((match.start(), match.start(1), match.end(1)))
    if view is None:
        return None
    transformed = bytes(view)
    transformed_tree = parser.parse(transformed)
    if transformed_tree.root_node.has_error:
        return None
    for operand in operands:
        if not _retains_scalar_type(transformed_tree, operand):
            return None
    return {'source': transformed, 'policy': POLICY, 'edits': edits}
