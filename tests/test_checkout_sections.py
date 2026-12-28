"""Opt-in evidence selection must not turn a missing section into negative evidence."""

from copy import deepcopy
from typing import get_args

import pytest

from atlas.checkout_node_pages import checkout_description_page, DescriptionCursorError
from atlas.checkout_sections import Section, select_sections


def test_omitted_warnings_and_diagnostics():
    """A missing edge list is different from a confirmed empty direction."""
    details = {'sourceStatus': 'failed', 'analysisIssue': {'message': 'parse failed'},
               'unresolved': ['unknown'], 'truncation': {'events': True},
               'calls': {'incoming': []}, 'health': {'components': [{'warning': 'partial'}]},
               'analysisContext': {'mods': ['a'], 'version': 4, 'fingerprint': 'xyz'},
               'documentation': {'truncated': True}}
    result = select_sections(details, ['incoming', 'outgoing', 'signature'])
    assert result['calls'] == {'incoming': []}
    assert result['selection']['unavailable'] == ['outgoing', 'signature']
    assert result['analysisContext'] == {'version': 4, 'fingerprint': 'xyz'}
    assert result['omittedNotices'] == {'health.components.0.warning': 'partial', 'documentation.truncated': True}
    for field in ('analysisIssue', 'truncation', 'unresolved', 'sourceStatus'):
        assert result[field] == details[field]


def test_projection_pages_cover_entire_values_and_reject_changed_identity():
    """Reconstruct every selected long value, with stable cursors across fresh read times."""
    details = {'sourceByteHash': '1' * 64, 'sourceReadAt': 'before',
               'documentation': {'remarks': '🙂' * 46000}, 'analysisContext': {'version': 2},
               'signature': 'run()', 'calls': {'incoming': [], 'outgoing': []}, 'warning': 'partial'}
    original = deepcopy(details)
    all_fields = select_sections(details, list(get_args(Section)))
    all_fields.pop('selection')
    assert all_fields == original

    def read(cursor, sections=('documentation',), node='n', snapshot='s'):
        """Simulate a repeated request through the same pager as the HTTP endpoint."""
        payload = select_sections(details, sections) if sections else details
        return checkout_description_page(payload, 'session', snapshot, node, cursor, 3)

    page = read(None)
    first = page['projection']['nextCursor']
    assert first
    with pytest.raises(DescriptionCursorError):
        read(first.split('.')[0] + '.8')
    text = ''
    details['sourceReadAt'] = 'after'
    while True:
        assert page['warning'] == 'partial' and page['selection']['sections'] == ['documentation']
        for item in page['details']:
            if item['path'] == ['documentation', 'remarks']:
                assert len(text) == item['textOffset']
                text += item['text']
        if not page['projection']['nextCursor']:
            break
        page = read(page['projection']['nextCursor'])
    assert text == original['documentation']['remarks']
    for params in ({'sections': []}, {'sections': ['documentation', 'signature']},
                   {'node': 'other'}, {'snapshot': 'other'}):
        with pytest.raises(DescriptionCursorError):
            read(first, **params)
    details['sourceByteHash'] = '2' * 64
    with pytest.raises(DescriptionCursorError):
        read(first)


def test_omitted_dispatch_and_unavailable_placeholders():
    """Do not hide unresolved DI candidates or count placeholder payloads as evidence."""
    evidence = dict(diUnresolvedCount=1, ambiguous=True, runtimeSelectionKnown=False)
    details = dict(sourceStatus='unavailable', signature='', complexity={'status': 'unavailable'},
                   calls={'incoming': [], 'outgoing': [{'confidence': 'candidate', 'evidence': evidence}]})
    result = select_sections(details, ['incoming', 'signature', 'complexity'])
    assert result['selection']['unavailable'] == ['signature', 'complexity']
    for key, value in evidence.items():
        assert result['omittedNotices']['calls.outgoing.0.evidence.' + key] == value


def test_changed_target_and_snapshot_warning(tmp_path, monkeypatch):
    """A surviving namesake must not be substituted on deletion or a concurrent edit."""
    from hashlib import sha256
    from atlas import checkout_sections as api
    from atlas.store import StoreError

    path = tmp_path / 'a.cs'
    path.write_text('class A { public int Run(int x) => x; }\nclass B { public int Run(int y) => 0; }')
    graph = {'nodes': [dict(id='n', kind='method', line=1, file=path.name, label='Run()')], 'edges': [],
             'metadata': {'sourceFileHashes': {path.name: sha256(path.read_bytes()).hexdigest()},
                          'analysisDiagnostics': {'analysisStatus': 'partial', 'errorCount': 1}}}

    def read():
        """Always select the original node and revision."""
        return api.describe_sections(tmp_path, graph, 'n', 's', ['signature', 'incoming'])

    result = read()
    assert result['selection']['analysis'] == {'analysisStatus': 'partial', 'errorCount': 1}
    original = api.build_node_description

    def edit_during_analysis(*args, **kwargs):
        """Invalidate the file after the analyzer obtains its facts."""
        result = original(*args, **kwargs)
        path.write_text('// A removed\nclass B { public int Run(int y) => 0; }')
        return result

    monkeypatch.setattr(api, 'build_node_description', edit_during_analysis)
    with pytest.raises(StoreError) as error:
        read()
    assert error.value.status == 409
    monkeypatch.setattr(api, 'build_node_description', original)
    with pytest.raises(StoreError) as error:
        read()
    assert error.value.status == 409


def test_missing_type_placeholder_is_not_available():
    """An empty parameter stub alone does not establish a type."""
    result = select_sections(dict(sourceStatus='unavailable', parameterFacts={'parameters': []}), ['types'])
    assert result['selection']['unavailable'] == ['types']


@pytest.mark.parametrize('line,hashed', [(1, False), (1, True), (2, True)])
def test_no_sibling_substitution_with_missing_or_current_hash(tmp_path, line, hashed):
    """A stale coordinate or conflicting captured owner always wins over a name match."""
    from hashlib import sha256
    from atlas.checkout_sections import describe_sections
    from atlas.store import StoreError

    path = tmp_path / 'a.cs'
    path.write_text('// removed\nclass B { public int Run(int y) => 0; }')
    node = dict(id='n', kind='method', label='Run()', line=line, file=path.name)
    if line == 2:
        node['callableFacts'] = dict(sourceKind='snapshot-captured-source', declaringType='A')
    metadata = {'sourceFileHashes': {path.name: sha256(path.read_bytes()).hexdigest()}} if hashed else {}
    with pytest.raises(StoreError) as error:
        describe_sections(tmp_path, dict(nodes=[node], edges=[], metadata=metadata), 'n', 's', ['signature'])
    assert error.value.status == 409
