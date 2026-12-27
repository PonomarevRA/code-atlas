"""Workbook fixtures for static formula links and their captured graph projection."""

from io import BytesIO
from zipfile import ZipFile

import pytest
from openpyxl import Workbook
from openpyxl.workbook.defined_name import DefinedName

from atlas.documents.models import MAX_QUERY_BYTES, encode
from atlas.documents.provider_xlsx import XlsxProvider
from atlas.documents.providers import available_providers, resolve_provider
from atlas.documents.store import DocumentStore


def _bytes(book):
    """
    Serialize the openpyxl book as an in-memory OOXML package for the reader.
    """
    with BytesIO() as stream:
        book.save(stream)
        return stream.getvalue()


def _links(tree):
    """
    Read directed local IDs from tree as sheet-qualified label pairs in edge order.
    """
    cells = {}
    for node in tree["nodes"]:
        if "sheetName" in node["attributes"]:
            cells[node["id"]] = node["attributes"]["sheetName"] + "!" + node["label"]
    return [(cells[edge["source"]], cells[edge["target"]]) for edge in tree["edges"]]


def test_forward_references_cycles_and_formula_cache_contract(tmp_path):
    """
    Use tmp_path to compare file and captured-byte routes with a legacy selector.
    """
    book = Workbook()
    sheet = book.active
    sheet.title = "Totals"
    sheet["A1"] = "=B1+$B$1+'o''brien ! 1'!$b1+\"C1\""
    sheet["B1"] = "=A$1"
    sheet["C1"] = "=C1"
    book.create_sheet("O'Brien ! 1")["B1"] = 7
    path = tmp_path / "rates.xlsx"
    payload = _bytes(book)
    path.write_bytes(payload)
    provider = resolve_provider(path, strategy="document-xlsx-v1")
    entry = next(item for item in available_providers() if item["id"] == provider.id)
    assert entry["version"] == provider.version == "2"
    tree = provider.parse(path, {}, {})
    assert tree == provider.parse_bytes(payload, path.name, {})
    assert path.read_bytes() == payload
    assert _links(tree) == [
        ("Totals!A1", "Totals!B1"), ("Totals!A1", "O'Brien ! 1!B1"),
        ("Totals!B1", "Totals!A1"), ("Totals!C1", "Totals!C1"),
    ]
    assert tree["edges"][1]["reference"] == "'o''brien ! 1'!$b1"
    assert tree["coverage"]["formulaStats"] == {
        "formulas": 3, "dependencies": 4, "missingCells": 0, "ranges": 0,
        "partialFormulas": 0, "sharedTranslated": 0,
    }
    assert tree["coverage"]["formulasEvaluated"] is False
    with pytest.raises(ValueError, match="office_source_byte_limit"):
        provider.parse_bytes(payload, path.name, {"max_source_bytes": len(payload) - 1})


def test_sparse_ranges_and_shared_empty_targets():
    """
    Expand short rectangles by address and represent whole columns and rows once.
    """
    book = Workbook()
    sheet = book.active
    sheet["A1"] = "=SUM(Data!$B$2:$C3,Data!B2,Data!XFD1048576)"
    sheet["A2"] = "=SUM(Data!C3:B2,$B:$B,2:3,XFD1048576:A1)"
    book.create_sheet("Data")["B2"] = 9
    tree = XlsxProvider().parse_bytes(_bytes(book), "ranges.xlsx", {})
    rectangle = ["Data!B2", "Data!C2", "Data!B3", "Data!C3"]
    assert _links(tree) == [
        *(("Sheet!A1", target) for target in [*rectangle, "Data!XFD1048576"]),
        *(("Sheet!A2", target) for target in [*rectangle, "Sheet!B:B", "Sheet!2:3", "Sheet!A1:XFD1048576"]),
    ]
    assert len([node for node in tree["nodes"] if node["kind"] == "cell"]) == 3
    empty = [node for node in tree["nodes"] if node["attributes"].get("present") is False]
    assert [node["sourceLocator"]["range"] for node in empty] == ["C2", "B3", "C3", "XFD1048576"]
    assert all(node["sourceLocator"]["sheetId"] == "2" for node in empty)
    assert tree["coverage"]["formulaStats"]["missingCells"] == 4
    assert tree["coverage"]["formulaStats"]["ranges"] == 3
    assert "xlsx_range_not_expanded" in tree["coverage"]["reasonCodes"]


