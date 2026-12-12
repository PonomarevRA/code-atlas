"""Early, file-local Java and Go evidence without build tools or project execution."""

from functools import lru_cache

_MAX_BYTES = 1024 * 1024
_MAX_NODES = 65_536
_MAX_DEPTH = 256
_MAX_DECLARATIONS = 512
_MAX_TESTS = 256
_MAX_DIAGNOSTICS = 64
_JAVA_KINDS = {
    'class_declaration': 'class', 'enum_declaration': 'enum',
    'interface_declaration': 'interface', 'record_declaration': 'record',
    'annotation_type_declaration': 'annotation', 'method_declaration': 'method',
    'constructor_declaration': 'constructor', 'compact_constructor_declaration': 'constructor',
    'annotation_type_element_declaration': 'method',
}
_JAVA_TESTS = {
    'org.junit.Test': 'junit4', 'org.testng.annotations.Test': 'testng',
    'org.junit.jupiter.api.Test': 'junit5', 'org.junit.jupiter.api.RepeatedTest': 'junit5',
    'org.junit.jupiter.api.TestFactory': 'junit5', 'org.junit.jupiter.api.TestTemplate': 'junit5',
    'org.junit.jupiter.params.ParameterizedTest': 'junit5',
}
_GO_KINDS = {
    'type_spec': 'type', 'type_alias': 'alias', 'method_elem': 'method',
    'method_declaration': 'method', 'function_declaration': 'function',
}
_GO_TESTS = {'Test': 'T', 'Benchmark': 'B', 'Fuzz': 'F'}


@lru_cache(maxsize=2)
def _grammar(java: bool):
    """Reuse immutable language tables, keeping mutable parsers local to one invocation."""
    from tree_sitter import Language
    if java:
        import tree_sitter_java as grammar
    else:
        import tree_sitter_go as grammar
    return Language(grammar.language())


def _name(node) -> str:
    """Return identifier-only spelling without literals, comments or type arguments."""
    if node is None or node.is_missing or node.has_error or node.end_byte - node.start_byte > 512:
        return ''
    value = node.text.decode('utf-8')
    if all(part.replace('$', '_').isidentifier() for part in value.split('.')):
        return value
    return ''


def _java_test(node, imports) -> tuple[str, str]:
    """Match direct method annotations only with explicit import or full name evidence."""
    modifiers = node.named_child(0)
    if modifiers is None or modifiers.type != 'modifiers':
        return '', ''
    for item in modifiers.named_children:
        if item.type in {'annotation', 'marker_annotation'}:
            name = _name(item.child_by_field_name('name'))
            framework = _JAVA_TESTS.get(imports.get(name, name))
            if framework:
                return framework, name
    return '', ''


def _string_comparison(node) -> bool:
    """Restrict reference-equality hints to a variable compared with a string literal."""
    operator = node.child_by_field_name('operator')
    if not operator or operator.type not in {'==', '!='} or node.has_error:
        return False
    left, right = node.child_by_field_name('left'), node.child_by_field_name('right')
    return left is not None and right is not None and {left.type, right.type} == {'identifier', 'string_literal'}


def _go_receiver(node) -> str:
    """Resolve the base receiver identifier even for a pointer to a generic type."""
    parameters = node.child_by_field_name('receiver')
    if not parameters or parameters.named_child_count != 1:
        return ''
    target = parameters.named_child(0).child_by_field_name('type')
    if target and target.type == 'pointer_type':
        target = target.named_child(0)
    if target and target.type == 'generic_type':
        target = target.child_by_field_name('type')
    return _name(target)


