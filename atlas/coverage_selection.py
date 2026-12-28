"""Version and filter the source inventory before either transport projects a page."""
import hashlib
import json

LOOPS = {"for", "foreach", "while", "do"}


class CoverageSelection:
    """Request-local view of a finished analysis. Do not retain or mutate its rows."""

    def __init__(self, inventory: dict):
        """Bind the project, snapshot, source facts and all records including the unseen tail."""
        self.inventory = inventory
        self.tests = {row["id"]: row for row in inventory.get("tests", [])}
        digest = hashlib.sha256()
        # Avoid a second serialization of the entire inventory in one contiguous buffer.
        for name, value in sorted(inventory.items()):
            digest.update(json.dumps(name).encode("ascii"))
            if isinstance(value, list):
                digest.update(b"[")
                for start in range(0, len(value), 128):
                    self._update(digest, value[start:start + 128])
                digest.update(b"]")
            else:
                self._update(digest, value)
        self.version = digest.hexdigest()

    @staticmethod
    def _update(digest, value):
        """Use deterministic key order, preserving the order of records in each section."""
        digest.update(json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii"))

    def check_page(self, query: dict) -> str:
        """Reject unversioned or stale continuations and reset the offset after a filter change."""
        supplied = query["analysisId"]
        if query["offset"] and not supplied:
            raise ValueError("Для продолжения нужен analysisId. Начните с offset=0.")
        # Unfiltered conditions also accept the ID returned by the legacy summary.
        stamp = self.version
        filters = (query["section"], query["query"].casefold(), query["kind"], query["runtimeStatus"], query["testKind"])
        if filters not in (("conditions", "", "all", "all", "all"), ("summary", "", "all", "all", "all")):
            key = hashlib.sha256(json.dumps(filters).encode("ascii")).hexdigest()
            stamp += "." + key[:24]
        if supplied is not None and supplied.partition(".")[0] != self.version:
            raise ValueError("Анализ изменился. Начните выборку заново с offset=0; analysisId=" + stamp)
        if supplied != stamp:
            query["offset"] = 0
        return stamp

    def filtered(self, query: dict) -> list:
        """Return references in inventory order, without copying matching evidence."""
        section = query["section"]
        rows = self.inventory.get(section, [])
        if not query["query"] and query["kind"] == query["runtimeStatus"] == query["testKind"] == "all":
            return rows
        return [row for row in rows if matches(row, query, section, self.tests)]


def matches(row: dict, query: dict, section: str, tests: dict) -> bool:
    """Фильтрует source facts; total testKinds важнее representative links при фильтре unit/Gherkin."""
    if query["runtimeStatus"] != "all" and row.get("runtime", {}).get("status", "unknown") != query["runtimeStatus"]:
        return False
    if section == "conditions":
        kind = "loop" if row.get("kind") in LOOPS else "switch" if str(row.get("kind", "")).startswith("switch") else row.get("kind")
        if kind == "conditional":
            kind = "if"
        if query["kind"] != "all" and kind != query["kind"]:
            return False
        requested = query["testKind"]
        if requested != "all":
            counts = row.get("testKinds", {})
            if requested in counts:
                if not isinstance(counts[requested], int) or counts[requested] <= 0:
                    return False
            elif not any(tests.get(link.get("testId"), {}).get("kind") == requested for link in row.get("testLinks", [])):
                return False
        text = [row.get(key, "") for key in ("condition", "methodLabel", "namespace", "file")]
        text.extend(tests.get(link.get("testId"), {}).get("name", "") for link in row.get("testLinks", []))
    else:
        if query["testKind"] != "all" and row.get("kind") != query["testKind"]:
            return False
        text = [row.get(key, "") for key in ("name", "namespace", "file", "feature", "rule")]
        text.extend(step.get("text", "") for step in row.get("steps", []))
    needle = query["query"].casefold()
    return not needle or any(needle in str(value).casefold() for value in text)
