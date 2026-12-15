"""Extract bounded lexical facts from Lua without loading the program or its modules."""
import re

_MAX_BYTES = 1024 * 1024
_MAX_NODES = 100_000
_MAX_NAME = 80
_MAX_ITEMS = 10
_MODULE = re.compile(rb'[A-Za-z_]\w*(?:[./-][A-Za-z0-9_]+)*')
_NAME = re.compile(rb'[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*(?::[A-Za-z_]\w*)?')


def _visit(root):
    """Walk the syntax tree in source order without recursion or materializing descendants."""
    cursor = root.walk()
    while True:
        yield cursor.node
        if cursor.goto_first_child():
            continue
        while not cursor.goto_next_sibling():
            if not cursor.goto_parent():
                return


def _single(parent):
    """Return one non-comment named child or None for absent or ambiguous values."""
    selected = None
    for child in parent.named_children:
        if child.is_extra:
            continue
        if selected is not None:
            return None
        selected = child
    return selected


def _name(node, pattern=_NAME):
    """Admit short names only, excluding paths with traversal, escaped text and expressions."""
    if not node or node.end_byte - node.start_byte > _MAX_NAME:
        return None
    value = node.text
    return value.decode('ascii') if pattern.fullmatch(value) else None


def _append(facts, key, value):
    """Limit each list independently so frequent imports cannot hide the final return."""
    if len(facts[key]) < _MAX_ITEMS:
        facts[key].append(value)
    else:
        facts['truncated'] = True


def _require(node, facts):
    """Collect exact calls named require, without evaluating arguments or resolving bindings."""
    if _name(node.child_by_field_name('name')) != 'require':
        return
    line = node.start_point.row + 1
    argument = _single(node.child_by_field_name('arguments'))
    if argument is None:
        facts['truncated'] = True
    elif argument.type != 'string':
        _append(facts, 'dynamicRequireLines', line)
    else:
        module = _name(argument.child_by_field_name('content'), _MODULE)
        if module:
            _append(facts, 'requires', {'module': module, 'line': line})
        else:
            facts['truncated'] = True


def _function(node, facts):
    """Recognize named declarations and unambiguous single assignments of function literals."""
    if node.type == 'function_declaration':
        target = node.child_by_field_name('name')
        kind = 'local' if node.child(0).type == 'local' else 'function'
        if target.type == 'method_index_expression':
            kind = 'method'
    else:
        parts = [child for child in node.named_children if not child.is_extra]
        if len(parts) != 2:
            return
        value = _single(parts[1])
        if not value or value.type != 'function_definition':
            return
        target = _single(parts[0])
        kind = 'assignment'
    name = _name(target)
    if name:
        _append(facts, 'functions', {'name': name, 'kind': kind, 'line': node.start_point.row + 1})
    else:
        facts['truncated'] = True


def _module_return(node):
    """Describe the final chunk return without copying arbitrary literal values."""
    result = {'line': node.start_point.row + 1, 'kind': 'empty'}
    expressions = _single(node)
    if expressions is None:
        return result
    value = _single(expressions)
    if not value:
        result['kind'] = 'multiple'
    elif value.type == 'table_constructor':
        result['kind'] = 'table'
    elif value.type == 'function_definition':
        result['kind'] = 'function'
    elif value.type in {'identifier', 'dot_index_expression'} and (name := _name(value)):
        result.update(kind='name', name=name)
    else:
        result['kind'] = 'expression'
    return result


def analyze(source: bytes) -> dict:
    """Read one UTF-8 Lua chunk up to 1 MiB. Report syntax or budget limits without partial AST facts."""
    if len(source) > _MAX_BYTES:
        return {'status': 'partial', 'truncated': True}
    try:
        source.decode('utf-8')
    except UnicodeDecodeError:
        return {'status': 'partial', 'truncated': False}
    try:
        from tree_sitter import Language, Parser
        import tree_sitter_lua
        parser = Parser(Language(tree_sitter_lua.language()))
    except (ImportError, OSError, AttributeError, TypeError, ValueError):
        return {'status': 'unavailable', 'truncated': False}

    root = parser.parse(source).root_node
    if root.has_error or root.descendant_count > _MAX_NODES:
        return {'status': 'partial', 'truncated': root.descendant_count > _MAX_NODES}
    facts = {'requires': [], 'dynamicRequireLines': [], 'functions': [], 'truncated': False}
    for node in _visit(root):
        if node.type == 'function_call':
            _require(node, facts)
        elif node.type in {'function_declaration', 'assignment_statement'}:
            _function(node, facts)
        elif node.type == 'return_statement' and node.parent.type == 'chunk':
            facts['moduleReturn'] = _module_return(node)
    facts['status'] = 'partial' if facts['truncated'] else 'complete'
    return facts
