"""Private, single-request storage for the offline Graphistry process."""

from contextlib import contextmanager
from hashlib import sha256
import mmap
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory

from .snapshot_pages import MAX_EDGES, MAX_NODES


_FORMAT = "atlas-grouping-v1"
_DIRECTORY_PREFIX = "atlas-graphistry-"
_FILENAME = "topology.bin"
BYTES_PER_EDGE = 16  # Native-endian uint64 pair plus float64 weight on the same host.


def _shape(graphs: list[dict]) -> int:
    """Reject malformed sizes before mapping data or allocating node tables."""
    nodes = edges = 0
    for graph in graphs:
        n, m = graph["nodes"], graph["edges"]
        if type(n) is not int or type(m) is not int or min(n, m) < 0 or (m and not n):
            raise ValueError("Invalid Graphistry topology size")
        nodes += n
        edges += m
    if nodes > MAX_NODES or edges > MAX_EDGES:
        raise ValueError("Graphistry topology exceeds snapshot limits")
    return edges * BYTES_PER_EDGE


def _write(path: Path, topologies, size: int) -> dict:
    """Store pairs then weights per scope. Close the writer before launching the reader."""
    digest = sha256()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as stream:
        for graph in topologies:
            if len(graph.pairs) != len(graph.weights):
                raise ValueError("Graphistry topology columns differ in length")
            for column in (graph.pairs, graph.weights):
                stream.write(column)
                digest.update(column)
        if stream.tell() != size:
            raise ValueError("Invalid Graphistry column width")
    return {"format": _FORMAT, "bytes": size, "sha256": digest.hexdigest(), "path": str(path)}


@contextmanager
def mapped_request(topologies, *, batch: bool):
    """
    Keep one private file alive for the child, including on timeout or malformed output.

    Only a local staging failure permits a JSON retry. Never retry a worker that ran.
    """
    shapes = [{"nodes": len(g.labels), "edges": len(g.pairs)} for g in topologies]
    size = _shape(shapes)
    if not size:
        yield None
        return
    directory = None
    try:
        try:
            directory = TemporaryDirectory(prefix=_DIRECTORY_PREFIX)
            path = Path(directory.name).resolve() / _FILENAME
            descriptor = _write(path, topologies, size)
        except OSError:
            yield None
            return
        request = {"graphs": shapes} if batch else shapes[0]
        yield {**request, "mmap": descriptor}
    finally:
        if directory is not None:
            directory.cleanup()


def _open_private_file(path: Path):
    """Open only an absolute, non-redirected file in the producer's private directory."""
    if not path.is_absolute() or path.name != _FILENAME or not path.parent.name.startswith(_DIRECTORY_PREFIX):
        raise ValueError("Invalid Graphistry mapping path")
    if path.resolve(strict=True) != path:
        raise ValueError("Redirected Graphistry mapping path")
    if os.name == "posix":
        directory = path.parent.stat()
        if directory.st_uid != os.geteuid() or directory.st_mode & 0o077:
            raise ValueError("Graphistry mapping directory is not private")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    return os.fdopen(os.open(path, flags), "rb")


@contextmanager
def read_mapping(descriptor: dict, graphs: list[dict]):
    """Borrow a checked, read-only mapping for the duration of one worker request."""
    size = _shape(graphs)
    if descriptor["format"] != _FORMAT or not size:
        raise ValueError("Invalid Graphistry mapping descriptor")
    if type(descriptor["bytes"]) is not int or descriptor["bytes"] != size:
        raise ValueError("Invalid Graphistry mapping size")
    with _open_private_file(Path(descriptor["path"])) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != size or info.st_nlink != 1:
            raise ValueError("Invalid Graphistry mapping file")
        with mmap.mmap(stream.fileno(), size, access=mmap.ACCESS_READ) as data:
            if sha256(data).hexdigest() != descriptor["sha256"]:
                raise ValueError("Graphistry mapping checksum mismatch")
            yield data


def edge_columns(data: mmap.mmap, offset: int, nodes: int, count: int) -> dict:
    """
    Validate a single scope before sending its numeric columns to Graphistry.

    Return owned arrays so a library retaining its input cannot keep the file open.
    No Python list of edges or repeated node IDs is materialized by the reader.
    """
    import numpy as np

    # The producer and child use the same host byte order. Splitting the key
    # into its two words avoids extra uint64 temporaries during validation.
    words = np.frombuffer(data, dtype=np.uint32, count=2 * count, offset=offset).reshape(count, 2)
    # Release borrowed views before validation. A raised exception can otherwise
    # keep the memoryview alive through its traceback when closing the mapping.
    try:
        source = words[:, 1 if np.little_endian else 0].copy()
        target = words[:, 0 if np.little_endian else 1].copy()
    finally:
        del words
    weights = np.frombuffer(data, dtype=np.float64, count=count, offset=offset + 8 * count).copy()
    if (source > target).any() or (target >= nodes).any():
        raise ValueError("Invalid Graphistry node rank")
    if not np.isfinite(weights).all() or (weights <= 0).any():
        raise ValueError("Invalid Graphistry edge weight")
    return {"source": source, "target": target, "weight": weights}
