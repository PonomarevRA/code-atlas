"""Validate the bare this(...) subset of Java's flexible constructor bodies."""

from collections import Counter

POLICY = 'java-flexible-this-constructor-v1'
_MAX_EDITS = 32


def _nodes(root):
    """Walk children iteratively, including the missing punctuation left by the grammar."""
    stack = [root]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(reversed(node.children))


def _delegation_candidates(root) -> dict[tuple[int, int], int]:
    """Find this tokens that the pinned grammar split into a standalone statement."""
    positions = {}
    for statement in _nodes(root):
        if (statement.type != 'expression_statement' or not statement.has_error
                or statement.parent is None or statement.parent.type != 'constructor_body'):
            continue
        children = statement.children
        if len(children) != 2 or children[0].type != 'this':
            continue
        token, semicolon = children
        if semicolon.type != ';' or not semicolon.is_missing or semicolon.start_byte != token.end_byte:
            continue
        positions[token.start_byte, token.end_byte] = token.start_point.row + 1
        if len(positions) > _MAX_EDITS:
            return {}
    return positions


def _unused_alias(source: bytes) -> bytes | None:
    """Pick a same-width identifier absent even from case-insensitive provider IDs."""
    lowered = source.lower()
    for number in range(100):
        alias = f'zq{number:02d}'.encode()
        if alias not in lowered:
            return alias
    return None


def _verified_positions(root, alias: bytes) -> set[tuple[int, int]]:
    """Accept only one direct alias statement per constructor and no second invocation."""
    positions = set()
    seen_bodies = set()
    for node in _nodes(root):
        if node.type != 'identifier' or node.text != alias:
            continue
        invocation = node.parent
        if (invocation is None or invocation.type != 'method_invocation'
                or invocation.child_by_field_name('name') != node
                or invocation.child_by_field_name('object') is not None):
            return set()
        statement = invocation.parent
        if statement is None or statement.type != 'expression_statement':
            return set()
        body = statement.parent
        if (body is None or body.type != 'constructor_body' or body.parent is None
                or body.parent.type != 'constructor_declaration' or body.id in seen_bodies
                or any(child.type == 'explicit_constructor_invocation' for child in body.named_children)):
            return set()
        seen_bodies.add(body.id)
        positions.add((node.start_byte, node.end_byte))
    return positions


def normalize(source, parser):
    """Validate a same-width view; the alias must be removed before its facts are published."""
    if b'this' not in source:
        return None
    original = parser.parse(source).root_node
    if not original.has_error:
        return None
    positions = _delegation_candidates(original)
    if not positions:
        return None
    alias = _unused_alias(source)
    if alias is None:
        return None
    view = bytearray(source)
    for start, end in positions:
        if source[start:end] != b'this':
            return None
        view[start:end] = alias
    candidate = bytes(view)
    root = parser.parse(candidate).root_node
    if root.has_error or _verified_positions(root, alias) != set(positions):
        return None
    return {'source': candidate, 'policy': POLICY,
            'edits': [{'startByte': start, 'endByte': end} for start, end in positions],
            'delegateAlias': alias.decode('ascii'), 'delegationLines': list(positions.values())}


def verify_extraction(original: dict, recovered: dict, view: dict) -> dict | None:
    """Drop exactly the synthetic raw calls and require all other output to match."""
    expected = Counter(f'L{line}' for line in view['delegationLines'])
    removed = Counter()
    retained = []
    calls = recovered.get('raw_calls')
    if not isinstance(calls, list) or not original.get('parse_errors') or recovered.get('parse_errors'):
        return None
    for call in calls:
        if not isinstance(call, dict):
            return None
        if (call.get('callee') == view['delegateAlias'] and call.get('lang') == 'java'
                and call.get('receiver') is None and call.get('is_member_call') is False):
            location = call.get('source_location')
            if not isinstance(location, str) or location not in expected:
                return None
            removed[location] += 1
        else:
            retained.append(call)
    if removed != expected:
        return None
    candidate = {**recovered, 'raw_calls': retained}
    baseline = {key: value for key, value in original.items() if key != 'parse_errors'}
    return candidate if candidate == baseline else None