def test_spaced_and_repeated_sheet_qualifiers_do_not_leak_to_the_current_sheet():
    """
    Resolve both endpoints on one sheet while ignoring deleted and 3D references.
    """
    book = Workbook()
    book.create_sheet("Data")
    book.active["A1"] = "=SUM(Data!A1 : B1,'Data'!C1:'Data'!D1,Sheet!#REF!E1,Sheet!F1:Data!G1)"
    tree = XlsxProvider().parse_bytes(_bytes(book), "qualified.xlsx", {})
    assert [target for _, target in _links(tree)] == ["Data!A1", "Data!B1", "Data!C1", "Data!D1"]
    assert {"xlsx_formula_error", "xlsx_3d_reference"} <= set(tree["coverage"]["reasonCodes"])


def test_dynamic_range_retains_only_literal_inputs():
    """Recover named endpoints on either side of a dynamic expression without evaluating it."""
    book = Workbook()
    book.create_sheet("Data")
    sheet = book.active
    sheet["C1"] = '=SUM(A1:INDIRECT("F2"))'
    sheet["C2"] = '=SUM(Data!A1:OFFSET(Data!B1,1,0))'
    sheet["C3"] = '=SUM(Data!A2 : INDIRECT("F2"))'
    sheet["C4"] = '=SUM(INDIRECT("F2"):A3)'
    tree = XlsxProvider().parse_bytes(_bytes(book), "dynamic.xlsx", {})
    assert _links(tree) == [
        ("Sheet!C1", "Sheet!A1"), ("Sheet!C2", "Data!A1"), ("Sheet!C2", "Data!B1"),
        ("Sheet!C3", "Data!A2"), ("Sheet!C4", "Sheet!A3"),
    ]
    assert tree["coverage"]["formulaStats"]["partialFormulas"] == 4
    assert "xlsx_dynamic_reference" in tree["coverage"]["reasonCodes"]


def test_exact_sheet_precedes_ambiguous_unicode_casefold():
    """Keep both sheets separate and refuse a third spelling that could refer to either one."""
    book = Workbook()
    sheet = book.active
    sheet.title = "Straße"
    book.create_sheet("STRASSE")["A1"] = 2
    sheet["A1"] = 1
    sheet["B1"] = "=A1"
    sheet["B2"] = "='STRASSE'!A1"
    sheet["B3"] = "='strasse'!A1"
    tree = XlsxProvider().parse_bytes(_bytes(book), "names.xlsx", {})
    assert _links(tree) == [("Straße!B1", "Straße!A1"), ("Straße!B2", "STRASSE!A1")]
    assert "xlsx_ambiguous_sheet" in tree["coverage"]["reasonCodes"]
    assert tree["coverage"]["formulaStats"]["partialFormulas"] == 1


def test_no_links_from_literals_names_or_external_workbooks():
    """
    Keep unsupported operands explicit without guessing local cells from substrings.
    """
    book = Workbook()
    sheet = book.active
    sheet["A1"] = '=INDIRECT("B1")+OFFSET(C2,1,0)+Rate+Table1[B2]+IF(D1,"E1","")'
    sheet["A2"] = "='[rates.xlsx]Sheet'!A1+Sheet:Other!A2+Missing!A3+#REF!A4"
    sheet["A3"] = "=XFE1+A1048577+$A$0+R5C2"
    sheet["A4"] = "=A1#"
    book.defined_names.add(DefinedName("Rate", attr_text="Sheet!$F$1"))
    tree = XlsxProvider().parse_bytes(_bytes(book), "names.xlsx", {})
    assert _links(tree) == [("Sheet!A1", "Sheet!C2"), ("Sheet!A1", "Sheet!D1")]
    assert tree["coverage"]["formulaStats"]["partialFormulas"] == 4
    assert {
        "xlsx_dynamic_reference", "xlsx_named_or_unsupported_reference", "xlsx_structured_reference",
        "xlsx_external_reference", "xlsx_3d_reference", "xlsx_unknown_sheet", "xlsx_formula_error",
        "xlsx_formula_syntax",
    } <= set(tree["coverage"]["reasonCodes"])
    assert any(node["label"] == "Rate" and node["text"] == "Sheet!$F$1" for node in tree["nodes"])


