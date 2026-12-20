"""Check a bounded subset of unresolved Code Tree calls against C# declarations."""

from collections import defaultdict
from hashlib import sha256
from pathlib import Path

from .code_tree_native import MAX_CSHARP_SITES
from .source_viewer import SourceError, _read_regular_file

_MAX_FILES = 64
_MAX_BYTES = 256 * 1024
_MAX_SITES = 512


def _candidates(graph, sites):
    """Group native caller and target ordinals by file and reject different owners."""
    files = defaultdict(list)
    for caller_id, line, column, target_id in sites:
        caller, target = graph["nodes"][caller_id], graph["nodes"][target_id]
        if caller["kind"] != "method" or caller["file"] != target["file"] or caller_id == target_id:
            continue
        owner = caller["qualifiedName"].rpartition(".")[0]
        if not owner or owner != target["qualifiedName"].rpartition(".")[0]:
            continue
        files[caller["file"]].append((caller, line, column, target))
    return files


def _identifier(tree, lines, line, column, name):
    """Match UTF-16 and byte offsets only where an ASCII prefix guarantees agreement."""
    if not 1 <= line <= len(lines) or not 1 <= column <= len(lines[line - 1]):
        return None
    if not lines[line - 1][:column - 1].isascii():
        return None
    start = line - 1, column - 1
    node = tree.descendant_for_point_range(start, (line - 1, column))
    if node and node.type == "identifier" and node.start_point == start and node.text == name.encode():
        return node
    return None


def _static_method(tree, lines, node):
    """Require a static method declaration at the projected CTG name coordinates."""
    identifier = _identifier(tree, lines, node["line"], node["column"], node["name"])
    if identifier is None or identifier.parent.type != "method_declaration":
        return None
    method = identifier.parent
    if method.child_by_field_name("name") != identifier:
        return None
    modifiers = {part.text for part in method.named_children if part.type == "modifier"}
    return method if b"static" in modifiers and b"partial" not in modifiers else None


def _unique_target(method, target, name):
    """Reject inherited or partial classes, overloads, nested scopes and local shadowing."""
    body = method.parent
    if body.type != "declaration_list" or body != target.parent:
        return False
    owner = body.parent
    if owner.type != "class_declaration" or owner.parent.type not in {"compilation_unit", "declaration_list"}:
        return False
    if owner.parent.type == "declaration_list" and owner.parent.parent.type != "namespace_declaration":
        return False
    for child in owner.named_children:
        if child.type in {"base_list", "type_parameter_list"}:
            return False
        if child.type == "modifier" and child.text == b"partial":
            return False
    for member in body.named_children:
        identifier = member.child_by_field_name("name")
        if member != target and identifier and identifier.text.lstrip(b"@") == name:
            return False
    # A local function or delegate may shadow the class method throughout the block.
    # Allow repeated direct invocations but abstain on any other use of this name.
    pending = [method]
    while pending:
        item = pending.pop()
        if item.type == "identifier" and item.text.lstrip(b"@") == name:
            if item.parent.type != "invocation_expression" or item.parent.child_by_field_name("function") != item:
                return False
        if item.type == "identifier" and item.text == b"dynamic":
            return False
        pending.extend(item.named_children)
    return True


def _arity(target, invocation):
    """Accept positional calls with ordinary fixed parameters that mention each type variable."""
    generic = target.child_by_field_name("type_parameters")
    if not generic:
        return None
    parameters = target.child_by_field_name("parameters").named_children
    arguments = invocation.child_by_field_name("arguments").named_children
    if not parameters or len(parameters) != len(arguments):
        return None
    type_names = set()
    for param, arg in zip(parameters, arguments):
        if (param.type != "parameter" or param.child_count != 2 or arg.type != "argument"
                or arg.child_count != 1 or not param.child_by_field_name("type")):
            return None
        pending = [param.child_by_field_name("type")]
        while pending:
            part = pending.pop()
            if part.type == "identifier":
                type_names.add(part.text)
            pending.extend(part.named_children)
    for parameter in generic.named_children:
        if parameter.type != "type_parameter" or parameter.child_by_field_name("name").text not in type_names:
            return None
    return len(arguments)


def _resolve(tree, lines, site):
    """Require an unqualified invocation statement directly inside the verified caller."""
    caller, line, column, target = site
    identifier = _identifier(tree, lines, line, column, target["name"])
    if identifier is None or identifier.parent.type != "invocation_expression":
        return None
    invocation = identifier.parent
    if invocation.child_by_field_name("function") != identifier or invocation.parent.type != "expression_statement":
        return None
    enclosing = invocation.parent.parent
    while enclosing.type in {"block", "foreach_statement", "if_statement", "for_statement", "while_statement"}:
        enclosing = enclosing.parent
    method = _static_method(tree, lines, caller)
    if not method or enclosing != method:
        return None
    declaration = _static_method(tree, lines, target)
    if not declaration or not _unique_target(method, declaration, identifier.text):
        return None
    arity = _arity(declaration, invocation)
    if arity is None:
        return None
    return {
        "source": caller["id"], "target": target["id"], "relation": "calls",
        "source_file": caller["file"], "source_location": f"L{line}", "column": column,
        "confidence": "INFERRED",
        "evidence": {"kind": "csharp-static-generic", "argumentCount": arity, "runtimeSelectionKnown": False},
    }


def enrich_csharp_generics(graph, root, hashes, sites):
    """
    Append inferred C# calls only for matching source bytes, retaining the native counts.

    Each site holds native caller and target ordinals plus a one-based line and
    column. Read files below root only when their digest matches hashes. These
    checks establish a lexical candidate without proving type conversions.
    """
    files = _candidates(graph, sites)
    if not files:
        return
    stats = {"candidateSites": sum(map(len, files.values())), "checkedFiles": 0, "recoveredCalls": 0,
             "truncated": len(files) > _MAX_FILES or len(sites) >= MAX_CSHARP_SITES}
    graph["metadata"]["csharpGenerics"] = stats
    try:
        import tree_sitter_c_sharp
        from tree_sitter import Language, Parser
        parser = Parser(Language(tree_sitter_c_sharp.language()))
    except (ImportError, TypeError, ValueError):
        stats["parserUnavailable"] = True
        return
    remaining = _MAX_SITES
    recovered = {}
    for file in list(files)[:_MAX_FILES]:
        if not remaining:
            break
        try:
            data = _read_regular_file(root, Path(file), _MAX_BYTES)
        except (SourceError, OSError):
            continue
        if sha256(data).hexdigest() != hashes.get(file) or b"\\u" in data or b"\\U" in data or b"#if" in data:
            continue
        tree = parser.parse(data).root_node
        if tree.has_error:
            continue
        stats["checkedFiles"] += 1
        lines = data.split(b"\n")
        for site in files[file][:remaining]:
            remaining -= 1
            edge = _resolve(tree, lines, site)
            if edge:
                recovered[edge["source"], edge["source_location"], edge["column"]] = edge
    stats["truncated"] |= stats["candidateSites"] > _MAX_SITES
    if not recovered:
        return
    # Existing native or enriched calls take precedence, even on a repeated pass.
    for edge in graph["edges"]:
        if edge["relation"] == "calls":
            recovered.pop((edge["source"], edge["source_location"], edge.get("column")), None)
    graph["edges"].extend(recovered.values())
    stats["recoveredCalls"] = len(recovered)
    graph["metadata"]["edgeCount"] = len(graph["edges"])
