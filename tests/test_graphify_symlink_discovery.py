"""Exercise Atlas source admission with the real pinned Graphify provider."""

from hashlib import sha256
from pathlib import Path
import runpy

import pytest

from comparison_provider import build_graph


def _link(alias, target):
    """Create an alias, skipping only when the OS denies symlink creation."""
    try:
        alias.symlink_to(target, target_is_directory=target.is_dir())
    except PermissionError:
        pytest.skip('Creating symbolic links requires additional OS privileges')


def test_aliases_never_replace_or_duplicate_source(tmp_path):
    """Keep the real target even when its alias sorts first and other links are unsafe."""
    root = tmp_path / 'repository'
    root.mkdir()
    target = root / 'real.py'
    target.write_bytes(b'def original(): return 1\n')
    outside = tmp_path / 'external'
    outside.mkdir()
    external_file = outside / 'hidden.py'
    external_file.write_bytes(b'def external(): return 2\n')
    _link(root / 'alias.py', Path(target.name))
    _link(root / 'external.py', external_file)
    _link(root / 'linked-directory', outside)
    _link(root / 'missing.py', root / 'absent.py')
    _link(root / 'loop.py', root / 'loop.py')

    graph = build_graph(root, tmp_path / 'job', chunk_max_files=1)
    report = graph['metadata']['chunkAnalysis']
    assert report['fileCount'] == report['chunkCount'] == 1
    assert report['chunks'][0]['files'] == ['real.py']
    assert report['sourceFiles'] == [{
        'file': 'real.py', 'bytes': target.stat().st_size, 'sha256': sha256(target.read_bytes()).hexdigest(),
    }]
    assert report['analysisDiagnostics']['analysisStatus'] == 'complete'
    assert any(node['label'] == 'original()' for node in graph['nodes'])
    assert {node['file'] for node in graph['nodes']} == {'real.py'}


@pytest.mark.parametrize('replace_parent', [False, True])
def test_alias_added_after_extraction_cannot_pass_hash_fence(tmp_path, monkeypatch, replace_parent):
    """Reject a replaced file even when a new external target has identical bytes."""
    pytest.importorskip('graphify')
    import graphify.detect as detector
    import graphify.extract as provider

    root, output = tmp_path / 'repository', tmp_path / 'output'
    root.mkdir()
    output.mkdir()
    source = root / 'src' / 'main.js'
    source.parent.mkdir()
    source.write_bytes(b'export function main() { return 1; }\n')
    worker = runpy.run_path(str(Path(__file__).parents[1] / 'resources/integrations/graphify/chunk_worker.py'))
    original_check = detector._is_regular_file

    def simulate_cli(*args, **kwargs):
        """Swap a previously safe file while the CLI is exporting its graph."""
        provider.extract([source], root=root, cache_root=output)
        original = source.parent if replace_parent else source
        external = tmp_path / original.name
        original.rename(external)
        _link(original, external)

    monkeypatch.setattr(runpy, 'run_module', simulate_cli)
    with pytest.raises(RuntimeError, match='Source changed'):
        worker['run_chunked'](root, output)
    assert detector._is_regular_file is original_check
    assert not (output / 'graphify-out' / 'atlas-chunks.json').exists()
