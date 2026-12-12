"""Recover one known Go AST relationship omission without waiving graph integrity."""

from copy import deepcopy
import json
from pathlib import Path

import pytest

from atlas.analysis_diagnostics import attach_diagnostics, diagnostic_summary
from atlas.graphify_adapter import GraphifyError, build_graph, normalize_graph


FILE = 'probe.go'
SOURCE = """
package sample

type Flag bool

func probe(enabled Flag, value struct {
    number int
    reserved [0]int
    nested [2][0]int
}, _, _, _, _, _, _, _, _, _, _, _, _ [0]int) int {
    if enabled { return value.number }
    return 0
}
"""


def _graph():
    """Model the worker's existing-source AST reference to an unidentified parameter type."""
    node = {'id': 'probe', 'label': 'probe()', 'file_type': 'code', '_origin': 'ast',
            'source_file': FILE, 'source_location': 'L6'}
    valid = {'source': 'probe', 'target': 'flag', 'relation': 'references', 'confidence': 'EXTRACTED'}
    invalid = {'source': 'probe', 'target': '', 'relation': 'references', 'confidence': 'EXTRACTED',
               'source_file': FILE, 'source_location': 'L6', 'context': 'parameter_type', '_origin': 'ast'}
    return {'nodes': [node, {'id': 'flag', 'label': 'Flag'}], 'edges': [valid, invalid]}


def test_only_the_missing_go_parameter_edge_is_omitted(tmp_path):
    """Preserve raw nodes and relationships, count the omission and keep file coverage independent."""
    raw = _graph()
    before = deepcopy(raw)
    graph = normalize_graph(raw, tmp_path / 'graph.json')
    assert raw == before
    assert [node['id'] for node in graph['nodes']] == ['probe', 'flag']
    assert graph['edges'] == raw['edges'][:1]
    metadata = graph['metadata']
    assert metadata['nodeCount'] == 2 and metadata['edgeCount'] == 1
    assert metadata['implicitNodes'] == 0 and metadata['omittedEdges'] == 1
    coverage = diagnostic_summary(graph)['coverage']['relationCoverage']
    assert coverage['rawEdgeCount'] == 2 and coverage['retainedEdgeCount'] == 1
    assert coverage['status'] == 'partial' and coverage['omittedEdges'] == 1
    issue, = coverage['issues']
    assert issue['sourceNodeId'] == 'probe' and issue['line'] == 6 and issue['file'] == FILE
    worker = {'version': 1, 'sourceFileCount': 1, 'processedFileCount': 1, 'failedFileCount': 0,
              'excludedDataCount': 0, 'analysisStatus': 'complete', 'errorCount': 0, 'issues': []}
    attach_diagnostics(graph, worker)
    result = diagnostic_summary(graph)
    assert worker['analysisStatus'] == 'complete'
    assert result['analysisStatus'] == 'partial' and result['errorCount'] == result['failedFileCount'] == 0
    assert result['coverage']['programExtractionStatus'] == 'complete'
    assert result['coverage']['relationCoverage'] == coverage
    assert metadata['diagnosticNodeCount'] == 0


@pytest.mark.parametrize('change', [
    {'source': ''}, {'source': 'unseen'}, {'target': None}, {'context': 'return_type'},
    {'relation': 'calls'}, {'confidence': 'INFERRED'}, {'_origin': 'heuristic'},
    {'source_file': 'probe.java'}, {'source_location': 'L7'},
])
def test_unrecognized_damaged_edge_still_fails(change, tmp_path):
    """Recovery must not soften validation outside the exact AST parameter signature."""
    raw = _graph()
    raw['edges'][-1].update(change)
    with pytest.raises(GraphifyError):
        normalize_graph(raw, tmp_path / 'graph.json')


def test_relationship_cannot_use_an_implicit_source(tmp_path):
    """An earlier valid edge may add an external node, but it does not prove a Go declaration."""
    raw = _graph()
    raw['edges'][0]['target'] = 'implicit'
    raw['edges'][1]['source'] = 'implicit'
    with pytest.raises(GraphifyError):
        normalize_graph(raw, tmp_path / 'graph.json')


def test_relation_diagnostics_are_bounded(tmp_path):
    """The count describes every omitted edge while samples stay bounded."""
    raw = _graph()
    raw['edges'] += [dict(raw['edges'][-1]) for _ in range(24)]
    graph = normalize_graph(raw, tmp_path / 'graph.json')
    coverage = diagnostic_summary(graph)['coverage']['relationCoverage']
    assert coverage['omittedEdges'] == 25 and coverage['truncated'] is True
    assert 0 < len(coverage['issues']) < 25


def test_real_go_graphify_build_keeps_nodes_and_reports_missing_parameter_type(tmp_path):
    """Reproduce the upstream empty target with a real source extraction."""
    root = tmp_path / 'source'
    root.mkdir()
    (root / FILE).write_text(SOURCE, encoding='utf-8')
    graph = build_graph(root, tmp_path / 'work')
    raw = json.loads(Path(graph['metadata']['rawGraphPath']).read_text(encoding='utf-8'))
    empty, = (edge for edge in raw['edges'] if edge.get('target') == '')
    assert empty['context'] == 'parameter_type' and empty['source_file'] == FILE
    assert graph['metadata']['omittedEdges'] == 1
    assert len(raw['edges']) - len(graph['edges']) == 1
    assert any(node['id'] == empty['source'] for node in graph['nodes'])
    summary = diagnostic_summary(graph)
    assert summary['analysisStatus'] == 'partial' and summary['failedFileCount'] == 0
    assert summary['coverage']['programExtractionStatus'] == 'complete'
    issue, = summary['coverage']['relationCoverage']['issues']
    assert issue['file'] == FILE and issue['line'] == 6
