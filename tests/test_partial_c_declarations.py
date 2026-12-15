"""A failed translation unit can still contribute isolated searchable definitions."""

from hashlib import sha256
import pytest

from atlas.agent_views import search_nodes
from atlas.analysis_diagnostics import diagnostic_summary
from atlas.c_partial_declarations import recover_c_definitions
from atlas.graphify_adapter import build_graph
from atlas.integrations.graphify.chunking import _validate_parse_indices

SOURCE = b'int *useful(void) { return 0; }\nint damaged(void) { return +; }\n'


def test_partial_function_is_searchable_but_not_linked(tmp_path):
    """An isolated definition is never offered to the provider resolver."""
    root = tmp_path / 'repo'
    root.mkdir()
    (root / 'broken.c').write_bytes(SOURCE)
    (root / 'good.c').write_text('void caller(void) { useful(); }\n')
    graph = build_graph(root, tmp_path / 'output', chunk_max_files=1)
    status = diagnostic_summary(graph)
    assert status['analysisStatus'] == 'partial' and status['processedFileCount'] == 1
    assert status['coverage']['partialCDefinitions']['definitions'] == 1
    found = search_nodes(graph, 'useful')
    match = next(n for n in found['nodes'] if n['label'] == 'useful()')
    assert match['sourceKind'] == 'partial-c-definition' and match['declarationOnly']
    node, = [n for n in graph['nodes'] if n.get('sourceKind') == 'partial-c-definition']
    assert node['line'] == 1 and node['byteColumn'] == 6 and node['sourceHash'] == sha256(SOURCE).hexdigest()
    assert all(node['id'] not in (e['source'], e['target']) for e in graph['edges'])
    issue, = graph['metadata']['analysisDiagnostics']['issues']
    assert issue['recoveredMemberCount'] == 1 and issue['code'] == 'PARSE_ERROR'


def test_recovery_outside_sample_and_changed_source(tmp_path):
    """The UI cap does not hide a late file; a subsequent checkout edit invalidates recovery."""
    path = tmp_path / 'z.c'
    path.write_bytes(SOURCE)
    entries = [{'file': f'{i}.ts'} for i in range(256)]
    entries.append({'file': 'z.c', 'bytes': len(SOURCE), 'sha256': sha256(SOURCE).hexdigest()})
    report = {'sourceFiles': entries, 'parseErrorIndices': list(range(257)),
              'analysisDiagnostics': {'failedFileCount': 257,
                  'issues': [{'path': e['file'], 'code': 'PARSE_ERROR'} for e in entries[:-1]]}}
    _validate_parse_indices(report, entries)
    graph = {'metadata': {'chunkAnalysis': report}, 'nodes': []}
    recover_c_definitions(graph, tmp_path)
    assert [n['label'] for n in graph['nodes']] == ['useful()']
    path.write_bytes(SOURCE.replace(b'useful', b'edited'))
    graph['nodes'].clear()
    recover_c_definitions(graph, tmp_path)
    assert not graph['nodes']


@pytest.mark.parametrize('indices', [[True], [-1], [2], [0, 0], [1, 0], [], [1]])
def test_invalid_parse_inventory_is_rejected(indices):
    """Reject out-of-range, contradictory and repeated identities before reading a path."""
    report = {'parseErrorIndices': indices, 'analysisDiagnostics': {'failedFileCount': 2,
              'issues': [{'path': 'one.c', 'code': 'PARSE_ERROR'}]}}
    with pytest.raises(ValueError):
        _validate_parse_indices(report, [{'file': 'one.c'}, {'file': 'two.c'}])


def test_optional_host_grammar_can_be_absent(tmp_path, monkeypatch):
    """A standalone provider failure must not make a missing fallback crash publication."""
    from atlas import c_partial_declarations
    monkeypatch.setattr(c_partial_declarations, '_parser', lambda: None)
    report = {'sourceFiles': [{'file': 'broken.c', 'bytes': 5}], 'parseErrorIndices': [0],
              'analysisDiagnostics': {'issues': []}}
    graph = {'metadata': {'chunkAnalysis': report}, 'nodes': []}
    recover_c_definitions(graph, tmp_path)
    coverage = report['analysisDiagnostics']['partialCDefinitions']
    assert coverage['truncated'] and coverage['files'] == 0 and not graph['nodes']


def test_inventory_cannot_spend_an_excluded_data_slot():
    """Even beyond the visible sample, a parse error must have a failed source slot."""
    entries = [{'file': f'{i}.c'} for i in range(257)]
    report = {'parseErrorIndices': [256], 'analysisDiagnostics': {
        'failedFileCount': 256, 'excludedDataCount': 1,
        'issues': [{'path': e['file'], 'code': 'GRAMMAR_UNAVAILABLE'} for e in entries[:-1]]}}
    with pytest.raises(ValueError, match='Excess parse error'):
        _validate_parse_indices(report, entries)
