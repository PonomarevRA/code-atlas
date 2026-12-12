"""Safe JSON sparse multilabel CPU classifier; scores are never calibrated probabilities."""
import hashlib
import json
import math
import stat
from pathlib import Path
from threading import RLock
from .features import DIMENSIONS, FEATURE_VERSION, LABELS, features

MODEL_VERSION = 'atlas-integration-linear-v1'
MAX_MODEL_BYTES = 16 * 1024 * 1024
_lock = RLock()
_resident = None


def sigmoid(value):
    """Compute a numerically stable bounded logistic score."""
    value = max(-40.0, min(40.0, value))
    return 1.0 / (1.0 + math.exp(-value))


def _bounded_number(value, name):
    """Reject huge integers before float conversion so malformed JSON cannot overflow inference."""
    if type(value) not in (int, float) or abs(value) > 100 or not math.isfinite(value):
        raise ValueError('Invalid integration ' + name)
    return float(value)


class Model:
    """Immutable-after-loading coefficients; concurrent predictions allocate only sparse features."""
    def __init__(self, document, digest='in-memory'):
        """Validate every coefficient and schema before exposing a model to the worker."""
        if document.get('schema') != MODEL_VERSION or document.get('featureVersion') != FEATURE_VERSION:
            raise ValueError('Unsupported integration model schema/features')
        if document.get('dimensions') != DIMENSIONS or document.get('labels') != list(LABELS):
            raise ValueError('Incompatible integration feature dimensions or labels')
        coefficients = document.get('coefficients')
        biases = document.get('biases')
        if not isinstance(coefficients, dict) or set(coefficients) != set(LABELS):
            raise ValueError('Invalid integration coefficients')
        if not isinstance(biases, dict) or set(biases) != set(LABELS):
            raise ValueError('Invalid integration biases')
        self.weights, self.biases = {}, {}
        for label in LABELS:
            rows = coefficients[label]
            if not isinstance(rows, dict) or len(rows) > DIMENSIONS:
                raise ValueError('Invalid integration weight count')
            weights = {}
            for index, value in rows.items():
                if not isinstance(index, str) or not index.isdecimal() or not 0 <= int(index) < DIMENSIONS:
                    raise ValueError('Invalid integration feature index')
                weights[int(index)] = _bounded_number(value, 'coefficient')
            bias = biases[label]
            self.weights[label], self.biases[label] = weights, _bounded_number(bias, 'bias')
        self.version = digest
        self.training = document.get('training', {})
        if not isinstance(self.training, dict):
            raise ValueError('Invalid integration training metadata')
        support = self.training.get('trainPositiveCounts', {})
        if not isinstance(support, dict) or set(support) - set(LABELS):
            raise ValueError('Invalid integration training support')
        for count in support.values():
            if type(count) is not int or count < 0:
                raise ValueError('Invalid integration training support count')

    def predict(self, text, language='unknown'):
        """Return uncalibrated scores only; absence of a high score does not prove absence."""
        vector = features(text, language)
        result = []
        for label in LABELS:
            value = self.biases[label]
            weights = self.weights[label]
            for index, amount in vector.items():
                value += weights.get(index, 0.0) * amount
            support = self.training.get('trainPositiveCounts', {}).get(label)
            result.append({'label': label, 'score': sigmoid(value), 'calibratedProbability': None,
                           'trainingPositiveCount': support,
                           'calibrationStatus': 'not-validated',
                           'status': 'unsupported' if support == 0 else 'model-candidate'})
        return result


def load_model(path):
    """Keep one resident model, invalidated by path/stat; reject oversized or executable artifacts."""
    global _resident
    path = Path(path).expanduser().resolve()
    with _lock:
        before = path.stat()
        key = (str(path), before.st_size, before.st_mtime_ns, before.st_ino)
        if _resident and _resident[0] == key:
            return _resident[1]
        if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_MODEL_BYTES:
            raise ValueError('Integration model byte budget exceeded')
        with path.open('rb') as source:
            content = source.read(MAX_MODEL_BYTES + 1)
        after = path.stat()
        if len(content) > MAX_MODEL_BYTES or (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
            raise ValueError('Integration model changed or exceeded byte budget')
        document = json.loads(content)
        if not isinstance(document, dict):
            raise ValueError('Invalid integration model document')
        model = Model(document, hashlib.sha256(content).hexdigest())
        _resident = key, model
        return model
