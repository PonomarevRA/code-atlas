"""Static EJS scriptlet analysis. Never render markup, evaluate JS or resolve includes."""

import re

_MAX_BYTES = 1024 * 1024
_MAX_TAGS = 8192
_MAX_NODES = 2048
_SPACE = bytes(value if value in (10, 13) else 32 for value in range(256))
_NAME = re.compile(rb'[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*')


def _javascript(source):
    """Keep one byte-aligned program so blocks can span tags and markup stays inert."""
    view = bytearray(source.translate(_SPACE))
    outputs = set()
    cursor = 0
    tags = 0
    while (start := source.find(b'<%', cursor)) >= 0:
        tags += 1
        if tags > _MAX_TAGS:
            raise OverflowError
        if source.startswith(b'<%%', start):
            cursor = start + 3  # Escaped opening delimiter.
            continue
        end = source.find(b'%>', start + 2)
        if end < 0:
            raise ValueError
        cursor = end + 2
        marker = source[start + 2:start + 3]
        if marker == b'#':
            continue
        begin = start + (3 if marker in (b'=', b'-', b'_') else 2)
        stop = end
        if stop > begin and source[stop - 1:stop] in (b'-', b'_'):
            stop -= 1
        if marker in (b'=', b'-'):
            # An output tag is one expression. Newlines terminate JS line comments,
            # while source locations below always come from the original bytes.
            # Unary ! keeps adjacent outputs separate without inserting an empty
            # statement between a brace-free if/else and its output expression.
            view[start:begin] = b'\n!('
            view[end:cursor] = b'\n)'
            outputs.add(begin - 1)
            expr = source[begin:stop].rstrip()
            if not expr:
                raise ValueError
            if expr.endswith(b';'):
                stop = begin + len(expr) - 1
        else:
            view[start] = view[end] = 10
        view[begin:stop] = source[begin:stop]
    return bytes(view), outputs


def _symbols(root, source, outputs):
    """Yield bounded lexical facts. A helper reference does not identify its implementation."""
    cursor = root.walk()
    while True:
        node = cursor.node
        name = None
        if node.type == 'call_expression':
            name = node.child_by_field_name('function')
            kind = 'helper'
        elif node.type == 'function_declaration':
            name = node.child_by_field_name('name')
            kind = 'function'
        elif node.type == 'parenthesized_expression' and node.start_byte in outputs:
            name = node.named_child(0)
            kind = 'output'
        if (name is not None and name.type in ('identifier', 'member_expression')
                and name.end_byte - name.start_byte <= 128):
            value = source[name.start_byte:name.end_byte]
            if _NAME.fullmatch(value):
                yield name.start_byte, kind, value.decode('ascii')
        if cursor.goto_first_child():
            continue
        while not cursor.goto_next_sibling():
            if not cursor.goto_parent():
                return


def extract_ejs(path):
    """Emit file ownership and original-line references, rejecting partial or oversized trees."""
    from graphify.extractors.base import _make_id

    with path.open('rb') as stream:
        source = stream.read(_MAX_BYTES + 1)
    failed = {'nodes': [], 'edges': []}
    if len(source) > _MAX_BYTES:
        return dict(failed, error='EJS source byte limit')
    filename = str(path)
    file_id = _make_id(filename)
    nodes = [{'id': file_id, 'label': path.name, 'file_type': 'code',
              'source_file': filename, 'source_location': 'L1'}]
    edges = []
    result = {'nodes': nodes, 'edges': edges, 'raw_calls': []}
    try:
        source.decode('utf-8')
        if b'\x00' in source:
            raise ValueError
        if b'<%' not in source:
            return result  # Static or empty partial.
        program, outputs = _javascript(source)
    except ValueError:
        return dict(failed, parse_errors=True)
    except OverflowError:
        return dict(failed, error='EJS tag limit')

    import tree_sitter_javascript
    from tree_sitter import Language, Parser
    root = Parser(Language(tree_sitter_javascript.language())).parse(program).root_node
    if root.has_error:
        return dict(failed, parse_errors=True)
    if root.descendant_count > 100_000:
        return dict(failed, error='EJS syntax tree limit')
    line, previous = 1, 0
    for start, kind, name in _symbols(root, source, outputs):
        if len(edges) >= _MAX_NODES:
            return dict(failed, error='EJS symbol limit')
        line += source.count(b'\n', previous, start)
        previous = start
        location = f'L{line}'
        node_id = _make_id(filename, str(start))
        nodes.append({'id': node_id, 'label': f'EJS {kind} · {name}', 'file_type': 'code',
                      'source_file': filename, 'source_location': location})
        edges.append({'source': file_id, 'target': node_id, 'relation': 'contains',
                      'confidence': 'EXTRACTED', 'source_file': filename,
                      'source_location': location, 'weight': 1.0})
    return result
