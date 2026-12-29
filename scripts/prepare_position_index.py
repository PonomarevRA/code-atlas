"""Backfill the optional position index for one existing local Atlas snapshot."""

from argparse import ArgumentParser
from pathlib import Path

from atlas.code_tree_context_pages import _health_references, is_paged
from atlas.code_tree_topology_storage import _totals
from atlas.health_payload_codec import MARKER, decode_health_payloads
from atlas.position_context.mapped import write_index
from atlas.position_context.paged import OrdinalBuilder
from atlas.position_context.storage import INDEX_NAME, PAGED_NAME, _identity, _large
from atlas.snapshot_objects import _manifest, _read_document, read_snapshot
from atlas.store import ProjectStore, StoreError


def _read_large(snapshot, graph_index):
    """Verify each page once, releasing raw facts while retaining codec validation."""
    def collect(manifest, header, key, rows):
        """Consume the original order including non-call edges and duplicate sites."""
        if key == 'nodes':
            graph_index.add_nodes(rows)
            rows[:] = list(_health_references(rows)) if MARKER in header else []
        else:
            graph_index.add_edges(rows)
            rows.clear()

    graph = read_snapshot(snapshot, project_page=collect)
    graph['metadata']['snapshotId'] = snapshot.parent.name
    return decode_health_payloads(graph, read_only=True)


def prepare(store, project_id):
    """Publish only into the selected Atlas snapshot. Never read checkout source files."""
    snapshot = store._snapshot_path(project_id, '_graph')
    root = store.source_scope(project_id, snapshot.parent.name)
    stamp = store._search_stamp(snapshot, strong=True)
    if stamp[0] is None:
        raise ValueError('Reliable manifest revisions required')
    identity = _identity(snapshot, stamp)
    manifest = _manifest(_read_document(snapshot))
    if is_paged(snapshot) and _large(*_totals(manifest)):
        if stamp[2:] != (0, 0, (0, 0)):
            raise ValueError('A large snapshot with overlays needs republication')
        builder = OrdinalBuilder(manifest, root)
        graph = _read_large(snapshot, builder)
        target = snapshot.with_name(PAGED_NAME)
        builder.publish(target, graph, identity)
    else:
        graph = store._interactive_view((project_id, snapshot, stamp), position_only=True).graph
        target = snapshot.with_name(INDEX_NAME)
        if not write_index(target, root, graph, identity):
            raise ValueError('Cannot write the position index within its limits')
    store.assert_snapshot(project_id, snapshot.parent.name)
    if store._search_stamp(snapshot, strong=True) != stamp:
        raise ValueError('Snapshot changed during indexing')
    return target


def main():
    """Require a local registry and a single explicit project. Do not initiate a build."""
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', required=True, type=Path)
    parser.add_argument('--project', required=True)
    args = parser.parse_args()
    if not (args.data_dir / 'projects.json').is_file():
        parser.error('Unknown Atlas data directory')
    store = ProjectStore(args.data_dir)
    try:
        print(prepare(store, args.project))
    except (OSError, StoreError, ValueError) as error:
        parser.error(str(error))
    finally:
        store.close()


if __name__ == '__main__':
    main()
