"""Offline report contracts. PVS-shaped data below is synthetic, not a vendor export."""

from copy import deepcopy
from hashlib import sha256
import json

import pytest

from atlas.external_reports import MAX_REPORT_BYTES, ReportError, parse_report


def _location(uri='|?|/src/Foo.cs', **artifact):
    """Make a synthetic PVS-style position, including a snippet that must not survive."""
    if uri is not None:
        artifact['uri'] = uri
    return {'physicalLocation': {'artifactLocation': artifact,
                                 'region': {'startLine': 3, 'startColumn': 7, 'endLine': 4,
                                            'endColumn': 2, 'snippet': {'text': 'hidden-source'}}}}


def _run():
    """Make a minimal synthetic SARIF run with one disabled-by-user diagnostic."""
    return {'tool': {'driver': {'name': 'PVS-Studio', 'version': 'sample',
                                'rules': [{'id': 'V3080', 'helpUri': 'https://example.org/V3080'}]}},
            'results': [{'ruleIndex': 0, 'level': 'warning', 'message': {'text': 'possible null'},
                         'locations': [_location()], 'suppressions': [{'kind': 'inSource'}]}]}


def _parse(*runs, root=''):
    """Send ordered run objects through the same UTF-8 byte boundary as production."""
    data = json.dumps({'version': '2.1.0', 'runs': runs}, ensure_ascii=False).encode()
    return parse_report(data, source_root=root)


def test_multiple_runs_preserve_occurrences_tables_and_flow_order():
    """Keep non-primary positions and thread ordering separate from the main site."""
    first = _run()
    first.update({'columnKind': 'unicodeCodePoints',
                  'artifacts': [{'location': {'uri': 'src/Foo.cs'}, 'hashes': {'sha-256': 'ab' * 32}}],
                  'invocations': [{'executionSuccessful': True}],
                  'versionControlProvenance': [{'revisionId': 'a' * 40}],
                  'conversion': {'tool': {'driver': {'name': 'example-converter', 'version': '1.0'}}}})
    result = first['results'][0]
    result.update({'locations': [_location(None, index=0), _location('alt.cs')],
                   'relatedLocations': [_location('related.cs')],
                   'fingerprints': {'stable': 'abc'}, 'partialFingerprints': {'line/v1': 'def'},
                   'codeFlows': [{'threadFlows': [{'id': 'T', 'locations': [
                       {'location': _location('A.cs')}, {'location': _location('B.cs')},
                       {'location': _location('A.cs')}]}]}]})
    first['results'].append(deepcopy(result))
    second = _run()
    second['tool']['driver']['name'] = 'Microsoft (R) Visual C# Compiler'
    second['results'][0].pop('locations')
    report = _parse(first, second)
    assert report == _parse(first, second)
    assert report['format'] == 'sarif' and not report['nodes'] and not report['edges']
    a, b, c = report['findings']
    assert len({a['id'], b['id'], c['id']}) == 3
    assert (a['tool'], a['ruleId'], a['message'], a['severity']) == ('PVS-Studio', 'V3080', 'possible null', 'warning')
    assert (a['file'], a['line'], a['column'], a['endLine'], a['endColumn']) == ('src/Foo.cs', 3, 7, 4, 2)
    assert a['columnKind'] == 'unicodeCodePoints' and a['helpUri'] == 'https://example.org/V3080'
    assert a['sha256'] == 'ab' * 32 and a['revision'] == 'a' * 40
    assert [item['file'] for item in a['locations']] == ['src/Foo.cs', 'alt.cs']
    assert a['relatedLocations'][0]['file'] == 'related.cs'
    assert [step['file'] for step in a['codeFlows'][0]['threadFlows'][0]['locations']] == ['A.cs', 'B.cs', 'A.cs']
    assert a['suppressions'][0]['kind'] == 'inSource' and a['partialFingerprints']['line/v1'] == 'def'
    assert c['runIndex'] == 1 and c['file'] == '' and c['line'] == c['column'] == 0
    assert c['columnKind'] == 'utf16CodeUnits' and c['revision'] == ''
    assert 'hidden-source' not in json.dumps(report)
    one, two = report['metadata']['runs']
    assert one['successful'] is True and two['successful'] is None
    assert (one['converter'], one['converterVersion']) == ('example-converter', '1.0')


@pytest.mark.parametrize('uri,root,expected', [
    ('file:///|?|/src/Foo.cs', '', 'src/Foo.cs'), ('file:///%7C%3F%7C/src/Foo.cs', '', 'src/Foo.cs'),
    ('./src/Foo.cs', '', 'src/Foo.cs'), ('|?|/src/Foo.cs', '', 'src/Foo.cs'),
    (r'|?|\src\Foo.cs', '', 'src/Foo.cs'), ('%7C%3F%7C/src/Foo.cs', '', 'src/Foo.cs'),
    ('file:///repo/a%20b/%D0%A4.cs', '/repo', 'a b/Ф.cs'),
    ('file:///C:/Repo/src/F.cs', r'c:\repo', 'src/F.cs'), (r'c:\repo\src\F.cs', 'C:/Repo', 'src/F.cs'),
    ('/tmp/src/Foo.cs', '', ''), ('/repo2/src/Foo.cs', '/repo', ''),
    ('file://server/share/Foo.cs', '/share', ''), ('https://example.org/Foo.cs', '', ''),
    ('//server/share/file', '', ''), ('%2F%2Fserver/a', '', ''), (r'\\server\share\a', '', ''),
    ('..%2foutside.cs', '', ''), ('%252E%252E/else', '', ''), ('%00evil', '', ''),
    ('a/../b', '', ''), ('file:relative', '', ''), ('|?|/C:/Foo.cs', '', ''),
    ('|?|//etc/passwd', '', ''), ('C:foo', '', ''), ('a%0D%0Ab', '', ''),
])
def test_source_paths(uri, root, expected):
    """Explicit root mapping never falls back to an ambiguous suffix or network URI."""
    run = _run()
    run['results'][0]['locations'] = [_location(uri)]
    finding = _parse(run, root=root)['findings'][0]
    assert finding['file'] == expected
    if not expected:
        assert finding['pathIssue'] == 'unmapped'