def test_shared_formula_translation_is_scoped_by_sheet_and_master_rectangle():
    """
    Translate only actual followers, retaining cached values and original metadata.
    """
    book = Workbook()
    for sheet in [book.active, book.create_sheet("Other")]:
        for address in ("C1", "D2", "D3"):
            sheet[address] = "=1"
    output = BytesIO()
    with ZipFile(BytesIO(_bytes(book))) as source, ZipFile(output, "w") as target:
        for name in source.namelist():
            content = source.read(name)
            if name.startswith("xl/worksheets/sheet"):
                if name.endswith("sheet1.xml"):
                    master = b'<f t="shared" si="1" ref="C1:D2">A1+$A1+A$1+$A$1</f><v>4</v>'
                    content = content.replace(b"<f>1</f><v></v>", master, 1)
                content = content.replace(b"<f>1</f><v></v>", b'<f t="shared" si="1"/><v>7</v>')
            target.writestr(name, content)
    tree = XlsxProvider().parse_bytes(output.getvalue(), "shared.xlsx", {})
    assert _links(tree) == [
        ("Sheet!C1", "Sheet!A1"), ("Sheet!D2", "Sheet!B2"), ("Sheet!D2", "Sheet!A2"),
        ("Sheet!D2", "Sheet!B1"), ("Sheet!D2", "Sheet!A1"),
    ]
    stats = tree["coverage"]["formulaStats"]
    assert stats["sharedTranslated"] == 1 and stats["partialFormulas"] == 4
    followers = [n for n in tree["nodes"] if n["label"] == "D2"]
    attributes = followers[0]["attributes"]
    assert attributes["formula"] == followers[0]["text"] == "=B2+$A2+B$1+$A$1"
    assert attributes["formulaStatus"] == "translated_shared"
    assert attributes["cachedValue"] == "7" and attributes["value"] is None
    assert attributes["formulaAttributes"] == {"t": "shared", "si": "1"}
    assert followers[1]["attributes"]["formula"] is None


def test_derived_evidence_never_displaces_physical_nodes(monkeypatch):
    """
    Lower the edge budget with monkeypatch to check clipping without a huge file.
    """
    book = Workbook()
    book.active["A1"] = "=SUM(C1:C128)+B1"
    book.active["B1"] = 1
    payload = _bytes(book)
    tree = XlsxProvider().parse_bytes(payload, "bounded.xlsx", {"max_nodes": 5})
    assert len(tree["nodes"]) == 5
    assert _links(tree) == [("Sheet!A1", "Sheet!B1")]
    assert "xlsx_reference_limit" in tree["coverage"]["reasonCodes"]
    monkeypatch.setattr("atlas.documents.xlsx_formulas.MAX_DEPENDENCIES", 3)
    tree = XlsxProvider().parse_bytes(payload, "bounded.xlsx", {})
    assert [target for _, target in _links(tree)] == ["Sheet!C1", "Sheet!C2", "Sheet!C3"]
    assert "xlsx_dependency_limit" in tree["coverage"]["reasonCodes"]


def test_document_graph_uses_captured_formulas_and_document_scoped_ids(tmp_path):
    """
    Build two copies in tmp_path, then query bounded graphs without any originals.
    """
    project = tmp_path / "project"
    project.mkdir()
    book = Workbook()
    for row in range(1, 180):
        book.active.cell(row, 1).value = row
    book.active["B180"] = "=Data!A1"
    book.active["B181"] = "=42"
    book.create_sheet("Data")["A1"] = 5
    payload = _bytes(book)
    paths = [project / "a.xlsx", project / "b.xlsx"]
    for path in paths:
        path.write_bytes(payload)
    store = DocumentStore(tmp_path / "storage", project, "xlsx")
    try:
        job = store.ensure("workbooks", [path.name for path in paths])
        result = store.wait(job["id"], 15)
        assert result["status"] == "completed", result
        snapshot = result["snapshotId"]
        for path in paths:
            path.unlink()
        graph = store.graph("workbooks", snapshot_id=snapshot)
        by_id = {node["id"]: node for node in graph["nodes"]}
        assert len(by_id) == len(graph["nodes"])
        assert not graph["truncated"]
        assert len(encode(graph).encode()) <= MAX_QUERY_BYTES
        edges = [edge for edge in graph["edges"] if edge.get("kind") == "formula_reference"]
        assert len(edges) == 2
        for edge in edges:
            source, target = by_id[edge["source"]], by_id[edge["target"]]
            assert source["label"] == "Sheet!B180" and source["preview"] == "=Data!A1"
            assert target["label"] == "Data!A1"
            assert source["documentId"] == target["documentId"]
            assert edge["relation"] == "references"
        assert sum(node["label"] == "Sheet!B181" for node in by_id.values()) == 2
        clipped = store.graph("workbooks", snapshot_id=snapshot, max_nodes=2, max_edges=1)
        assert clipped["truncated"]
        assert len(clipped["nodes"]) == 2 and clipped["edges"] == edges[:1]
    finally:
        store.close()
