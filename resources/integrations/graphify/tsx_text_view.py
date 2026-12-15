"""Handle unescaped ampersands in JSX text without touching code or attributes."""


def normalize(source, parser):
    """Require literal JSX text at every original error and every adjusted byte."""
    if len(source) > 1024 * 1024 or b'&' not in source:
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
        i = node.start_byte
        if (len(edits) >= 128 or not node.parent or node.parent.type != 'jsx_element'
                or source[i:i + 1] != b'&' or source[i + 1:i + 2] not in (b' ', b'\t')):
            return None
        # One error may span several literal ampersands. Every edited byte
        # must still be a text leaf after reparsing, including the last one.
        while i != -1:
            if source[i + 1:i + 2] in (b' ', b'\t'):
                if len(edits) >= 128:
                    return None
                view[i] = ord('_')
                edits.append({'startByte': i, 'endByte': i + 1})
            i = source.find(b'&', i + 1, node.end_byte)
    result = bytes(view)
    root = parser.parse(result).root_node
    if not edits or root.has_error or not _matching_tags(root):
        return None
    for edit in edits:
        leaf = root.descendant_for_byte_range(edit['startByte'], edit['endByte'])
        if leaf.type != 'jsx_text' or leaf.parent.type != 'jsx_element':
            return None
    return {'source': result, 'policy': 'tsx-text-ampersand-v1', 'edits': edits}


def _matching_tags(root):
    """Check all nested and sibling tag names since the grammar accepts mismatches."""
    pending = [root]
    while pending:
        node = pending.pop()
        pending.extend(node.named_children)
        if node.type != 'jsx_element':
            continue
        opening = node.child_by_field_name('open_tag')
        closing = node.child_by_field_name('close_tag')
        if not opening or not closing:
            return False
        left = opening.child_by_field_name('name')
        right = closing.child_by_field_name('name')
        if (left and left.text) != (right and right.text):
            return False
    return True
