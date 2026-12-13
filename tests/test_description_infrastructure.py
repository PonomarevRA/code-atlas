"""Regression checks for infrastructure evidence returned by node descriptions."""

from copy import deepcopy

import pytest

from atlas import interface_source
from atlas.architecture_http import http_facts
from atlas.infrastructure import mediator, syntax
from atlas.source_viewer import SourceError, read_node_source
from test_interface_dispatch import fixture


@pytest.mark.parametrize('filename, code', [
    ('example.cs', 'namespace Sample { class Outer { class Inner { void Read() { Run(1); } } } }'),
    ('example.py', 'def call(x):\n    return [read(i) for i in x]  # ordered\n'),
    ('example.js', 'const result = users.map(user => fetch(user.url));'),
])
def test_cursor_matches_named_children_and_enforces_exact_node_limit(filename, code, monkeypatch):
    """
    Verify traversal order, subtree boundaries and the inclusive per-file limit.

    Args:
        filename: Selects the grammar for the fixture.
        code: Source containing nested expressions and unnamed punctuation.
        monkeypatch: Sets the exact node limit and restores it after the test.
    """
    source = {'file': filename, 'text': code}
    nodes = syntax.parse(source).nodes
    assert nodes == list(interface_source.walk(nodes[0]))
    for node in nodes:
        assert list(syntax.walk(node)) == list(interface_source.walk(node))
    monkeypatch.setattr(syntax, 'MAX_AST_NODES', len(nodes))
    assert len(syntax.parse(source).nodes) == len(nodes)
    monkeypatch.setattr(syntax, 'MAX_AST_NODES', len(nodes) - 1)
    with pytest.raises(ValueError, match='AST budget'):
        syntax.parse(source)


def test_type_inventory_rejects_all_declarations_of_an_over_budget_file(tmp_path, monkeypatch):
    """
    Keep nested declaration order and reject a partial last file as a whole.

    Args:
        tmp_path: Isolated checkout for C# declarations.
        monkeypatch: Reduces the model budget to one fewer than the required node count.
    """
    graph, _ = fixture(tmp_path, 'class Outer { class Inner { } } class Other { }')
    model = interface_source.SourceModel(tmp_path, graph)
    assert [item['name'] for item in model.types] == ['Outer', 'Inner', 'Other']
    monkeypatch.setattr(interface_source, 'MAX_AST_NODES', model.ast_nodes - 1)
    limited = interface_source.SourceModel(tmp_path, graph)
    assert limited.truncated and not limited.types and not limited.files
    assert limited.ast_nodes == 0


def test_http_import_is_checked_once_per_csharp_file():
    """
    Keep real calls in order and ignore imports mentioned only in comments.
    """
    code = '''using System.Net.Http;
class Api {
    void Send() {
        client.GetAsync("https://one.example/path");
        client.GetAsync("https://two.example/path");
    }
}
'''
    source = {'file': 'Api.cs', 'text': code, 'sourceByteHash': 'hash'}
    parsed = syntax.parse(source)
    original_nodes = parsed.nodes
    import_passes = []

    class CountedSyntax:
        """Observe import scans separately from the traversal of call expressions."""

        language = parsed.language
        content = parsed.content
        calls = parsed.calls

        @property
        def nodes(self):
            """Expose an independent cursor for each import scan."""
            import_passes.append(1)
            return iter(original_nodes)

    facts = http_facts(source, syntax=CountedSyntax())
    assert [fact['host'] for fact in facts] == ['one.example', 'two.example']
    assert import_passes == [1]
    assert http_facts({**source, 'text': '// ' + code}) == []


def test_mediator_only_resolves_typed_send_methods_once(tmp_path, monkeypatch):
    """
    Resolve a real caller once, ignoring unrelated calls, closures and untyped receivers.

    Args:
        tmp_path: Isolated checkout with a registered request and handler.
        monkeypatch: Observes creation of lexical receiver bindings.
    """
    graph, _ = fixture(tmp_path, '''using MediatR;
namespace N;
class Request { }
class Handler : IRequestHandler<Request, int> { public int Handle(Request request) { return 1; } }
class Controller {
    IMediator mediator;
    void Run(Request r) { mediator.Send(r); mediator.Send(r); }
    void Unrelated(Request r) { sender.Send(r); }
    void Closure(Request r) { var nested = () => mediator.Send(r); }
}
''')
    before = deepcopy(graph)
    resolver = mediator._ReceiverResolver
    resolved_methods = []

    def observe(model, method):
        """
        Record the owning method and delegate to the production resolver.

        Args:
            model: Shared lexical type information.
            method: Method containing a possible MediatR call.
        Returns:
            Receiver resolver for that method.
        """
        resolved_methods.append(method['name'])
        return resolver(model, method)

    monkeypatch.setattr(mediator, '_ReceiverResolver', observe)
    edges, coverage = mediator.mediator_edges(tmp_path, graph)
    assert resolved_methods == ['Run']
    assert len(edges) == coverage['candidates'] == 2
    assert all(edge['evidence']['requestType'] == 'N.Request' for edge in edges)
    assert graph == before


def test_source_control_byte_filter_preserves_whitespace_and_rejects_other_c0(tmp_path):
    """
    Check every control byte with fact-only reading enabled.

    Args:
        tmp_path: Contains the repeatedly edited source file.
    """
    path = tmp_path / 'example.py'
    for value in range(32):
        path.write_bytes(b'prefix' + bytes([value]) + b'suffix')
        if value in {9, 10, 12, 13}:
            result = read_node_source(tmp_path, {'file': path.name}, 'sample', include_syntax=False)
            assert result['text'] == 'prefix' + chr(value) + 'suffix'
        else:
            with pytest.raises(SourceError) as error:
                read_node_source(tmp_path, {'file': path.name}, 'sample', include_syntax=False)
            assert error.value.status == 415
