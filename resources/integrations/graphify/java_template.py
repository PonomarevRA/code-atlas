"""Read Maven Java archetype declarations without generating or executing a project."""

import re

_MAX_BYTES = 1024 * 1024
_MAX_SYMBOLS = 2048
_TRIVIA = re.compile(rb'[ \t\f\r\n]+|//[^\r\n]*|/\*.*?\*/', re.DOTALL)
_PACKAGE = re.compile(rb'package[ \t]+\$\{package\}[ \t]*;')
_COMMENTS = {'line_comment', 'block_comment'}


def _header(source):
    """Recognize one Maven package directive only as the first token after comments."""
    position = 0
    while match := _TRIVIA.match(source, position):
        position = match.end()
    return _PACKAGE.match(source, position)


def _class_unit(root):
    """Restrict Java's permissive program grammar to imports followed by real classes."""
    found_class = False
    for child in root.named_children:
        if child.type in _COMMENTS:
            continue
        if child.type == 'import_declaration' and not found_class:
            continue
        if child.type != 'class_declaration':
            return False
        found_class = True
    return found_class


def _declarations(root):
    """Walk nested and anonymous class bodies without treating calls as methods."""
    cursor = root.walk()
    while True:
        node = cursor.node
        if node.type in ('class_declaration', 'method_declaration'):
            name = node.child_by_field_name('name')
            if name is None or name.type != 'identifier':
                raise ValueError
            if name.end_byte - name.start_byte > 256:
                raise OverflowError
            if node.child_by_field_name('body') is not None:
                yield 'class' if node.type == 'class_declaration' else 'method', name
        if cursor.goto_first_child():
            continue
        while not cursor.goto_next_sibling():
            if not cursor.goto_parent():
                return


def extract_java_template(path):
    """Return labelled lexical facts only for Maven placeholders, delegating plain Java."""
    from graphify.extract import extract_java
    from graphify.extractors.base import _make_id

    if path.suffix.lower() != '.java' or 'archetype-resources' not in path.parts:
        return extract_java(path)
    with path.open('rb') as stream:
        source = stream.read(_MAX_BYTES + 1)
    directive = _header(source)
    if directive is None:
        return extract_java(path)

    failed = {'nodes': [], 'edges': []}
    if len(source) > _MAX_BYTES:
        return dict(failed, error='Java template source byte limit')
    try:
        source.decode('utf-8')
    except UnicodeDecodeError:
        return dict(failed, parse_errors=True)
    if b'\x00' in source:
        return dict(failed, parse_errors=True)

    import tree_sitter_java
    from tree_sitter import Language, Parser

    # Blank only the directive. No invented package enters the tree or the output.
    start, end = directive.span()
    program = source[:start] + b' ' * (end - start) + source[end:]
    root = Parser(Language(tree_sitter_java.language())).parse(program).root_node
    if root.descendant_count > 100_000:
        return dict(failed, error='Java template syntax tree limit')
    if root.has_error or not _class_unit(root):
        return dict(failed, parse_errors=True)
    filename = str(path)
    common = {'file_type': 'code', 'source_file': filename, 'template': 'maven-archetype'}
    nodes = [dict(common, id=_make_id(filename), label=path.name, source_location='L1')]
    try:
        for kind, name in _declarations(root):
            if len(nodes) > _MAX_SYMBOLS:
                return dict(failed, error='Java template symbol limit')
            text = source[name.start_byte:name.end_byte].decode('utf-8')
            suffix = '()' if kind == 'method' else ''
            nodes.append(dict(common, id=_make_id(filename, str(name.start_byte)),
                              label=f'Java template {kind} · {text}{suffix}',
                              source_location=f'L{name.start_point.row + 1}'))
    except OverflowError:
        return dict(failed, error='Java template identifier byte limit')
    except ValueError:
        return dict(failed, parse_errors=True)
    return {'nodes': nodes, 'edges': [], 'raw_calls': []}