def test_nested_uri_base_ids_and_cycles():
    """Resolve the entire base chain or keep an unbound site."""
    run = _run()
    run['originalUriBaseIds'] = {'HERE': {'uri': 'src/', 'uriBaseId': 'ROOT'}, 'ROOT': {'uri': 'file:///repo/'}}
    run['results'][0]['locations'] = [_location('X.cs', uriBaseId='HERE')]
    assert _parse(run, root='/repo')['findings'][0]['file'] == 'src/X.cs'
    run['originalUriBaseIds']['ROOT'] = {'uri': 'sub/', 'uriBaseId': 'HERE'}
    assert _parse(run, root='/repo')['findings'][0]['file'] == ''
    del run['originalUriBaseIds']['ROOT']
    assert _parse(run, root='/repo')['findings'][0]['file'] == ''


@pytest.mark.parametrize('change', [
    {'ruleId': 'other'}, {'ruleIndex': True}, {'ruleIndex': 1}, {'locations': [_location(None, index=1)]},
    {'locations': [None]}, {'level': 'unknown'}, {'message': 'invalid'}, {'fingerprints': {'x': []}},
    {'baselineState': 'absent'}, {'kind': 'pass'}, {'locations': [{'physicalLocation': {'region': {'startLine': 0}}}]},
])
def test_invalid_result_rejects_entire_report(change):
    """Never partially import a valid run followed by a malformed record."""
    second = _run()
    second['results'][0].update(change)
    with pytest.raises(ReportError):
        _parse(_run(), second)


def test_unsafe_link_and_file_identity():
    """Ignore script URLs, reject inconsistent file tables and indices."""
    run = _run()
    run['tool']['driver']['rules'][0]['helpUri'] = 'javascript:alert(1)'
    assert _parse(run)['findings'][0]['helpUri'] == ''
    run['artifacts'] = [{'location': {'uri': 'src/Foo.cs'}, 'hashes': {'sha-256': 'f' * 64}}]
    run['results'][0]['locations'] = [_location('wrong.cs', index=0)]
    with pytest.raises(ReportError):
        _parse(run)
    run['results'][0]['locations'] = [_location()]
    run['artifacts'].append({'location': {'uri': 'src/Foo.cs'}, 'hashes': {'sha-256': 'a' * 64}})
    with pytest.raises(ReportError):
        _parse(run)


@pytest.mark.parametrize('data', [
    b'{}', b'[]', b'{', b'\xff', b'{"runs": [],"runs":[]}', b'{"x":1e999}', b'{"x": NaN}',
    b'{"version":"2.0.0","runs":[{}]}', b'{"version":"2.1.0","runs":[]}',
    b'{"nodes":[],"runs":[],"edges":[]}', b'[' * 5000 + b']' * 5000,
    b'{"nodes":[{"id":"\\ud800"}],"edges":[]}',
])
def test_malformed_json_and_unknown_formats(data):
    """Expose only the documented exception type for invalid report bytes."""
    with pytest.raises(ReportError):
        parse_report(data)


def test_import_budgets():
    """Fail before parsing dense JSON or oversized uncompressed data."""
    for data in (b' ' * (MAX_REPORT_BYTES + 1), b'[]' * 850_001):
        with pytest.raises(ReportError):
            parse_report(data)


@pytest.mark.parametrize('key', ['edges', 'links'])
def test_graphify_provenance_and_parallel_edges(key):
    """Preserve Graphify candidates separately even when the same pair occurs twice."""
    export = {'nodes': [{'id': 'x', 'label': 'X', 'source_file': 'a.py', 'source_location': 'L42'},
                        {'id': 'y', 'source_location': None}],
              key: [{'source': 'x', 'target': 'y', 'relation': 'calls', 'confidence': confidence, '_origin': 'ast'}
                    for confidence in ('EXTRACTED', 'INFERRED')]}
    data = b'\xef\xbb\xbf' + json.dumps(export).encode()
    report = parse_report(data)
    assert report['format'] == 'graphify' and report['digest'] == sha256(data).hexdigest()
    assert not report['findings'] and report['nodes'][0]['line'] == 42
    assert report['nodes'][0]['file'] == 'a.py' and report['nodes'][1]['line'] == 0
    assert [edge['confidence'] for edge in report['edges']] == ['EXTRACTED', 'INFERRED']
    assert all(edge['provenance'] == 'graphify' and edge['origin'] == 'ast' for edge in report['edges'])


@pytest.mark.parametrize('bad', [
    {'nodes': [{'id': 'a'}, {'id': 'a'}]}, {'edges': [{'source': 'a', 'target': 'z', 'relation': 'calls'}]},
    {'hyperedges': [{}]}, {'links': []}, {'nodes': [{'id': ''}]},
])
def test_graphify_rejects_ambiguous_or_incomplete_edges(bad):
    """A malformed graph cannot silently drop evidence or merge nodes."""
    with pytest.raises(ReportError):
        parse_report(json.dumps({'nodes': [{'id': 'a'}], 'edges': [], **bad}).encode())
