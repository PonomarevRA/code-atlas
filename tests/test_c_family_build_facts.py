"""Keep imported compiler declarations anchored to the analyzed bytes."""
from hashlib import sha256
import json

from atlas.analysis_diagnostics import diagnostic_summary
from atlas.analysis_facts import analysis_preview
from atlas.c_family_build_facts import EXPORT_PATH, EXPORT_SCHEMA, attach_c_family_build_facts


SOURCE = b'WRAPPED(first) {}\nint second(void) { return 1; }\n'
PATH = 'src/input.c'
HASH = sha256(SOURCE).hexdigest()


def _scenario(root):
    """Set up one pinned file with a parse diagnostic and one original symbol."""
    (root / EXPORT_PATH.parent).mkdir()
    path = root / PATH
    path.parent.mkdir()
    path.write_bytes(SOURCE)
    entry = {'file': PATH, 'language': 'c', 'sourceHash': HASH, 'declarations': [
        {'line': 1, 'column': 9, 'name': 'first'}, {'line': 2, 'column': 5, 'name': 'second'}]}
    document = {'schemaVersion': EXPORT_SCHEMA, 'build': {'name':'test-flags', 'configurationHash':'a'*64},
                'files': [entry]}
    issue = {'path': PATH, 'code': 'PARSE_ERROR', 'message':'Parser failed.', 'sourceHash': HASH}
    graph = {'nodes': [{'id':'error', 'kind':'analysis-error', 'file':PATH, 'analysisIssue':issue.copy()},
                       {'id':'orig', 'kind':'symbol', 'file':PATH, 'label':'second()', 'line':2}],
             'edges': [], 'metadata': {'diagnosticNodeCount':1, 'analysisDiagnostics':{
                 'analysisStatus':'partial', 'errorCount':1, 'failedFileCount':1,
                 'processedFileCount':0,'sourceFileCount':1,'excludedDataCount':0,'issues':[issue]}}}
    return path, entry, document, graph


def test_source_matched_export_reuses_symbols_and_keeps_raw_failure(tmp_path):
    """A compiler declaration has original byte provenance and introduces no call edges."""
    _, _, document, graph = _scenario(tmp_path)
    (tmp_path / EXPORT_PATH).write_text(json.dumps(document))
    attach_c_family_build_facts(graph, tmp_path)
    assert len(graph['nodes']) == 3 and graph['edges'] == []
    assert graph['nodes'][1]['id'] == 'orig'
    assert graph['nodes'][1]['compilerDeclaration']['name'] == 'second'
    fact = analysis_preview(graph['nodes'][2], graph)['compilerDeclaration']
    assert (fact['name'], fact['line'], fact['byteColumn'], fact['sourceHash']) == ('first', 1, 9, HASH)
    assert fact['sourceKind'] == 'imported-compiler-export'
    summary = diagnostic_summary(graph)
    assert summary['failedFileCount'] == 1 and summary['analysisStatus'] == 'partial'
    assert summary['coverage']['compilerDeclarationCoverage']['declarations'] == 2
    assert graph['nodes'][0]['analysisIssue']['compilerDeclarationCount'] == 2
    assert graph['metadata']['programNodeCount'] == 2


def test_stale_bytes_and_invalid_coordinates_do_not_publish_symbols(tmp_path):
    """Reject wrong offsets and a changed file even when the recorded hash still matches the diagnostic."""
    path, entry, document, graph = _scenario(tmp_path)
    export = tmp_path / EXPORT_PATH
    entry['declarations'][0]['column'] = 1
    export.write_text(json.dumps(document))
    attach_c_family_build_facts(graph, tmp_path)
    assert 'compilerDeclarationCoverage' not in graph['metadata']['analysisDiagnostics']
    entry['declarations'][0]['column'] = 9
    export.write_text(json.dumps(document))
    path.write_bytes(SOURCE + b'\n')
    attach_c_family_build_facts(graph, tmp_path)
    assert len(graph['nodes']) == 2 and 'compilerDeclaration' not in graph['nodes'][1]


def test_duplicate_and_outside_exports_are_inert(tmp_path):
    """Path aliases and repeated records never select an alternative compilation target."""
    _, entry, document, graph = _scenario(tmp_path)
    document['files'].extend([dict(entry), {**entry, 'file': '../external.c'}])
    external = tmp_path / 'fixture.json'
    external.write_text(json.dumps(document))
    (tmp_path / EXPORT_PATH).symlink_to(external)
    attach_c_family_build_facts(graph, tmp_path)
    assert len(graph['nodes']) == 2
    (tmp_path / EXPORT_PATH).unlink()
    (tmp_path / EXPORT_PATH).write_bytes(external.read_bytes())
    attach_c_family_build_facts(graph, tmp_path)
    assert len(graph['nodes']) == 2
