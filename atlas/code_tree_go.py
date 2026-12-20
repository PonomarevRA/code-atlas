"""Restore omitted package-level Go functions returning a function in pilot graphs."""

from collections import Counter
from hashlib import sha256
from pathlib import Path
import re

from .member_declarations import method_parameters
from .member_schema import member_id
from .source_viewer import SourceError, _read_regular_file

_MAX_BYTES = 1024 * 1024
_MAX_FILES = 12
_MAX_FACTORIES = 32
_MAX_CALLS = 2048
_HEADER = re.compile(rb"(?m)^(?:func [a-zA-Z_]\w*\([^{}\r\n]*)?\) func\(")


def may_have_go_factories(data):
    """
    Screen a Go file's existing bytes for single-line or wrapped function signatures.

    A match only schedules parsing. Strings and comments cannot supply facts.
    """
    return len(data) <= _MAX_BYTES and b") func(" in data and _HEADER.search(data) is not None


def _position(identifier, lines):
    """
    Return one-based coordinates when byte and UTF-16 columns coincide on this line.
    """
    row, col = identifier.start_point
    if lines[row][:col].isascii():
        return row + 1, col + 1
    return None


def _declaration(ast, data, file, digest):
    """
    Return a Go factory declaration with the same ID as the Atlas member pass.

    Use the verified source data and digest for this file. Reject generic and
    variadic declarations, which need additional argument binding rules.
    """
    result = ast.child_by_field_name("result")
    if not result or result.type != "function_type" or ast.child_by_field_name("type_parameters"):
        return None
    name = ast.child_by_field_name("name")
    if not re.fullmatch(rb"[a-zA-Z_]\w*", name.text) or name.text in {b"_", b"init"}:
        return None
    arity = 0
    for param in ast.child_by_field_name("parameters").named_children:
        if param.type != "parameter_declaration":
            return None
        arity += max(1, len(param.children_by_field_name("name")))
    label = name.text.decode()
    parameters = method_parameters(ast, data)
    identifier = member_id("go", file, "<module>", "method", label, parameters)
    return {
        "id": identifier, "kind": "function", "name": label, "label": label + "()",
        "signature": label + parameters, "qualifiedName": label, "file": file,
        "line": name.start_point.row + 1, "column": name.start_point.column + 1,
        "file_type": "code", "_callable": True, "_origin": "source-members",
        "provider": "atlas-go-ast", "sourceHash": digest, "sourceKind": "snapshot-captured-source",
    }, arity


def _direct_sites(caller, spelling, arity, lines, stats):
    """
    Find bare calls with the expected spelling and arity in one AST caller.

    A non-call occurrence, including a local binding or parameter, disqualifies
    the caller. A closure's calls never belong to its enclosing declaration.
    Use lines for coordinates and mark stats truncated for oversized candidates.
    """
    positions = []
    for index, match in enumerate(spelling.finditer(caller.text)):
        # Do not retain a prefix before ruling out a later shadowing declaration.
        if index >= _MAX_CALLS:
            stats["truncated"] = True
            return []
        start, end = caller.start_byte + match.start(), caller.start_byte + match.end()
        name = caller.descendant_for_byte_range(start, end)
        call = name.parent
        if name.type != "identifier" or name.text != match.group() or call.type != "call_expression":
            return []
        if call.child_by_field_name("function") != name:
            return []
        if len(call.child_by_field_name("arguments").named_children) != arity:
            return []
        parent = call.parent
        while parent != caller and parent.type != "func_literal":
            parent = parent.parent
        if parent == caller:
            position = _position(name, lines)
            if position:
                positions.append(position)
    return positions


