"""The bounded batch must reconstruct exactly the same slices as pinned single reads."""

from hashlib import sha256
from threading import Event

import pytest
from pydantic import ValidationError

from atlas import source_viewer
from atlas.checkout_batch import BatchRequest, read_batch
from atlas.checkout_sections import describe_sections
from atlas.checkout_source import SourceRequest, read_source
from atlas.mcp_response_budget import json_bytes
from atlas.store import StoreError


def corpus(root):
    """Include non-ASCII nested ranges, a namesake in another file and a large sibling."""
    body = ('def outer():\r\n    a = "😺"\r\n    def inner():\r\n        return a\r\n    return inner\r\n'
            'def other():\r\n    return "' + '汉' * 3000 + '"\r\n')
    nodes, hashes = [], {}
    for filename in ('a.py', 'b.py'):
        data = body.encode('utf-8-sig')
        (root / filename).write_bytes(data)
        hashes[filename] = sha256(data).hexdigest()
        for name, line in [('outer', 1), ('inner', 3), ('other', 6)]:
            nodes.append(dict(id=filename[0] + name, file=filename, label=name + '()', line=line, kind='method'))
    return dict(nodes=nodes, metadata=dict(sourceFileHashes=hashes), edges=[])


def batch(root, graph, items, *, cancelled=None, **limits):
    """Measure the actual envelope including coverage, errors and the cost fields themselves."""
    request = BatchRequest(snapshotId='v', items=items, **limits)
    result = read_batch(root, graph, 'session', request, cancelled or Event())
    assert json_bytes(result) == result['cost']['bytes'] <= request.capacity
    assert [row['nodeId'] for row in result['items']] == [item['nodeId'] for item in items]
    return result


def test_merge_duplicate_and_nested_only_inside_one_file(tmp_path, monkeypatch):
    """The nested source begins after an emoji and CRLF. Offsets are Unicode, not bytes."""
    graph = corpus(tmp_path)
    calls = []
    original = source_viewer._read_regular_file

    def observe(root, relative, *args, **kwargs):
        """Count physical reads, including any performed by the description builder."""
        calls.append(relative.name)
        return original(root, relative, *args, **kwargs)

    monkeypatch.setattr(source_viewer, '_read_regular_file', observe)
    items = [dict(nodeId='ainner'), dict(nodeId='binner'), dict(nodeId='aouter', sections=['incoming']),
             dict(nodeId='aouter', sections=['incoming'])]
    result = batch(tmp_path, graph, items)
    assert result['complete'] and len(result['fragments']) == 2
    assert sorted(calls) == ['a.py', 'b.py']
    for row in result['items']:
        request = SourceRequest(nodeId=row['nodeId'], snapshotId='v')
        single = read_source(tmp_path, graph, 'session', request)
        start = row['charOffset']
        text = result['fragments'][row['fragment']]['text']
        assert text[start:start + row['charLength']] == single['text']
        for key in ('line', 'endLine', 'owners', 'sourceByteHash', 'file', 'conditions'):
            assert row[key] == single[key]
    description = describe_sections(tmp_path, graph, 'aouter', 'v', ['incoming'])
    for key in ('selection', 'calls', 'warning', 'truncation', 'unresolved'):
        assert result['items'][2]['description'][key] == description[key]
    assert len(calls) > 2  # No cache remains after the request.


def test_shortage_required_before_optional_and_priority(tmp_path):
    """Do not let optional input consume an unfulfilled required budget."""
    graph = corpus(tmp_path)
    items = [dict(nodeId='aouter', required=False, priority=100), dict(nodeId='aother')]
    result = batch(tmp_path, graph, items, maxTokens=1024)
    assert result['budget']['requiredMissing'] == [1] and not result['fragments']
    assert all(row['status'] == 'deferred' for row in result['items'])
    retry = dict(nodeId='aother', expectedSourceHash=result['items'][1]['sourceByteHash'])
    assert batch(tmp_path, graph, [retry])['complete']
    (tmp_path / 'a.py').write_text('def other(): pass')
    assert batch(tmp_path, graph, [retry])['items'][0]['reason'] == 'source_conflict'

    graph = corpus(tmp_path)
    items = [dict(nodeId='aother', required=False, priority=3),
             dict(nodeId='bother', required=False, priority=4)]
    for expected in (1, 0):
        result = batch(tmp_path, graph, items, maxBytes=12000)
        assert result['items'][expected]['complete']
        assert result['items'][1 - expected]['status'] == 'deferred'
        items[0]['priority'] = 4
    items[1].update(required=True, priority=0)
    result = batch(tmp_path, graph, items, maxBytes=12000)
    assert result['items'][1]['complete'] and result['budget']['requiredMissing'] == []


