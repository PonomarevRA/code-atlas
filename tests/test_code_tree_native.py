"""Validate the optional Code Tree reader against the CLI and its host trust boundary."""

import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

from atlas import code_tree_native as native
from atlas.code_tree_projection import project_graph


def test_library_selection_rejects_project_paths_and_redirects(monkeypatch, tmp_path):
    """A project cannot supply its own reader, including through a host-side symlink."""
    root = tmp_path / "repo"
    root.mkdir()
    binary = tmp_path / "code-tree"
    binary.touch()
    suffix = "dylib" if sys.platform == "darwin" else "so"
    adjacent = tmp_path / f"libcodetree.{suffix}"
    adjacent.touch()
    monkeypatch.delenv("ATLAS_CODE_TREE_LIB", raising=False)
    assert native.library_path(binary, root) == adjacent.resolve()
    with pytest.raises(ValueError, match="outside"):
        native.library_path(root / "code-tree", root)

    override = tmp_path / "host-library"
    override.touch()
    monkeypatch.setenv("ATLAS_CODE_TREE_LIB", str(override))
    assert native.library_path(binary, root) == override.resolve()
    project_library = root / "untrusted"
    project_library.touch()
    redirect = tmp_path / "redirect"
    redirect.symlink_to(project_library)
    for candidate in (project_library, redirect, "relative", tmp_path / "missing"):
        monkeypatch.setenv("ATLAS_CODE_TREE_LIB", str(candidate))
        with pytest.raises(ValueError, match="ATLAS_CODE_TREE_LIB"):
            native.library_path(binary, root)


def test_incompatible_abi_fails_before_open(monkeypatch, tmp_path):
    """Calling ABI 1 functions with an incompatible structure layout would be unsafe."""
    library = Mock()
    library.ct_abi_version.return_value = 2
    monkeypatch.setattr(native.c, "CDLL", Mock(return_value=library))
    with pytest.raises(ValueError, match="Unsupported Code Tree ABI"):
        native.read_graph(tmp_path / "library", tmp_path)
    library.ct_open.assert_not_called()


@pytest.mark.parametrize("status", [1, -2])
def test_incomplete_read_releases_handle(monkeypatch, tmp_path, status):
    """CT_MORE and errors both stop publication and close the successfully opened reader."""
    library = Mock()
    library.ct_abi_version.return_value = 1
    library.ct_verify.__name__ = "ct_verify"
    library.ct_verify.side_effect = lambda handle: library.ct_verify.errcheck(
        status, library.ct_verify, (handle,)
    )
    monkeypatch.setattr(native.c, "CDLL", Mock(return_value=library))
    with pytest.raises(ValueError, match="ct_verify failed"):
        native.read_graph(tmp_path / "library", tmp_path)
    library.ct_close.assert_called_once()
    library.ct_get_info.assert_not_called()


@pytest.fixture
def tools(tmp_path):
    """Use the same host CLI as the pilot and require its matching ABI when configured."""
    default = Path(__file__).resolve().parents[2] / "code-tree/out/native/code-tree"
    if "ATLAS_CODE_TREE_BIN" not in os.environ and not default.exists():
        pytest.skip("Set ATLAS_CODE_TREE_BIN to exercise the native Code Tree reader")
    binary = Path(os.environ.get("ATLAS_CODE_TREE_BIN", default))
    return binary, native.library_path(binary, tmp_path)


def _build(binary, snapshot, profile, padding="", previous=None):
    """Update just the Python caller after building a mixed-language segmented snapshot."""
    sources = {"скрипт.py": padding + (
        "def parent(x):\n    if x:\n        child()\n        missing()\n        child()\n"
        "\ndef child():\n    return 12\n"
    )}
    if previous is None:
        sources["Tools.cs"] = "interface ITool { void Run(); } class Tools : ITool { public void Run() {} }\n"
        command = [binary, "stream", snapshot, profile, "--infer", "--incremental", "--segmented"]
    else:
        command = [binary, "update", previous, snapshot]
    frames = bytearray(b"CTSTREAM1\n")
    for file, text in sources.items():
        path, data = file.encode(), text.encode()
        frames.extend(f"PUT {len(path)} {len(data)}\n".encode())
        frames.extend(path)
        frames.extend(data)
    frames.extend(b"END\n")
    subprocess.run(command, input=frames, check=True, stdout=subprocess.DEVNULL)


@pytest.mark.parametrize("profile", ["--semantic", "--structure"])
def test_direct_projection_matches_export_with_line_shifts(tmp_path, tools, profile):
    """Preserve positions, parallel edges, evidence, coverage and stable Atlas IDs."""
    binary, library = tools
    ids = []
    previous = None
    for offset in (0, 7):
        snapshot = tmp_path / f"снимок-{offset}"
        _build(binary, snapshot, profile, "\n" * offset, previous)
        previous = snapshot
        exported = json.loads(subprocess.check_output([binary, "export", snapshot]))
        graph = native.read_graph(library, snapshot)
        assert graph == project_graph(exported)
        assert graph["metadata"]["codeTree"]["unresolved"] == 1
        calls = [edge for edge in graph["edges"] if edge["relation"] == "calls"]
        assert [edge["source_location"] for edge in calls] == [f"L{3 + offset}", f"L{5 + offset}"]
        if profile == "--structure":
            assert any(edge["relation"] == "contains" for edge in graph["edges"])
        ids.append([node["id"] for node in graph["nodes"]])
    assert ids[0] == ids[1]


