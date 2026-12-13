"""Preserve preview semantics when many links share a tiny JSON projection."""
import json

import pytest

from atlas import progressive_map


def test_repeated_pairs_preserve_order_and_distinct_provider_payloads(monkeypatch):
    """Reuse common text pairs without conflating null, missing or structured evidence."""
    link = {'source': 'A', 'target': 'B', 'relation': 'calls', 'extra': 7}
    common = {**link, 'confidence': 'EXTRACTED'}
    edges = [common, {**common, 'target': 'unknown'}, common, link,
             {**link, 'confidence': None}, {**link, 'confidence': {'weight': 0.9}}]
    encoded = []
    encode = progressive_map._encode

    def track(value):
        """Count actual serializations separately from SQLite rows."""
        encoded.append(value)
        return encode(value)

    monkeypatch.setattr(progressive_map, '_encode', track)
    rows = list(progressive_map._edge_rows(edges, {'A': 0, 'B': 1}))
    assert [row[:3] for row in rows] == [(i, 0, 1) for i in (0, 2, 3, 4, 5)]
    assert len(encoded) == 4
    for i, _, _, data in rows:
        expected = {key: edges[i][key] for key in ('relation', 'confidence') if key in edges[i]}
        assert json.loads(data) == expected


def test_nonfinite_confidence_still_rejected():
    """The fast path must not bypass strict JSON validation."""
    edge = {'source': 'A', 'target': 'A', 'relation': 'calls', 'confidence': float('nan')}
    with pytest.raises(ValueError):
        list(progressive_map._edge_rows([edge], {'A': 0}))
