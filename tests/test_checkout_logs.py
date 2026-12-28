"""Snapshot-to-log contracts, with no AG Media dependencies or event-name allowlists."""

from hashlib import sha256
import json

import pytest

from atlas.checkout_logs import trace_log, on_symbol_miss
from atlas.checkout_guidance import guide_next_calls
from atlas import log_candidates
from atlas.store import StoreError


def example(tmp_path, text, path='demo.py', line=1):
    """Keep test paths, graph declaration coordinates and backing files independent."""
    file = tmp_path / path
    file.write_text(text, encoding='utf-8')
    digest = sha256(file.read_bytes()).hexdigest()
    nodes = [dict(file=path, kind='file', label=path, id='f', line=1),
             dict(file=path, kind='method', label='.publish()', id='m', line=line)]
    return {'metadata': {'sourceFileHashes': {path: digest}}, 'nodes': nodes}


def test_event_trace_links_method_handler_and_omits_payload(tmp_path):
    """A real handler is static context, not a claim about which exception actually ran."""
    source = '''def publish(x):
    try:
        return process(x)
    except (TimeoutError, ValueError) as error:
        log.event("reader-timeout", secret="DO_NOT_ECHO")
'''
    graph = example(tmp_path, source)
    query = '{"event":"reader_timeout","message":"user details","file":"../arbitrary"}'
    result = trace_log(tmp_path, graph, 's', query, 4)
    assert result['total'] == 1
    site = result['nodes'][0]
    assert site['matchKind'] == 'event' and site['matchLine'] == 5 and site['line'] == 1
    assert site['callee'] == 'log.event' and site['binding'] == 'declaration' and site['id'] == 'm'
    assert site['handler'] == {'line': 4, 'types': ['TimeoutError', 'ValueError']}
    assert not result['literalSearch']['runtimeVerified']
    assert 'DO_NOT_ECHO' not in json.dumps(result) and 'user details' not in json.dumps(result)
    assert trace_log(tmp_path, graph, 's', 'TimeoutError', 4)['nodes'][0]['matchKind'] == 'exception'


def test_no_guess_from_docstring_comment_or_prefix(tmp_path):
    """A token hit cannot turn an unrelated spelling or a comment into a log event."""
    graph = example(tmp_path, '''def publish():
    """reader_timeout"""
    # log.event("reader_timeout")
    log.event("reader_timeout_extra")
    return reader_timeout
''')
    assert not trace_log(tmp_path, graph, 's', 'reader_timeout', 8)['nodes']


def test_cold_and_warm_modified_source(tmp_path):
    """Never hand out stale links, even from a warm candidate cache."""
    graph = example(tmp_path, 'def publish():\n    raise ValueError("unknown mode")\n')
    item = trace_log(tmp_path, graph, 's', 'ValueError', 5)['nodes'][0]
    assert item['raiseLine'] == 2
    assert trace_log(tmp_path, graph, 's', 'unknown mode', 5)['nodes'][0]['matchLine'] == 2
    (tmp_path / 'demo.py').write_text('different = True\n')
    for rev in ('s', 'new'):
        reply = trace_log(tmp_path, graph, rev, 'ValueError', 5)
        assert reply['nodes'] == [] and reply['truncated']
        assert reply['literalSearch']['limitations']['changed'] == 1
        assert reply['literalSearch']['changedFiles'] == ['demo.py']
    (tmp_path / 'demo.py').write_text('def publish():\n    raise ValueError("unknown mode")\n')
    assert trace_log(tmp_path, graph, 'new', 'ValueError', 5)['total'] == 1


def test_single_hop_handler_evidence_ignores_other_scopes(tmp_path):
    """Only the directly invoked local method contributes a static lead."""
    graph = example(tmp_path, '''class Reader:
    def wait(self, future, t):
        if t <= 0:
            raise TimeoutError()
        return future.result(timeout=t)

    def publish(self, future):
        try:
            def unused():
                raise TimeoutError()
            return self.wait(future, 3)
        except OSError as error:
            log.event("batch_failure", reason=type(error).__name__)

    def unrelated(self):
        raise TimeoutError()
''', line=7)
    graph['nodes'].append(dict(id='target', kind='method', label='.wait()', line=2, file='demo.py'))
    query = '{"event":"batch_failure","reason":"TimeoutError"}'
    reply = trace_log(tmp_path, graph, 's', query, 1)
    site = reply['nodes'][0]
    assert reply['coverage']['local']['freshness'] == 'match'
    assert site['id'] == 'm' and site['matchLine'] == 13 and site['handler']['line'] == 12
    assert site['possibleCauses'] == [dict(owner='wait', ownerLine=2, nodeId='target', callLines=[11],
                                           raiseLines=[4], conditionLines=[3], timeoutCallLines=[5])]
    other = trace_log(tmp_path, graph, 's', query.replace('TimeoutError', 'ValueError'), 1)
    assert 'possibleCauses' not in other['nodes'][0]


