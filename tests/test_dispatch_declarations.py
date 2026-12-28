"""Соседние проходы C# переиспользуют объявления без общих привязок и бюджетов."""

from copy import deepcopy
from hashlib import sha256

import pytest

from atlas import dispatch_declarations, enrichment_pipeline, interface_source
from atlas.dispatch_declarations import DispatchDeclarations
from atlas.enrichment_chunks import EnrichmentTrees
from atlas.interface_source import SourceModel
from atlas.source_viewer import SnapshotSourceChanged, pin_source_reads
from test_delegate_dispatch import callback_fixture
from test_enrichment_tree_reuse import _without_clocks
from test_interface_dispatch import _add_source


@pytest.mark.parametrize("consume", [False, True])
@pytest.mark.parametrize("tree_budget", [1, 1024 * 1024])
def test_pipeline_reuses_declarations_but_rebinds_missing_methods(tmp_path, monkeypatch, consume, tree_budget):
    """
    Сравнивает все факты конвейера с независимыми проходами при обоих режимах владения.
    """
    graph = callback_fixture(tmp_path)
    graph["nodes"] = [node for node in graph["nodes"] if node["id"] != "Strategy.Run"]
    graph["edges"] = [edge for edge in graph["edges"] if edge["target"] != "Strategy.Run"]
    graph["metadata"]["sourceFileHashes"] = {}
    _add_source(tmp_path, graph, "Calls.cs", """interface IJob { int Run(); }
class Worker : IJob { public int Run() => 1; }
class Caller { int Invoke(IJob job) => job.Run(); }""")
    original = deepcopy(graph)
    scans = []
    scan = SourceModel._scan

    def track_scan(model, file, *args):
        """Считает полные проходы по объявлениям независимо от наличия готового AST."""
        scans.append(file)
        return scan(model, file, *args)

    monkeypatch.setattr(SourceModel, "_scan", track_scan)
    with monkeypatch.context() as control:
        control.setattr(enrichment_pipeline, "DispatchDeclarations", lambda: None)
        expected = enrichment_pipeline.enrich_snapshot(
            deepcopy(graph), tmp_path, consume=consume, trees=EnrichmentTrees(tree_budget),
        )
    assert len(scans) == 10
    scans.clear()
    actual = enrichment_pipeline.enrich_snapshot(graph, tmp_path, consume=consume, trees=EnrichmentTrees(tree_budget))
    assert len(scans) == len(set(scans)) == 5
    assert _without_clocks(actual) == _without_clocks(expected)
    assert actual["metadata"]["interfaceDispatch"]["derivedDispatch"] > 0
    callback, = [edge for edge in actual["edges"] if edge.get("_origin") == "method-group-dispatch"]
    generated = next(node for node in actual["nodes"] if node["id"] == callback["source"])
    assert generated["_origin"] == "csharp-source-structure"
    assert callback["target"] == "Formula.Calculate"
    if not consume:
        assert graph == original


def test_models_keep_separate_raw_owners_and_mutable_fields(tmp_path):
    """
    Меняет ID владельца и метода при тех же исходниках и проверяет изоляцию обеих моделей.
    """
    graph = callback_fixture(tmp_path)
    declarations = DispatchDeclarations()
    first = SourceModel(tmp_path, graph, focus_indexed_receivers=True, declarations=declarations)
    formula = first.definition("Example.Formula")
    formula["fields"]["ghost"] = "int"
    formula["methods"][0]["parameters"][0]["type"] = "bool"
    for node in graph["nodes"]:
        node["id"] = "new:" + node["id"]
    for edge in graph["edges"]:
        edge["source"] = "new:" + edge["source"]
        edge["target"] = "new:" + edge["target"]
    second = SourceModel(tmp_path, graph, declarations=declarations)
    rebound = second.definition("Example.Formula")
    assert rebound["id"] == "new:Formula" and formula["id"] == "Formula"
    method, = rebound["methods"]
    assert method["id"] == "new:Formula.Calculate" and method["owner"] is rebound
    assert method["parameters"][0]["type"] == "int" and rebound["fields"] == {}
    assert formula["methods"][0]["owner"] is formula


