"""Resolve imported locations against a captured graph without opening any paths."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import islice
import re

from ..source_provenance import _captured_hash, _hash
from .frames import _valid_path
from .junit import FeedbackError, TestCase, safe_path
from .package import MAX_SOURCE_FACTS

MAX_GRAPH_ROWS = 1_000_000
_WINDOWS = re.compile(r"^[a-zA-Z]:/")
_CAPTURED = ("snapshot-captured-source", "snapshot-captured-ast")
_TEST_PATH = re.compile(
    r"(?i:(^|/)(?:__tests__|tests?|specs?|[^/]+\.tests?)/|"
    r"(^|/)test_|[._](?:tests?|spec)\.[^/]+$)|(?:Tests?|Spec)\.[^/]+$"
)


def _positive(value) -> int | None:
    """
    Accept a one-based line or column, excluding booleans and oversized numbers.
    """
    return value if type(value) is int and 0 < value < 1_000_000_000 else None


def _symbol(value: str) -> str:
    """
    Remove the Graphify leading dot and parameter suffix from a reported or captured name.
    """
    if not isinstance(value, str):
        return ""
    return value.partition("(")[0].partition("[")[0].strip().lstrip(".")


def _basename(path: str) -> str:
    """
    Bucket both separators and case variants together before exact path comparison.
    """
    return path.replace("\\", "/").rpartition("/")[2].casefold()


def _name(node: dict) -> str:
    """
    Prefer a lexical member name over a display label or qualified signature.
    """
    member = node.get("memberFacts")
    name = member.get("name") if isinstance(member, dict) else None
    return _symbol(name or node.get("label") or node.get("name")).rpartition(".")[2]


def _scope(nodes: Iterable[dict], basenames: set[str], names: set[str]) -> dict[str, list[dict]]:
    """
    Collect whole candidate files, including hash evidence that precedes the test.

    A fileless test requires a first pass by name. Retain references only for
    one-shot inputs. Never use a prefix of a graph to claim a unique candidate.
    """
    if not names and not basenames:
        return {}
    if not isinstance(nodes, (list, tuple)):
        nodes = list(islice(nodes, MAX_GRAPH_ROWS + 1))
    if len(nodes) > MAX_GRAPH_ROWS:
        raise FeedbackError("source_limit", "Feedback graph exceeds scan budget", 413)
    paths = set()
    if names:
        for node in nodes:
            if isinstance(node, dict) and _name(node) in names:
                path = node.get("file") or node.get("source_file")
                if isinstance(path, str):
                    paths.add(path.replace("\\", "/"))
                    if len(paths) > MAX_SOURCE_FACTS:
                        raise FeedbackError("source_limit", "Feedback candidates exceed scan budget", 413)
    files = defaultdict(list)
    count = 0
    for node in nodes:
        if not isinstance(node, dict):
            continue
        raw = node.get("file") or node.get("source_file")
        if not isinstance(raw, str):
            continue
        path = raw.replace("\\", "/")
        if path not in paths and _basename(path) not in basenames:
            continue
        file = safe_path(path)[0]
        if not file:
            continue
        count += 1
        if count > MAX_SOURCE_FACTS:
            raise FeedbackError("source_limit", "Feedback candidates exceed scan budget", 413)
        files[file].append(node)
    return files


def _file_match(raw: str, candidates: list[str]) -> tuple[str, str | None]:
    """
    Translate a reported path into one safe captured path or a non-disclosing status.

    Compare entire components. An absolute build prefix can be dropped only for
    a full captured suffix. Bare names must be unique even beside a root file.
    """
    if not raw or not _valid_path(raw) or raw.endswith(("/", "\\")):
        return "unsafe", None
    path = raw.replace("\\", "/")
    windows = "\\" in raw or bool(_WINDOWS.match(path))
    absolute = path.startswith("/") or bool(_WINDOWS.match(path))
    path = _WINDOWS.sub("", path).lstrip("/")
    path = safe_path(path)[0]
    if not path:
        return "unsafe", None
    target = path.casefold() if windows else path
    matches = []
    for file in candidates:
        name = file.casefold() if windows else file
        if name == target:
            if not windows and "/" in target:
                return "matched", file
            matches.append(file)
        elif absolute and target.endswith("/" + name):
            matches.append(file)
        elif not absolute and name.endswith("/" + target):
            matches.append(file)
    if not matches:
        return "unmatched", None
    if absolute:
        depth = max(file.count("/") for file in matches)
        if not depth and len(candidates) > 1:
            # A CI directory alone cannot distinguish a root file from its namesake.
            return "ambiguous", None
        matches = [file for file in matches if file.count("/") == depth]
    if len(matches) != 1:
        return "ambiguous", None
    return "matched", matches[0]


def _file_hash(file: str, nodes: list[dict], file_hashes: dict) -> str | None:
    """
    Return a full digest only if all captured hashes for the same file agree.
    """
    digest = _hash(file_hashes.get(file))
    for node in nodes:
        nested, conflict = _captured_hash(node)
        if conflict:
            return None
        review = node.get("reviewDeclaration")
        if isinstance(review, dict) and review.get("sourceKind") in _CAPTURED:
            if review.get("file", file) != file:
                return None
            review_hash = _hash(review.get("sourceHash"))
        else:
            review_hash = None
        for candidate in (nested, review_hash, _hash(node.get("sourceByteHash")), _hash(node.get("sourceHash"))):
            if candidate:
                if digest and candidate != digest:
                    return None
                digest = candidate
    return digest


@dataclass(frozen=True)
class _Declaration:
    """Captured callable, with an optional inclusive range and lexical owner."""

    node: dict
    file: str
    name: str
    owner: str
    line: int
    start: int
    end: int | None

    def matches_owner(self, owner: str) -> bool:
        """
        Compare a reported class or pytest dotted module with the lexical owner.
        """
        if not owner or self.owner == owner:
            return True
        if self.file.endswith(".py"):
            module = self.file[:-3].replace("/", ".")
            qualified = module + "." + self.owner if self.owner else module
            return qualified == owner or qualified.endswith("." + owner)
        return self.owner.endswith("." + owner) or bool(self.owner and owner.endswith("." + self.owner))


def _declaration(node: dict, file: str) -> _Declaration | None:
    """
    Read a callable and its explicit bounds. A class range does not own its methods.
    """
    member = node.get("memberFacts") or {}
    facts = node.get("callableFacts") or {}
    review = node.get("reviewDeclaration") or {}
    if not all(isinstance(item, dict) for item in (member, facts, review)):
        return None
    kind = member.get("kind") or facts.get("kind") or node.get("kind")
    if kind not in ("method", "constructor", "function", "test", "symbol", None):
        return None
    if kind == "symbol" and not (node.get("_callable") or "(" in str(node.get("label", ""))):
        return None
    name = _name(node)
    line = _positive(node.get("line")) or _positive(node.get("source_line"))
    if not line:
        location = re.fullmatch(r"L([1-9][0-9]{0,8})", str(node.get("source_location", "")))
        line = int(location[1]) if location else None
    start, end = line, _positive(node.get("endLine"))
    for source in (review, facts, node.get("declarationFacts")):
        if not isinstance(source, dict) or source.get("sourceKind") not in _CAPTURED:
            continue
        first, last = _positive(source.get("line")), _positive(source.get("endLine"))
        if first and last:
            start, end = first, last
            line = line or first
            break
    if not name or len(name) > 512 or "/" in name or "\\" in name or not name.isprintable():
        return None
    if not line or (end and not start <= line <= end):
        return None
    owner = facts.get("declaringType") or member.get("className") or node.get("className")
    owner = owner or _symbol(node.get("label")).rpartition(".")[0]
    if not isinstance(owner, str) or owner == file:
        owner = ""
    return _Declaration(node, file, name, owner, line, start, end)


def _location(file: str, line: int, digest: str | None, declaration: _Declaration | None,
              is_test: bool) -> dict:
    """
    Keep the reported line distinct from the declaration and withhold uncertain IDs.
    """
    result = {"status": "matched", "file": file, "line": line, "isTest": is_test}
    if not digest:
        return result
    result["sourceHash"] = digest
    if declaration:
        node = declaration.node
        identifier = node.get("id")
        if (isinstance(identifier, str) and 0 < len(identifier) <= 512 and identifier.isprintable()
                and not identifier.startswith(("/", "\\")) and ":/" not in identifier and ":\\" not in identifier
                and not (node.get("reviewDeclaration") or {}).get("ambiguousIdentities")):
            result.update(nodeId=identifier, name=declaration.name, declarationLine=declaration.line)
    return result


def _test(case: TestCase, paths: dict, by_name: dict, hashes: dict) -> dict | None:
    """
    Bind one unambiguous test by name and file or by name and reported class.

    Test line offsets vary across producers. Keep the reported value on the
    original case and navigate to the captured one-based declaration.
    """
    if case.ambiguous or case.path_status == "invalid":
        return None
    file = None
    if case.file:
        _, file = _file_match(case.file, paths.get(_basename(case.file), []))
        if not file:
            return None
    if not file and not case.class_name:
        return None
    prefix, _, name = _symbol(case.name).rpartition(".")
    if prefix and prefix != case.class_name:
        return None
    matches = []
    for item in by_name.get(name, []):
        if (not file or item.file == file) and item.matches_owner(case.class_name):
            matches.append(item)
    if len(matches) == 1:
        item = matches[0]
        if (item.node.get("reviewDeclaration") or {}).get("ambiguousIdentities"):
            return None
        return _location(item.file, item.line, hashes[item.file], item, True)
    return None


def _crosses_declaration(candidate: _Declaration, line: int, siblings: list[_Declaration]) -> bool:
    """
    Reject a name-only match where the file gives evidence for another method.

    An explicit range owns its lines. Even without an end, a later declaration
    in the same scope prevents extending the candidate past that declaration.
    """
    for other in siblings:
        if other is candidate:
            continue
        if other.end and other.start <= line <= other.end:
            return True
        if candidate.owner and other.owner and candidate.owner != other.owner:
            continue
        if candidate.line <= other.start <= line:
            return True
    return False


def _frame(frame: dict, paths: dict, declarations: dict, hashes: dict, test: dict | None) -> dict:
    """
    Resolve a reported frame and retain its TRX origin even for an unmatched path.

    Match only paths, declarations and hashes from the captured graph. The
    optional test identifies its own file. Unresolved entries return a status
    without exposing the raw frame's file.
    """
    raw = frame["file"]
    line = _positive(frame.get("line"))
    status, file = _file_match(raw, paths.get(_basename(raw), []))
    result = {"format": frame["format"], "status": status if line else "unsafe"}
    if frame.get("origin") in ("StackTrace", "Message"):
        result["origin"] = frame["origin"]
    if not file or not line:
        return result
    owner, _, name = _symbol(frame.get("function")).rpartition(".")
    matches = []
    for item in declarations[file]:
        if name and item.name != name:
            continue
        if item.owner and not item.matches_owner(owner):
            continue
        if item.end:
            eligible = item.start <= line <= item.end
        else:
            eligible = line == item.line or (name and line >= item.line and item.matches_owner(owner))
        if eligible:
            matches.append(item)
    # Reject contradictions only after checking uniqueness. Filtering candidates
    # earlier could turn an ambiguous overload into a nearest-method guess.
    declaration = matches[0] if len(matches) == 1 else None
    if declaration and not declaration.end and _crosses_declaration(declaration, line, declarations[file]):
        declaration = None
    is_test = bool((test and test["file"] == file) or _TEST_PATH.search(file)
                   or (declaration and declaration.node.get("testFacts")))
    result.update(_location(file, line, hashes[file], declaration, is_test))
    if _positive(frame.get("column")):
        result["column"] = frame["column"]
    return result


def _focus(stack: list[dict], test: dict | None) -> tuple[dict | None, str]:
    """
    Prefer application frames nearest the exception. Python prints the innermost last.
    """
    order = reversed(stack) if stack and stack[0]["format"] in ("python", "pytest") else stack
    assertion = None
    for frame in order:
        if frame["status"] == "matched":
            if not frame["isTest"]:
                return frame, "non_test_frame"
            assertion = assertion or frame
    if assertion:
        return assertion, "test_frame"
    if test:
        return test, "test_declaration"
    return None, "none"


def resolve_locations(nodes: Iterable[dict], cases: list[TestCase], frames: dict[int, list[dict]],
                      *, file_hashes: dict | None = None) -> dict[int, dict]:
    """
    Return captured source candidates and a heuristic focus by original case index.

    Args:
        nodes: Read-only graph rows from a single pinned snapshot.
        cases: Bounded failure page after the caller checks snapshot and build identity.
        frames: One source per case index in reported order, either the stack or fallback text.
        file_hashes: Optional snapshot metadata keyed by project-relative file.

    Returns:
        Per-case test location, stack and focus. A file match alone proves no call.

    Raises:
        FeedbackError: The graph or candidate scope exceeds the scan budget.
    """
    basenames, names = set(), set()
    for case in cases:
        if case.file:
            basenames.add(_basename(case.file))
        elif case.class_name and not case.ambiguous and case.path_status != "invalid":
            name = _symbol(case.name).rpartition(".")[2]
            if name:
                names.add(name)
        for frame in frames.get(case.index, []):
            basenames.add(_basename(frame["file"]))
    paths, declarations, by_name = defaultdict(list), defaultdict(list), defaultdict(list)
    hashes = {}
    for file, rows in _scope(nodes, basenames, names).items():
        paths[_basename(file)].append(file)
        hashes[file] = _file_hash(file, rows, file_hashes or {})
        for node in rows:
            declaration = _declaration(node, file)
            if declaration:
                declarations[file].append(declaration)
                by_name[declaration.name].append(declaration)

    results = {}
    for case in cases:
        test = _test(case, paths, by_name, hashes)
        stack = [_frame(frame, paths, declarations, hashes, test) for frame in frames.get(case.index, [])]
        focus, reason = _focus(stack, test)
        results[case.index] = {"testLocation": test, "stack": stack, "focus": focus, "focusReason": reason}
    return results
