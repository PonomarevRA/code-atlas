"""Python immutable context lifetime and exact byte-coordinate contracts."""
import ast
import gc
from concurrent.futures import ThreadPoolExecutor
from weakref import ref

from atlas.flow_languages.python import analyze
from atlas.flow_languages.parsed_source import ParseBudget
from atlas.flow_languages.python_support.source import Source

TEXT = '# café 😀\r\n@decorate\r\ndef run(a: str = "é"):\r\n    return work(a)\r\n'
NODE = {'id': 'run', 'label': 'run()', 'line': 2}


def test_reader_offsets_match_bytes_splitlines_for_every_ascii_control():
    """Changing allocation strategy cannot alter valid byte spans or line conventions."""
    for control in range(128):
        for ending in ('', '\r', '\n', '\r\n', '\n\r'):
            text = 'é' + chr(control) + '😀' + ending
            offsets = [0]
            for line in text.encode('utf-8').splitlines(keepends=True):
                offsets.append(offsets[-1] + len(line))
            assert Source(text).offsets == offsets
    assert Source('').offsets == [0]


def test_retained_and_direct_models_match_and_mutable_results_stay_independent():
    budget = ParseBudget()
    source = {'text': TEXT, '_flow_parse_cache': {'_budget': budget}}
    expected = analyze({'text': TEXT}, NODE, max_events=20)
    first = analyze(source, NODE, max_events=20)
    assert first == expected
    tree = source['_flow_parse_cache']['trees']['python']
    reader = tree._atlas_python_reader
    assert reader.data is source['_flow_parse_cache']['bytes']
    first['events'].clear(); first['parameters'].clear()
    assert analyze(source, NODE, max_events=20) == expected
    assert tree._atlas_python_reader is reader
    assert not hasattr(reader, 'lines')


def test_concurrent_descriptions_and_text_changes_remain_source_exact():
    budget = ParseBudget()
    source = {'text': TEXT, '_flow_parse_cache': {'_budget': budget}}
    expected = analyze({'text': TEXT}, NODE, max_events=20)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: analyze(source, NODE, max_events=20), range(32)))
    assert all(result == expected for result in results)
    old_reader = ref(source['_flow_parse_cache']['trees']['python']._atlas_python_reader)
    source['text'] = TEXT.replace('work(a)', 'next_work(a)')
    fresh = analyze(source, NODE, max_events=20)
    assert any(event.get('callee') == 'next_work' for event in fresh['events'])
    assert old_reader() is None


def test_context_released_on_budget_eviction_and_full_host_drop():
    budget = ParseBudget(max_bytes=len(TEXT.encode('utf-8')) + 20)
    source = {'text': TEXT, '_flow_parse_cache': {'_budget': budget}}
    analyze(source, NODE, max_events=20)
    tree = source['_flow_parse_cache']['trees']['python']
    weak_tree, weak_reader = ref(tree), ref(tree._atlas_python_reader)
    del tree
    other = {'text': TEXT.replace('run', 'two'), '_flow_parse_cache': {'_budget': budget}}
    analyze(other, {'label': 'two()', 'line': 2}, max_events=20)
    assert source['_flow_parse_cache']['trees'] == {}
    gc.collect()
    assert weak_tree() is None and weak_reader() is None
    reader = ref(other['_flow_parse_cache']['trees']['python']._atlas_python_reader)
    del source, other, budget
    gc.collect()
    assert reader() is None


def test_rejected_ast_does_not_gain_retained_context():
    source = {'text': 'pass\n' * 20_001, '_flow_parse_cache': {}}
    result = analyze(source, {'label': 'run()'}, max_events=20)
    assert result['sourceStatus'] == 'unavailable'
    assert source['_flow_parse_cache']['trees'] == {}


def test_unresolved_and_ambiguous_lookups_never_construct_coordinate_reader(monkeypatch):
    """Huge comments cannot force an offsets allocation before exact declaration selection."""
    import atlas.flow_languages.python as adapter
    def unexpected_reader(*args, **kwargs):
        raise AssertionError('unselected source reader')
    monkeypatch.setattr(adapter, 'Source', unexpected_reader)
    prefix = '# comment\n' * 100_000
    for source, node in [({'text': ''}, {'label': 'missing()'}),
                         ({'text': prefix}, {'label': 'missing()'}),
                         ({'text': prefix + 'def one(): pass\n'}, {'label': 'missing()'}),
                         ({'text': prefix + 'def run(): pass\ndef run(): pass\n'}, {'label': 'run()'})]:
        source['_flow_parse_cache'] = {}
        result = adapter.analyze(source, node, max_events=20)
        assert result['sourceStatus'] == 'unresolved'
        assert not any(hasattr(tree, '_atlas_python_reader') for tree in source['_flow_parse_cache'].get('trees', {}).values())
