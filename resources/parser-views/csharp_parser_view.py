"""Recover contextual C# syntax for Graphify while keeping source coordinates."""

import re

_ASYNC = re.compile(rb'(?<![@\w])async(?!\w)')
_ANTI_CONSTRAINT = re.compile(rb'allows[ \t]+ref[ \t]+struct[ \t]*$')
_MAX_EDITS = 512
POLICY = 'csharp-contextual-syntax-v1'
_ASYNC_DECLARATIONS = {'method_declaration', 'local_function_statement',
                       'lambda_expression', 'anonymous_method_expression'}


def _nodes(root):
    """Visit named nodes in source order without a recursive Python stack."""
    pending = [root]
    while pending:
        node = pending.pop()
        yield node
        pending.extend(reversed(node.named_children))


def _identifier_spans(root, spelling):
    """Find exact tokens, excluding comments, strings and longer identifiers."""
    return {(node.start_byte, node.end_byte) for node in _nodes(root)
            if node.type == 'identifier' and node.text == spelling}


def _async_edits(source, parser, root, view, limit):
    """Find contextual identifiers by testing a same-width spelling in the AST."""
    if b'async' not in source:
        return [], None
    positions = [match.span() for match in _ASYNC.finditer(source)]
    if not positions or len(positions) > limit:
        return [], None
    lowered = source.lower()
    # Avoid collisions with captured symbols, including case-folded provider IDs.
    marker = None
    for number in range(1000):
        candidate = f'zq{number:03d}'.encode()
        if candidate not in lowered:
            marker = candidate
            break
    if marker is None:
        return [], None
    protected = set()
    for node in _nodes(root):
        if (node.type == 'modifier' and node.text == b'async'
                and node.parent.type in _ASYNC_DECLARATIONS):
            protected.add((node.start_byte, node.end_byte))
    trial = bytearray(view)
    for start, end in positions:
        if (start, end) not in protected:
            trial[start:end] = marker
    candidates = _identifier_spans(parser.parse(bytes(trial)).root_node, marker)
    edits = [span for span in positions if span in candidates]
    for start, end in edits:
        view[start:end] = marker
    return edits, marker


def _constraint_edits(source, root, view):
    """Blank the terminal anti-constraint that the pinned grammar rejects.

    Graphify extracts declarations and calls. The anti-constraint itself still
    belongs to the original source and is recorded as a parser-view edit.
    """
    edits = []
    for node in _nodes(root):
        if node.type != 'type_parameter_constraints_clause' or not node.has_error:
            continue
        match = _ANTI_CONSTRAINT.search(source, node.start_byte, node.end_byte)
        if match is None or not any(child.is_error and child.start_byte == match.start()
                                    for child in node.named_children):
            continue
        preceding = source[node.start_byte:match.start()].rstrip()
        if preceding.endswith(b':'):
            start = node.start_byte
        elif preceding.endswith(b','):
            start = node.start_byte + len(preceding) - 1
        else:
            continue
        end = match.end()
        if len(edits) >= _MAX_EDITS:
            break
        for offset in range(start, end):
            if view[offset] not in (10, 13):
                view[offset] = 32
        edits.append((start, end))
    return edits


def normalize(source, parser):
    """Return a fully parsed C# view or preserve the original parser diagnostic."""
    if b'async' not in source and b'allows' not in source:
        return None
    root = parser.parse(source).root_node
    if not root.has_error:
        return None
    view = bytearray(source)
    constraints = _constraint_edits(source, root, view)
    async_edits, marker = _async_edits(source, parser, root, view, _MAX_EDITS - len(constraints))
    edits = sorted(constraints + async_edits)
    if not edits:
        return None
    candidate = bytes(view)
    parsed = parser.parse(candidate).root_node
    if parsed.has_error or (async_edits and _identifier_spans(parsed, marker) != set(async_edits)):
        return None
    return {'source': candidate, 'policy': POLICY,
            'edits': [{'startByte': start, 'endByte': end} for start, end in edits],
            'identifierAlias': marker.decode() if async_edits else None}


def restore_identifiers(value, alias):
    """Restore the contextual name before caching or cross-file resolution."""
    if isinstance(value, str):
        return value.replace(alias, 'async')
    if isinstance(value, list):
        return [restore_identifiers(item, alias) for item in value]
    if isinstance(value, dict):
        return {key.replace(alias, 'async'): restore_identifiers(item, alias)
                for key, item in value.items()}
    return value
