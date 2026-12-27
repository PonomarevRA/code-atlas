"""Run one isolated local SARIF import and indexed page benchmark with synthetic data."""

import argparse
import json
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

from atlas.external_reports import parse_report
from atlas.report_layers.storage import Layers


def payload(count):
    """Create a representative repeated-rule stream without keeping a second Python graph."""
    result = (b'{"ruleId":"R1","message":{"text":"Review this use"},'
              b'"locations":[{"physicalLocation":{"artifactLocation":{"uri":"src/file.cs"},'
              b'"region":{"startLine":42}}}]}')
    return (b'{"version":"2.1.0","runs":[{"tool":{"driver":{"name":"Fixture"}},"results":['
            + (result + b',') * (count-1) + result + b']}]}')


def peak_mib():
    """Process maximum RSS in MiB including interpreter and input, where supported."""
    try:
        import resource
    except ImportError:
        return None
    unit = 1024 * 1024 if sys.platform == 'darwin' else 1024
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / unit, 1)


def measure(count):
    """Report cold import and 100 deterministic, scattered reads with separate connections."""
    data = payload(count)
    with TemporaryDirectory() as directory:
        layer = Layers(Path(directory), 'sample', 'a'*32)
        layer.path.parent.mkdir(parents=True)
        start = perf_counter()
        parsed = parse_report(data)
        parsed_at = perf_counter()
        info = layer.save(parsed, '')
        saved_at = perf_counter()
        assert info['count'] == count
        samples = []
        for i in range(100):
            offset = (i * 7919) % (count-20)
            before = perf_counter()
            page = layer.page(info['reportId'], offset, 20)
            samples.append((perf_counter()-before) * 1000)
            assert len(page['items']) == 20
        return {'count':count, 'inputBytes':len(data), 'dbBytes':layer.path.stat().st_size,
                'parseMs':round((parsed_at-start)*1000, 2), 'saveMs':round((saved_at-parsed_at)*1000, 2),
                'readP50Ms':round(median(samples), 3), 'readP95Ms':round(sorted(samples)[94], 3),
                'peakRSSMiB':peak_mib()}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('count', type=int, choices=(1000, 10000, 100000))
    print(json.dumps(measure(parser.parse_args().count)))
