"""Bounded graph discovery and Cobertura evidence, separate from the source inventory."""
from collections import Counter


PROVIDERS = ("native-python", "native-java", "native-csharp", "other", "unknown")
FRAMEWORKS = ("pytest", "unittest.TestCase", "junit", "xunit", "unknown")


def map_status(graph: dict) -> str:
    """Keep an incomplete or unqualified snapshot distinct from the local scan limits."""
    metadata = graph.get("metadata") or {}
    diagnostics = metadata.get("analysisDiagnostics") or {}
    states = {part.get("analysisStatus") for part in (graph, metadata, diagnostics)}
    if "partial" in states or metadata.get("inventoryTruncated") or any(
            part.get("truncated") for part in (graph, metadata, diagnostics)):
        return "partial"
    return "complete" if "complete" in states else "unknown"


def record_candidate(targets: dict, edge: dict, source: dict) -> None:
    """Count each target once. Legacy edges without markers never imply pytest by filename."""
    evidence = edge.get("evidence")
    provider = evidence.get("provider") if isinstance(evidence, dict) else None
    provider = provider or source.get("provider") or "unknown"
    if provider not in PROVIDERS:
        provider = "other"
    marker = edge.get("name")
    if marker in ("unittest.TestCase", "pytest"):
        framework = marker
    elif isinstance(marker, str) and marker.startswith(("junit.", "xunit.")):
        framework = marker.partition(".")[0]
    else:
        framework = "unknown"
    target = edge["target"]
    if target in targets:
        previous_provider, previous_framework = targets[target]
        if provider != previous_provider:
            provider = "unknown"
        if framework != previous_framework:
            framework = "unknown"
    targets[target] = provider, framework


def candidate_summary(targets: dict, graph: dict) -> dict:
    """Summarize the observed test_case targets, including ambiguous and older markers."""
    providers, frameworks = Counter(), Counter()
    for provider, framework in targets.values():
        providers[provider] += 1
        frameworks[framework] += 1
    return {"relation": "test_case", "total": len(targets), "byProvider": dict(providers),
            "byFramework": dict(frameworks), "mapStatus": map_status(graph)}


def runtime_summary(reports: list[dict], conditions: list[dict], incomplete_search: bool) -> dict:
    """Report discovery and condition counters say nothing about any individual test run."""
    states = {report["status"] for report in reports}
    if not reports:
        status = "search-incomplete" if incomplete_search else "not-found"
    elif states == {"rejected"}:
        status = "rejected"
    elif states == {"parsed"} and not incomplete_search:
        status = "parsed"
    else:
        status = "partial"
    known = any(condition["runtime"]["status"] != "unknown" for condition in conditions)
    return {"reportStatus": status, "conditionCoverage": "reported" if known else "unknown",
            "testExecution": "unknown"}