def test_test_case_markers_survive_both_projections(tmp_path, tools):
    """A unittest method in a pytest file keeps its framework even when names overlap."""
    binary, library = tools
    snapshot = tmp_path / "tests"
    source = (b"import unittest\nclass TestSuite(unittest.TestCase):\n"
              b"    def test_method(self): pass\ndef test_free(): pass\n")
    path = b"test_mix.py"
    frame = f"CTSTREAM1\nPUT {len(path)} {len(source)}\n".encode() + path + source + b"END\n"
    subprocess.run([binary, "stream", snapshot, "--semantic"], input=frame, check=True, stdout=subprocess.DEVNULL)
    exported = json.loads(subprocess.check_output([binary, "export", snapshot]))
    graph = native.read_graph(library, snapshot)
    assert graph == project_graph(exported)
    assert sorted(edge["name"] for edge in graph["edges"] if edge["relation"] == "test_case") == [
        "pytest", "unittest.TestCase"]


def test_truncated_snapshot_rejected(tmp_path, tools):
    """An incomplete graph cannot masquerade as a complete, empty snapshot."""
    binary, library = tools
    snapshot = tmp_path / "snapshot"
    _build(binary, snapshot, "--semantic")
    graph = snapshot / "graph.ctg"
    graph.write_bytes(graph.read_bytes()[:16])
    with pytest.raises(ValueError, match="ct_open|ct_verify"):
        native.read_graph(library, snapshot)


@pytest.mark.parametrize("batch", [False, True])
def test_reader_selects_available_abi_and_preserves_site_order(tmp_path, tools, monkeypatch, batch):
    """Split one caller across pages. Require the selected path alone to match CLI output."""
    binary, library = tools
    snapshot = tmp_path / "ranges"
    _build(binary, snapshot, "--structure")
    expected = project_graph(json.loads(subprocess.check_output([binary, "export", snapshot])))
    api = native._load(library)
    monkeypatch.setattr(native, "_load", lambda path: api)
    monkeypatch.setattr(native, "_BATCH_SIZE", 2)
    if batch:
        if not hasattr(api, "ct_get_sites_v1"):
            pytest.skip("Optional Code Tree range API unavailable")
        api.ct_get_node = Mock(side_effect=AssertionError("Scalar node read"))
        api.ct_get_site = Mock(side_effect=AssertionError("Scalar site read"))
        # Only the scalar reader needs to infer the relation from a reason.
        monkeypatch.setattr(native, "_RELATIONS", frozenset())
    else:
        api.ct_get_nodes_v1 = api.ct_get_sites_v1 = None
        api.ct_get_node = Mock(wraps=api.ct_get_node)
        api.ct_get_site = Mock(wraps=api.ct_get_site)
    assert native.read_graph(library, snapshot) == expected
    if not batch:
        assert api.ct_get_node.call_count == len(expected["nodes"])
        assert api.ct_get_site.call_count > 2


def test_range_error_is_not_retried_as_scalar(tmp_path, tools, monkeypatch):
    """A failed range invalidates the projection and still releases the native handle."""
    binary, library = tools
    snapshot = tmp_path / "range-error"
    _build(binary, snapshot, "--semantic")
    api = native._load(library)
    if not hasattr(api, "ct_get_sites_v1"):
        pytest.skip("Optional Code Tree range API unavailable")
    read = api.ct_get_sites_v1
    api.ct_get_sites_v1 = lambda handle, first, count, out: read(handle, first, 0, out)
    api.ct_close = Mock(wraps=api.ct_close)
    api.ct_get_site = Mock(side_effect=AssertionError("Retried an invalid range"))
    monkeypatch.setattr(native, "_load", lambda path: api)
    with pytest.raises(ValueError, match="ct_get_sites_v1 failed"):
        native.read_graph(library, snapshot)
    api.ct_close.assert_called_once()


def test_ranges_reuse_a_bounded_buffer_and_read_exact_tail(monkeypatch):
    """No native read for zero rows. Never expose stale rows past a short final range."""
    calls = []

    def read(handle, first, count, output):
        """Return the absolute ordinal in each caller-provided slot."""
        calls.append((first, count, len(output)))
        for index in range(count):
            output[index] = first + index

    monkeypatch.setattr(native, "_BATCH_SIZE", 3)
    assert list(native._read_ranges(read, None, native._U32, 0)) == []
    assert list(native._read_ranges(read, None, native._U32, 7)) == list(range(7))
    assert calls == [(0, 3, 3), (3, 3, 3), (6, 1, 3)]
