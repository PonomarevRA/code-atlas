"""Bounded, deterministic sparse features shared by fit and local inference."""
import hashlib
import math
import re

FEATURE_VERSION = 'integration-lexical-v1'
MAX_TEXT_CHARS = 16384
DIMENSIONS = 8192
LABELS = ('http_entrypoint', 'http_client', 'message_consumer', 'message_producer',
          'database', 'cache', 'object_storage', 'configuration')


def features(text, language='unknown'):
    """Hash API tokens and character fragments; ignore paths/repository names to avoid leakage."""
    counts = {}
    tokens = re.findall(r'[A-Za-z_][A-Za-z_0-9.]{0,95}', text[:MAX_TEXT_CHARS])[:768]
    terms = ['language:' + str(language)[:24]]
    previous = None
    for token in tokens:
        token = token.lower()
        terms.append('t:' + token)
        if previous is not None:
            terms.append('b:' + previous + ':' + token)
        for index in range(min(len(token) - 2, 8)):
            terms.append('c:' + token[index:index + 3])
        previous = token
    for term in terms:
        digest = hashlib.blake2s(term.encode(), digest_size=4).digest()
        index = int.from_bytes(digest, 'little') % DIMENSIONS
        counts[index] = counts.get(index, 0) + 1
    norm = math.sqrt(sum(value * value for value in counts.values())) or 1
    return {index: value / norm for index, value in counts.items()}
