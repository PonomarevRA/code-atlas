"""Translate directed Code Tree exports into Atlas declarations and call sites."""

from collections import Counter
from collections.abc import Iterable
from hashlib import sha256
import json

_TYPES = {"class", "interface", "struct", "record", "enum", "trait", "contract", "library"}
_METHODS = {"method", "constructor", "destructor", "operator"}
_CALLABLES = _METHODS | {"function", "local_function", "procedure"}


def load_export(payload: bytes | bytearray) -> dict:
    """Decode for projection only. Intern repeated paths and endpoints within this export."""
    strings = {}

    def compact(row):
        """Release unresolved site details per node, retaining their exact count."""
        if "source" in row and "target" in row:
            fields = ("source", "target", "evidence", "relation", "reason")
        elif "id" in row and "file" in row:
            if isinstance(row.get("unresolved"), list):
                # The canonical CTG keeps each site. Atlas reads only the count,
                # so discard per-site dicts before decoding the rest of the file.
                row["unresolved"] = [None] * len(row["unresolved"])
            fields = ("id", "file", "provider", "kind")
        else:
            return row
        for field in fields:
            value = row.get(field)
            if isinstance(value, str):
                row[field] = strings.setdefault(value, value)
        return row

    data = json.loads(payload, object_hook=compact)
    if not isinstance(data, dict):
        raise ValueError("Expected Code Tree graph object")
    return data


def _text(item: dict, field: str) -> str:
    """Require nonempty names and references before building any indexes."""
    value = item.get(field)
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError(f"Invalid Code Tree {field}")
    return value


def _position(item: dict) -> tuple[int, int]:
    """Preserve the one-based line and UTF-16 column of a declaration or site."""
    line, column = item.get("line"), item.get("column")
    if type(line) is not int or type(column) is not int or line < 1 or column < 1:
        raise ValueError("Invalid Code Tree coordinates")
    return line, column


def _declaration(item: dict, occurrences: Counter) -> dict:
    """
    Map a CTG item to an Atlas declaration with a line-independent identity.

    Args:
        item: Native declaration with one-based coordinates and a relative path.
        occurrences: Per-export counter updated to distinguish repeated signatures.
    Returns:
        A new declaration carrying both native and Atlas identifiers.
    Raises:
        ValueError: Invalid fields, coordinates or unsafe relative path.
    """
    if not isinstance(item, dict):
        raise ValueError("Invalid Code Tree declaration")
    file, name = _text(item, "file"), _text(item, "name")
    if "\\" in file or ":" in file or any(part in {"", ".", ".."} for part in file.split("/")):
        raise ValueError("Expected relative Code Tree file")
    line, column = _position(item)
    kind, provider = _text(item, "kind"), _text(item, "provider")
    signature = item.get("signature")
    if not isinstance(signature, str) or "\x00" in signature:
        raise ValueError("Invalid Code Tree signature")
    identity = "\x00".join((file, provider, kind, name, signature))
    ordinal = occurrences[identity]
    occurrences[identity] += 1
    identifier = "ct:" + sha256(f"{identity}\x00{ordinal}".encode()).hexdigest()[:24]
    anchor = kind in {"module", "project", "file"} and name == file
    callable_ = kind in _CALLABLES
    label = file.rsplit("/", 1)[-1] if anchor else name
    if callable_:
        label = ("." if kind in _METHODS else "") + name + "()"
    qualified = signature.partition("(")[0] or name
    if provider == "native-csharp" and kind == "method" and "<" in qualified:
        # Generic parameters may carry attributes with their own parentheses.
        # Keep them in the identity, but match ownership on the method name.
        stem = qualified.partition("<")[0]
        if stem.endswith("." + name) and ">(" in signature:
            qualified = stem
    node = {
        "id": identifier, "codeTreeId": _text(item, "id"), "provider": provider,
        "label": label, "kind": "file" if anchor else kind, "name": name,
        "signature": signature, "qualifiedName": qualified,
        "file": file, "line": line, "column": column,
        "file_type": "code",
        "community": None, "description": "",
    }
    if anchor:
        node["codeTreeKind"] = kind
    if callable_ or kind in _TYPES:
        node["_callable"] = True
    if kind in _TYPES:
        node["_callable_class"] = True
    if "unresolved" in item:
        if not isinstance(item["unresolved"], list):
            raise ValueError("Invalid Code Tree unresolved sites")
        node["unresolvedCount"] = len(item["unresolved"])
    return node


def _site(link: dict, declarations: dict) -> dict:
    """Retain parallel calls and native relations, including candidate evidence."""
    if not isinstance(link, dict):
        raise ValueError("Invalid Code Tree link")
    source = declarations.get(_text(link, "source"))
    target = declarations.get(_text(link, "target"))
    if source is None or target is None:
        raise ValueError("Dangling Code Tree reference")
    relation, reason = _text(link, "relation"), _text(link, "reason")
    line, column = _position(link)
    return _edge(source, target, relation, reason, line, column, _text(link, "evidence"), link.get("name"))


