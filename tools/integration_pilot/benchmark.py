"""Measure classifier-only cold/warm and eight-thread costs on fixed cleaned examples."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import resource
import statistics
import sys
import time
import tracemalloc
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from atlas.integration_shadow.model import load_model
from tools.integration_pilot.train import rows


def percentile(values, proportion):
    """Use nearest rank for a bounded timing sample."""
    ordered = sorted(values)
    return ordered[min(len(ordered)-1, int(len(ordered)*proportion))]


def benchmark(corpus, model_path, repeats=80):
    """Exclude source IO/parser/MCP latency; peak RSS is a process high-water mark."""
    examples = []
    for row in rows(corpus):
        examples.append((row['text'], row.get('language', 'unknown')))
        if len(examples) >= 100:
            break
    if not examples:
        raise ValueError('Empty benchmark corpus')
    started = time.perf_counter()
    model = load_model(model_path)
    cold = (time.perf_counter() - started)*1000
    def run(index):
        """Time one complete feature-vector extraction and score calculation."""
        begin = time.perf_counter()
        model.predict(*examples[index % len(examples)])
        return (time.perf_counter()-begin)*1000
    cpu = time.process_time()
    warm = [run(index) for index in range(repeats)]
    sequential_cpu = time.process_time()-cpu
    cpu = time.process_time()
    with ThreadPoolExecutor(max_workers=8) as pool:
        parallel = list(pool.map(run, range(repeats)))
        resident_ids = list(pool.map(lambda _: id(load_model(model_path)), range(8)))
    parallel_cpu = time.process_time()-cpu
    tracemalloc.start()
    run(0)
    allocation_peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform != 'darwin':
        rss *= 1024
    return {'scope': 'classifier-only; not MCP/network/source parsing or training quality',
            'examples': len(examples), 'requestsPerScenario': repeats, 'threads': 8,
            'coldLoadMs': cold, 'modelBytes': Path(model_path).stat().st_size,
            'warmMs': {'p50': statistics.median(warm), 'p95': percentile(warm, .95)},
            'eightThreadMs': {'p50': statistics.median(parallel), 'p95': percentile(parallel, .95)},
            'sequentialCpuSeconds': sequential_cpu, 'parallelCpuSeconds': parallel_cpu,
            'processPeakRssBytes': rss, 'inferenceTracedPeakBytes': allocation_peak,
            'residentModelInstances': len(set(resident_ids)), 'modelVersion': model.version}


def main():
    """Persist measurements with exact model hash and sample count."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--corpus', required=True)
    parser.add_argument('--model', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    report = benchmark(args.corpus, args.model)
    Path(args.output).write_text(json.dumps(report, indent=2)+'\n')
    print(json.dumps(report))


if __name__ == '__main__':
    main()
