"""Recover simple conditional C initializer entries without running a preprocessor."""

import re

POLICY = 'c-conditional-initializer-v1'
_MAX_BYTES = 1024 * 1024
_MAX_DIRECTIVES = 128
_NAME = rb'[A-Za-z_]\w*'
_OPEN = re.compile(
    rb'#\s*(?:ifn?def\s+' + _NAME +
    rb'|if\s+!?\s*defined\s*(?:\(\s*' + _NAME + rb'\s*\)|\s+' + _NAME + rb'))'
)
_CLOSE = re.compile(rb'#\s*endif')


def _directive_errors(root, source):
    """Accept only whole-line errors between entries of the same initializer."""
    pending = [root]
    errors = []
    while pending:
        node = pending.pop()
        if node.is_missing:
            return None
        if not node.is_error:
            pending.extend(child for child in reversed(node.children) if child.has_error)
            continue
        if len(errors) >= _MAX_DIRECTIVES or node.parent is None or node.parent.type != 'initializer_list':
            return None
        start, end = node.start_byte, node.end_byte
        line = source.rfind(b'\n', 0, start) + 1
        stop = source.find(b'\n', end)
        if (stop < 0 or end - start > 256 or b'\n' in node.text or source[line:start].strip(b' \t')
                or source[end:stop].strip(b' \t\r') or source[max(0, line - 3):line].endswith((b'\\\n', b'\\\r\n'))):
            return None
        errors.append(node)
    return errors


def normalize(source, parser):
    """Keep all potential entries for static search, validating both inclusion and omission."""
    if len(source) > _MAX_BYTES or b'#' not in source:
        return None
    errors = _directive_errors(parser.parse(source).root_node, source)
    if not errors or len(errors) % 2:
        return None

    enabled = bytearray(source)
    disabled = bytearray(source)
    edits = []
    for index in range(0, len(errors), 2):
        start, end = errors[index:index + 2]
        # A guard may only wrap complete comma-terminated elements, never part
        # of an expression. Alternative branches would require a separate view.
        if (start.parent != end.parent or not _OPEN.fullmatch(start.text)
                or not _CLOSE.fullmatch(end.text)
                or not start.prev_sibling or start.prev_sibling.type not in ('{', ',')
                or not end.prev_sibling or end.prev_sibling.type != ','
                or source.find(b'#', start.end_byte, end.start_byte) >= 0):
            return None
        for node in (start, end):
            enabled[node.start_byte:node.end_byte] = b' ' * (node.end_byte - node.start_byte)
            edits.append({'startByte': node.start_byte, 'endByte': node.end_byte})
        disabled[start.start_byte:end.end_byte] = b' ' * (end.end_byte - start.start_byte)

    if parser.parse(enabled).root_node.has_error or parser.parse(disabled).root_node.has_error:
        return None
    return {'source': bytes(enabled), 'edits': edits, 'policy': POLICY}