def _go_test(node, name, testing) -> str:
    """Check Go test discovery spelling and the imported *testing.T, B or F shape."""
    if not testing or node.child_by_field_name('result') or node.child_by_field_name('type_parameters'):
        return ''
    params = node.child_by_field_name('parameters')
    if not params or params.named_child_count != 1:
        return ''
    param = params.named_child(0)
    if param.type != 'parameter_declaration' or len(param.children_by_field_name('name')) > 1:
        return ''
    pointer = param.child_by_field_name('type')
    if not pointer or pointer.type != 'pointer_type':
        return ''
    target = pointer.named_child(0)
    if not target or target.type != 'qualified_type' or _name(target.child_by_field_name('package')) != testing:
        return ''
    kind = _name(target.child_by_field_name('name'))
    for prefix, expected in _GO_TESTS.items():
        if kind == expected and name.startswith(prefix) and not name[len(prefix):len(prefix)+1].islower():
            return 'go-testing'
    return ''


def _inspect_body(node, content, java):
    """Prune valid callable subtrees only when no local type or diagnostic can occur.

    Scan ranges on the original bytes. A match in a comment causes extra work but
    only a corresponding syntax node can generate a declaration or finding.
    """
    if node.has_error:
        return True
    markers = (b'class', b'interface', b'record', b'enum', b'new', b'==', b'!=') if java else (b'defer', b'type')
    for marker in markers:
        if content.find(marker, node.start_byte, node.end_byte) >= 0:
            return True
    return False


