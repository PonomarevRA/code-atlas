"""Компактная проекция результатов поиска без изменения идентичности снимка."""


def first_page_limit(limit, compact, explore):
    """Start ordinary compact MCP searches with five candidates unless the caller chose a limit."""
    if compact and not explore and limit is None:
        return 5
    return limit


def compact_checkout_search(result, detail_tool="describe_checkout_node"):
    """Сохраняет идентичность и границы покрытия, указывая инструмент подробностей."""
    if not isinstance(result.get("nodes"), list):
        return result
    keep = ("projectId", "checkoutSessionId", "temporary", "snapshotId", "analysisStatus", "errorCount",
            "coverage", "sourceFileCount", "processedFileCount", "failedFileCount",
            "excludedDataCount", "total", "truncated", "warning", "freshness", "literalSearch")
    compact = {key: result[key] for key in keep if key in result}
    context = result.get("analysisContext")
    if isinstance(context, dict):
        compact["analysisContext"] = {key: context[key] for key in
                                      ("version", "fingerprint", "status", "sourceKind", "truncated")
                                      if key in context}
        compact["analysisContext"]["detailsOmitted"] = True
    compact["nodes"] = []
    for node in result.get("nodes", []):
        compact["nodes"].append({key: node[key] for key in ("id", "label", "kind", "file", "line",
                                                           "matchReason", "candidateForControl", "candidateRoute",
                                                           "matchLine", "matchKind", "matchColumn", "binding")
                                 if key in node})
    compact["projection"] = {"mode": "compact", "nodeDetailsOmitted": True,
                             "next": detail_tool}
    return compact