def _edge(source: dict, target: dict, relation: str, reason: str, line: int,
          column: int, provider: str, name: str | None = None) -> dict:
    """Map a validated site with already-resolved declarations into an Atlas edge."""
    inferred = reason.endswith("candidate") or relation in {"dispatches_to", "may_repeat"}
    evidence = {"kind": reason}
    if provider != source["provider"]:
        evidence["provider"] = provider
    if relation in {"calls", "dispatches_to"}:
        evidence["runtimeSelectionKnown"] = False
    edge = {
        "source": source["id"], "target": target["id"], "relation": relation,
        "source_file": source["file"], "source_location": f"L{line}", "column": column,
        "confidence": "INFERRED" if inferred else "EXTRACTED", "evidence": evidence,
    }
    # A test_case name identifies the discovery marker, not the target method.
    if relation == "test_case" and isinstance(name, str) and name and len(name) <= 128 and name.isprintable():
        edge["name"] = name
    return edge


def _ownership(nodes: list, owned: set) -> list:
    """Add file and unique lexical type ownership only where CTG lacks containment."""
    files, types = {}, {}
    for node in nodes:
        file = node["file"]
        if node["kind"] == "file":
            files[file] = node
        elif node["kind"] in _TYPES:
            key = file, node["qualifiedName"]
            types[key] = None if key in types else node
    edges = []
    for node in nodes:
        if node["id"] in owned or node["kind"] == "file":
            continue
        file = node["file"]
        prefix, _, member = node["qualifiedName"].rpartition(".")
        owner = types.get((file, prefix)) if prefix and member == node["name"] else None
        parent = owner or files.get(file)
        if parent is None:
            continue
        # File definitions are not lexical type ownership. Atlas uses that
        # distinction to attach a Go receiver or C# attributes later by AST.
        relation = "defines"
        if owner:
            relation = "method" if node["kind"] in _METHODS else "contains"
        edges.append({
            "source": parent["id"], "target": node["id"], "relation": relation,
            "source_location": f"L{node['line']}",
            "confidence": "INFERRED" if owner else "EXTRACTED",
            "evidence": {"kind": "code-tree-signature" if owner else "code-tree-file"},
        })
    return edges


def project_graph(exported: dict) -> dict:
    """
    Project a directed CTG1 export into an Atlas graph.

    Args:
        exported: Decoded JSON object with nodes, links and a CTG1 manifest.
    Returns:
        Atlas nodes, directed edges and projection metadata.
    Raises:
        ValueError: Invalid arrays, counts or graph records.
    """
    if not isinstance(exported, dict) or exported.get("directed") is not True:
        raise ValueError("Expected a directed Code Tree graph")
    raw_nodes, links, info = exported.get("nodes"), exported.get("links"), exported.get("metadata")
    if not isinstance(raw_nodes, list) or not isinstance(links, list) or not isinstance(info, dict):
        raise ValueError("Invalid Code Tree export")
    if info.get("nodes") != len(raw_nodes) or info.get("edges") != len(links):
        raise ValueError("Inconsistent Code Tree metadata")
    return project_rows(raw_nodes, links, info)


def project_rows(raw_nodes: Iterable[dict], links: Iterable[dict], info: dict) -> dict:
    """
    Build an Atlas graph from one-pass CTG1 records in native declaration order.

    Args:
        raw_nodes: Declarations consumed before reading the first edge.
        links: Native call sites and other relations, including parallel occurrences.
        info: CTG1 manifest with integer node and edge counts.
    Returns:
        Atlas nodes, edges and metadata with a separate synthetic ownership count.
    Raises:
        ValueError: Invalid records, duplicate IDs, dangling links or inconsistent counts.
    """
    if not isinstance(info, dict) or info.get("format") != "CTG1":
        raise ValueError("Inconsistent Code Tree metadata")
    if type(info.get("nodes")) is not int or type(info.get("edges")) is not int:
        raise ValueError("Inconsistent Code Tree metadata")

    declarations, occurrences = {}, Counter()
    for item in raw_nodes:
        node = _declaration(item, occurrences)
        key = node["codeTreeId"]
        if key in declarations:
            raise ValueError("Duplicate Code Tree declaration")
        declarations[key] = node
    del occurrences
    if len(declarations) != info["nodes"]:
        raise ValueError("Inconsistent Code Tree node count")
    nodes = list(declarations.values())
    edges = [_site(link, declarations) for link in links]
    del declarations
    return _assemble_graph(nodes, edges, info)


def _assemble_graph(nodes: list, edges: list, info: dict) -> dict:
    """Validate native counts before appending Atlas-only ownership edges."""
    if len(edges) != info["edges"]:
        raise ValueError("Inconsistent Code Tree edge count")
    # Explicit native containment takes precedence over inferred type ownership.
    owned = {e["target"] for e in edges if e["relation"] in {"contains", "method", "field", "property"}}
    edges.extend(_ownership(nodes, owned))
    metadata = {
        "provider": "Code Tree", "mode": "code-only", "codeTree": dict(info),
        "nodeCount": len(nodes), "edgeCount": len(edges), "implicitNodes": 0,
        "omittedEdges": 0, "ownershipEdges": len(edges) - info["edges"],
    }
    return {"nodes": nodes, "edges": edges, "metadata": metadata}
