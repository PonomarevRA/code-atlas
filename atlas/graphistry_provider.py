"""Изолированный провайдер локальной группировки PyGraphistry без облачного API."""

from array import array
import json
import math
import os
from pathlib import Path
import subprocess

import networkx as nx

from .graphistry_transport import mapped_request
from .grouping_weights import WeightedTopology
from .runtime_paths import worker_executable, worker_creation_flags


_BASE_TIMEOUT_SECONDS = 120
_MAX_TIMEOUT_SECONDS = 900
_RECORDS_PER_EXTRA_MINUTE = 1_000_000


class GraphistryError(RuntimeError):
    """PyGraphistry недоступен, превысил лимит или вернул неверное разбиение."""


def _worker_environment() -> dict[str, str]:
    """Передаёт только необходимые переменные запуска, без токенов и настроек SDK."""
    environment = {}
    for key in ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "LANG", "LC_ALL"):
        if key in os.environ:
            environment[key] = os.environ[key]
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    environment["PYTHONHASHSEED"] = "0"
    return environment


def _weight(attributes: dict) -> float:
    """Отклоняет веса, которые не имеют смысла в алгоритме модулярности."""
    try:
        value = float(attributes.get("weight", 1))
    except (TypeError, ValueError, OverflowError) as exc:
        raise GraphistryError("Graphistry ожидает числовые веса связей.") from exc
    if not math.isfinite(value) or value <= 0:
        raise GraphistryError("Graphistry ожидает положительные конечные веса связей.")
    return value


def _labels(graph: nx.Graph) -> list[str]:
    """Проверяет идентификаторы до сортировки и присвоения номеров."""
    if any(not isinstance(node, str) for node in graph.nodes):
        raise GraphistryError("Graphistry ожидает строковые идентификаторы узлов.")
    return sorted(graph.nodes)


def _topology(graph: nx.Graph) -> dict:
    """Сериализует только идентификаторы и веса, без кода, путей и описаний."""
    nodes = _labels(graph)
    edges = []
    for source, target, data in graph.edges(data=True):
        left, right = sorted((source, target))
        edges.append([left, right, _weight(data)])
    edges.sort()
    return {"nodes": nodes, "edges": edges}


def _compact(graph: nx.Graph) -> WeightedTopology:
    """Преобразует простой граф области в упорядоченные пары без списка строк."""
    labels = _labels(graph)
    ranks = {label: rank for rank, label in enumerate(labels)}
    pairs, weights = array("Q"), array("d")
    for left, label in enumerate(labels):
        neighbors = graph[label]
        for target in sorted(neighbors):
            right = ranks[target]
            if right >= left:
                pairs.append((left << 32) | right)
                weights.append(_weight(neighbors[target]))
    return WeightedTopology(labels, pairs, weights)


def _validate_partition(value: object, expected: set[str]) -> list[set[str]]:
    """Проверяет полное покрытие узлов без неизвестных элементов и пересечений."""
    if not isinstance(value, list):
        raise GraphistryError("Graphistry вернул некорректный список сообществ.")
    seen = set()
    result = []
    for group in value:
        if not isinstance(group, list) or not group:
            raise GraphistryError("Graphistry вернул пустое или некорректное сообщество.")
        if any(not isinstance(node, str) for node in group):
            raise GraphistryError("Graphistry вернул некорректный идентификатор узла.")
        members = set(group)
        if len(members) != len(group) or seen.intersection(members):
            raise GraphistryError("Graphistry вернул повторяющиеся узлы.")
        seen.update(members)
        result.append(members)
    if seen != expected:
        raise GraphistryError("Разбиение Graphistry не совпадает с исходным набором узлов.")
    return result


def _restore_partition(value: object, labels: list[str]) -> list[set[str]]:
    """Проверяет каждую позицию ровно один раз до восстановления строковых ID."""
    if not isinstance(value, list):
        raise GraphistryError("Graphistry вернул некорректный список сообществ.")
    seen = bytearray(len(labels))
    result = []
    for group in value:
        if not isinstance(group, list) or not group:
            raise GraphistryError("Graphistry вернул пустое или некорректное сообщество.")
        members = set()
        for rank in group:
            if type(rank) is not int or not 0 <= rank < len(labels) or seen[rank]:
                raise GraphistryError("Graphistry вернул неверный или повторяющийся номер узла.")
            seen[rank] = 1
            members.add(labels[rank])
        result.append(members)
    if 0 in seen:
        raise GraphistryError("Разбиение Graphistry не совпадает с исходным набором узлов.")
    return result