def test_rank_stage_with_emitter_before_other_literals(tmp_path):
    """A callback argument before a stage name should not hide the real measurement."""
    graph = example(tmp_path, '''def publish():
    log.event("unrelated", details="collect-parts")
    with stage(emit, "collect-parts"):
        pass
''')
    reply = trace_log(tmp_path, graph, 's', 'collect_parts', 1)
    assert reply['total'] == 2 and reply['truncated']
    assert reply['nodes'][0]['matchLine'] == 3 and reply['nodes'][0]['matchKind'] == 'event'
    next_page = trace_log(tmp_path, graph, 's', 'collect_parts', 1, reply['nextOffset'])
    assert next_page['nodes'][0]['matchLine'] == 2 and next_page['nextOffset'] is None
    assert not next_page['truncated']


def test_log_next_call_carries_hash_and_not_query(tmp_path):
    """An emitted lead is a single source read bound to the requested snapshot."""
    graph = example(tmp_path, 'def publish():\n    log.event("reader-timeout")\n')
    result = trace_log(tmp_path, graph, 's', 'reader-timeout', 1)
    result.update(temporary=True, checkoutSessionId='t')
    payload = {'snapshotId': 's', 'query': 'private data'}
    guided = guide_next_calls(result, '/trace-log', 't', payload)
    assert guided['nextCalls'] == [dict(tool='read_checkout_source', reason='inspect-log-site',
                                       arguments=dict(sessionId='t', snapshotId='s', nodeId='m',
                                                      expectedSourceHash=result['nodes'][0]['sourceByteHash']))]
    assert 'nextCalls' not in guide_next_calls(result, '/trace-log', 'other', payload)
    result['nodes'][0]['binding'] = 'file'
    assert 'nextCalls' not in guide_next_calls(result, '/trace-log', 't', payload)


def test_hidden_symlink_is_not_a_source(tmp_path):
    """A symlink cannot substitute even identical bytes after the snapshot."""
    graph = example(tmp_path, 'def publish():\n    emit("reader-timeout")\n')
    file = tmp_path / 'demo.py'
    new = file.rename(tmp_path / 'other.py')
    file.symlink_to(new)
    reply = trace_log(tmp_path, graph, 's', 'reader_timeout', 1)
    assert not reply['nodes'] and reply['literalSearch']['limitations']['unavailable'] == 1


def test_budget_marks_a_negative_answer_partial(tmp_path, monkeypatch):
    """A missing posting due to a scan limit is not a complete absence."""
    monkeypatch.setattr('atlas.log_candidates.MAX_FILES', 0)
    graph = example(tmp_path, 'def publish():\n    emit("reader-timeout")\n')
    reply = trace_log(tmp_path, graph, 's', 'reader_timeout', 1)
    assert reply['truncated'] and not reply['nodes']
    assert reply['literalSearch']['limitations'] == {'scanBudget': 1}


def test_scan_charges_changed_files_before_digest_check(tmp_path, monkeypatch):
    """A stale tree cannot turn a bounded cold scan into an unbounded one."""
    monkeypatch.setattr(log_candidates, 'MAX_BYTES', 128)
    hashes = {f'source{i}.py': 'a' * 64 for i in range(12)}
    for path in hashes:
        (tmp_path / path).write_bytes(b'a' * 64)
    reads = []
    original = log_candidates._read_regular_file

    def counted(root, path, limit):
        """Measure actual returned bytes independent of the index counters."""
        data = original(root, path, limit)
        reads.append(len(data))
        return data

    monkeypatch.setattr(log_candidates, '_read_regular_file', counted)
    index = log_candidates._build(tmp_path, hashes)
    assert sum(reads) == index.total_bytes == 128
    assert index.gaps['scanBudget'] == 10
    monkeypatch.setattr(log_candidates, 'MAX_BYTES', 96)
    reads.clear()
    index = log_candidates._build(tmp_path, hashes)
    assert sum(reads) == index.total_bytes == 64 and index.gaps['scanBudget'] == 11