class _Index:
    """Collect a bounded per-file preview. Its symbols are candidates, with no bound edges."""

    def __init__(self, path: str):
        """Keep import and package provenance inside a single file."""
        self.java = path.lower().endswith('.java')
        self.test_file = path.endswith('_test.go')
        self.package = ''
        self.imports = {}
        self.local_annotations = set()
        self.test_annotations = []
        self.testing = ''
        self.result = {'engine': 'tree-sitter-java' if self.java else 'tree-sitter-go',
                       'status': 'complete', 'declarations': [], 'diagnostics': [], 'tests': []}

    def report(self, line, rule, severity, message):
        """Cap hints without aborting discovery of later declarations."""
        language = 'java' if self.java else 'go'
        rule = f'{language}.{rule}'
        if rule.endswith('.limit'):
            self.result['truncated'] = True
        if severity == 'error' or rule.endswith('.limit'):
            self.result['status'] = 'partial'
        if len(self.result['diagnostics']) < _MAX_DIAGNOSTICS:
            self.result['diagnostics'].append(dict(rule=rule, line=line, severity=severity, message=message))
        else:
            self.result.update(status='partial', truncated=True)

    def header(self, node):
        """Read only package names and imports needed to recognize test entry points."""
        if node.type in {'package_declaration', 'package_clause'}:
            if node.named_child_count:
                self.package = _name(node.named_child(node.named_child_count - 1))
        elif node.type == 'import_declaration' and self.java and node.child_count == 3:
            name = _name(node.named_child(0))
            short = name.rsplit('.', 1)[-1]
            self.imports[short] = name if self.imports.get(short, name) == name else ''
        elif node.type == 'import_spec':
            path = node.child_by_field_name('path')
            if path and path.end_byte - path.start_byte == 9 and path.text in {b'"testing"', b'`testing`'}:
                alias = node.child_by_field_name('name')
                self.testing = _name(alias) if alias else 'testing'

    def declaration(self, node, kind, owner):
        """Attach names to lexical owners, using the explicit receiver for Go methods."""
        name_node = node.child_by_field_name('name')
        name = _name(name_node)
        if not name or (not self.java and name == '_'):
            if not name:
                self.result['status'] = 'partial'
                if name_node and name_node.end_byte - name_node.start_byte > 512:
                    self.result['truncated'] = True
            return owner
        context = owner or self.package
        framework, annotation = '', ''
        if kind == 'annotation':
            self.local_annotations.add(name)
        if self.java and node.type == 'method_declaration' and not node.has_error:
            framework, annotation = _java_test(node, self.imports)
        elif not self.java and node.type == 'method_declaration':
            receiver = _go_receiver(node)
            if not receiver:
                self.result['status'] = 'partial'
                return owner
            context = f'{context}.{receiver}' if context else receiver
        elif self.test_file and kind == 'function' and not node.has_error:
            framework = _go_test(node, name, self.testing)
        qualified = f'{context}.{name}' if context else name
        if len(qualified) > 1024:
            self.result.update(status='partial', truncated=True)
            return owner
        line = name_node.start_point.row + 1
        self.result['declarations'].append(dict(label=name, kind=kind, line=line, qualifiedName=qualified))
        if framework:
            if len(self.result['tests']) < _MAX_TESTS:
                self.test_annotations.append(annotation)
                self.result['tests'].append(dict(name=name, qualifiedName=qualified, line=line,
                                                 framework=framework, role='test'))
            else:
                self.result.update(status='partial', truncated=True)
        return qualified

    def suppress_shadowed_tests(self):
        """A local @interface can shadow an import even when declared after the test."""
        if self.local_annotations:
            self.result['tests'] = [
                test for test, name in zip(self.result['tests'], self.test_annotations, strict=True)
                if name not in self.local_annotations
            ]

    def scan(self, tree, content):
        """Track lexical scope on the cursor path. A nested function owns its own defers."""
        kinds = _JAVA_KINDS if self.java else _GO_KINDS
        cursor = tree.walk()
        scopes = [('', False)]
        for _ in range(_MAX_NODES):
            node = cursor.node
            owner, loop = scopes[-1]
            tag = node.type
            descend = node.is_named and not node.is_error
            if node.is_error or node.is_missing:
                self.report(node.start_point.row + 1, 'syntax', 'error',
                            'Check the syntax near this line. Some declarations may be missing.')
            elif tag in kinds:
                if len(self.result['declarations']) >= _MAX_DECLARATIONS:
                    break
                kind = kinds[tag]
                owner = self.declaration(node, kind, owner)
                if kind in {'method', 'constructor', 'function'}:
                    descend = _inspect_body(node, content, self.java)
            elif tag in {'package_declaration', 'package_clause', 'import_declaration', 'import_spec'}:
                self.header(node)
            elif tag == 'class_body' and node.parent.type in {'object_creation_expression', 'enum_constant'}:
                # A nested anonymous implementation must not masquerade as an enclosing method.
                line, column = node.start_point
                owner = f'{owner}.<anonymous@{line + 1},{column + 1}>'
            elif tag == 'binary_expression' and self.java and _string_comparison(node):
                self.report(node.start_point.row + 1, 'string-reference-equality', 'warning',
                            'Check whether you mean string contents. Use Objects.equals for null-safe value comparison.')
            elif tag == 'for_statement':
                loop = True
            elif tag == 'func_literal':
                loop = False
            elif tag == 'defer_statement' and loop and not node.has_error:
                self.report(node.start_point.row + 1, 'defer-in-loop', 'warning',
                            'Deferred calls accumulate until the function returns. Consider a per-iteration helper.')
            if descend and cursor.goto_first_child():
                if len(scopes) >= _MAX_DEPTH:
                    break
                scopes.append((owner, loop))
                continue
            while not cursor.goto_next_sibling():
                if not cursor.goto_parent():
                    return
                scopes.pop()
        self.report(1, 'limit', 'info', 'File preview reached its syntax or declaration limit.')


def analyze(path: str, content: bytes, *, tree=None) -> dict:
    """Parse one captured Java/Go file without running code, annotation processors or builds."""
    from tree_sitter import Parser

    index = _Index(path)
    if len(content) > _MAX_BYTES:
        index.report(1, 'limit', 'info', 'File exceeds the one MiB analysis limit.')
        return index.result
    try:
        content.decode('utf-8')
    except UnicodeDecodeError:
        index.report(1, 'encoding', 'error', 'Provide UTF-8 input to analyze this file.')
        return index.result
    # The host can supply its tree for this exact grammar and byte capture.
    if tree is None:
        tree = Parser(_grammar(index.java)).parse(content)
    index.scan(tree, content)
    index.suppress_shadowed_tests()
    return index.result
