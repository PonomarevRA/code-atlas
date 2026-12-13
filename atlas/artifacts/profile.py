"""One event and process lifetime per local profile. Attribute exclusive sample weight once."""

import json
import re
from collections import Counter


def _integer(value):
    """Reject booleans, floats and negative timestamps, addresses and weights."""
    if type(value) is not int or not 0 <= value < 2**64:
        raise ValueError('Expected unsigned 64-bit integer')
    return value


def _label(value):
    """Require explicit, short identities; never infer a method from its display name."""
    if not isinstance(value, str) or not value.strip() or len(value) > 512:
        raise ValueError('Missing profile identity')
    return value


def analyze(data):
    """Join half-open time and address ranges. Keep all conflicting and unbound samples."""
    if data['schema'] != 'atlas.profile.v1':
        raise ValueError('Unsupported export')
    info = {key: _label(data[key]) for key in ('runId', 'event', 'unit')}
    info['processId'] = _integer(data['processId'])
    info['processStart'] = _integer(data['processStart'])
    begin, end = map(_integer, data['window'])
    if begin >= end or begin < info['processStart']:
        raise ValueError('Invalid time window')
    loads, samples = data['loads'], data['samples']
    if len(loads) > 4096 or len(samples) > 150000 or len(loads) * len(samples) > 5000000:
        raise ValueError('Split profile into smaller windows')
    ranges = []
    for item in loads:
        lo, hi, start, stop = (_integer(item[k]) for k in ('start', 'end', 'from', 'to'))
        if lo >= hi or start >= stop or start < info['processStart']:
            raise ValueError('Invalid code lifetime')
        identity = tuple(_label(item[key]) for key in ('sha256', 'symbolId', 'version'))
        if not re.fullmatch('[a-f0-9]{64}', identity[0]):
            raise ValueError('Invalid image hash')
        ranges.append((lo, hi, start, stop, identity))
    weights = Counter()
    ambiguous = unmapped = total = 0
    for sample in samples:
        time, ip, weight = (_integer(sample[key]) for key in ('time', 'ip', 'weight'))
        if not begin <= time < end:
            raise ValueError('Sample outside window')
        total += weight
        matches = {identity for lo, hi, start, stop, identity in ranges
                   if lo <= ip < hi and start <= time < stop}
        if len(matches) == 1:
            weights[matches.pop()] += weight
        elif matches:
            ambiguous += weight
        else:
            unmapped += weight
    info.update(window=[begin, end], totalWeight=total, ambiguous=ambiguous, unmapped=unmapped,
                attribution='exclusive, export claims only')
    rows = [dict(sha256=key[0], symbolId=key[1], version=key[2], weight=value)
            for key, value in weights.most_common()]
    symbol = dict(id='profile', name=info['event'], kind='profile', metadata=info,
                  representations={'profile': json.dumps(dict(**info, buckets=rows), indent=2, ensure_ascii=False)})
    return dict(format='profile', architecture='unknown', metadata=info, symbols=[symbol], diagnostics=[])
