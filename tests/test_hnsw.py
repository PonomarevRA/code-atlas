"""Checks of local HNSW retrieval and the exact binary cosine used for ranking."""
from random import Random

import pytest

from atlas import hnsw
from atlas.hnsw import HnswIndex, similarity


def test_search_retains_indices_supports_duplicates_and_breaks_ties_by_offset():
    """Equal vectors preserve all original offsets, including labels after an empty row."""
    labels = ['', 'User.Profile', 'Other', 'user/profile', 'User.Profile']
    index = HnswIndex(labels)
    assert index.search('User.Profile', 3, 1) == [(1, 1.0), (3, 1.0), (4, 1.0)]
    assert index.exact('user profile', 2) == [(1, 1.0), (3, 1.0)]
    assert index.search(' --- ', 3, 16) == []
    assert index.exact('User.Profile', 0) == []
    assert index.search('other', -1, 64) == []
    assert index.search('陌生', 10, 64) == []
    assert HnswIndex([]).search('User', 5, 64) == []


@pytest.mark.parametrize('query', ['CashFlowService', 'cash flow', 'ashFlowSer', 'CashFlwoService'])
def test_fuzzy_identifiers_and_paths(query):
    """Match token boundaries, continuous substrings and a transposed pair."""
    labels = ['Metrics src/CountMetrics', 'Finance src/Payments/CashFlowService', 'Services src/Setup']
    index = HnswIndex(labels)
    result = index.search(query, 5, 16)
    assert result[0][0] == 1
    assert result == index.exact(query, 5)
    assert all(0 < score <= 1 and score == similarity(query, labels[i]) for i, score in result)


def test_scoring_matches_exact_including_unseen_terms():
    """Novel query grams reduce cosine without expanding the immutable index vocabulary."""
    labels = ['IO /src/io', 'alpha/HTTPServer', 'HTTP.Server', 'Клиенты/Данные']
    index = HnswIndex(labels)
    for query in ('IO', 'HTTP Server', 'http server missing', 'ДАННЫЕ', ''):
        scored = [(i, similarity(query, label)) for i, label in enumerate(labels)]
        expected = sorted(((i, s) for i, s in scored if s), key=lambda row: (-row[1], row[0]))
        assert index.exact(query, 10) == expected
        assert index.search(query, 10, 64) == expected
    assert similarity('HTTP Server', 'HTTP.Server') == 1
    assert similarity('HTTP Server missing', 'HTTP.Server') < 1


def test_layers_and_recall_for_mixed_queries():
    """Check graph structure and reproducible recall on nontrivial, generated project paths."""
    rng = Random(231)
    names = [''.join(rng.choices('abcdefghijklmnopqrstuvwxyz', k=10)) for _ in range(1200)]
    labels = [f'Group{i % 22}/src/{name}Parser/Project{i % 5}' for i, name in enumerate(names)]
    index = HnswIndex(labels)
    rebuilt = HnswIndex(labels)
    assert len(index._layers) > 1 and index._layers == rebuilt._layers
    for level, layer in enumerate(index._layers):
        for vertex, links in layer.items():
            assert len(links) <= (hnsw._M if level else 2 * hnsw._M)
            assert vertex not in links and all(other in layer for other in links)
    hits = total = 0
    for position in range(0, len(labels), 60):
        name = names[position]
        typo = name[:3] + name[4] + name[3] + name[5:]
        for query in (labels[position], name[1:8], typo):
            reference = set(index.exact(query, 10))
            actual = index.search(query, 10, 64)
            assert actual == rebuilt.search(query, 10, 64)
            assert actual == sorted(actual, key=lambda match: (-match[1], match[0]))
            hits += len(reference.intersection(actual))
            total += len(reference)
    assert hits / total >= 0.90


def test_graph_retrieval_works_without_posting_seeds(monkeypatch):
    """An approximate graph traversal must still work when auxiliary query seeds are disabled."""
    monkeypatch.setattr(hnsw, '_SEED_FEATURES', 0)
    labels = [f'BillingInvoiceService{i}' for i in range(100)] + ['ImageProcessing']
    index = HnswIndex(labels)
    assert index.search('BillingInvoiceService7', 1, 32) == [(7, 1.0)]
    assert index.search('BillingInvoice', 5, 32)


def test_index_budgets_trigger_exact_fallback(monkeypatch):
    """The host can catch a stable ValueError before paths grow unbounded bitsets."""
    with pytest.raises(ValueError, match='label length'):
        HnswIndex(['x' * (hnsw._MAX_LABEL_CHARS + 1)])
    monkeypatch.setattr(hnsw, '_MAX_FEATURES', 4)
    with pytest.raises(ValueError, match='vocabulary'):
        HnswIndex(['abcdefgh'])
    monkeypatch.setattr(hnsw, '_MAX_VECTOR_BYTES', 1)
    with pytest.raises(ValueError, match='vector memory'):
        HnswIndex(['IO'])
