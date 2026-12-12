"""Evaluate fixed-model scores on held-out families, distinguishing weak agreement from gold quality."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import time
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from atlas.integration_shadow.features import LABELS
from atlas.integration_shadow.model import load_model
from tools.integration_pilot.train import audit_splits, rows


def evaluate(corpus, model_path, *, split='test', threshold=0.5):
    """Assess only explicitly known roles; unknown annotations never become negatives."""
    audit = audit_splits(corpus, require_training=False, require_test=(split == 'test'))
    model = load_model(model_path)
    seen_families = set(model.training.get('fitFamilyIds', []))
    seen_hashes = set(model.training.get('fitContentHashes', []))
    if split == 'test':
        seen_families.update(model.training.get('developmentFamilyIds', []))
        seen_hashes.update(model.training.get('developmentContentHashes', []))
    counts = {label: {'tp': 0, 'fp': 0, 'fn': 0, 'tn': 0, 'assessed': 0, 'unknown': 0} for label in LABELS}
    latency, examples, qualities = [], [], set()
    for row in rows(corpus):
        if row['split'] != split:
            continue
        if (row['family'] in seen_families
                or hashlib.sha256(row['text'].encode()).hexdigest() in seen_hashes):
            raise ValueError('Evaluation rows overlap fitted/development model context')
        unknown_labels = row.get('unknown_labels', [])
        if (not isinstance(unknown_labels, list)
                or any(not isinstance(label, str) or label not in LABELS for label in unknown_labels)):
            raise ValueError('Invalid unknown integration labels')
        unknown = set(unknown_labels)
        expected = set(row['labels'])
        if unknown & expected:
            raise ValueError('Integration labels cannot be both known-positive and unknown')
        start = time.perf_counter()
        scores = model.predict(row['text'], row.get('language', 'unknown'))
        latency.append((time.perf_counter() - start) * 1000)
        predicted = {entry['label'] for entry in scores if entry['score'] >= threshold}
        qualities.add(str(row.get('label_source', 'unknown')))
        examples.append({'sample_id': row.get('sample_id'), 'expected': sorted(expected),
                         'predicted': sorted(predicted), 'unknownLabels': sorted(unknown), 'family': row['family']})
        for label in LABELS:
            if label in unknown:
                counts[label]['unknown'] += 1
                continue
            counts[label]['assessed'] += 1
            key = ('tp' if label in expected else 'fp') if label in predicted else ('fn' if label in expected else 'tn')
            counts[label][key] += 1
    for record in counts.values():
        record['precision'] = record['tp'] / (record['tp'] + record['fp']) if record['tp'] + record['fp'] else None
        record['recall'] = record['tp'] / (record['tp'] + record['fn']) if record['tp'] + record['fn'] else None
    latency.sort()
    gold = bool(qualities) and all(value.startswith('manual-gold') for value in qualities)
    return {'split': split, 'samples': len(examples), 'threshold': threshold, 'modelVersion': model.version,
            'evaluationKind': 'manual-gold' if gold else 'weak-label-agreement', 'labelSources': sorted(qualities),
            'calibrationStatus': 'not-validated', 'perLabel': counts, 'splitAudit': audit,
            'modelTrainingLeakageChecked': 'fitFamilyIds' in model.training,
            'warmMilliseconds': {'p50': latency[len(latency)//2] if latency else None,
                                 'p95': latency[min(len(latency)-1, int(len(latency)*0.95))] if latency else None},
            'examples': examples, 'warning': 'Tiny pilot; weak agreement is not integration precision or production readiness.'}


def main():
    """Save exact heldout predictions for independent review and paired regression."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--corpus', required=True)
    parser.add_argument('--model', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--split', default='test', choices=['dev', 'calibration', 'test'])
    args = parser.parse_args()
    report = evaluate(args.corpus, args.model, split=args.split)
    Path(args.output).write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps({key: report[key] for key in ('samples', 'evaluationKind', 'warmMilliseconds')}))


if __name__ == '__main__':
    main()
