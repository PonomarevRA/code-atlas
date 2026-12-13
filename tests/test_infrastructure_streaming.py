"""Lifetimes and collection order for infrastructure providers on mixed pages."""

from types import SimpleNamespace
from weakref import ref

import pytest

from atlas.infrastructure import index as module


def mixed_page(root):
    """Put callers before their configuration and C# declarations in file order."""
    sources = {
        'a.py': 'import kafka\nrequests.get("https://a.example/x")\nproducer.send(topic)\n',
        'b.cs': ('using Confluent.Kafka; using Settings; '
                 'class App { void Send(){ producer.ProduceAsync(Bus.Topic, message); } }'),
        'c.js': 'fetch("https://c.example/x");',
        'd.ts': 'fetch("https://d.example/x");',
        'z.cs': 'namespace Settings; class Bus { public const string Topic = "bound"; }',
        'appsettings.json': '{"Kafka":{"TopicName":"configured"}}',
    }
    for file, text in sources.items():
        (root / file).write_text(text)
    return list(sources)


def test_local_trees_expire_before_next_parse_and_late_bindings_survive(tmp_path, monkeypatch):
    """Check parser object lifetimes, a single pass, late settings and cross-file C#."""
    files = mixed_page(tmp_path)
    parse = module.parse
    seen = []
    local_trees = []

    def observe(source):
        """A previous local tree must be gone when the next parser starts."""
        assert all(previous() is None for previous in local_trees)
        syntax = parse(source)
        seen.append(source['file'])
        if syntax.language != 'csharp':
            local_trees.append(ref(syntax))
        return syntax

    monkeypatch.setattr(module, 'parse', observe)
    index = module.InfrastructureIndex(tmp_path, {}, 'snapshot', files)
    assert seen == files[:-1] and index.coverage['complete']
    assert index.coverage['facts'] == 5
    assert list(index.facts) == ['a.py', 'b.cs', 'c.js', 'd.ts']
    kafka, http = index.facts['a.py']
    assert kafka['status'] == 'unknown'
    assert [item['name'] for item in kafka['configurationCandidates']] == ['configured']
    assert http['name'] == 'a.example'
    assert index.facts['b.cs'][0]['name'] == 'bound'
    assert index.facts['b.cs'][0]['evidence'][0]['file'] == 'z.cs'
    assert not index.syntaxes
    assert all('text' not in source for source in index.sources.values())


@pytest.mark.parametrize('limit', [1, 2, 3, 4, 5])
def test_local_fact_budget_respects_mixed_publication_order(tmp_path, monkeypatch, limit):
    """Local facts queued early must never displace C# or mask a truncated page."""
    files = mixed_page(tmp_path)
    monkeypatch.setattr(module, 'MAX_FACTS', limit)
    index = module.InfrastructureIndex(tmp_path, {}, 'snapshot', files)
    values = [fact['name'] for facts in index.facts.values() for fact in facts]
    assert values == [None, 'a.example', 'bound', 'c.example', 'd.example'][:limit]
    assert index.coverage['facts'] == limit
    assert index.coverage['limited'] is (limit < 5)
    assert index.coverage['processedFiles'] == len(files)


def test_streaming_respects_page_deadline_and_cursor(tmp_path, monkeypatch):
    """Preserve the read deadline and advertise the next unprocessed file."""
    files = mixed_page(tmp_path)
    ticks = iter([0, 0, 26, 26])
    monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda: next(ticks)))
    index = module.InfrastructureIndex(tmp_path, {}, 'snapshot', files)
    assert index.coverage['limited'] and not index.coverage['complete']
    assert index.coverage['nextFileOffset'] == 1
    assert index.coverage['processedFiles'] == 1
    assert index.coverage['facts'] == 2
