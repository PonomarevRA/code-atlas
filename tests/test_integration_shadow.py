"""Shadow inference preserves facts and explicitly bounds source and candidate access."""
import hashlib
import json
from pathlib import Path
from atlas.integration_shadow import capture_integration_shadow
from atlas.integration_shadow.features import DIMENSIONS, FEATURE_VERSION, LABELS
from atlas.integration_shadow.model import MODEL_VERSION


def model(tmp_path):
    """Create a deliberately constant test model; its scores are not quality evidence."""
    path = tmp_path / 'model.json'
    path.write_text(json.dumps({'schema': MODEL_VERSION, 'featureVersion': FEATURE_VERSION,
        'dimensions': DIMENSIONS, 'labels': list(LABELS),
        'biases': {label: 2 for label in LABELS}, 'coefficients': {label: {} for label in LABELS}}))
    return path


def graph(filename='a.py'):
    """Canonical facts must remain identical regardless of inference state."""
    return {'nodes': [{'id': 'a', 'file': filename}], 'edges': [], 'metadata': {'saved': True}}


def test_opt_in_and_failed_model_do_not_break_graph(tmp_path, monkeypatch):
    monkeypatch.delenv('CODE_ATLAS_INTEGRATION_MODEL', raising=False)
    original = graph()
    result = capture_integration_shadow(original, tmp_path)
    assert result['metadata']['integrationShadow']['status'] == 'disabled'
    assert 'integrationShadow' not in original['metadata']
    result = capture_integration_shadow(original, tmp_path, model_path=tmp_path/'missing')
    assert result['metadata']['integrationShadow']['status'] == 'unavailable'
    assert result['nodes'] is original['nodes'] and result['edges'] is original['edges']


def test_candidates_capture_real_hash_without_claiming_operations(tmp_path):
    content = b'import redis\ncache = redis.Redis()\n'
    (tmp_path/'a.py').write_bytes(content)
    original = graph()
    result = capture_integration_shadow(original, tmp_path, model_path=model(tmp_path))
    candidate = result['metadata']['integrationShadow']['candidates'][0]
    assert candidate['sourceHash'] == hashlib.sha256(content).hexdigest()
    assert candidate['sourceKind'] == 'working-tree'
    assert candidate['span']['startLine'] == 1
    assert candidate['relatedNodeIds'] == ['a']
    assert candidate['runtimeSelectionKnown'] is False
    assert all(item['calibratedProbability'] is None for item in candidate['predictions'])
    assert result['nodes'] == original['nodes']


def test_symlinks_escapes_and_source_budget_are_explicit(tmp_path):
    path = model(tmp_path)
    (tmp_path/'a.py').write_text('x' * 100)
    limited = capture_integration_shadow(graph(), tmp_path, model_path=path, max_bytes=8)
    assert limited['metadata']['integrationShadow']['coverage']['unavailableFiles'] == 1
    assert limited['metadata']['integrationShadow']['status'] == 'partial'
    (tmp_path/'link.py').symlink_to(tmp_path/'a.py')
    for filename in ('../outside.py', 'link.py'):
        result = capture_integration_shadow(graph(filename), tmp_path, model_path=path)
        assert not result['metadata']['integrationShadow']['candidates']
        assert result['metadata']['integrationShadow']['status'] == 'partial'


def test_candidate_cap_and_invalid_budget(tmp_path):
    path = model(tmp_path)
    for filename in ('a.py', 'b.py'):
        (tmp_path/filename).write_text('import redis')
    original = graph()
    original['nodes'].append({'id': 'b', 'file': 'b.py'})
    result = capture_integration_shadow(original, tmp_path, model_path=path, max_candidates=1)
    assert len(result['metadata']['integrationShadow']['candidates']) == 1
    assert result['metadata']['integrationShadow']['coverage']['limited']
    invalid = capture_integration_shadow(original, tmp_path, model_path=path, max_bytes=-1)
    assert invalid['metadata']['integrationShadow']['status'] == 'unavailable'


def test_special_file_is_rejected_without_blocking(tmp_path):
    """FIFO sources must fail before a blocking read, preserving other candidates."""
    import os
    if not hasattr(os, 'mkfifo'):
        return
    os.mkfifo(tmp_path/'a.py')
    result = capture_integration_shadow(graph(), tmp_path, model_path=model(tmp_path))
    assert result['metadata']['integrationShadow']['status'] == 'partial'
    assert result['metadata']['integrationShadow']['coverage']['unavailableFiles'] == 1


def test_oversized_numeric_model_values_fail_closed(tmp_path):
    """Both JSON integer biases and coefficients must become unavailable, never OverflowError."""
    from atlas.integration_shadow.model import Model
    import pytest
    for field in ('bias', 'coefficient'):
        path = model(tmp_path)
        document = json.loads(path.read_text())
        if field == 'bias':
            document['biases']['cache'] = 10 ** 400
        else:
            document['coefficients']['cache']['1'] = -(10 ** 400)
        with pytest.raises(ValueError, match=field):
            Model(document)
        path.write_text(json.dumps(document))
        result = capture_integration_shadow(graph(), tmp_path, model_path=path)
        assert result['metadata']['integrationShadow']['status'] == 'unavailable'
        assert result['metadata']['integrationShadow']['reason'] == 'model-unavailable'


def test_feature_scope_is_explicit_in_shadow_metadata_and_candidates(tmp_path):
    """A file-prefix span must not imply that every token became a model feature."""
    (tmp_path/'a.py').write_text('import redis\n')
    result = capture_integration_shadow(graph(), tmp_path, model_path=model(tmp_path))
    shadow = result['metadata']['integrationShadow']
    assert shadow['featureScope'] == 'first768tokens-of-first16384characters'
    assert shadow['candidates'][0]['featureScope'] == shadow['featureScope']
