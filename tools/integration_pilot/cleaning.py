"""Conservative literal cleaning and bounded weak-label context for public code."""
import hashlib
import re

PATTERNS = {
 'http_entrypoint': r'\.(?:get|post|route)\s*\(|@(?:app|router)\.(?:get|post)|MapGet\(',
 'http_client': r'fetch\s*\(|requests\.(?:get|post)|HttpClient|axios\.',
 'message_consumer': r'KafkaConsumer|consume\s*\(|\.subscribe\s*\(|basic_consume',
 'message_producer': r'KafkaProducer|\.produce\s*\(|basic_publish|sendToQueue',
 'database': r'sqlite3|psycopg|SqlConnection|create_engine|Pool\s*\(',
 'cache': r'\bredis\b|RedisClient|IDistributedCache',
 'object_storage': r'S3Client|PutObjectCommand|GetObjectCommand|put_object|fput_object|@aws-sdk/client-s3',
 'configuration': r'process\.env|os\.environ|IConfiguration|load_dotenv',
}


def clean_text(text):
    """Redact secret assignments, URI credentials and email literals; names in code survive.

    This is a bounded heuristic, not a proof of absence of all personal data. Collector
    output is a research artifact requiring review before redistribution.
    """
    stats = {'secret_assignments': 0, 'uri_credentials': 0, 'emails': 0, 'private_keys': 0}
    # Remove the entire key first: assignment cleaning must not destroy its BEGIN
    # marker while leaving a multiline payload behind. Truncated keys fail closed.
    private_keys = r'-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----[\s\S]*?(?:-----END (?:[A-Z ]+ )?PRIVATE KEY-----|\Z)'
    text, stats['private_keys'] = re.subn(private_keys, '<PRIVATE_KEY>', text)
    assignments = re.compile(r"(?im)([\w-]*(?:password|passwd|secret|api[_-]?key|access[_-]?(?:token|key)|authorization)[\w-]*[\s\"']*[:=]\s*)(?:([\"'])(?:\\.|(?!\2)[^\\\r\n])*\2|[^\s,;}]+)")
    text, stats['secret_assignments'] = assignments.subn(lambda match: match[1] + '"<REDACTED>"', text)
    rules = [
      ('uri_credentials', r'(?i)([a-z][a-z0-9+.-]*://)[^\s/@:\"\x27]+:[^\s/@\"\x27]+@', r'\1<REDACTED>@'),
      ('emails', r'(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b', '<EMAIL>'),
    ]
    for name, pattern, replacement in rules:
        text, stats[name] = re.subn(pattern, replacement, text)
    return text, stats


def candidate_text(text, max_chars=16000):
    """Keep import prefix and non-overlapping operation windows within a fixed budget."""
    if len(text) <= max_chars:
        return text, False
    blocks = [text[: min(4000, max_chars)]]
    remaining, end = max_chars - len(blocks[0]), len(blocks[0])
    pattern = '|'.join('(?:' + value + ')' for value in PATTERNS.values())
    for match in re.finditer(pattern, text, re.I):
        start = max(end, match.start() - 300)
        stop = min(len(text), match.end() + 700)
        if stop <= start or remaining <= 0:
            continue
        block = text[start:stop][:remaining]
        blocks.append(block)
        remaining -= len(block)
        end = stop
    return '\n'.join(blocks)[:max_chars], True


def weak_labels(text):
    """Pattern votes identify candidates only; they are neither gold labels nor cache-role proof."""
    return [label for label, pattern in PATTERNS.items() if re.search(pattern, text, re.I)]


def near_key(text):
    """Normalize whitespace for conservative exact normalized dedup, not semantic clones."""
    normalized = re.sub(r'\s+', ' ', text).strip()
    return hashlib.sha256(normalized.encode()).hexdigest()