def _factory_calls(tree, lines, anchors, target, arity, stats):
    """
    Yield direct calls to target in declaration order from callers with known anchors.

    Match each caller by the name and coordinates recorded in lines. Check arity
    before publishing a call and propagate truncation to the snapshot stats.
    """
    token = target["name"].encode()
    spelling = re.compile(rb"\b" + token + rb"\b")
    for caller in tree.named_children:
        if caller.type not in {"function_declaration", "method_declaration"} or token not in caller.text:
            continue
        name = caller.child_by_field_name("name")
        position = _position(name, lines)
        source = anchors.get((*position, name.text.decode())) if position else None
        if not source:
            continue
        for line, column in _direct_sites(caller, spelling, arity, lines, stats):
            yield {
                "source": source, "target": target["id"], "relation": "calls",
                "source_file": target["file"], "source_location": f"L{line}", "column": column,
                "confidence": "INFERRED",
                "evidence": {"kind": "go-file-function", "runtimeSelectionKnown": False},
            }


def _recover_file(graph, file, raw, data, tree, digest, pending, stats):
    """
    Append missing Go declarations to graph and queue possible calls in pending.

    Match tree declarations to raw records for file and its verified data digest.
    Respect the snapshot-wide recovery limits in stats.
    """
    files = [n for n in raw if n["kind"] == "file"]
    if len(files) != 1:
        return
    names = {n["name"] for n in raw}
    anchors = {(n["line"], n["column"], n["name"]): n["id"] for n in raw
               if n["kind"] in {"method", "function"}}
    functions = [c for c in tree.named_children if c.type == "function_declaration"]
    counts = Counter(c.child_by_field_name("name").text for c in functions)
    lines = data.split(b"\n")
    for function in functions:
        token = function.child_by_field_name("name")
        if token.text.decode() in names or counts[token.text] != 1:
            continue
        factory = _declaration(function, data, file, digest)
        if not factory or not _position(token, lines):
            continue
        if stats["addedNodes"] >= _MAX_FACTORIES:
            stats["truncated"] = True
            return
        target, arity = factory
        graph["nodes"].append(target)
        graph["edges"].append({
            "source": files[0]["id"], "target": target["id"], "relation": "defines",
            "source_location": f"L{target['line']}", "confidence": "EXTRACTED",
            "evidence": {"kind": "go-function-declaration"},
        })
        stats["addedNodes"] += 1
        for call in _factory_calls(tree, lines, anchors, target, arity, stats):
            if len(pending) >= _MAX_CALLS:
                stats["truncated"] = True
                return
            pending[file, call["source_location"], call["column"]] = call


def enrich_go_factories(graph, root, hashes, files):
    """
    Enrich a fresh pilot graph from bounded candidate files below root.

    Verify source hashes before parsing. Native counts and unresolved sites stay
    intact. Report added declarations and calls separately in graph metadata.
    """
    if not files:
        return
    stats = {"checkedFiles": 0, "addedNodes": 0, "recoveredCalls": 0, "truncated": len(files) > _MAX_FILES}
    graph["metadata"]["goFactories"] = stats
    try:
        import tree_sitter_go
        from tree_sitter import Language, Parser
        parser = Parser(Language(tree_sitter_go.language()))
    except (ImportError, ValueError, TypeError):
        stats["parserUnavailable"] = True
        return
    by_file = {file: [] for file in files[:_MAX_FILES]}
    for node in graph["nodes"]:
        if node["file"] in by_file:
            by_file[node["file"]].append(node)
    pending = {}
    for file, raw in by_file.items():
        try:
            data = _read_regular_file(root, Path(file), _MAX_BYTES)
        except (SourceError, OSError):
            continue
        digest = sha256(data).hexdigest()
        if digest != hashes.get(file):
            continue
        tree = parser.parse(data).root_node
        if tree.has_error:
            continue
        stats["checkedFiles"] += 1
        _recover_file(graph, file, raw, data, tree, digest, pending, stats)
    # Keep only the bounded proposals in memory, even for large native graphs.
    if pending:
        for edge in graph["edges"]:
            if edge["relation"] == "calls" and edge.get("source_file") in by_file:
                pending.pop((edge["source_file"], edge["source_location"], edge["column"]), None)
        graph["edges"].extend(pending.values())
        stats["recoveredCalls"] = len(pending)
    graph["metadata"].update(nodeCount=len(graph["nodes"]), edgeCount=len(graph["edges"]))
