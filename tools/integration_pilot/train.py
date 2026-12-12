"""Fit a portable sparse integration baseline from streamed, family-separated JSONL."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from atlas.integration_shadow.features import DIMENSIONS, FEATURE_VERSION, LABELS, features
from atlas.integration_shadow.model import MODEL_VERSION, sigmoid


def rows(path):
    """Yield bounded JSONL records without loading the complete training corpus."""
    with Path(path).open(encoding='utf-8') as source:
        while True:
            line = source.readline(1024 * 1024 + 1)
            if not line:
                return
            if len(line) > 1024 * 1024:
                raise ValueError('Corpus row exceeds byte budget')
            record = json.loads(line)
            if not isinstance(record, dict) or not isinstance(record.get('text'), str):
                raise ValueError('Invalid corpus text')
            if not isinstance(record.get('labels'), list) or set(record['labels']) - set(LABELS):
                raise ValueError('Invalid corpus labels')
            if record.get('split') not in ('train', 'dev', 'calibration', 'test'):
                raise ValueError('Missing explicit corpus split')
            if not isinstance(record.get('family'), str) or not record['family']:
                raise ValueError('Missing repository family')
            unknown = record.get('unknown_labels', [])
            if (not isinstance(unknown, list)
                    or any(not isinstance(label, str) or label not in LABELS for label in unknown)
                    or set(unknown) & set(record['labels'])):
                raise ValueError('Invalid or contradictory unknown integration labels')
            yield record


def audit_splits(path, *, require_training=True, require_test=True):
    """Reject family and exact-content leakage before any fitting; report training support."""
    families, hashes, counts = {}, {}, {}
    positives = {label: 0 for label in LABELS}
    assessed = {label: 0 for label in LABELS}
    qualities = {}
    split_families = {}
    split_hashes = {}
    for row in rows(path):
        split, family = row['split'], row['family']
        if family in families and families[family] != split:
            raise ValueError('Repository family crosses splits')
        families[family] = split
        digest = hashlib.sha256(row['text'].encode()).hexdigest()
        if digest in hashes and hashes[digest] != split:
            raise ValueError('Exact cleaned content crosses splits')
        hashes[digest] = split
        split_families.setdefault(split, set()).add(family)
        split_hashes.setdefault(split, set()).add(digest)
        counts[split] = counts.get(split, 0) + 1
        if len(hashes) > 1000000 or len(families) > 10000:
            raise ValueError('Corpus audit budget exceeded')
        if split == 'train':
            quality = str(row.get('label_source', 'unknown'))
            qualities[quality] = qualities.get(quality, 0) + 1
            unknown = set(row.get('unknown_labels', []))
            for label in LABELS:
                if label not in unknown:
                    assessed[label] += 1
            for label in row['labels']:
                positives[label] += 1
    if require_training and counts.get('train', 0) < 2:
        raise ValueError('Need at least two training rows')
    if require_test and not counts.get('test'):
        raise ValueError('Need held-out test rows')
    return {'splitCounts': counts, 'familyCount': len(families), 'trainPositiveCounts': positives,
            'trainAssessedCounts': assessed, 'trainLabelSources': qualities,
            'fitFamilyIds': sorted(split_families.get('train', set())),
            'developmentFamilyIds': sorted(split_families.get('dev', set())),
            'fitContentHashes': sorted(split_hashes.get('train', set())),
            'developmentContentHashes': sorted(split_hashes.get('dev', set())),
            'exactContentLeakage': False, 'familyLeakage': False}


def fit(path, *, epochs=20, learning_rate=0.8, class_balance=False):
    """Stream deterministic binary logistic updates for each role; weak labels remain weak."""
    if type(class_balance) is not bool or not 1 <= epochs <= 200 or not 0 < learning_rate <= 2:
        raise ValueError('Invalid training budget')
    audit = audit_splits(path, require_test=False)
    positive_weights = {}
    for label in LABELS:
        positive = audit['trainPositiveCounts'][label]
        negative = audit['trainAssessedCounts'][label] - positive
        positive_weights[label] = min(10.0, max(1.0, negative / max(1, positive))) if class_balance else 1.0
    weights = {label: {} for label in LABELS}
    biases = {label: 0.0 for label in LABELS}
    for epoch in range(epochs):
        rate = learning_rate / (1 + epoch * 0.1)
        for row in rows(path):
            if row['split'] != 'train':
                continue
            vector = features(row['text'], row.get('language', 'unknown'))
            targets = set(row['labels'])
            unknown = set(row.get('unknown_labels', []))
            for label in LABELS:
                if label in unknown:
                    continue
                coefficients = weights[label]
                value = biases[label]
                for index, amount in vector.items():
                    value += coefficients.get(index, 0) * amount
                gradient = (float(label in targets) - sigmoid(value)) * rate
                if label in targets:
                    gradient *= positive_weights[label]
                biases[label] += gradient
                for index, amount in vector.items():
                    coefficients[index] = coefficients.get(index, 0) + gradient * amount
    return {'schema': MODEL_VERSION, 'featureVersion': FEATURE_VERSION, 'dimensions': DIMENSIONS,
            'labels': list(LABELS), 'biases': biases,
            'coefficients': {label: {str(index): value for index, value in values.items()}
                             for label, values in weights.items()},
            'training': {**audit, 'epochs': epochs, 'learningRate': learning_rate,
                         'recipe': 'balanced-v2' if class_balance else 'unweighted-v1',
                         'positiveWeights': positive_weights,
                         'labelQuality': 'source-provided; weak annotations are not gold',
                         'calibrationStatus': 'not-validated'}}


def main():
    """Write model JSON and fit audit, leaving calibration probabilities unavailable."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--corpus', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--epochs', type=int, default=20)
    parser.add_argument('--balanced', action='store_true', help='Train-only class reweighting; scores remain uncalibrated')
    args = parser.parse_args()
    model = fit(args.corpus, epochs=args.epochs, class_balance=args.balanced)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.name + '.tmp')
    try:
        temporary.write_text(json.dumps(model, sort_keys=True, separators=(',', ':')) + '\n')
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
    print(json.dumps(model['training'], indent=2))


if __name__ == '__main__':
    main()
