"""Static Terraform and Terragrunt names from the HCL syntax tree, never attribute values."""

from functools import lru_cache
import json
import re

_MAX_BYTES = 1024 * 1024
_MAX_NODES = 100_000
_MAX_ITEMS = 12
_MAX_JSON = 3200
_IDENTIFIER = re.compile(rb'[a-zA-Z_][a-zA-Z_0-9-]{0,63}')
_LABEL_COUNTS = {
    'resource': 2, 'data': 2, 'module': 1, 'provider': 1, 'variable': 1, 'output': 1,
    'terraform': 0, 'locals': 0, 'dependency': 1, 'dependencies': 0,
}
_REF_ROOTS = {'var', 'local', 'module', 'data', 'dependency'}


@lru_cache(maxsize=1)
def _language():
    """Share the grammar across files while keeping parser state local to each invocation."""
    import tree_sitter_hcl
    from tree_sitter import Language
    return Language(tree_sitter_hcl.language())


def _identifier(node):
    """Accept plain identifiers and quoted block labels without interpolation or escapes."""
    if node is None or node.end_byte - node.start_byte > 66:
        return None
    value = node.text
    if node.type == 'string_lit':
        value = value[1:-1]
    elif node.type != 'identifier':
        return None
    return value.decode('ascii') if _IDENTIFIER.fullmatch(value) else None


def _declaration(block):
    """Read a known top-level block header only, never a nested value or source URL."""
    parts = []
    for node in block.named_children:
        if node.type == 'block_start':
            break
        if not node.is_extra:
            parts.append(_identifier(node))
    if not parts or None in parts or _LABEL_COUNTS.get(parts[0]) != len(parts) - 1:
        return None
    entry = {'kind': parts[0], 'line': block.start_point.row + 1}
    if len(parts) == 3:
        entry['type'] = parts[1]
    if len(parts) > 1:
        entry['name'] = parts[-1]
    return entry


def _address(node, resources):
    """Return a literal address prefix, stopping before field names, indexes and values."""
    root = _identifier(node.named_child(0))
    if not root or (root not in _REF_ROOTS and root not in resources):
        return None
    parts = [root]
    for _ in range(2 if root == 'data' else 1):
        node = node.next_named_sibling
        if node is None or node.type != 'get_attr':
            return None
        name = _identifier(node.named_child(0))
        if not name:
            return None
        parts.append(name)
    if root not in _REF_ROOTS and parts[1] not in resources[root]:
        return None
    return '.'.join(parts)


def _references(root, resources):
    """Walk syntax iteratively, keeping only the first occurrence of each address."""
    cursor = root.walk()
    seen = set()
    while True:
        node = cursor.node
        if node.type == 'variable_expr':
            address = _address(node, resources)
            if address and address not in seen:
                seen.add(address)
                yield {'address': address, 'line': node.start_point.row + 1}
        if cursor.goto_first_child():
            continue
        while not cursor.goto_next_sibling():
            if not cursor.goto_parent():
                return


def _capture_blocks(root, result):
    """Count supported headers and index only the sampled resources for local references."""
    resources = {}
    for body in root.named_children:
        if body.type != 'body':
            continue
        for block in body.named_children:
            if block.type != 'block':
                continue
            entry = _declaration(block)
            if entry is None:
                result['truncated'] = True
                continue
            kind = entry['kind']
            result['blockCounts'][kind] = result['blockCounts'].get(kind, 0) + 1
            if len(result['blocks']) >= _MAX_ITEMS:
                result['truncated'] = True
                continue
            result['blocks'].append(entry)
            if kind == 'resource':
                resources.setdefault(entry['type'], set()).add(entry['name'])
    return resources


def analyze(source: bytes) -> dict:
    """Return bounded source declarations and address hints, with explicit parser availability."""
    result = {'status': 'partial', 'truncated': False, 'blockCounts': {}, 'blocks': [], 'references': []}
    if len(source) > _MAX_BYTES:
        result['truncated'] = True
        return result
    try:
        source.decode('utf-8')
    except UnicodeDecodeError:
        return result
    try:
        from tree_sitter import Parser
        root = Parser(_language()).parse(source).root_node
    except (ImportError, OSError, AttributeError, TypeError, ValueError):
        result['status'] = 'unavailable'
        return result
    if root.descendant_count > _MAX_NODES:
        result['truncated'] = True
        return result
    if root.has_error or b'\0' in source:
        return result

    resources = _capture_blocks(root, result)
    for reference in _references(root, resources):
        if len(result['references']) == _MAX_ITEMS:
            result['truncated'] = True
            break
        result['references'].append(reference)
    if not result['truncated']:
        result['status'] = 'complete'
    # Headers and addresses are ASCII. Keep identifiers intact and prefer declarations.
    while len(json.dumps(result)) > _MAX_JSON:
        entries = result['references'] or result['blocks']
        entries.pop()
        result.update(status='partial', truncated=True)
    return result
