"""Read a private Code Tree snapshot through ABI 1 without exporting graph JSON."""

from array import array
from collections import Counter
import ctypes as c
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import sys

from .code_tree_projection import _assemble_graph, _declaration, _edge
from .code_tree_provider import active_engine
from .semantic_process import outside_checkout

_U32 = c.c_uint32
_HANDLE = c.c_void_p
_OUTGOING = 0
_UNRESOLVED = 0xFFFFFFFF
_BATCH_SIZE = 4096
MAX_CSHARP_SITES = 4096

# Older ABI 1 builds return the reason alone. Mirror their edge_relation
# (src/query.cpp) only when the optional native site reader is absent.
_RELATIONS = frozenset("""
reads writes uses inherits implements reads_field writes_field dispatches_to includes
imports contains depends_on links entrypoint configures registers watches jumps_to
may_repeat triggers feeds instantiates conflicts_with connects has_pad references
matches_net sends receives invokes derives delegates_to staticcalls emits
applies_modifier overrides reverts creates generated_from test_case test_fixture
test_hook uses_fixture
""".split())


def engine_digest(binary: str | Path, library: Path) -> bytes:
    """Identify the writer and reader by content, independent of install paths and timestamps."""
    digest = sha256(b'atlas-code-tree-pair-v1\0')
    for path in (Path(binary), library):
        with path.open('rb') as stream:
            digest.update(file_digest(stream, 'sha256').digest())
    return digest.digest()


def library_path(binary: str | Path, root: Path) -> Path:
    """Select the host library next to the trusted executable or at an explicit absolute path."""
    if not outside_checkout(binary, root):
        raise ValueError("Expected a Code Tree executable outside the project")
    managed = active_engine()
    if managed and Path(binary) != managed.binary:
        raise ValueError("Code Tree executable does not match the selected library")
    override = managed.library if managed else os.environ.get("ATLAS_CODE_TREE_LIB")
    if override is None:
        suffix = "dylib" if sys.platform == "darwin" else "so"
        candidate = Path(binary).resolve().with_name(f"libcodetree.{suffix}")
    else:
        candidate = Path(override)
    if not candidate.is_absolute() or not outside_checkout(candidate, root):
        raise ValueError("Set ATLAS_CODE_TREE_LIB to an absolute library outside the project")
    if not candidate.is_file():
        raise ValueError("Code Tree library unavailable. Set ATLAS_CODE_TREE_LIB")
    return candidate.resolve()


class _View(c.Structure):
    """Borrowed UTF-8 bytes valid until ct_close, with no NUL terminator required."""

    _fields_ = [("data", c.c_void_p), ("size", c.c_size_t)]

    def text(self) -> str:
        """Copy the complete view, accepting a null pointer only for empty strings."""
        if not self.size:
            return ""
        if not self.data:
            raise ValueError("Invalid Code Tree string")
        return c.string_at(self.data, self.size).decode("utf-8")


class _Info(c.Structure):
    _fields_ = [("nodes", _U32), ("edges", _U32), ("sites", _U32), ("metadata_json", _View)]


class _Node(c.Structure):
    _fields_ = [(field, _U32) for field in ("line", "column", "outgoing", "incoming")]
    _fields_ += [(field, _View) for field in ("file", "name", "kind", "signature", "provider")]


class _Site(c.Structure):
    _fields_ = [(field, _U32) for field in ("source", "target", "line", "column")]
    _fields_ += [("name", _View), ("reason", _View)]


class _SiteFact(c.Structure):
    """Expose the original site fields alongside the native export relation."""

    _anonymous_ = ("site",)
    _fields_ = [("site", _Site), ("relation", _View)]


def _check(status, function, arguments):
    """Reject both native errors and CT_MORE, since Atlas requires complete rows."""
    if status != 0:
        raise ValueError(f"Code Tree {function.__name__} failed ({status})")
    return status


