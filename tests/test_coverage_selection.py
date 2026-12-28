"""Select from the complete bounded inventory before limiting response bytes."""
from types import SimpleNamespace

import pytest

from atlas.checkout_maps import orientation
from atlas.coverage_selection import CoverageSelection
from atlas.store import StoreError
from atlas.test_coverage import analyze_test_coverage, build_test_coverage
from atlas.test_coverage_mcp import _rendered_size, project_test_coverage

BASE = "http://127.0.0.1:8765"


def sample(root, extra=0):
    """Place every matching condition beyond the legacy 8 MiB response."""
    nodes, lines = [], ["class Demo {"]
    for i in range(100):
        nodes.append({"id": f"n{i}", "kind": "method", "label": f"M{i}()",
                      "file": "Demo.cs", "line": len(lines) + 1})
        value = "isSpecialCase" if i == 99 else "input"
        lines.append(f"public bool M{i}(int {value}) {{")
        for number in range(100 + (extra if i == 99 else 0)):
            lines.append(f"if ({value} == {number}) return true;")
        lines.append("return false; }")
    (root / "Demo.cs").write_text("\n".join(lines + ["}"]))
    return {"nodes": nodes, "links": []}


def pages(inventory, query=""):
    """Follow the emitted offsets even on byte-limited pages."""
    source = CoverageSelection(inventory)
    offset, version = 0, None
    while offset is not None:
        filters = dict(section="conditions", query=query, limit=40, offset=offset, analysisId=version)
        page = project_test_coverage(source, filters, BASE)
        rendered, envelope = _rendered_size(page)
        assert rendered <= 30_000 and envelope <= 64_000
        assert page["pagination"]["offset"] == offset
        assert version is None or page["analysisId"] == version
        version = page["analysisId"]
        offset = page["pagination"]["nextOffset"]
        yield from (row["id"] for row in page["records"])


def test_full_inventory_tail_and_cap(tmp_path):
    """The response budget must not turn an omitted HTTP tail into zero search hits."""
    graph = sample(tmp_path)
    legacy = build_test_coverage(tmp_path, graph, "rev")
    assert legacy["truncation"]["response"] and legacy["returned"]["conditions"] < 10_000
    raw = analyze_test_coverage(tmp_path, graph, "rev")
    expected = [row["id"] for row in raw["conditions"]]
    assert len(set(expected)) == 10_000 and not raw["truncation"]["conditions"]
    assert list(pages(raw)) == expected
    detail = analyze_test_coverage(tmp_path, graph, "rev", "n99")
    assert list(pages(raw, "isSpecialCase")) == list(pages(detail)) == expected[-100:]
    first = project_test_coverage(raw, dict(section="conditions"), BASE)
    raw["conditions"][-1]["condition"] = "tail changed"
    with pytest.raises(ValueError, match="analysisId="):
        project_test_coverage(raw, dict(section="conditions", offset=1, analysisId=first["analysisId"]), BASE)
    excess = analyze_test_coverage(tmp_path, sample(tmp_path, extra=1), "rev")
    assert excess["status"] == "partial" and excess["truncation"]["conditions"]
    assert excess["summary"]["conditions"] == 10_000


def test_checkout_page_needs_version_even_for_same_snapshot(tmp_path):
    """A working-tree insertion must never silently repeat the previous first row."""
    path = tmp_path / "Demo.cs"
    path.write_text("class Demo {\n public bool M(int value) {\n if (value == 1) return true;\n"
                    " if (value == 2) return true;\n return false;\n }\n}")
    graph = {"nodes": [{"id": "m", "kind": "method", "label": "M()", "file": "Demo.cs", "line": 2}],
             "links": []}
    store = SimpleNamespace(_read_snapshot_analysis=lambda project, revision, fn: fn(tmp_path, graph))
    entry = SimpleNamespace(store=store, project_id="p")
    query = orientation.TestsQuery(snapshotId="s", section="conditions", limit=1)
    first = orientation.checkout_tests(entry, query)
    assert first["pagination"]["nextOffset"] == 1
    query.offset = 1
    with pytest.raises(StoreError, match="analysisId"):
        orientation.checkout_tests(entry, query)
    query.analysisId = first["analysisId"]
    second = orientation.checkout_tests(entry, query)
    assert second["records"][0]["id"] != first["records"][0]["id"]
    query.query = "value"
    assert orientation.checkout_tests(entry, query)["pagination"]["offset"] == 0
    path.write_text(path.read_text().replace(" if (value == 1)", " if (value == 0) return true;\n if (value == 1)"))
    with pytest.raises(StoreError, match="analysisId"):
        orientation.checkout_tests(entry, query)
