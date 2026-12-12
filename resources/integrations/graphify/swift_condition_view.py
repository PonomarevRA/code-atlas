"""Narrow parser view for Swift's misread ``if try await receiver.call(...) {``.

Only an AST-identified if condition whose block was consumed as a trailing
closure is grouped. The complete try/await condition stays inside parentheses;
no effect scope is narrowed. Original bytes and line breaks are retained.
Byte positions require the insertion mapping returned with the parser view.
"""

import re

POLICY = 'swift-effect-condition-v2'
MAX_SOURCE_BYTES = 1024 * 1024
MAX_AST_NODES = 200_000
MAX_EDITS = 64
MAX_HEADER_BYTES = 4096
_QUALIFIED_NAME = rb'[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)*'
_PREFIX = re.compile(rb'try[ \t\r\n]+await[ \t\r\n]+' + _QUALIFIED_NAME + rb'[ \t\r\n]*')
_NAME = re.compile(_QUALIFIED_NAME)


def _direct_if(source, node, budget):
    """Require the real if keyword immediately before the entire try expression."""
    parent = node.parent
    if parent is None or parent.type not in {'if_statement', 'ERROR'}:
        return False
    previous = node.prev_sibling
    if previous is None or previous.type != 'if':
        return False
    if source[previous.end_byte:node.start_byte].strip():
        return False
    # A real if body after this condition proves that its trailing closure
    # belongs to the call. Charge sibling visits to the shared work budget;
    # malformed files can put many unrelated expressions under one ERROR.
    following = node.next_sibling
    while following is not None:
        budget[0] += 1
        if budget[0] > MAX_AST_NODES:
            return False
        if following.type == 'ERROR':
            break
        if following.type == '{':
            return False
        following = following.next_sibling
    return True


def _simple_arguments(source, arguments):
    """Allow only explicit name/member arguments; closures and expressions stay unsupported."""
    for argument in arguments.named_children:
        if argument.type != 'value_argument':
            return False
        value = argument.child_by_field_name('value')
        if value is None or value.type not in {'simple_identifier', 'navigation_expression'}:
            return False
        if _NAME.fullmatch(source[value.start_byte:value.end_byte]) is None:
            return False
    return True


def _condition_span(source, node, budget):
    """Prove explicit call arguments and the immediately following consumed if block."""
    if not _direct_if(source, node, budget):
        return None
    pending = [node]
    arguments, closure_starts = [], set()
    while pending:
        child = pending.pop()
        budget[0] += 1
        if budget[0] > MAX_AST_NODES:
            return None
        if child.type == 'lambda_literal':
            closure_starts.add(child.start_byte)
            # The block body is irrelevant to condition recognition and may
            # contain arbitrary effects or nested closures of its own.
            continue
        if child.type == 'value_arguments':
            arguments.append(child)
        pending.extend(child.named_children)
    if len(closure_starts) != 1:
        return None
    for values in arguments:
        prefix_length = values.start_byte - node.start_byte
        if not 0 < prefix_length <= MAX_HEADER_BYTES:
            continue
        if _PREFIX.fullmatch(source[node.start_byte:values.start_byte]) is None:
            continue
        if values.has_error or not _simple_arguments(source, values):
            continue
        block_start = values.end_byte
        while block_start < len(source) and source[block_start] in b' \t\r\n':
            block_start += 1
        if block_start in closure_starts and source[block_start:block_start + 1] == b'{':
            return node.start_byte, values.end_byte
    return None


def normalize(source: bytes, parser):
    """Return insertion-only source/policy/spans, or None for every unproved shape.

    Source and AST work are bounded. ``insertions`` lists original byte offsets
    in ascending order, opening then closing for each half-open edit span.
    View insertion coordinates are ``position + index``. Callers must map byte
    offsets back to the original source and retain its original content hash.
    """
    if not isinstance(source, bytes) or len(source) > MAX_SOURCE_BYTES:
        return None
    tree = parser.parse(source)
    if not tree.root_node.has_error:
        return None
    pending, edits, budget = [tree.root_node], [], [0]
    while pending:
        node = pending.pop()
        budget[0] += 1
        if budget[0] > MAX_AST_NODES:
            return None
        pending.extend(node.named_children)
        if node.type != 'try_expression':
            continue
        span = _condition_span(source, node, budget)
        if span is not None:
            edits.append(span)
            if len(edits) > MAX_EDITS:
                return None
    if not edits or budget[0] > MAX_AST_NODES:
        return None
    edits.sort()
    previous_end = -1
    for start, end in edits:
        if start <= previous_end:
            return None
        previous_end = end
    parts, insertions, previous = [], [], 0
    for start, end in edits:
        parts.extend((source[previous:start], b'(', source[start:end], b')'))
        insertions.extend((start, end))
        previous = end
    parts.append(source[previous:])
    view = b''.join(parts)
    if parser.parse(view).root_node.has_error:
        return None
    return {'source': view, 'policy': POLICY, 'insertions': insertions,
            'edits': [{'startByte': start, 'endByte': end} for start, end in edits]}