def _load(library: Path) -> c.CDLL:
    """Load a trusted absolute library path and return the typed ABI 1 reader.

    Missing range symbols select scalar reads independently. A missing mandatory
    symbol or an incompatible ABI raises ValueError before opening any graph.
    """
    if not library.is_absolute():
        raise ValueError("Expected an absolute Code Tree library path")
    try:
        api = c.CDLL(str(library))
        api.ct_abi_version.argtypes = []
        api.ct_abi_version.restype = _U32
        if api.ct_abi_version() != 1:
            raise ValueError("Unsupported Code Tree ABI")
        api.ct_close.argtypes = [_HANDLE]
        api.ct_close.restype = None
        signatures = (
            (api.ct_open, [c.c_char_p, c.POINTER(_HANDLE)]),
            (api.ct_verify, [_HANDLE]),
            (api.ct_get_info, [_HANDLE, c.POINTER(_Info)]),
            (api.ct_get_node, [_HANDLE, _U32, c.POINTER(_Node)]),
            (api.ct_get_site, [_HANDLE, _U32, _U32, _U32, c.POINTER(_Site)]),
        )
        for function, arguments in signatures:
            function.argtypes = arguments
            function.restype = c.c_int32
            function.errcheck = _check
        # Both builds report ABI 1. A range error still goes through _check,
        # since retrying a partial read could duplicate enrichment candidates.
        for symbol, row in (("ct_get_nodes_v1", _Node), ("ct_get_sites_v1", _SiteFact)):
            function = getattr(api, symbol, None)
            if function is not None:
                function.argtypes = [_HANDLE, _U32, c.c_size_t, c.POINTER(row)]
                function.restype = c.c_int32
                function.errcheck = _check
        return api
    except (OSError, AttributeError) as error:
        raise ValueError("Cannot load Code Tree ABI 1") from error


def check_library(library: Path) -> None:
    """Check platform, ABI and required reader functions before serving requests."""
    _load(library)


def _metadata(api, handle) -> dict:
    """Cross-check the native header against CTG1 counts before reading declarations."""
    info = _Info()
    api.ct_get_info(handle, c.byref(info))
    metadata = json.loads(info.metadata_json.text())
    if not isinstance(metadata, dict) or metadata.get("format") != "CTG1" or info.sites < info.edges:
        raise ValueError("Invalid Code Tree metadata")
    counts = {"nodes": info.nodes, "edges": info.edges, "unresolved": info.sites - info.edges}
    for field, expected in counts.items():
        if type(metadata.get(field)) is not int or metadata[field] != expected:
            raise ValueError(f"Inconsistent Code Tree {field}")
    return metadata


def _read_ranges(read, handle, row_type, count):
    """Yield borrowed rows in graph order. Consume each before the next buffer refill."""
    if not count:
        return
    buffer = (row_type * min(_BATCH_SIZE, count))()
    for first in range(0, count, _BATCH_SIZE):
        size = min(_BATCH_SIZE, count - first)
        read(handle, first, size, buffer)
        for index in range(size):
            yield buffer[index]