def test_imports_are_shared_only_within_the_file_of_one_model(tmp_path):
    """
    Исключает рост числа копий импортов пропорционально числу объявлений файла.
    """
    graph = {"nodes": [], "edges": [], "metadata": {"sourceFileHashes": {}}}
    _add_source(tmp_path, graph, "More.cs", "using System; class A {} class B {}")
    declarations = DispatchDeclarations()
    first = SourceModel(tmp_path, graph, focus_indexed_receivers=True, declarations=declarations)
    second = SourceModel(tmp_path, graph, declarations=declarations)
    left, right = second.types
    assert left["usings"] == ["System"]
    assert left["usings"] is right["usings"]
    assert left["usings"] is not first.types[0]["usings"]


def test_receiver_priority_and_local_caps_select_different_files(tmp_path, monkeypatch):
    """
    Сохраняет независимую очередь файлов при фокусе интерфейсов и достижении бюджета AST.
    """
    graph = {"nodes": [], "edges": [], "metadata": {"sourceFileHashes": {}}}
    contract = _add_source(tmp_path, graph, "Z/IJob.cs", "interface IJob { void Run(int x); }")
    job = _add_source(tmp_path, graph, "Z/Job.cs", """class Job : IJob {
    IJob[] jobs;
    public void Run(int x) { jobs[x].Run(x); }
}""")
    graph["edges"].append({"source": job["Job"], "target": contract["IJob"], "relation": "implements"})
    for index in range(6):
        _add_source(tmp_path, graph, f"A{index}/Noise.cs", f"class Noise{index} {{ int Work() => 1; }}")
    monkeypatch.setattr(interface_source, "MAX_AST_NODES", 70)
    declarations = DispatchDeclarations()
    focused = SourceModel(tmp_path, graph, focus_indexed_receivers=True, declarations=declarations)
    second = SourceModel(tmp_path, graph, declarations=declarations)
    control = SourceModel(tmp_path, graph)
    assert focused.truncated and second.truncated
    assert focused.prefilter_files > 0 and second.prefilter_files == 0
    assert "Z/Job.cs" in focused.files and "Z/Job.cs" not in second.files
    assert list(second.files) == list(control.files)
    assert second.capture_stats() == control.capture_stats()
    assert second.fingerprint == control.fingerprint


@pytest.mark.parametrize("change", ["edit", "range", "ast", "bytes", "syntax"])
def test_fallback_preserves_diagnostics_and_file_budgets(tmp_path, monkeypatch, change):
    """
    Проверяет полный отказ от неподходящей записи и сохранение предупреждений и лимитов.
    """
    path = tmp_path / "A.cs"
    source = b"class A { void Run() {} }"
    path.write_bytes(source[:-3] if change == "syntax" else source)
    graph = {"nodes": [{"file": path.name, "id": "A", "label": "A", "line": 1}], "edges": []}
    declarations = DispatchDeclarations()
    first = SourceModel(tmp_path, graph, focus_indexed_receivers=True, declarations=declarations)
    if change == "edit":
        path.write_bytes(source.replace(b"Run", b"Get"))
        with pytest.raises(SnapshotSourceChanged), pin_source_reads(tmp_path, {path.name: sha256(source).hexdigest()}):
            SourceModel(tmp_path, graph, declarations=declarations)
    elif change == "range":
        locate = dispatch_declarations._locate

        def mismatched_method(root, span):
            """Портит только вторую координату, чтобы исключить частичную публикацию."""
            return None if span[0] == "method_declaration" else locate(root, span)

        monkeypatch.setattr(dispatch_declarations, "_locate", mismatched_method)
    elif change == "ast":
        monkeypatch.setattr(interface_source, "MAX_AST_NODES", first.ast_nodes - 1)
    elif change == "bytes":
        monkeypatch.setattr(interface_source, "MAX_BYTES", first.bytes - 1)
    second = SourceModel(tmp_path, graph, declarations=declarations)
    control = SourceModel(tmp_path, graph)
    assert second.capture_stats() == control.capture_stats()
    assert (second.truncated, second.warnings, second.fingerprint) == (
        control.truncated, control.warnings, control.fingerprint,
    )
    assert [method["name"] for method in second.methods] == [method["name"] for method in control.methods]
    if change in {"bytes", "ast"}:
        assert second.truncated and not second.types
    if change == "syntax":
        assert second.truncated and second.warnings
