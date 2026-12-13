"""One bounded JS, JSX, TS or TSX syntax pass without evaluating project code."""

from importlib import import_module
from pathlib import PurePosixPath

from ..member_declarations import callable_initializer
from ..member_languages import JS, TS, TSX
from .javascript_checks import callback_issue, test_case


_MAX_BYTES = 1024 * 1024
_MAX_NODES = 65_536
_MAX_DEPTH = 256
_MAX_ROWS = {'declarations': 512, 'tests': 256, 'diagnostics': 64}
_DECLARATIONS = {
    'function_declaration': 'function', 'generator_function_declaration': 'function',
    'function_signature': 'function', 'class_declaration': 'class', 'abstract_class_declaration': 'class',
    'method_definition': 'method', 'method_signature': 'method', 'abstract_method_signature': 'method',
    'interface_declaration': 'interface', 'type_alias_declaration': 'type',
    'enum_declaration': 'enum', 'internal_module': 'namespace',
}
_BINDINGS = {'variable_declarator': 'name', 'public_field_definition': 'name',
             'field_definition': 'property', 'pair': 'key'}
_IDENTIFIERS = {'identifier', 'type_identifier', 'shorthand_property_identifier_pattern'}
_FACT_TYPES = set(_DECLARATIONS) | set(_BINDINGS) | {
    'assignment_expression', 'import_specifier', 'call_expression', 'new_expression',
}
_FACTS_WITH_SHADOWING = _FACT_TYPES | _IDENTIFIERS
_TEST_MODULES = {b'vitest', b'@jest/globals', b'node:test', b'@playwright/test', b'mocha'}


def _parser(suffix):
    """Select an installed grammar without consulting tsconfig or project dependencies."""
    from tree_sitter import Language, Parser
    grammar = JS
    if suffix == '.tsx':
        grammar = TSX
    elif suffix in {'.ts', '.mts', '.cts'}:
        grammar = TS
    language = getattr(import_module(grammar.module), grammar.language_function)
    return Parser(Language(language()))


def _declaration(node):
    """Use the declared binding for arrows and class expressions, never a computed property."""
    kind = _DECLARATIONS.get(node.type)
    if kind:
        return node.child_by_field_name('name'), kind
    if node.type == 'assignment_expression':
        left = node.child_by_field_name('left')
        if left and left.type == 'member_expression':
            obj = left.child_by_field_name('object')
            if (obj and obj.end_byte - obj.start_byte <= 14
                    and obj.text in {b'exports', b'module.exports', b'module'}
                    and callable_initializer(node.child_by_field_name('right'))):
                name = left.child_by_field_name('property')
                if obj.text != b'module' or (name and name.text == b'exports'):
                    return name, 'function'
    if node.type in _BINDINGS:
        name = node.child_by_field_name(_BINDINGS[node.type])
        value = node.child_by_field_name('value')
        if value and value.type == 'class':
            return name, 'class'
        if value and value.type == 'object':
            return name, 'object'
        if callable_initializer(value):
            return name, 'function' if node.type == 'variable_declarator' else 'method'
    return None, None


def _test_binding(node):
    """Accept an imported test function only from a known runner module."""
    name = node.child_by_field_name('name')
    if not name or node.child(0).type == 'type' or name.text not in (b'it', b'test'):
        return None
    parent = node.parent
    while parent and parent.type in ('named_imports', 'import_clause'):
        parent = parent.parent
    if parent and parent.type == 'import_statement' and parent.child(1).type != 'type':
        source = parent.child_by_field_name('source')
        if source and source.text[1:-1] in _TEST_MODULES:
            return (node.child_by_field_name('alias') or name).text
    return None


def _possible_binding(parent):
    """Suppress native Promise advice on possible shadowing anywhere in this source."""
    return parent is not None and parent.type in {
        'class', 'class_declaration', 'abstract_class_declaration', 'function_declaration',
        'function_expression', 'formal_parameters', 'required_parameter', 'optional_parameter',
        'variable_declarator', 'arrow_function', 'import_specifier', 'import_clause', 'namespace_import',
        'object_pattern', 'pair_pattern', 'array_pattern', 'catch_clause', 'assignment_pattern',
        'assignment_expression',
    }