@pytest.mark.parametrize('field', ['exception', 'errorType', 'reason'])
def test_qualified_exception_uses_short_name(tmp_path, field):
    """The package prefix in a log need not occur in a raising file."""
    graph = example(tmp_path, 'def publish():\n    raise TimeoutError()\n')
    reply = trace_log(tmp_path, graph, 's', json.dumps({field: 'builtins.TimeoutError'}), 3)
    assert [node['raiseLine'] for node in reply['nodes']] == [2]


@pytest.mark.parametrize('file,text', [
    ('demo.js', 'function publish() { console.error(`other ${reader_timeout}`); }'),
    ('demo.ts', 'function publish() { console.error(`other ${reader_timeout}`); }'),
    ('demo.cs', 'class Sink { void publish() { Log.LogError($"other {reader_timeout}"); } }'),
])
def test_interpolation_expressions_are_not_literal_strings(tmp_path, file, text):
    """The variable or expression in a template is not emitted verbatim."""
    graph = example(tmp_path, text, file)
    assert trace_log(tmp_path, graph, 's', 'reader_timeout', 3)['total'] == 0
    assert trace_log(tmp_path, graph, 's', 'other', 3)['nodes'][0]['matchKind'] == 'event'


def test_metadata_does_not_outrank_the_actual_message(tmp_path):
    """Only direct message arguments should lead an event search."""
    graph = example(tmp_path, '''function publish() {
  console.error("other", {note: "reader_timeout"});
  console.error("reader_timeout");
}''', 'demo.js')
    reply = trace_log(tmp_path, graph, 's', 'reader_timeout', 4)
    assert [(n['matchKind'], n['matchLine']) for n in reply['nodes']] == [('event', 3), ('literal', 2)]


@pytest.mark.parametrize('path,text', [
    ('demo.ts', 'export function publish(x: number) { console.error("reader_timeout"); }'),
    ('demo.js', 'function publish() { console.error("reader_timeout"); }'),
    ('demo.cs', 'class Sink {\n public void publish() { Log.LogError("reader_timeout"); }\n}'),
])
def test_verified_cross_language_owner(tmp_path, path, text):
    """Look up a declaration in the graph, keeping the logged line separate."""
    graph = example(tmp_path, text, path, 2 if path.endswith('.cs') else 1)
    result = trace_log(tmp_path, graph, 's', 'reader_timeout', 2)
    assert result['total'] == 1, result
    row = result['nodes'][0]
    assert row['matchKind'] == 'event' and row['id'] == 'm'


def test_ambiguity_retains_only_file_anchor(tmp_path):
    """Duplicate declarations never select an arbitrary graph ID."""
    graph = example(tmp_path, 'def publish():\n    emit("changed")\n')
    graph['nodes'].append({**graph['nodes'][1], 'id': 'other'})
    site = trace_log(tmp_path, graph, 's', 'changed', 2)['nodes'][0]
    assert (site['id'], site['binding']) == ('f', 'file')


def test_missing_manifest_and_outside_source(tmp_path):
    """Explicit limitations replace unrestricted filesystem search."""
    graph = {'metadata': {}, 'nodes': []}
    assert trace_log(tmp_path, graph, 's', 'mode', 1)['literalSearch']['limitations']['missingManifest']
    graph['metadata']['sourceFileHashes'] = {'../outside.py': 'a' * 64}
    assert trace_log(tmp_path, graph, 's', 'mode', 1)['literalSearch']['limitations']['unavailable']


@pytest.mark.parametrize('query', ['{"file":"/secret/path"}', '{broken', '!!', 'z' * 257])
def test_invalid_json_or_unbounded_query(tmp_path, query):
    """Reject malformed event requests rather than searching raw user messages."""
    with pytest.raises(StoreError) as exc:
        trace_log(tmp_path, {}, 's', query, 3)
    assert exc.value.status == 422


def test_ordinary_symbol_hit_does_not_open_sources():
    """An existing match always takes precedence, with no second search."""
    page = {'total': 1, 'nodes': [{'id': 'real'}]}
    on_symbol_miss(None, page, 'sample_event', 10)
    assert page['nodes'] == [{'id': 'real'}]