class _Rows:
    """Project verified declarations and look up resolved edge endpoints by native ordinal."""

    def __init__(self, api, handle, java_sites, csharp_sites):
        self.java_sites = java_sites
        self.csharp_sites = csharp_sites
        self.generics = {}
        self.api = api
        self.handle = handle
        self.outgoing = array("I")
        self.strings = {}
        self.unresolved = 0

    def _shared(self, view: _View) -> str:
        """Decode recurring pooled strings once per snapshot, while their addresses remain valid."""
        key = view.data, view.size
        value = self.strings.get(key)
        if value is None:
            value = self.strings[key] = view.text()
        return value

    def _node_rows(self, count):
        """Prefer contiguous declarations. Older libraries only expose one ordinal at a time."""
        read = getattr(self.api, "ct_get_nodes_v1", None)
        if read is not None:
            yield from _read_ranges(read, self.handle, _Node, count)
            return
        node = _Node()
        output = c.byref(node)
        for ordinal in range(count):
            self.api.ct_get_node(self.handle, ordinal, output)
            yield node

    def nodes(self, count: int):
        """Yield the header's count of declarations in CTG order and save their degrees.

        A repeated file position raises ValueError. Equal signatures at different
        positions receive distinct occurrence numbers even across batch boundaries.
        """
        found = set()
        occurrences = Counter()
        for ordinal, node in enumerate(self._node_rows(count)):
            file = self._shared(node.file)
            provider = self._shared(node.provider)
            key = f"{file}:{node.line}:{node.column}"
            if key in found:
                raise ValueError("Duplicate Code Tree declaration")
            found.add(key)
            # Preserve caller boundaries independently of the native read buffer.
            self.outgoing.append(node.outgoing)
            name, kind, signature = node.name.text(), self._shared(node.kind), node.signature.text()
            if (self.csharp_sites is not None and provider == "native-csharp" and kind == "method"
                    and f".{name}<" in signature):
                # Keep only unique generic names in this file. The C# pass checks
                # class ownership, non-generic overloads and the actual invocation.
                methods = self.generics.setdefault(file, {})
                methods[name] = None if name in methods else ordinal
            yield _declaration({
                "id": key, "file": file, "line": node.line, "column": node.column,
                "name": name, "kind": kind, "signature": signature, "provider": provider,
            }, occurrences)

    def _scalar_sites(self):
        """Reconstruct CTG order on libraries that only support per-caller reads."""
        site = _Site()
        output = c.byref(site)
        for caller, count in enumerate(self.outgoing):
            for index in range(count):
                self.api.ct_get_site(self.handle, caller, _OUTGOING, index, output)
                yield site

    def edges(self, nodes, total):
        """Yield resolved edges for the ordered nodes and count missing sites on each caller.

        The CTG total includes unresolved sites. Raise ValueError on inconsistent
        degrees, invalid endpoints or malformed relation records. Optional Java
        and C# candidate lists retain their original caller ordinals and limits.
        """
        if sum(self.outgoing) != total:
            raise ValueError("Inconsistent Code Tree site count")
        read = getattr(self.api, "ct_get_sites_v1", None)
        if read is None:
            sites = self._scalar_sites()
        else:
            # ct_verify checks that each caller's slots immediately follow the
            # previous caller's slots. A range may end in the middle of a caller.
            sites = _read_ranges(read, self.handle, _SiteFact, total)
        for caller, count in enumerate(self.outgoing):
            source = nodes[caller]
            provider = source["provider"]
            missing = 0
            methods = None
            if (count and self.generics and provider == "native-csharp"
                    and len(self.csharp_sites) < MAX_CSHARP_SITES):
                methods = self.generics.get(source["file"])
            for _ in range(count):
                site = next(sites)
                if site.source != caller:
                    raise ValueError("Inconsistent Code Tree caller")
                target = site.target
                if target == _UNRESOLVED:
                    if (self.java_sites is not None and provider == "native-java"
                            and len(self.java_sites) < 50000 and site.name.size <= 256
                            and self._shared(site.reason) == "ambiguous"):
                        self.java_sites.append((caller, site.line, site.column, site.name.text()))
                    elif (methods and len(self.csharp_sites) < MAX_CSHARP_SITES and site.name.size <= 256
                          and self._shared(site.reason) == "unresolved"):
                        candidate = methods.get(site.name.text())
                        if candidate is not None:
                            self.csharp_sites.append((caller, site.line, site.column, candidate))
                    missing += 1
                    continue
                if target >= len(nodes):
                    raise ValueError("Dangling Code Tree target")
                reason = self._shared(site.reason)
                if not reason or "\x00" in reason or not site.line or not site.column:
                    raise ValueError("Invalid Code Tree site")
                if read is None:
                    relation = reason if reason in _RELATIONS or reason.startswith("user-") else "calls"
                else:
                    relation = self._shared(site.relation)
                    if not relation or "\x00" in relation:
                        raise ValueError("Invalid Code Tree relation")
                marker = site.name.text() if relation == "test_case" else None
                yield _edge(source, nodes[target], relation, reason, site.line, site.column, provider, marker)
            if missing:
                source["unresolvedCount"] = missing
                self.unresolved += missing


def read_graph(library: Path, snapshot: Path, *, java_sites=None, csharp_sites=None) -> dict:
    """Return a verified Atlas graph from an immutable Code Tree snapshot directory.

    The library must be a trusted absolute path. Caller-supplied Java and C# lists
    collect unresolved candidates for later AST checks. If validation raises
    ValueError, discard those lists. All returned strings survive closing the handle.
    """
    api = _load(library)
    handle = _HANDLE()
    api.ct_open(os.fsencode(snapshot), c.byref(handle))
    try:
        api.ct_verify(handle)
        info = _metadata(api, handle)
        rows = _Rows(api, handle, java_sites, csharp_sites)
        nodes = list(rows.nodes(info["nodes"]))
        edges = list(rows.edges(nodes, info["edges"] + info["unresolved"]))
        if rows.unresolved != info["unresolved"]:
            raise ValueError("Inconsistent Code Tree unresolved sites")
        return _assemble_graph(nodes, edges, info)
    finally:
        api.ct_close(handle)