class _Analysis:
    """Collect file-local evidence with bounded names, diagnostics and test candidates."""

    def __init__(self, path):
        """Keep all per-file state separate from concurrent or later captures."""
        file = PurePosixPath(path)
        self.suffix = file.suffix.lower()
        engine = 'javascript' if self.suffix in {'.js', '.jsx', '.mjs', '.cjs'} else 'typescript'
        self.result = {'engine': 'tree-sitter-' + engine, 'status': 'complete',
                       'declarations': [], 'diagnostics': [], 'tests': []}
        self.test_file = file.stem.endswith(('.test', '.spec')) or '__tests__' in file.parts
        self.test_names = set()
        self.shadows_promise = False

    def append(self, key, value):
        """Stop at a result budget instead of returning a misleading complete status."""
        if len(self.result[key]) >= _MAX_ROWS[key]:
            raise OverflowError
        self.result[key].append(value)

    def report(self, rule, line, message, severity='warning'):
        """Publish fixed diagnostic text without source fragments or paths."""
        self.append('diagnostics', dict(rule=rule, line=line, severity=severity, message=message))

    def record_call(self, node):
        """Keep advisory receiver guesses distinct from direct array literal evidence."""
        issue = callback_issue(node)
        if issue:
            rule, message = issue
            callee = node.child_by_field_name('function')
            receiver = callee.child_by_field_name('object') if callee else None
            if receiver and receiver.type != 'array':
                self.report(rule, node.start_point.row + 1,
                            'If this is an array, check this pattern. ' + message, 'info')
            else:
                self.report(rule, node.start_point.row + 1, message)
        if node.type == 'call_expression' and (self.test_file or self.test_names):
            test = test_case(node, self.test_file, self.test_names)
            if test:
                self.append('tests', test)

    def visit(self, node, owner):
        """Collect a candidate declaration, call or diagnostic and return the lexical owner."""
        if node.is_error or node.is_missing:
            self.report('javascript.syntax', node.start_point.row + 1,
                        'Check the syntax near this location using the target parser.', 'error')
            return owner
        if node.type in _IDENTIFIERS:
            if node.end_byte - node.start_byte == 7 and node.text == b'Promise':
                self.shadows_promise |= _possible_binding(node.parent)
            return owner
        if node.has_error:
            return owner
        if node.type == 'import_specifier':
            alias = _test_binding(node)
            if alias:
                self.test_names.add(alias)
            return owner
        if node.type in {'call_expression', 'new_expression'}:
            self.record_call(node)
            return owner
        name, kind = _declaration(node)
        if not name or name.type not in {'identifier', 'type_identifier', 'property_identifier',
                                         'private_property_identifier'}:
            return owner
        if name.end_byte - name.start_byte > 512:
            raise OverflowError
        label = name.text.decode()
        qualified = f'{owner}.{label}' if owner else label
        if len(qualified) > 1024:
            raise OverflowError
        self.append('declarations', dict(label=label, kind=kind, line=name.start_point.row + 1,
                                         qualifiedName=qualified))
        return qualified

    def walk(self, tree, content):
        """Count every node against the traversal budget but visit only evidence candidates."""
        # Identifier checks can only contribute when this exact token might be shadowed.
        candidates = _FACTS_WITH_SHADOWING if b'Promise' in content else _FACT_TYPES
        cursor = tree.walk()
        owners = ['']
        for _ in range(_MAX_NODES):
            node = cursor.node
            if node.is_named or node.is_missing:
                owner = owners[-1]
                if node.type in candidates or node.is_error or node.is_missing:
                    owner = self.visit(node, owner)
                if not node.is_error and cursor.goto_first_child():
                    if len(owners) >= _MAX_DEPTH:
                        raise OverflowError
                    owners.append(owner)
                    continue
            while not cursor.goto_next_sibling():
                if not cursor.goto_parent():
                    return
                owners.pop()
        raise OverflowError


def analyze(path: str, content: bytes, *, tree=None) -> dict:
    """Index declarations and local review hints without evaluating project code.

    A caller may supply its existing tree for exactly these bytes and grammar. The
    tree is read only during this call and never retained in the returned result.
    """
    analysis = _Analysis(path)
    try:
        if len(content) > _MAX_BYTES:
            raise OverflowError
        content.decode('utf-8')
        if tree is None:
            tree = _parser(analysis.suffix).parse(content)
        if tree.root_node.has_error:
            analysis.result['status'] = 'partial'
        analysis.walk(tree, content)
    except OverflowError:
        analysis.result.update(status='partial', truncated=True)
        if len(analysis.result['diagnostics']) < _MAX_ROWS['diagnostics']:
            analysis.report('javascript.limit', 1, 'File exceeds the syntax preview budget.', 'info')
    except UnicodeError:
        analysis.result['status'] = 'partial'
        analysis.report('javascript.encoding', 1, 'Check UTF-8 encoding before parsing.', 'error')
    except ImportError:
        analysis.result['status'] = 'unavailable'
        analysis.report('javascript.grammar', 1, 'Install the matching Tree-sitter grammar.', 'error')
    if analysis.shadows_promise or analysis.result['status'] != 'complete':
        analysis.result['diagnostics'] = [
            row for row in analysis.result['diagnostics'] if row['rule'] != 'javascript.async-promise-executor'
        ]
    return analysis.result
