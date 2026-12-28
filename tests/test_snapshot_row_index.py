"""Parity, corruption and cache limits for sparse Code Tree page reads."""

import ctypes
import json
from pathlib import Path
from random import Random
import shutil
import subprocess
import sys

import pytest

from atlas import native_graph, snapshot_row_index as index
from atlas.code_tree_context_pages import PageDirectory
from atlas.snapshot_object_store import canonical_bytes, checked_object_path, write_encoded_object, write_object
from atlas.snapshot_objects import object_root


@pytest.fixture(scope='module')
def compiled(tmp_path_factory):
    """Exercise the real scanner without requiring prebuilt binaries in a source checkout."""
    compiler = shutil.which('c++')
    if compiler is None or sys.platform not in ('linux', 'darwin'):
        pytest.skip('optional native compiler unavailable')
    stage = tmp_path_factory.mktemp('page-kernel')
    script = Path(__file__).resolve().parents[1] / 'scripts' / 'build_atlas_graph.py'
    subprocess.run([sys.executable, script, '--output-dir', stage], check=True, cwd=stage)
    name = '_atlas_graph.dylib' if sys.platform == 'darwin' else '_atlas_graph.so'
    library = ctypes.CDLL(str(stage / name))
    assert index._kernel(library) and library.atlas_grouping_weights_v1
    return library


@pytest.fixture(params=['python', 'native'])
def backend(request, monkeypatch):
    """Guarantee a genuine native call where supported and force the independent Python path."""
    monkeypatch.delenv('ATLAS_NATIVE_PAGES', raising=False)
    lib = request.getfixturevalue('compiled') if request.param == 'native' else None
    monkeypatch.setattr(index, 'load_library', lambda: lib)
    return lib


def test_sparse_pages_preserve_unicode_escapes_order_and_exact_objects(backend, tmp_path, monkeypatch):
    """Select duplicates across nonuniform pages. The second lookup must not rebuild offsets."""
    path = tmp_path / 'revision' / 'graph.json'
    root = object_root(path)
    rng = Random(12345)
    rows = [{'id': str(i), 'name': ''.join(rng.choices('é🙂九а}{[]"\\\t\n\x00', k=2200)),
             'nested': [None, True, False, -3.41e-35, {}, {'q': '},{"\\'}]} for i in range(31)]
    refs = [{**write_object(root, batch), 'count': len(batch)} for batch in (rows[:10], rows[10:])]
    directory = PageDirectory(path, manifest={'nodes': refs, 'edges': []})
    target = [0, 3, 3, 10, 17, 30]
    assert directory.rows('nodes', target) == [rows[i] for i in target]
    assert len(directory._row_index.tables) == 2
    monkeypatch.setattr(index, '_index', lambda *_: pytest.fail('re-indexed unchanged content'))
    assert directory.rows('nodes', [30, 0, 19]) == [rows[i] for i in (30, 0, 19)]
    checked_object_path(root, refs[0]['hash']).write_bytes(b'damaged')
    with pytest.raises(ValueError):
        directory.rows('nodes', [0])


@pytest.mark.parametrize('bad', [
    b'{"key":}', b'{"x":42,}', b'{"a":012}', b'{"a":untrue}', b'{"x":[1,,2]}',
    b'{"x":-}', b'{"a":1e+}', b'{"x":"\\u12q3"}', b'{"a":"\\."}',
    b'{"x":"\x03"}', b'{"x":"\xff"}', b'{"x":null}junk', b'[]', b'{"x":{"a":1]}',
])
def test_invalid_unselected_row_is_not_hidden(backend, tmp_path, bad):
    """Even a correctly hashed object must pass JSON and row-shape checks before caching."""
    root = tmp_path / 'objects'
    ref = write_encoded_object(root, b'[{"ok":true},' + bad + b',{}]')
    cache = index.RowIndex()
    with pytest.raises(ValueError):
        cache.select(root, ref, 3, [0])
    assert cache.size == 0


def test_normal_decoder_fallback_and_lru_byte_limit(backend, tmp_path):
    """Reject bad counts. Preserve noncanonical valid input and cap both cache size and lifetime."""
    root = tmp_path / 'objects'
    cache = index.RowIndex(budget=12)
    refs = [write_object(root, [{'id': i}, {}]) for i in range(2)]
    for i, ref in enumerate(refs):
        assert cache.select(root, ref, 2, [0]) == [{'id': i}]
        assert cache.size == 12
    assert list(cache.tables) == [(refs[1]['hash'], 2)]
    with pytest.raises(ValueError):
        cache.select(root, refs[1], 3, [0])
    legacy = write_encoded_object(root, b'[ {"id": 1}, {} ]')
    assert cache.select(root, legacy, 2, [0]) == [{'id': 1}]
    assert list(cache.tables) == [(refs[1]['hash'], 2)]
    uncached = index.RowIndex(budget=0)
    assert uncached.select(root, refs[1], 2, [0]) == [{'id': 1}]
    assert not uncached.tables


def test_native_and_python_boundaries_match(compiled, monkeypatch):
    """Compare every offset, including the last row sentinel and multibyte strings."""
    data = [{'name': f'🎛{i}', 'x': [1e-50, -5, '":{"\t\n', None, True]} for i in range(1024)]
    raw = canonical_bytes(data)
    monkeypatch.setattr(index, 'load_library', lambda: compiled)
    monkeypatch.delenv('ATLAS_NATIVE_PAGES', raising=False)
    native = index._index(raw, len(data))
    monkeypatch.setenv('ATLAS_NATIVE_PAGES', '0')
    assert native is not None and native == index._index(raw, len(data))
    assert [json.loads(raw[a:b - 1]) for a, b in zip(native, native[1:])] == data


def test_absent_kernel_and_explicit_opt_out(monkeypatch):
    """An unrelated or disabled library leaves ordinary source runs usable."""
    assert index._kernel(object()) is None
    monkeypatch.setenv('ATLAS_NATIVE_GRAPH', '0')
    assert native_graph.load_library() is None


def test_relocatable_native_module(compiled, monkeypatch, tmp_path):
    """Only load a sibling of the installed Atlas package, even when the CWD contains a library."""
    module = Path(compiled._name).parent / 'native_graph.py'
    monkeypatch.delenv('ATLAS_NATIVE_GRAPH', raising=False)
    monkeypatch.chdir(module.parent)
    try:
        monkeypatch.setattr(native_graph, '__file__', str(tmp_path / module.name))
        native_graph._open_library.cache_clear()
        assert native_graph.load_library() is None
        monkeypatch.setattr(native_graph, '__file__', str(module))
        native_graph._open_library.cache_clear()
        assert native_graph.load_library().atlas_page_offsets_v1
    finally:
        native_graph._open_library.cache_clear()