def test_invalid_inputs_local_failure_and_cancellation(tmp_path):
    """A stale item stays local, a stopped request emits no payload."""
    graph = corpus(tmp_path)
    for items in [[], [dict(nodeId='ainner')] * 9, [dict(nodeId='ainner', path='/untrusted')]]:
        with pytest.raises(ValidationError):
            batch(tmp_path, graph, items)
    items = [dict(nodeId='unknown'), dict(nodeId='binner'), dict(nodeId='ainner', expectedSourceHash='f' * 64)]
    result = batch(tmp_path, graph, items)
    assert result['status'] == 'partial'
    assert [row.get('reason') for row in result['items']] == ['unknown_node', None, 'source_conflict']
    assert len(result['fragments']) == 1
    cancelled = Event()
    cancelled.set()
    for kwargs, status in [({'maxBytes': 0}, 413), ({'maxTokens': 10}, 413), ({'cancelled': cancelled}, 499)]:
        with pytest.raises(StoreError) as error:
            batch(tmp_path, graph, items, **kwargs)
        assert error.value.status == status


def test_mutation_before_publication_and_midflight_stop(tmp_path, monkeypatch):
    """A concurrent write or cancellation cannot yield an apparently successful result."""
    from atlas import checkout_batch as api
    original = api._fragments
    for cancel in (True, False):
        graph = corpus(tmp_path)
        token = Event()

        def interfere(parts, rows):
            """Interrupt between rendering and the final identity checks."""
            if parts:
                if cancel:
                    token.set()
                else:
                    (tmp_path / 'a.py').write_text('def outer(): pass')
            return original(parts, rows)

        monkeypatch.setattr(api, '_fragments', interfere)
        with pytest.raises(StoreError) as error:
            batch(tmp_path, graph, [dict(nodeId='aouter')], cancelled=token)
        assert error.value.status == (499 if cancel else 409)


def test_fastmcp_measures_serialized_text_and_structured_payload(tmp_path):
    """The public size cap applies even after FastMCP adds indentation and JSON escapes."""
    import asyncio
    import json
    from mcp.server.fastmcp import FastMCP
    from atlas.checkout_maps_mcp import register_checkout_tools

    graph = corpus(tmp_path)
    server = FastMCP('checkout-test')

    async def request(method, path, body):
        """Keep the server's public argument validation and serialization unchanged."""
        assert path.endswith('/sources')
        return read_batch(tmp_path, graph, 'a' * 32, BatchRequest(**body), Event())

    register_checkout_tools(server, request)
    args = dict(sessionId='a' * 32, snapshotId='v', items=[{'nodeId': 'aouter'}, {'nodeId': 'bother'}],
                maxTokens=1024)
    result = asyncio.run(server.call_tool('read_checkout_sources', args))
    text, structured = result if isinstance(result, tuple) else (result, json.loads(result[0].text))
    assert len(text[0].text.encode()) == structured['cost']['mcpTextBytes'] <= 3072
    assert json_bytes(structured) == structured['cost']['bytes'] <= 3072
    assert structured['budget']['requiredMissing'] == [1]


def test_duplicate_raw_id_and_pinned_fallback(tmp_path):
    """Retain the same last locator when falling back from a deferred item to a single read."""
    graph = corpus(tmp_path)
    graph['nodes'][3]['id'] = 'aouter'
    path = tmp_path / 'b.py'
    path.write_bytes(path.read_bytes().replace('😺'.encode(), '🍐'.encode()))
    graph['metadata']['sourceFileHashes']['b.py'] = sha256(path.read_bytes()).hexdigest()
    items = [dict(nodeId='aouter')]
    row = batch(tmp_path, graph, items, maxBytes=900)['items'][0]
    assert row['status'] == 'deferred'
    request = SourceRequest(nodeId='aouter', snapshotId='v', expectedSourceHash=row['sourceByteHash'])
    single = read_source(tmp_path, graph, 'session', request)
    full = batch(tmp_path, graph, items)
    assert single['file'] == full['items'][0]['file'] == 'b.py'
    assert single['text'] == full['fragments'][0]['text'] and '🍐' in single['text']


def test_deferred_section_status_preserves_known_limitations(tmp_path):
    """A shortage is orthogonal to unavailable evidence and unresolved calls."""
    graph = corpus(tmp_path)
    items = [dict(nodeId='aouter', sections=['types'])]
    full = batch(tmp_path, graph, items)['items'][0]
    deferred = batch(tmp_path, graph, items, maxTokens=1024)['items'][0]
    assert full['status'] == 'partial' and deferred['status'] == 'deferred'
    assert deferred['reason'] == full['reason'] == 'sections_unavailable'
    assert deferred['unavailableSections'] == full['description']['selection']['unavailable'] == ['types']
    assert deferred['notices']['warning'] == full['description']['warning']
