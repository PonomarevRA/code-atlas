"""Deterministic language-preview admission limits independent of host load."""

from hashlib import sha256

import pytest

from atlas.language_analysis import build, runtime


def _preview(monkeypatch, tmp_path, count, per_file_ms):
    """Model a fixed parsing cost at the actual admission check, keeping SQLite and hashing real."""
    content = b'def route(): pass'
    files = [f'{number}.py' for number in range(count)]
    index = build.Preview({'files': files}, {'mods': [{'id': 'language-python'}]})
    clock = iter(range(-1, count))
    monkeypatch.setattr(build, 'monotonic', lambda: max(0, next(clock)) * per_file_ms / 1000)
    monkeypatch.setattr(build, '_read_regular_file', lambda *_: content)
    index.publish(tmp_path, tmp_path / 'preview', runtime.AnalysisCache())
    digest = sha256(content).hexdigest()
    graph = {'metadata': {'sourceFileHashes': dict.fromkeys(files, digest)}}
    index.attach(graph)
    return graph['metadata']['languageAnalysis']


def test_larger_inventory_has_time_to_finish(monkeypatch, tmp_path):
    """Compare the old six-second cap and scaled deadline for one fixed 15 ms/file schedule."""
    with monkeypatch.context() as baseline:
        baseline.setattr(build, '_MAX_SECONDS', 6)
        previous = _preview(baseline, tmp_path, 1246, 15)
    current = _preview(monkeypatch, tmp_path, 1246, 15)
    assert previous['matchedFiles'] == 400 and previous['limitations']['budget'] == 846
    assert previous['budget']['exhausted'] == 'seconds'
    assert current['matchedFiles'] == current['selectedFiles'] == 1246
    assert current['budget']['maxSeconds'] == 24 and current['budget']['exhausted'] is None
    assert current['status'] == 'complete' and current['limitations'] == {}


@pytest.mark.parametrize(('setting', 'value', 'cause'), [
    ('_MAX_FILES', 1, 'files'), ('_MAX_ROWS', 2, 'rows'), ('_MAX_BYTES', 17, 'bytes'),
    ('_MAX_SECONDS', .015, 'seconds'),
])
def test_exact_budget_reason_and_unprocessed_files(monkeypatch, tmp_path, setting, value, cause):
    """Stop before the second file and preserve the aggregate budget counter for old clients."""
    monkeypatch.setattr(build, setting, value)
    report = _preview(monkeypatch, tmp_path, 3, 15)
    assert report['status'] == 'partial' and report['matchedFiles'] == 1
    assert report['limitations']['budget'] == 2
    assert report['budget']['exhausted'] == cause


@pytest.mark.parametrize(('sizes', 'total_bytes', 'limitations', 'exhausted'), [
    ((17, 17, 4), 33, {'budget': 1}, 'bytes'),
    ((17, build.MAX_SOURCE_BYTES + 1, 4), build._MAX_BYTES, {'size': 1}, None),
])
def test_real_reader_separates_total_and_single_file_limits(tmp_path, monkeypatch, sizes, total_bytes,
                                                          limitations, exhausted):
    """Keep the first rejection visible when a later source fits in the remaining bytes."""
    monkeypatch.setattr(build, '_MAX_BYTES', total_bytes)
    hashes = {}
    for name, size in zip(('first.py', 'skipped.py', 'last.py'), sizes, strict=True):
        content = b'pass'.ljust(size)
        (tmp_path / name).write_bytes(content)
        hashes[name] = sha256(content).hexdigest()
    index = build.Preview({'files': list(hashes)}, {'mods': [{'id': 'language-python'}]})
    index.publish(tmp_path, tmp_path / 'preview', runtime.AnalysisCache())
    graph = {'metadata': {'sourceFileHashes': hashes}}
    index.attach(graph)
    report = graph['metadata']['languageAnalysis']
    assert list(index.captured) == ['first.py', 'last.py']
    assert report['status'] == 'partial' and report['matchedFiles'] == 2
    assert report['limitations'] == limitations
    assert report['budget']['exhausted'] == exhausted
