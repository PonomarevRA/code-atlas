"""Recover a narrow subset of ambiguous Java calls in the Code Tree pilot."""

from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path
import re

from .source_viewer import SourceError, _read_regular_file

_MAX_FILES = 64
_MAX_BYTES = 256 * 1024
_MAX_SITES = 512
_TYPE = re.compile(rb"[a-zA-Z_$][a-zA-Z0-9_$]*(?:\[\])*")


def _nested_sites(graph, sites):
    """
    Yield ambiguous sites paired with exactly one later call on the same line.

    Each site is a caller ordinal, line, column and name. Exclude multiple resolved
    calls on one line so an unrelated or already recovered edge cannot be reused.
    """
    pending = {}
    for ordinal, line, column, name in sites:
        caller = graph["nodes"][ordinal]
        if caller["provider"] == "native-java" and caller["kind"] == "method":
            key = caller["id"], f"L{line}"
            pending[key] = None if key in pending else (caller, line, column, name)
    if not pending:
        return
    resolved = {}
    for edge in graph["edges"]:
        if edge["relation"] != "calls":
            continue
        key = edge["source"], edge["source_location"]
        if key in pending:
            resolved[key] = None if key in resolved else edge
    for key, site in pending.items():
        edge = resolved.get(key)
        if site and edge and edge["column"] > site[2]:
            yield site, edge


def _candidate_files(graph, sites):
    """
    Group possible nested sites by file before charging the AST budget.

    Require a producer in the caller's class and two local one-argument overloads.
    Native signatures supply arity only. The parser still verifies types and scope.
    """
    possible = []
    needed = set()
    producers = {}
    for site, edge in _nested_sites(graph, sites):
        caller, _, _, name = site
        owner = caller["qualifiedName"].rpartition(".")[0]
        if owner:
            scope = caller["file"], owner
            possible.append((scope, site, edge))
            needed.add((scope, name))
            producers[edge["target"]] = None
    if not possible:
        return {}

    overloads = Counter()
    for node in graph["nodes"]:
        if node["provider"] != "native-java" or node["kind"] != "method":
            continue
        owner, _, name = node["qualifiedName"].rpartition(".")
        scope = node["file"], owner
        if node["id"] in producers:
            producers[node["id"]] = scope
        if (scope, name) in needed and node["signature"].endswith("(1)"):
            overloads[scope, name] += 1
    files = defaultdict(list)
    for scope, site, edge in possible:
        if producers[edge["target"]] == scope and overloads[scope, site[3]] >= 2:
            files[scope[0]].append((*site, edge))
    return files


def _static_parameters(method):
    """
    Return parameter names and exact type spellings for a simple static method.

    Abstain on generic declarations, varargs, complex types and trailing array
    dimensions, which require more than a direct type comparison.
    """
    if method.child_by_field_name("type_parameters") or method.child_by_field_name("dimensions"):
        return None
    modifiers = method.named_children[0]
    if modifiers.type != "modifiers" or not any(token.type == "static" for token in modifiers.children):
        return None
    parameters = {}
    for param in method.child_by_field_name("parameters").named_children:
        if param.type != "formal_parameter" or param.child_by_field_name("dimensions"):
            return None
        kind = param.child_by_field_name("type").text
        name = param.child_by_field_name("name").text
        if not _TYPE.fullmatch(kind) or name in parameters:
            return None
        parameters[name] = kind
    return parameters


def _match(methods, name, types):
    """
    Return a single static declaration named name with exactly the given parameter types.

    Reject unsupported overloads of that name, even if the other types appear unique.
    """
    found = None
    for method in methods:
        if method.type != "method_declaration" or method.child_by_field_name("name").text != name:
            continue
        params = _static_parameters(method)
        if params is None:
            return None
        if list(params.values()) == types:
            if found is not None:
                return None
            found = method
    return found


def _position(identifier, lines):
    """
    Convert an identifier's byte coordinates to CTG coordinates on ASCII prefixes only.

    The byte and UTF-16 columns coincide in this subset. Skip all other prefixes.
    """
    row, col = identifier.start_point
    if not lines[row][:col].isascii():
        return None
    return row + 1, col + 1


def _nested_return(tree, lines, line, column, name):
    """
    Locate an unqualified return of the form outer(inner(...)) at an ambiguous site.

    Require exact one-based line, column and name, and a top-level class without
    inheritance. Reject nested classes, lambdas and expressions with receivers.
    """
    if not 1 <= line <= len(lines) or not 1 <= column <= len(lines[line - 1]):
        return None
    point = line - 1, column - 1
    identifier = tree.descendant_for_point_range(point, (line - 1, column))
    if identifier.type != "identifier" or identifier.text != name.encode():
        return None
    if _position(identifier, lines) != (line, column):
        return None
    outer = identifier.parent
    if outer.type != "method_invocation" or outer.parent.type != "return_statement":
        return None
    arguments = outer.child_by_field_name("arguments").named_children
    if len(arguments) != 1 or arguments[0].type != "method_invocation":
        return None
    inner = arguments[0]
    for call in (outer, inner):
        if call.child_by_field_name("object") or call.child_by_field_name("type_arguments"):
            return None
    caller = outer.parent.parent
    while caller.type in {"if_statement", "block"}:
        caller = caller.parent
    if caller.type != "method_declaration" or caller.parent.type != "class_body":
        return None
    owner = caller.parent.parent
    if owner.type != "class_declaration" or owner.parent != tree:
        return None
    if any(owner.child_by_field_name(field) for field in ("superclass", "interfaces", "type_parameters")):
        return None
    return caller, inner


