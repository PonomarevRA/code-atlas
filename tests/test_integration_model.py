"""Sparse baseline correctness, provenance leakage and safe model artifact tests."""
import json
from concurrent.futures import ThreadPoolExecutor
import pytest
from atlas.integration_shadow.features import DIMENSIONS, FEATURE_VERSION, LABELS, features
from atlas.integration_shadow.model import MODEL_VERSION, Model, load_model
from tools.integration_pilot.train import fit, audit_splits
from tools.integration_pilot.evaluate import evaluate


def corpus(tmp_path):
    """Use isolated synthetic API contexts for algorithm tests, never a quality benchmark."""
    records = []
    for index in range(8):
        records.append({'sample_id': str(index), 'family': 'fit', 'split': 'train', 'language': 'python',
                        'text': ('redis cache get set ' if index % 2 else 'calculate total add number ') + str(index),
                        'labels': ['cache'] if index % 2 else [], 'label_source': 'synthetic-test'})
    records.append({'sample_id': 'heldout', 'family': 'holdout', 'split': 'test', 'language': 'python',
                    'text': 'redis cache get set value', 'labels': ['cache'], 'label_source': 'synthetic-test'})
    path = tmp_path / 'corpus.jsonl'
    path.write_text(''.join(json.dumps(row) + '\n' for row in records))
    return path


def test_training_learns_signal_and_does_not_claim_calibration(tmp_path):
    data = corpus(tmp_path)
    document = fit(data, epochs=20)
    model = Model(document)
    cache = {item['label']: item for item in model.predict('redis cache get set value', 'python')}
    plain = {item['label']: item for item in model.predict('calculate total add number', 'python')}
    assert cache['cache']['score'] > plain['cache']['score'] + 0.3
    assert all(item['calibratedProbability'] is None for item in cache.values())
    assert features('x', 'python') == features('x', 'python')
    assert len(features('a ' * 100000)) <= DIMENSIONS


def test_family_or_cleaned_content_overlap_rejected(tmp_path):
    data = corpus(tmp_path)
    rows = [json.loads(line) for line in data.read_text().splitlines()]
    rows[-1]['family'] = 'fit'
    data.write_text(''.join(json.dumps(row) + '\n' for row in rows))
    with pytest.raises(ValueError, match='family crosses'):
        audit_splits(data)
    rows[-1]['family'] = 'holdout'
    rows[-1]['text'] = rows[0]['text']
    data.write_text(''.join(json.dumps(row) + '\n' for row in rows))
    with pytest.raises(ValueError, match='content crosses'):
        fit(data)


def test_resident_model_shared_and_weak_evaluation_explicit(tmp_path):
    data = corpus(tmp_path)
    path = tmp_path / 'model.json'
    path.write_text(json.dumps(fit(data)))
    with ThreadPoolExecutor(max_workers=8) as pool:
        models = list(pool.map(lambda _: load_model(path), range(8)))
    assert len({id(model) for model in models}) == 1
    report = evaluate(data, path)
    assert report['samples'] == 1
    assert report['evaluationKind'] == 'weak-label-agreement'
    assert report['calibrationStatus'] == 'not-validated'


def test_nan_and_unknown_feature_rejected(tmp_path):
    document = fit(corpus(tmp_path), epochs=1)
    document['biases']['cache'] = float('nan')
    with pytest.raises(ValueError, match='bias'):
        Model(document)
    document['biases']['cache'] = 0
    document['coefficients']['cache'][str(DIMENSIONS)] = 1
    with pytest.raises(ValueError, match='index'):
        Model(document)


def test_unknown_gold_roles_are_excluded_from_confusion_counts(tmp_path):
    """An SDK prefix with unknown application role must not create a false positive/negative."""
    data = corpus(tmp_path)
    document = fit(data)
    path = tmp_path / 'model.json'
    path.write_text(json.dumps(document))
    records = [json.loads(line) for line in data.read_text().splitlines()]
    records[-1].update(labels=[], unknown_labels=['cache', 'database'], label_source='manual-gold-v1')
    data.write_text(''.join(json.dumps(row) + '\n' for row in records))
    report = evaluate(data, path, threshold=0)
    assert report['evaluationKind'] == 'manual-gold'
    for label in ('cache', 'database'):
        metrics = report['perLabel'][label]
        assert metrics['assessed'] == 0 and metrics['unknown'] == 1
        assert sum(metrics[key] for key in ('tp', 'fp', 'fn', 'tn')) == 0
        assert metrics['precision'] is None and metrics['recall'] is None
    assert report['perLabel']['http_entrypoint']['assessed'] == 1
    assert report['perLabel']['http_entrypoint']['fp'] == 1
    assert report['examples'][0]['unknownLabels'] == ['cache', 'database']


@pytest.mark.parametrize('unknown', [['unrecognised_role'], ['cache'], 'cache'])
def test_unknown_annotation_must_be_valid_and_disjoint(tmp_path, unknown):
    """Reject contradictory annotations rather than silently choose their interpretation."""
    data = corpus(tmp_path)
    path = tmp_path / 'model.json'
    path.write_text(json.dumps(fit(data)))
    records = [json.loads(line) for line in data.read_text().splitlines()]
    records[-1]['unknown_labels'] = unknown
    data.write_text(''.join(json.dumps(row) + '\n' for row in records))
    with pytest.raises(ValueError):
        evaluate(data, path)


def test_training_skips_unknown_roles_instead_of_learning_false_negatives(tmp_path):
    """Unknown cache labels leave no coefficient or bias updates for that role."""
    data = corpus(tmp_path)
    records = [json.loads(line) for line in data.read_text().splitlines()]
    for row in records:
        if row['split'] == 'train':
            row['labels'] = []
            row['unknown_labels'] = ['cache']
            row['label_source'] = 'manual-gold-v1'
    data.write_text(''.join(json.dumps(row) + '\n' for row in records))
    document = fit(data, epochs=2, class_balance=True)
    assert document['biases']['cache'] == 0
    assert document['coefficients']['cache'] == {}
    assert document['training']['trainAssessedCounts']['cache'] == 0
    assert document['training']['trainLabelSources'] == {'manual-gold-v1': 8}
    assert document['training']['recipe'] == 'balanced-v2'


def test_training_needs_no_test_rows_and_standalone_eval_checks_fit_context(tmp_path):
    """Freeze train-only recipes without looking at test; later evaluation rejects family/content reuse."""
    data = corpus(tmp_path)
    records = [json.loads(line) for line in data.read_text().splitlines()]
    training = tmp_path / 'training.jsonl'
    training.write_text(''.join(json.dumps(row) + '\n' for row in records if row['split'] == 'train'))
    document = fit(training, epochs=2, class_balance=True)
    path = tmp_path / 'model.json'
    path.write_text(json.dumps(document))
    test = tmp_path / 'test.jsonl'
    test.write_text(json.dumps(records[-1]) + '\n')
    assert evaluate(test, path)['modelTrainingLeakageChecked'] is True
    leaked = {**records[-1], 'family': 'fit'}
    test.write_text(json.dumps(leaked) + '\n')
    with pytest.raises(ValueError, match='overlap fitted'):
        evaluate(test, path)
    leaked = {**records[-1], 'text': records[0]['text']}
    test.write_text(json.dumps(leaked) + '\n')
    with pytest.raises(ValueError, match='overlap fitted'):
        evaluate(test, path)
