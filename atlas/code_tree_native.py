"""Read a private Code Tree snapshot through ABI 1 without exporting graph JSON."""

from array import array
import ctypes as c
import json
import os
from pathlib import Path
import sys

from .code_tree_projection import project_rows
from .semantic_process import outside_checkout

_U32 = c.c_uint32
_HANDLE = c.c_void_p
_OUTGOING = 0
_UNRESOLVED = 0xFFFFFFFF
MAX_CSHARP_SITES = 4096

# ABI 1 returns the reason alone. Match edge_relation in Code Tree 0.1.0
# (src/query.cpp), including the default for provider-specific call reasons.
_RELATIONS = frozenset("""
reads writes uses inherits implements reads_field writes_field dispatches_to includes
imports contains depends_on links entrypoint configures registers watches jumps_to
may_repeat triggers feeds instantiates conflicts_with connects has_pad references
matches_net sends receives invokes derives delegates_to staticcalls emits
applies_modifier overrides reverts creates generated_from test_case test_fixture
test_hook uses_fixture
""".split())


def library_path(binary: str | Path, root: Path) -> Path:
    """Select the host library next to the trusted executable or at an explicit absolute path."""
    if not outside_checkout(binary, root):
        raise ValueError("Expected a Code Tree executable outside the project")
    override = os.environ.get("ATLAS_CODE_TREE_LIB")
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


def _check(status, function, arguments):
    """Reject both native errors and CT_MORE, since Atlas requires complete rows."""
    if status != 0:
        raise ValueError(f"Code Tree {function.__name__} failed ({status})")
    return status


def _load(library: Path) -> c.CDLL:
    """Bind the exact pointer widths and return types in include/code_tree.h."""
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


class _Rows:
    """Stream declarations first, retaining only ordinal lookups needed to resolve sites."""

    def __init__(self, api, handle, java_sites, csharp_sites):
        self.java_sites = java_sites
        self.csharp_sites = csharp_sites
        self.generics = {}
        self.api = api
        self.handle = handle
        self.keys = []
        self.providers = []
        self.outgoing = array("I")
        self.unresolved = array("I")
        self.strings = {}

    def _shared(self, view: _View) -> str:
        """Decode recurring pooled strings once per snapshot, while their addresses remain valid."""
        key = view.data, view.size
        value = self.strings.get(key)
        if value is None:
            value = self.strings[key] = view.text()
        return value

    def nodes(self, count: int):
        """Reconstruct the CLI's positional keys in native order for stable Atlas projection."""
        node = _Node()
        output = c.byref(node)
        for ordinal in range(count):
            self.api.ct_get_node(self.handle, ordinal, output)
            file = self._shared(node.file)
            provider = self._shared(node.provider)
            key = f"{file}:{node.line}:{node.column}"
            self.keys.append(key)
            self.providers.append(provider)
            self.outgoing.append(node.outgoing)
            name, kind, signature = node.name.text(), self._shared(node.kind), node.signature.text()
            if (self.csharp_sites is not None and provider == "native-csharp" and kind == "method"
                    and f".{name}<" in signature):
                # Keep only unique generic names in this file. The C# pass checks
                # class ownership, non-generic overloads and the actual invocation.
                methods = self.generics.setdefault(file, {})
                methods[name] = None if name in methods else ordinal
            yield {
                "id": key, "file": file, "line": node.line, "column": node.column,
                "name": name, "kind": kind, "signature": signature, "provider": provider,
            }

    def links(self):
        """Keep parallel outgoing sites in native order and count unresolved targets per caller."""
        site = _Site()
        output = c.byref(site)
        for caller, count in enumerate(self.outgoing):
            missing = 0
            methods = None
            if (count and self.generics and self.providers[caller] == "native-csharp"
                    and len(self.csharp_sites) < MAX_CSHARP_SITES):
                file = self.keys[caller].rsplit(":", 2)[0]
                methods = self.generics.get(file)
            for index in range(count):
                self.api.ct_get_site(self.handle, caller, _OUTGOING, index, output)
                if site.source != caller:
                    raise ValueError("Inconsistent Code Tree caller")
                target = site.target
                if target == _UNRESOLVED:
                    if (self.java_sites is not None and self.providers[caller] == "native-java"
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
                if target >= len(self.keys):
                    raise ValueError("Dangling Code Tree target")
                reason = self._shared(site.reason)
                relation = reason if reason in _RELATIONS or reason.startswith("user-") else "calls"
                yield {
                    "source": self.keys[caller], "target": self.keys[target],
                    "line": site.line, "column": site.column, "evidence": self.providers[caller],
                    "reason": reason, "relation": relation,
                }
            self.unresolved.append(missing)


def read_graph(library: Path, snapshot: Path, *, java_sites=None, csharp_sites=None) -> dict:
    """Project a verified snapshot and optionally collect unresolved sites for AST checks."""
    api = _load(library)
    handle = _HANDLE()
    api.ct_open(os.fsencode(snapshot), c.byref(handle))
    try:
        api.ct_verify(handle)
        info = _metadata(api, handle)
        rows = _Rows(api, handle, java_sites, csharp_sites)
        graph = project_rows(rows.nodes(info["nodes"]), rows.links(), info)
        if sum(rows.unresolved) != info["unresolved"]:
            raise ValueError("Inconsistent Code Tree unresolved sites")
        for caller, count in enumerate(rows.unresolved):
            if count:
                graph["nodes"][caller]["unresolvedCount"] = count
        return graph
    finally:
        api.ct_close(handle)