def _producer(method, inner):
    """
    Resolve the inner call using only forwarded parameters of its static caller method.

    A local expression might require Java's type inference or select a different
    overload, so return no declaration if any argument is not a formal parameter.
    """
    params = _static_parameters(method)
    if params is None:
        return None
    types = []
    for arg in inner.child_by_field_name("arguments").named_children:
        if arg.type != "identifier" or arg.text not in params:
            return None
        types.append(params[arg.text])
    return _match(method.parent.named_children, inner.child_by_field_name("name").text, types)


def _resolve(tree, lines, declarations, site):
    """
    Verify an inner CTG call and match its static return type to one outer overload.

    Return an inferred Atlas edge only when the AST caller and both declarations
    agree with the file's projected nodes and exact coordinates.
    """
    caller, line, column, name, nested = site
    match = _nested_return(tree, lines, line, column, name)
    if not match:
        return None
    method, inner = match
    caller_position = _position(method.child_by_field_name("name"), lines)
    if declarations.get(caller_position) != caller["id"]:
        return None
    if _position(inner.child_by_field_name("name"), lines) != (line, nested["column"]):
        return None
    producer = _producer(method, inner)
    if not producer:
        return None
    producer_position = _position(producer.child_by_field_name("name"), lines)
    if declarations.get(producer_position) != nested["target"]:
        return None
    result = producer.child_by_field_name("type").text
    target = _match(method.parent.named_children, name.encode(), [result])
    if not target:
        return None
    target_id = declarations.get(_position(target.child_by_field_name("name"), lines))
    if not target_id:
        return None
    return {
        "source": caller["id"], "target": target_id, "relation": "calls",
        "source_file": caller["file"], "source_location": f"L{line}", "column": column,
        "confidence": "INFERRED",
        "evidence": {"kind": "java-static-return-type", "runtimeSelectionKnown": False,
                     "innerTarget": nested["target"], "argumentType": result.decode("ascii")},
    }


def _parse_source(parser, root, file, digest):
    """
    Return a Java tree and its byte lines for a matching file below root.

    Skip Java Unicode escapes, which change token positions before lexing, and
    static imports, whose overload sets the local parser cannot inspect.
    """
    try:
        data = _read_regular_file(root, Path(file), _MAX_BYTES)
    except (SourceError, OSError):
        return None
    if sha256(data).hexdigest() != digest or b"\\u" in data:
        return None
    tree = parser.parse(data).root_node
    if tree.has_error:
        return None
    for declaration in tree.named_children:
        if declaration.type == "import_declaration" and any(t.type == "static" for t in declaration.children):
            return None
    return tree, data.split(b"\n")


def enrich_java_overloads(graph, root, hashes, sites):
    """
    Append verified inferred calls to a pilot graph without changing native counts.

    Read bounded files below root only when their digests match hashes. The sites
    iterable carries ambiguous Java calls from the same CTG in native ordinal order.
    Optional parser absence, stale sources and unsupported syntax leave sites unresolved.
    """
    candidates = _candidate_files(graph, sites)
    if not candidates:
        return
    stats = {"candidateSites": sum(map(len, candidates.values())), "checkedFiles": 0, "recoveredCalls": 0}
    graph["metadata"]["javaOverloads"] = stats
    try:
        import tree_sitter_java
        from tree_sitter import Language, Parser
        parser = Parser(Language(tree_sitter_java.language()))
    except (ImportError, ValueError, TypeError):
        stats["parserUnavailable"] = True
        return
    files = list(candidates)[:_MAX_FILES]
    declarations = {file: {} for file in files}
    for node in graph["nodes"]:
        if node["file"] in declarations and node["kind"] == "method" and node["provider"] == "native-java":
            declarations[node["file"]][node["line"], node["column"]] = node["id"]
    remaining = _MAX_SITES
    for file in files:
        if not remaining:
            break
        parsed = _parse_source(parser, root, file, hashes.get(file))
        if not parsed:
            continue
        stats["checkedFiles"] += 1
        tree, lines = parsed
        for site in candidates[file][:remaining]:
            remaining -= 1
            edge = _resolve(tree, lines, declarations[file], site)
            if edge:
                graph["edges"].append(edge)
                stats["recoveredCalls"] += 1
    stats["truncated"] = len(files) < len(candidates) or stats["candidateSites"] > _MAX_SITES
    graph["metadata"]["edgeCount"] = len(graph["edges"])
