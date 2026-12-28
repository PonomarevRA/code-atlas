"""Одноразовый CPU-процесс PyGraphistry, запускаемый через offline_runner."""

from collections import defaultdict
from contextlib import redirect_stdout
import json
import random
import sys

from .graphistry_transport import BYTES_PER_EDGE, edge_columns, read_mapping


def compute_partitions(payload: dict, data=None, offset: int = 0) -> list[list]:
    """
    Группирует топологию через compute_igraph с сохранением изолятов.

    Для mmap используются номера в отсортированном списке узлов. Начало пар
    текущей области задаёт offset в байтах. JSON сохраняет строковые ID.
    """
    import graphistry
    import igraph
    import pandas as pd

    # RNG igraph глобальный, поэтому вычисление вынесено в отдельный процесс.
    igraph.set_random_number_generator(random.Random(42))
    if data is None:
        nodes = payload["nodes"]
        edges = payload["edges"]
        if not edges:
            return [[node] for node in nodes]
        edge_table = pd.DataFrame(edges, columns=["source", "target", "weight"])
    else:
        nodes = range(payload["nodes"])
        if not payload["edges"]:
            return [[node] for node in nodes]
        columns = edge_columns(data, offset, len(nodes), payload["edges"])
        edge_table = pd.DataFrame(columns, copy=False)
    node_table = pd.DataFrame({"id": nodes})
    graph = graphistry.nodes(node_table, "id")
    graph = graph.edges(edge_table, "source", "target")
    grouped = graph.compute_igraph(
        "community_multilevel", out_col="community", directed=False,
        params={"weights": "weight", "resolution": 1},
    )
    communities = defaultdict(list)
    for node_id, community in grouped._nodes[["id", "community"]].itertuples(index=False, name=None):
        communities[community].append(node_id)
    return sorted(sorted(members) for members in communities.values())


def _group_request(payload: dict) -> list:
    """Сопоставляет каждую область с диапазоном в общем файле в порядке запроса."""
    batch = "graphs" in payload
    graphs = payload["graphs"] if batch else [payload]
    if "mmap" in payload:
        result = []
        offset = 0
        with read_mapping(payload["mmap"], graphs) as data:
            for graph in graphs:
                result.append(compute_partitions(graph, data, offset))
                offset += BYTES_PER_EDGE * graph["edges"]
    else:
        result = [compute_partitions(graph) for graph in graphs]
    return result if batch else result[0]


def main() -> None:
    """Читает JSON или описание mmap из stdin. В stdout пишет только разбиение."""
    try:
        payload = json.load(sys.stdin)
        # Диагностика сторонних библиотек не должна повреждать протокол ответа.
        with redirect_stdout(sys.stderr):
            result = _group_request(payload)
        json.dump(result, sys.stdout, ensure_ascii=False)
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