def use_mmap() -> bool:
    """Сохраняет переключатель для сравнения с исходным протоколом JSON."""
    return os.environ.get("ATLAS_GROUPING_MMAP") != "0"


def _responses(response, count: int, batch: bool) -> list:
    """Проверяет количество областей до сопоставления ответов с их узлами."""
    if not batch:
        return [response]
    if not isinstance(response, list) or len(response) != count:
        raise GraphistryError("Graphistry вернул неверное число областей группировки.")
    return response


def _json_partitions(topologies: list[dict], *, batch: bool) -> list[list[set[str]]]:
    """Использует исходный протокол для контрольного прогона или без файла."""
    response = _run_worker({"graphs": topologies} if batch else topologies[0])
    rows = _responses(response, len(topologies), batch)
    return [_validate_partition(value, set(topology["nodes"]))
            for value, topology in zip(rows, topologies)]


def _mapped_partitions(topologies, *, batch: bool) -> list[list[set[str]]]:
    """Удерживает файл на время вызова. Ошибки уже запущенного процесса окончательны."""
    try:
        with mapped_request(topologies, batch=batch) as request:
            if request is None:
                return _json_partitions([item.json_payload() for item in topologies], batch=batch)
            response = _run_worker(request)
    except (OSError, ValueError) as exc:
        raise GraphistryError(f"Некорректная топология Graphistry: {exc}") from exc
    rows = _responses(response, len(topologies), batch)
    return [_restore_partition(value, item.labels) for value, item in zip(rows, topologies)]


def partitions_compact(topology: WeightedTopology) -> list[set[str]]:
    """Группирует уже свёрнутые пары, не создавая полный граф NetworkX."""
    if any(not isinstance(label, str) for label in topology.labels):
        raise GraphistryError("Graphistry ожидает строковые идентификаторы узлов.")
    return _mapped_partitions([topology], batch=False)[0]


def partitions(graph: nx.Graph) -> list[set[str]]:
    """Выполняет PyGraphistry CPU-группировку с запретом сети и ограничением времени."""
    if use_mmap() and not graph.is_directed() and not graph.is_multigraph():
        return partitions_compact(_compact(graph))
    return _json_partitions([_topology(graph)], batch=False)[0]


def partitions_many(graphs: list[nx.Graph]) -> list[list[set[str]]]:
    """Группирует независимые области одним изолированным процессом Graphistry."""
    if use_mmap() and all(not g.is_directed() and not g.is_multigraph() for g in graphs):
        return _mapped_partitions([_compact(graph) for graph in graphs], batch=True)
    return _json_partitions([_topology(graph) for graph in graphs], batch=True)


def _worker_timeout(payload: dict) -> int:
    """Allow more time for large topologies while retaining a bounded worker deadline."""
    graphs = payload['graphs'] if 'graphs' in payload else (payload,)
    if "mmap" in payload:
        records = sum(graph["nodes"] + graph["edges"] for graph in graphs)
    else:
        records = sum(len(graph["nodes"]) + len(graph["edges"]) for graph in graphs)
    extra_minutes = records // _RECORDS_PER_EXTRA_MINUTE
    return min(_MAX_TIMEOUT_SECONDS, _BASE_TIMEOUT_SECONDS + 60 * extra_minutes)


def _run_worker(payload: dict) -> object:
    """Передаёт топологии локальному процессу с запретом сети и общим тайм-аутом."""
    command = [worker_executable(), "-m", "atlas.offline_runner", "atlas.graphistry_worker"]
    timeout = _worker_timeout(payload)
    try:
        result = subprocess.run(
            command, input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, timeout=timeout, check=False,
            cwd=Path(__file__).resolve().parent.parent, env=_worker_environment(),
            creationflags=worker_creation_flags(),
        )
    except subprocess.TimeoutExpired as exc:
        raise GraphistryError(f"Группировка Graphistry превысила лимит {timeout} секунд.") from exc
    except OSError as exc:
        raise GraphistryError(f"Не удалось запустить Graphistry: {exc}") from exc
    if result.returncode:
        details = result.stderr.strip()[-2000:]
        raise GraphistryError(f"Локальный Graphistry завершился с ошибкой: {details}")
    try:
        response = json.loads(result.stdout)
    except ValueError as exc:
        raise GraphistryError("Graphistry вернул ответ, не являющийся JSON.") from exc
    return response
