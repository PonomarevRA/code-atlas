"""Keep failure pagination and page-local navigation consistent across HTTP and MCP."""

from ..mcp_response_budget import json_bytes
from .junit import FeedbackError
from .package import MAX_PACKAGE_BYTES


def _page_groups(items):
    """Group only repeated suggested coordinates on the returned page, never infer a common cause."""
    groups = {}
    for item in items:
        focus = item.get("navigation", {}).get("focus")
        if focus and focus.get("file") and focus.get("line"):
            key = (focus["file"], focus["line"])
            groups.setdefault(key, []).append(item["index"])
    repeats = [{"file": file, "line": line, "caseIndexes": indexes}
               for (file, line), indexes in groups.items() if len(indexes) > 1]
    return sorted(repeats, key=lambda entry: -len(entry["caseIndexes"]))


def _reduce_navigation(item):
    """For one oversized failure, drop optional previews before stack entries. Keep focus and nextCall."""
    route = item.get("navigation", {})
    for field in ("testSource", "source"):
        if "lines" in route.get(field, {}):
            route[field] = {"status": "response-budget"}
            return True
    if route.get("stack"):
        route["stack"].pop()
        route["stackTruncated"] = True
        return True
    return False


def fit_page(result, encode=None):
    """Fit one owned response in place, returning the data or its encoded representation.

    An optional encoder returns None when the transport envelope is too large.
    Offsets count failures, not XML rows. Never offer a continuation that cannot advance.
    Raise FeedbackError if even the mandatory evidence exceeds a budget.
    """
    items = result["items"]
    page = result["pagination"]
    while True:
        end = page["offset"] + len(items)
        page["nextOffset"] = end if end < page["total"] else None
        if not items and end < page["total"]:
            raise FeedbackError("feedback_limit", "No failure fits the response budget.", 413)
        result["repeatedLocations"] = _page_groups(items)
        if json_bytes(result) <= MAX_PACKAGE_BYTES:
            output = encode(result) if encode else result
            if output is not None:
                return output
        result["truncated"] = True
        if len(items) > 1:
            items.pop()
        elif not items or not _reduce_navigation(items[0]):
            raise FeedbackError("feedback_limit", "Feedback evidence exceeds response budget.", 413)
