"""Portable PDB links use the pinned graph and current byte hash. Never follow PDB paths."""

from pathlib import Path

from ..source_provenance import source_provenance
from ..source_viewer import _read_regular_file, SourceError
from .catalog import digest


def _span(node):
    """Match only callable declarations with a known range, never enclosing project/type nodes."""
    if str(node.get('kind')).lower() not in ('method', 'constructor', 'function', 'local_function'):
        return None
    start, end = node.get('line'), node.get('endLine')
    declaration = node.get('reviewDeclaration') or {}
    if (declaration.get('sourceKind') == 'snapshot-captured-source'
            and declaration.get('file') == node.get('file') and declaration.get('line') == start):
        end = end or declaration.get('endLine')
    roslyn = (node.get('metadata') or {}).get('roslyn') or {}
    end = end or roslyn.get('endLine')
    if type(start) is int and type(end) is int and 0 < start <= end:
        return start, end


def node_links(db, store, project_id, snapshotId, nodeId):
    """Require a matched sidecar, matching document hash and an unambiguous method/point pair."""
    def locate(root, graph):
        """Read only one graph-selected file, never opening a path from the uploaded binary."""
        nodes = graph['nodes']
        node = next((n for n in nodes if n.get('id') == nodeId), None)
        if not node:
            raise LookupError('Unknown node')
        name = node.get('file') or node.get('source_file')
        span = _span(node)
        if not name or not span or Path(name).is_absolute() or '..' in Path(name).parts:
            return dict(links=[], reason='missing-source-range')
        try:
            checksum = digest(_read_regular_file(root, Path(name)))
        except SourceError:
            return dict(links=[], reason='source-unavailable')
        declaration = node.get('reviewDeclaration') or {}
        if declaration.get('sourceHash') and declaration['sourceHash'] != checksum:
            return dict(links=[], reason='file-byte-hashes-differ')
        evidence = source_provenance(graph, node, dict(sourceByteHash=checksum), snapshotId)
        if evidence['status'] != 'match':
            return dict(links=[], reason=evidence['reason'])
        spans = []
        for other in nodes:
            if other is node or (other.get('file') or other.get('source_file')) != name:
                continue
            if (other_span := _span(other)) and other_span[0] <= span[1] and span[0] <= other_span[1]:
                spans.append(other_span)
        if spans:
            return dict(links=[], reason='overlapping-declarations')
        rows = db.execute('''SELECT points.rev,points.id,symbols.name,min(line)
            FROM points JOIN symbols USING(rev,id)
            WHERE checksum=? AND document=? AND line BETWEEN ? AND ?
            GROUP BY points.rev,points.id''', (checksum, Path(name).name, *span))
        unique = {}
        for rev, key, label, line in rows:
            if rev in unique:
                unique[rev] = None
                continue
            unique[rev] = dict(revision=rev, symbolId=key, name=label, file=name, line=line,
                               status='matched', reason='pdb-sequence-point')
        links = [match for match in unique.values() if match]
        return dict(links=links, reason='pdb-sequence-point' if links else 'no-unique-matching-point')
    return store._read_snapshot_analysis(project_id, snapshotId, locate)
