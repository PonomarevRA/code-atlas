"""Disambiguate one Scala 2/3 indentation conflict in multiline call arguments."""

import re


def normalize(source, parser):
    """Move only a lambda arrow into existing indentation before a try/catch argument."""
    if len(source) > 1024 * 1024 or b'=>' not in source:
        return None
    pending = [parser.parse(source).root_node]
    edits = []
    view = bytearray(source)
    while pending:
        node = pending.pop()
        if node.is_missing:
            return None
        if not node.is_error:
            pending.extend(child for child in reversed(node.children) if child.has_error)
            continue
        block, expr = node.parent, node.prev_named_sibling
        if (len(edits) >= 128 or not block or block.type != 'indented_block'
                or not block.parent or block.parent.type != 'lambda_expression'
                or not block.parent.parent or block.parent.parent.type != 'arguments'
                or not expr or expr.type != 'try_expression' or expr.has_error
                or not re.fullmatch(rb',[ \t]*"[^"\r\n]*"', node.text)):
            return None
        arrow = block.prev_sibling
        end = expr.start_byte
        if (not arrow or arrow.type != '=>'
                or not re.fullmatch(rb'[ \t]*\r?\n[ \t]{3,}', source[arrow.end_byte:end])):
            return None
        # Keep every original identifier and line break at the same byte offset.
        view[arrow.start_byte:arrow.end_byte] = b'  '
        view[end - 3:end - 1] = b'=>'
        edits.extend([{'startByte': arrow.start_byte, 'endByte': arrow.end_byte},
                      {'startByte': end - 3, 'endByte': end - 1}])
    result = bytes(view)
    if not edits or parser.parse(result).root_node.has_error:
        return None
    return {'source': result, 'policy': 'scala-lambda-argument-v1', 'edits': edits}
