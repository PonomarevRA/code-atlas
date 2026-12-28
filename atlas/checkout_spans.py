"""Identify a unique declaration by syntax, name and snapshot line, never by proximity."""

import ast
from dataclasses import dataclass
import importlib

from .code_health_source import MAX_AST, language_for
from .member_declarations import method_parameters


class SpanError(ValueError):
    """A stable reason for declining to return an unverifiable declaration."""


@dataclass(frozen=True)
class Span:
    """Offsets into decoded source use Python characters. Lines are inclusive and one-based."""

    start: int
    stop: int
    first: int
    last: int
    owners: tuple
    conditions: tuple


def _syntax(filename, content):
    """Load only packaged grammars. Do not use approximate ranges after parser recovery."""
    language = language_for(filename)
    if not language or language.name not in ('python', 'javascript', 'typescript', 'csharp'):
        raise SpanError('unsupported_language')
    try:
        from tree_sitter import Language, Parser
        grammar = importlib.import_module(language.module)
        tree = Parser(Language(getattr(grammar, language.language_function)())).parse(content)
    except (ImportError, AttributeError, TypeError, ValueError, RuntimeError) as error:
        raise SpanError('grammar_unavailable') from error
    if tree.root_node.has_error:
        raise SpanError('incomplete_syntax')
    if language.name == 'python':
        # The incremental grammar accepts empty suites while an editor is between lines.
        try:
            ast.parse(content.decode('utf-8'))
        except (SyntaxError, RecursionError, ValueError) as error:
            raise SpanError('incomplete_syntax') from error
    return tree.root_node, language


def _declaration(node, language):
    """Return the declaration wrapper and its name, including named JS arrow bindings."""
    outer = node
    if node.type in ('arrow_function', 'function_expression', 'generator_function'):
        if node.parent.type != 'variable_declarator':
            return None
        name = node.parent.child_by_field_name('name')
        outer = node.parent.parent
        if sum(c.type == 'variable_declarator' for c in outer.named_children) != 1:
            return None
    elif node.type in language.methods or node.type in language.classes:
        name = node.child_by_field_name('name')
    else:
        return None
    if outer.parent and outer.parent.type in ('decorated_definition', 'export_statement'):
        outer = outer.parent
    return (outer, name) if name else None


def _context(outer, language, content):
    """Keep lexical owners and conditional compilation guards outside the verbatim slice."""
    owners, guards = [], []
    parent = outer.parent
    while parent:
        owner = None
        if parent.type == 'compilation_unit':
            for sibling in parent.named_children:
                if sibling.start_byte >= outer.start_byte:
                    break
                if sibling.type == 'file_scoped_namespace_declaration':
                    owner = sibling.child_by_field_name('name')
        elif parent.type in ('arrow_function', 'function_expression', 'generator_function'):
            if parent.parent.type == 'variable_declarator':
                owner = parent.parent.child_by_field_name('name')
            else:
                owner = parent.child_by_field_name('name')
        elif parent.type in language.classes or parent.type in language.methods or parent.type == 'namespace_declaration':
            owner = parent.child_by_field_name('name')
        if owner:
            owners.append(content[owner.start_byte:owner.end_byte].decode())
        elif parent.type in ('arrow_function', 'function_expression', 'generator_function', 'lambda_expression'):
            owners.append('<anonymous>')
        if parent.type in ('preproc_if', 'preproc_elif', 'preproc_else'):
            guards.append(content[parent.start_byte:content.find(b'\n', parent.start_byte)].decode().rstrip())
        parent = parent.parent
    return tuple(reversed(owners)), tuple(reversed(guards))


def _bounds(outer, content, docs):
    """Preserve indentation, trailing line endings and adjacent documentation, not siblings."""
    head = outer
    while head.prev_named_sibling and head.prev_named_sibling.type == 'decorator':
        head = head.prev_named_sibling
    first = head.start_point.row + 1
    if docs:
        while head.prev_named_sibling and head.prev_named_sibling.type == 'comment':
            comment = head.prev_named_sibling
            if comment.end_point.row + 1 != head.start_point.row:
                break
            if content[content.rfind(b'\n', 0, comment.start_byte) + 1:comment.start_byte].strip():
                break
            head = comment
    start, stop = head.start_byte, outer.end_byte
    line = content.rfind(b'\n', 0, start) + 1
    if not content[line:start].strip():
        start = line
    end = content.find(b'\n', stop)
    end = len(content) if end < 0 else end + 1
    if not content[stop:end].strip():
        stop = end
    return start, stop, first, head.start_point.row + 1


class Declarations:
    """One bounded declaration index per requested file, discarded with the request."""

    def __init__(self, filename, text):
        """Index names once and keep byte offsets in the original UTF-8 text without BOM."""
        self.content = text.encode()
        if b'\r' in self.content.replace(b'\r\n', b''):
            raise SpanError('unsupported_line_breaks')
        root, self.language = _syntax(filename, self.content)
        pending, self.index = [root], {}
        visited = 0
        while pending:
            node = pending.pop()
            visited += 1
            if visited > MAX_AST:
                raise SpanError('syntax_budget')
            entry = _declaration(node, self.language)
            if entry:
                outer, name = entry
                key = self.content[name.start_byte:name.end_byte].decode().lstrip('@')
                self.index.setdefault(key, []).append((outer, name, node))
            pending.extend(node.named_children)

    def _verify_identity(self, node, declaration, owners):
        """An anchor must agree with captured owner and overload facts, even on matching bytes."""
        facts = node.get('callableFacts') or {}
        if facts.get('sourceKind') not in ('snapshot-captured-source', 'snapshot-captured-ast'):
            return
        owner = facts.get('declaringType')
        # Include enclosing functions: a nested namesake cannot stand in for a module or class member.
        expected_owner = '.'.join(owners) or node.get('file') or node.get('source_file')
        if owner and expected_owner != owner:
            raise SpanError('owner_mismatch')
        expected = facts.get('parameterList')
        if expected:
            actual = method_parameters(declaration, self.content)
            if not actual or actual.replace('\r\n', '\n') != expected.replace('\r\n', '\n'):
                raise SpanError('overload_mismatch')

    def locate(self, node, docs):
        """Reject stale line numbers and unresolved same-line overloads rather than guessing."""
        label = str(node.get('label') or '').split('(', 1)[0].split('.')[-1]
        key = (node.get('memberFacts') or {}).get('name') or node.get('name') or label
        line = node.get('line')
        found = []
        for outer, name, declaration in self.index.get(key.lstrip('@'), ()):
            if type(line) is not int or line > name.start_point.row + 1:
                continue
            start, stop, anchor, first = _bounds(outer, self.content, docs)
            if anchor <= line:
                found.append((outer, start, stop, first, declaration))
        if len(found) != 1:
            raise SpanError('ambiguous_declaration' if found else 'declaration_not_found')
        outer, start, stop, first, declaration = found[0]
        owners, guards = _context(outer, self.language, self.content)
        self._verify_identity(node, declaration, owners)
        return Span(len(self.content[:start].decode()), len(self.content[:stop].decode()),
                    first, outer.end_point.row + 1, owners, guards)
