"""Describe C definitions using the same parser view as file search and indexing."""

from ..parser_compat import compatible_tree
from .cpp_support.declarations import MAX_AST, declaration_facts, select, walk
from .parsed_source import parsed_tree, source_bytes

VERSION = 'c-declaration-v1'


def _parse(content):
    """Return a line-preserving C tree without running project macros."""
    from tree_sitter import Language, Parser
    import tree_sitter_c

    parser = Parser(Language(tree_sitter_c.language()))
    tree, _ = compatible_tree('c', content, parser)
    return tree


def analyze(source, node, *, max_events):
    """Resolve a single lexical definition. Conditional entries cannot attest runtime calls."""
    result = {'analyzerVersion': VERSION, 'sourceStatus': 'unresolved'}
    if node.get('kind') in {'file', 'module', 'struct', 'class'}:
        return {**result, 'unresolved': ['Выбранный узел не является функцией C.']}
    if type(node.get('line')) is not int or node['line'] < 1:
        return {**result, 'unresolved': ['В снимке нет позиции определения функции C.']}
    try:
        root = parsed_tree(source, VERSION, _parse).root_node
    except ImportError:
        return {**result, 'sourceStatus': 'unavailable', 'unresolved': ['Грамматика C недоступна.']}
    if root.has_error:
        return {**result, 'unresolved': ['В исходнике C остались ошибки синтаксиса.']}
    if root.descendant_count > MAX_AST:
        return {**result, 'declarationTruncated': True, 'unresolved': ['Превышен лимит узлов AST для C.']}

    # C and C++ use the same function_definition and function_declarator fields.
    content = source_bytes(source)
    declaration = select(walk(root), node, content)
    if declaration is None:
        return {**result, 'unresolved': ['Не удалось однозначно сопоставить определение функции C.']}
    facts = declaration_facts(declaration, content)
    if facts['parameters'] == [{'name': '', 'type': 'void'}]:
        facts['parameters'] = []
    return {**facts, 'analyzerVersion': VERSION, 'kind': 'method', 'sourceStatus': 'parsed',
            'line': declaration.start_point.row + 1, 'endLine': declaration.end_point.row + 1,
            'unresolved': ['Доступно объявление функции C. Поток выполнения и раскрытие макросов не анализировались.']}
