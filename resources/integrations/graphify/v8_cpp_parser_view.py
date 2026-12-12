"""Recognize V8 declaration annotations without expanding executable macros."""

import re

POLICY = 'v8-cpp-declaration-annotations-v1'
ATTRIBUTES = {
    b'V8_INLINE': b'inline',
    b'V8_NOINLINE': b'',
    b'V8_WARN_UNUSED_RESULT': b'[[nodiscard]]',
    b'V8_EXPORT': b'',
    b'V8_EXPORT_PRIVATE': b'',
    b'V8_NODISCARD': b'[[nodiscard]]',
    b'V8_PRESERVE_MOST': b'',
}
V8_HEADER = re.compile(rb'\A(?:\xef\xbb\xbf)?// Copyright [0-9]{4}(?:-[0-9]{4})? the V8 project authors\.')
TOKEN = re.compile(rb'\b(?:' + b'|'.join(ATTRIBUTES) + rb')\b')
REDEFINED = re.compile(rb'(?m)^\s*#\s*(?:define|undef)\s+(?:' + b'|'.join(ATTRIBUTES) + rb')\b')
DECLARATIONS = {'function_definition', 'declaration', 'field_declaration'}


def is_v8_cpp(source):
    """Check attribution and a source-layout marker before enabling the V8-specific view."""
    return bool(V8_HEADER.match(source) and
                (b'namespace v8' in source or b'#include "src/builtins/' in source))


def _is_annotation(root, start, end):
    """Accept an exact lexical token before the function declarator, never body text."""
    node = root.descendant_for_byte_range(start, end)
    if (node.start_byte != start or node.end_byte != end
            or node.type not in {'identifier', 'type_identifier'}):
        return False
    declaration = node.parent
    if declaration.type == 'ERROR':
        declaration = declaration.parent
    if declaration is None or declaration.type not in DECLARATIONS:
        return False
    declarator = declaration.child_by_field_name('declarator')
    if declarator is None:
        return False
    if declarator.start_byte >= end:
        return True
    # In a constructor declaration the grammar can classify its leading annotation
    # as a type while retaining the constructor's real name and parentheses.
    return declaration.child_by_field_name('type') == node and declarator.type == 'function_declarator'


def normalize(source, parser):
    """Retry V8's known declaration macros, requiring a clean C++ parse and equal offsets."""
    if len(source) > 1024 * 1024 or not is_v8_cpp(source) or REDEFINED.search(source):
        return None
    original = parser.parse(source).root_node
    if not original.has_error:
        return None
    view = bytearray(source)
    edits = []
    for match in TOKEN.finditer(source):
        if not _is_annotation(original, match.start(), match.end()):
            continue
        replacement = ATTRIBUTES[match[0]]
        view[match.start():match.end()] = replacement.ljust(len(match[0]))
        edits.append({'startByte': match.start(), 'endByte': match.end()})
        if len(edits) > 128:
            return None
    data = bytes(view)
    if not edits or parser.parse(data).root_node.has_error:
        return None
    return {'source': data, 'edits': edits, 'policy': POLICY}
