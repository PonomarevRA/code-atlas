"""The experimental artifact is pinned and remains inert until deliberately selected."""

import hashlib
import json
from pathlib import Path

from atlas.integration_shadow.model import load_model
from atlas.integration_shadow.runtime import capture_integration_shadow


def test_checked_in_bundle_is_pinned_and_disabled_by_default(monkeypatch, tmp_path):
    """Verify shipped bytes and unsupported roles without enabling normal Atlas builds."""
    bundle = Path(__file__).resolve().parents[1] / 'models/integrations/pilot-v1'
    manifest = json.loads((bundle / 'manifest.json').read_text())
    artifact = bundle / manifest['artifact']
    content = artifact.read_bytes()
    assert len(content) == manifest['bytes']
    assert hashlib.sha256(content).hexdigest() == manifest['sha256']
    assert manifest['enabledByDefault'] is False
    model = load_model(artifact)
    scores = model.predict('import redis; client.get(key)', 'python')
    cache = next(item for item in scores if item['label'] == 'cache')
    assert cache['status'] == 'unsupported'
    assert all(item['calibratedProbability'] is None for item in scores)

    monkeypatch.delenv('CODE_ATLAS_INTEGRATION_MODEL', raising=False)
    graph = {'nodes': [], 'edges': []}
    captured = capture_integration_shadow(graph, tmp_path)
    assert captured['metadata']['integrationShadow']['status'] == 'disabled'
    assert captured['metadata']['integrationShadow']['candidates'] == []
    assert 'metadata' not in graph
