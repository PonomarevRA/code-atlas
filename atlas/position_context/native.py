"""Resolve bounded editor positions directly from an immutable Code Tree index."""
import ctypes as c
import os

from ..code_tree_native import _HANDLE, _Node, _Site, _U32, _RELATIONS, _UNRESOLVED, _load
from ..code_tree_projection import _edge
from .graph import PositionGraph
from .models import PositionContextError

_MAX_ROWS = 10_000


class NativeIndex:
    """Own one verified mapping until all position requests on this revision finish."""

    def __init__(self, library, directory):
        """Bind exact lookup on a private ABI handle. Never retain a failed open."""
        self.api = _load(library)
        self.api.ct_exact.argtypes = [_HANDLE, c.c_char_p, c.POINTER(_U32), c.c_size_t,
                                      c.POINTER(c.c_size_t)]
        self.api.ct_exact.restype = c.c_int32
        self.handle = _HANDLE()
        self.api.ct_open(os.fsencode(directory), c.byref(self.handle))
        try:
            self.api.ct_verify(self.handle)
        except Exception:
            self.close()
            raise

    def close(self):
        """Release borrowed views before deleting a superseded editor revision."""
        if self.handle:
            self.api.ct_close(self.handle)
            self.handle = None

    def exact(self, name, capacity):
        """Require whole name matches so an omitted overload cannot look unique."""
        if not capacity or '\0' in name:
            raise PositionContextError('Too many declaration candidates', 413)
        ids, count = (_U32 * capacity)(), c.c_size_t()
        status = self.api.ct_exact(self.handle, name.encode(), ids, capacity, c.byref(count))
        if status == 1:
            raise PositionContextError('Too many declaration candidates', 413)
        if status:
            raise ValueError('Code Tree exact lookup failed')
        return ids[:count.value]

    def node(self, ordinal):
        """Fetch one declaration. Decode only rows participating in this request."""
        row = _Node()
        self.api.ct_get_node(self.handle, ordinal, c.byref(row))
        return row


class _Neighbors:
    """Expose the same lazy adjacency interface as the Atlas mmap position reader."""

    def __init__(self, graph, incoming):
        """Pin a direction while preserving the original call-site orientation."""
        self.graph, self.incoming = graph, incoming

    def get(self, key, default):
        """Bound native work, including unresolved and non-call sites skipped by BFS."""
        graph = self.graph
        ordinal = graph.ordinals[key]
        row = graph.index.node(ordinal)
        degree = row.incoming if self.incoming else row.outgoing
        site = _Site()
        for slot in range(degree):
            if graph.remaining <= 0:
                graph.limited = True
                break
            graph.remaining -= 1
            graph.index.api.ct_get_site(graph.index.handle, ordinal, self.incoming, slot, c.byref(site))
            if site.target == _UNRESOLVED:
                continue
            reason = site.reason.text()
            if not reason or reason in _RELATIONS or reason.startswith('user-'):
                continue
            source = graph.declaration(site.source)
            target = graph.declaration(site.target)
            yield _edge(source, target, 'calls', reason, site.line, site.column, source['provider'])


class NativePositionGraph(PositionGraph):
    """Request-local rows backed by exact lookup and directed native adjacency."""

    def __init__(self, index, snapshot, hashes):
        """Keep IDs local to this editor snapshot and expose only native call candidates."""
        super().__init__({'metadata': {'snapshotId': snapshot, 'sourceFileHashes': hashes,
                                      'analysisStatus': 'partial'}}, self)
        self.index = index
        self.nodes = {}
        self.ordinals = {}
        self.adjacency = {'incoming': _Neighbors(self, True), 'outgoing': _Neighbors(self, False)}
        self.missing = 0
        self.remaining = _MAX_ROWS
        self.limited = False

    def declaration(self, ordinal, row=None):
        """Detach a visited node from the C ABI with a snapshot-local, collision-free ID."""
        key = f'editor:{ordinal}'
        if key not in self.nodes:
            if row is None:
                row = self.index.node(ordinal)
            kind, name = row.kind.text(), row.name.text()
            label = ('.' if kind in ('method', 'constructor') else '') + name + '()'
            self.nodes[key] = dict(id=key, file=row.file.text(), line=row.line, column=row.column,
                                   kind=kind, label=label, provider=row.provider.text())
            self.ordinals[key] = ordinal
        return self.nodes[key]

    def seek_declarations(self, filename, declarations):
        """Locate AST candidate names in this file. Source analysis verifies the exact owner."""
        candidates = []
        remaining = _MAX_ROWS
        for name in dict.fromkeys(item['name'] for item in declarations if item['name']):
            ids = self.index.exact(name, remaining)
            remaining -= len(ids)
            for ordinal in ids:
                row = self.index.node(ordinal)
                if row.file.text() == filename and row.kind.text() in (
                        'method', 'function', 'constructor', 'local_function', 'procedure'):
                    candidates.append(self.declaration(ordinal, row))
        return candidates
