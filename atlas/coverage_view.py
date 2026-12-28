"""The two lists on the coverage page share one inventory and one immutable snapshot."""
from pydantic import BaseModel, ConfigDict, Field

from .coverage_selection import CoverageSelection
from .test_coverage_mcp import validate_coverage_query

PAGE_SIZE = 50
SYMBOL_PAGE_SIZE = 240
MAX_ORDER_KEYS = 8000


class CoverageViewInput(BaseModel):
    """Browser bookmarks use page numbers. A live continuation also supplies analysisId."""
    model_config = ConfigDict(strict=True, extra="forbid")
    query: str = Field(default="", max_length=500)
    kind: str = "all"
    runtimeStatus: str = "all"
    testKind: str = "all"
    conditionPage: int = Field(default=0, ge=0, le=100000)
    testPage: int = Field(default=0, ge=0, le=100000)
    conditionId: str | None = Field(default=None, max_length=1024)
    testId: str | None = Field(default=None, max_length=1024)
    analysisId: str | None = Field(default=None, min_length=1, max_length=128)

    def filters(self, section):
        """Match the MCP filters without applying condition kinds to test declarations."""
        return validate_coverage_query(section=section, query=self.query, kind=self.kind,
                                       runtimeStatus=self.runtimeStatus, testKind=self.testKind,
                                       analysisId=self.analysisId)


def _window(rows, page, selected):
    """Resolve a deep link against matches, keeping the two lists independently pageable."""
    if selected:
        for index, row in enumerate(rows):
            if row["id"] == selected:
                page = index // PAGE_SIZE
                break
    page = min(page, max(0, (len(rows) - 1) // PAGE_SIZE))
    start = page * PAGE_SIZE
    return rows[start:start + PAGE_SIZE], {"total": len(rows), "page": page}


def _targets(graph, scope, conditions, tests):
    """Project only the symbols reachable from the visible lists and their evidence."""
    ids = {scope.get("nodeId")}
    ids.update(row.get("nodeId") for row in tests)
    for condition in conditions:
        ids.add(condition.get("ownerNodeId"))
        for link in condition.get("testLinks", []):
            for field in ("path", "pathPrefix", "pathSuffix"):
                ids.update(link.get(field) or [])
    ids.discard(None)
    if not ids:
        return [], [], False
    fields = ("id", "file", "codeProjectId", "label", "kind", "_callable")
    nodes = [{k: n[k] for k in fields if k in n} for n in graph["nodes"] if n.get("id") in ids]
    # The architecture page sorts by browser locale. Send sort keys only for files
    # spanning multiple symbol pages, never full sibling records or arbitrary edges.
    groups = {(n.get("codeProjectId"), n.get("file")): [] for n in nodes}
    count = 0
    for node in graph["nodes"]:
        group = groups.get((node.get("codeProjectId"), node.get("file")))
        if group is not None:
            if count >= MAX_ORDER_KEYS:
                return nodes, [], True
            group.append(node)
            count += 1
    keys = []
    for group in groups.values():
        if len(group) > SYMBOL_PAGE_SIZE:
            for node in group:
                if node["id"] not in ids:
                    keys.append({k: node[k] for k in fields[:4] if k in node})
    return nodes, keys, False


def project_coverage_view(inventory, graph, view):
    """Filter before slicing. Linked tests remain available without polluting the list."""
    source = CoverageSelection(inventory)
    condition_filter = view.filters("conditions")
    stamp = source.check_page(condition_filter)
    reset = view.analysisId is not None and view.analysisId != stamp
    matching_conditions = source.filtered(condition_filter)
    matching_tests = source.filtered(view.filters("tests"))
    # MCP detail IDs outrank incompatible filters, including in older bookmarks.
    # A missing ID must stay missing instead of silently selecting another row.
    cleared = False
    if not reset:
        for section, matches, target in (("conditions", matching_conditions, view.conditionId),
                                         ("tests", matching_tests, view.testId)):
            if not target or any(row["id"] == target for row in matches):
                continue
            if any(row["id"] == target for row in inventory[section]):
                matching_conditions = inventory["conditions"]
                matching_tests = inventory["tests"]
                stamp = source.version
                cleared = True
                break
    conditions, left = _window(matching_conditions, 0 if reset or cleared else view.conditionPage,
                               None if reset else view.conditionId)
    tests, right = _window(matching_tests, 0 if reset or cleared else view.testPage,
                           None if reset else view.testId)
    visible = {test["id"] for test in tests}
    linked = {link["testId"] for row in conditions for link in row.get("testLinks", [])}
    evidence = [test for key, test in source.tests.items() if key in linked and key not in visible]
    nodes, keys, omitted = _targets(graph, inventory["scope"], conditions, tests + evidence)
    files = {row["file"] for row in conditions + tests + evidence if row.get("file")}
    facts = [fact for fact in inventory["sourceFacts"] if fact["file"] in files]
    result = {k: v for k, v in inventory.items()
              if k not in {"conditions", "tests", "sourceFacts", "namespaces", "methods"}}
    result.update(conditions=conditions, tests=tests, linkedTests=evidence, sourceFacts=facts,
                  analysisId=stamp, selection=dict(conditions=left, tests=right, pageSize=PAGE_SIZE,
                                                  nodes=nodes, orderKeys=keys, orderOmitted=omitted))
    if cleared:
        result['selection']['filtersCleared'] = True
    return result
