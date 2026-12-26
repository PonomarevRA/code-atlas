"""Локальное извлечение Graphify и преобразование его графа для интерфейса."""

import json
from itertools import islice
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
import time

from atlas.runtime_paths import worker_creation_flags
from atlas.semantic_process import analyzer_environment
from atlas import roslyn_build
from .runtime import command as provider_command, current_info

MAX_RELATION_ISSUES = 12
IDLE_SECONDS = 600
MAX_BUILD_SECONDS = 2 * 60 * 60
POLL_SECONDS = 5
STAGES = ('start', 'plan', 'chunks', 'cache', 'extract', 'resolved', 'exported')


class GraphifyError(RuntimeError):
    """Ошибка извлечения или некорректный результат Graphify."""


def _offline_environment() -> dict[str, str]:
    """Возвращает окружение дочернего процесса без настроек удалённых провайдеров и каталога вывода."""
    environment = analyzer_environment()
    environment['PYTHONNOUSERSITE'] = '1'
    environment['PYTHONSAFEPATH'] = '1'
    environment["PYTHONHASHSEED"] = "0"
    environment["PYTHONUNBUFFERED"] = "1"
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[3])
    return environment


def _line_number(location: object) -> int | None:
    """Возвращает номер первой строки из L42 или L42-L51 и None для координат без цифр."""
    match = re.search(r"\d+", str(location or ""))
    return int(match.group()) if match else None


def _go_parameter_type_issue(edge: dict, node: dict | None) -> dict | None:
    """Recognize the incomplete AST reference emitted for a Go parameter type."""
    file = edge.get("source_file")
    location = edge.get("source_location")
    if (node is None or not isinstance(edge["source"], str) or edge["target"] != ""
            or edge.get("relation") != "references" or edge.get("context") != "parameter_type"
            or edge.get("confidence") != "EXTRACTED" or edge.get("_origin") != "ast"
            or node.get("file_type") != "code" or node.get("_origin") != "ast"
            or not isinstance(file, str) or len(file) > 1024 or file != node.get("source_file")
            or not isinstance(location, str) or location != node.get("source_location")
            or re.fullmatch(r"L[1-9][0-9]{0,8}", location) is None):
        return None
    path = PurePosixPath(file)
    if (path.suffix != ".go" or path.is_absolute() or ".." in path.parts or path.as_posix() != file
            or any(ord(char) < 32 or char in "\\:" for char in file)):
        return None
    issue = {"code": "GRAPHIFY_GO_PARAMETER_TYPE_UNRESOLVED", "file": file,
             "line": int(location[1:]), "relation": "references", "context": "parameter_type",
             "message": "Graphify вернул ссылку на тип параметра Go без целевого идентификатора. Связь пропущена."}
    if len(edge["source"]) <= 1024:
        issue["sourceNodeId"] = edge["source"]
    return issue


def normalize_graph(raw: dict, graph_path: Path) -> dict:
    """Нормализует raw edges и NetworkX links, сохраняя исходные атрибуты узлов."""
    raw_nodes = raw.get("nodes")
    raw_edges = raw.get("edges", raw.get("links", []))
    if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list):
        raise GraphifyError("Graphify вернул неверный формат nodes/edges.")
    nodes = []
    identifiers = set()
    for item in raw_nodes:
        if not isinstance(item, dict) or item.get("id") is None:
            raise GraphifyError("В графе обнаружен узел без идентификатора.")
        node = dict(item)
        node_id = str(item["id"])
        if node_id in identifiers:
            continue
        identifiers.add(node_id)
        # Graphify emits documentation as rationale, not an executable declaration.
        fallback_kind = "note" if item.get("file_type") == "rationale" else "symbol"
        node.update({
            "id": node_id,
            "label": str(item.get("label") or node_id),
            "kind": str(item.get("kind") or item.get("type") or fallback_kind),
            "file": str(item.get("source_file") or item.get("file") or ""),
            "line": _line_number(item.get("source_location") or item.get("line")),
            "community": item.get("community"),
            "description": str(item.get("description") or ""),
        })
        nodes.append(node)
    edges = []
    implicit_nodes = 0
    source_node_count = len(nodes)
    source_nodes = None
    omitted_edges = 0
    relation_issues = []
    for item in raw_edges:
        if not isinstance(item, dict):
            raise GraphifyError("В графе обнаружена некорректная связь.")
        if item.get("source") is None or item.get("target") is None:
            raise GraphifyError("В графе обнаружена связь без source или target.")
        source = str(item["source"])
        target = str(item["target"])
        if not source or not target:
            if source and source_nodes is None:
                # Clean graphs never allocate another node index for recovery.
                source_nodes = {node["id"]: node for node in islice(nodes, source_node_count)}
            issue = _go_parameter_type_issue(item, source_nodes.get(source) if source_nodes else None)
            if issue is None:
                raise GraphifyError("В графе обнаружена связь с пустым идентификатором.")
            omitted_edges += 1
            if len(relation_issues) < MAX_RELATION_ISSUES:
                relation_issues.append(issue)
            continue
        # NetworkX внутри Graphify MCP создаёт узлы для внешних ссылок сам.
        # Повторяем эту семантику, чтобы интерфейс и MCP показывали один граф.
        for endpoint in (source, target):
            if endpoint in identifiers:
                continue
            identifiers.add(endpoint)
            nodes.append({
                "id": endpoint,
                "label": endpoint,
                "kind": "external",
                "file": "",
                "line": None,
                "community": None,
                "description": "Узел упомянут в связях; определение отсутствует в извлечённых исходниках.",
            })
            implicit_nodes += 1
        edge = dict(item)
        edge.update({
            "source": source,
            "target": target,
            "relation": str(item.get("relation") or "related"),
            "confidence": str(item.get("confidence") or "UNKNOWN"),
        })
        edges.append(edge)
    metadata = {
        "nodeCount": len(nodes),
        "edgeCount": len(edges),
        "omittedEdges": omitted_edges,
        "implicitNodes": implicit_nodes,
        "rawGraphPath": str(graph_path.resolve()),
        "provider": "Graphify",
        "mode": "code-only",
    }
    if omitted_edges:
        metadata["analysisDiagnostics"] = {
            "version": 1, "analysisStatus": "partial", "issues": [],
            "relationCoverage": {"status": "partial", "scope": "graphify-edge-normalization",
                                 "rawEdgeCount": len(raw_edges), "retainedEdgeCount": len(edges),
                                 "omittedEdges": omitted_edges, "issues": relation_issues,
                                 "truncated": omitted_edges > len(relation_issues)},
        }
    return {"nodes": nodes, "edges": edges, "metadata": metadata}


def _checkpoint(path: Path) -> tuple[int, int]:
    """Read a bounded milestone. Empty or malformed writes never extend the deadline."""
    try:
        with path.open('rb') as stream:
            data = stream.read(33)
        if len(data) > 32:
            return (0, 0)
        fields = data.decode('ascii').split()
        if len(fields) == 3 and fields[0] == 'chunks':
            name, count, total = fields
            if not (count.isdecimal() and total.isdecimal() and 0 < int(count) <= int(total)):
                return (0, 0)
        else:
            name, count = fields
            total = None
        if not count.isdecimal():
            return (0, 0)
        stage = STAGES.index(name)
        from atlas.build_progress import active_progress
        reporter = active_progress()
        current = (stage, int(count))
        if reporter is not None:
            previous, done, _ = reporter.extraction
            if current > (STAGES.index(previous), done):
                reporter.extraction = (name, int(count), int(total) if total else None)
        return current
    except (OSError, ValueError):
        return (0, 0)


def _wait_for_chunks(process, checkpoint: Path) -> subprocess.CompletedProcess:
    """Drain both pipes while enforcing a stall timeout and an absolute job budget."""
    started = last_progress = time.monotonic()
    latest = (0, 0)
    awaiting_plan = roslyn_build.active()
    while True:
        now = time.monotonic()
        remaining = min(started + MAX_BUILD_SECONDS, last_progress + IDLE_SECONDS) - now
        if remaining <= 0:
            reason = (f'общий лимит {MAX_BUILD_SECONDS} секунд'
                      if now >= started + MAX_BUILD_SECONDS
                      else f'{IDLE_SECONDS} секунд без продвижения')
            raise GraphifyError(f'Graphify остановлен ({reason}). Этап {STAGES[latest[0]]}, выполнено {latest[1]}.')
        try:
            interval = 0.1 if awaiting_plan else POLL_SECONDS
            stdout, stderr = process.communicate(timeout=min(interval, remaining))
            return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)
        except subprocess.TimeoutExpired:
            if awaiting_plan and (checkpoint.parent / 'request.json').is_file():
                roslyn_build.respond(checkpoint.parent, started + MAX_BUILD_SECONDS)
                last_progress = time.monotonic()
                awaiting_plan = False
            current = _checkpoint(checkpoint)
            if current > latest:
                latest = current
                last_progress = time.monotonic()


def _run_provider(command, output: Path, chunked: bool) -> subprocess.CompletedProcess:
    """Isolate progress per invocation and reap interrupted workers before removing scratch files."""
    options = dict(cwd=output, env=_offline_environment(), text=True,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=worker_creation_flags())
    if not chunked:
        return subprocess.run(command, timeout=IDLE_SECONDS, check=False, **options)
    with tempfile.TemporaryDirectory(dir=output, prefix='.watch-') as scratch:
        checkpoint = Path(scratch) / 'progress'
        options['env']['ATLAS_CHUNK_PROGRESS'] = str(checkpoint)
        if roslyn_build.active():
            options['env']['ATLAS_ROSLYN_FIRST'] = '1'
        with subprocess.Popen(command, **options) as process:
            try:
                return _wait_for_chunks(process, checkpoint)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()


def build_graph(project_path: Path, output_parent: Path, *, chunked: bool = True,
                chunk_max_files: int = 32, chunk_target_bytes: int = 2 * 1024 * 1024) -> dict:
    """
    Строит граф с контролем продвижения пакетов и общим пределом времени.

    Исходный проект не изменяется. Семантическая обработка и генерация через
    LLM отключены явным --code-only. Все грамматики должны быть установлены.
    По умолчанию целые файлы извлекаются ограниченными пакетами, после чего
    Graphify выполняет штатное глобальное разрешение по своему кэшу. Параметры
    chunk_max_files и chunk_target_bytes ограничивают пакет, а не общий RSS.
    chunked=False оставляет прежний монолитный путь для проверки эквивалентности.

    Args:
        project_path: Корень исходников; не изменяется.
        output_parent: Отдельный каталог результата и временного кэша.
        chunked: Использовать общий standalone pipeline с явными ошибками отдельных файлов.
        chunk_max_files: Максимальное число целых файлов в обычном пакете.
        chunk_target_bytes: Целевой размер пакета, не ограничение общего RSS.
    Returns:
        Нормализованный граф с отдельными diagnostic nodes и coverage при частичном анализе.
    Raises:
        GraphifyError: Runtime, глобальная целостность или формат результата недействителен.
    """
    project_path = project_path.expanduser().resolve()
    output_parent = output_parent.expanduser().resolve()
    if not project_path.is_dir():
        raise GraphifyError("Укажите существующий каталог проекта.")
    if output_parent == project_path or project_path in output_parent.parents:
        raise GraphifyError("Каталог данных должен находиться вне исходного проекта.")
    output_parent.mkdir(parents=True, exist_ok=True)
    integration = current_info(project_path)
    if not integration['available']:
        raise GraphifyError('Graphify provider unavailable; select an installed independent runtime')
    if type(chunked) is not bool:
        raise GraphifyError('chunked должен быть логическим значением.')
    if type(chunk_max_files) is not int or not 1 <= chunk_max_files <= 1024:
        raise GraphifyError('chunk_max_files должен быть от 1 до 1024.')
    if type(chunk_target_bytes) is not int or not 1 <= chunk_target_bytes <= 64 * 1024 * 1024:
        raise GraphifyError('chunk_target_bytes должен быть от 1 до 67108864.')
    if chunked:
        command = provider_command('graphify-chunks', [str(project_path), str(output_parent),
                                   '--max-files', str(chunk_max_files),
                                   '--target-bytes', str(chunk_target_bytes)])
    else:
        command = provider_command('graphify', ['extract', str(project_path), '--code-only', '--no-cluster',
                                               '--out', str(output_parent), '--max-workers', '1'])
    try:
        result = _run_provider(command, output_parent, chunked)
    except subprocess.TimeoutExpired as exc:
        raise GraphifyError(f"Извлечение Graphify превысило лимит {IDLE_SECONDS} секунд.") from exc
    except OSError as exc:
        raise GraphifyError(f"Не удалось запустить Graphify: {exc}") from exc
    if result.returncode:
        details = (result.stderr or result.stdout).strip()[-4000:]
        raise GraphifyError(f"Graphify завершился с кодом {result.returncode}: {details}")
    graph = _read_result(output_parent, chunked, project_path)
    graph["metadata"]["buildLog"] = (result.stdout + result.stderr)[-12000:]
    graph["metadata"]["integration"] = integration
    return graph


def _read_result(output_parent: Path, chunked: bool, project_path: Path) -> dict:
    """Return a normalized graph from a completed job, checking chunk evidence first.

    The project root is used solely to verify original bytes for declaration recovery.
    Invalid output or inconsistent chunk evidence raises GraphifyError.
    """
    graph_path = output_parent / "graphify-out" / "graph.json"
    try:
        raw = json.loads(graph_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GraphifyError(f"Не удалось прочитать результат Graphify: {exc}") from exc
    if not isinstance(raw, dict):
        raise GraphifyError("Корень графа Graphify должен быть объектом JSON.")
    graph = normalize_graph(raw, graph_path)
    del raw
    if chunked:
        from .chunking import read_chunk_report
        try:
            graph['metadata']['chunkAnalysis'] = read_chunk_report(output_parent)
            identities = graph['metadata']['chunkAnalysis'].get('sourceFiles', [])
            graph['metadata']['sourceFileHashes'] = {item['file']: item['sha256'] for item in identities}
            if 'parserAdaptations' in graph['metadata']['chunkAnalysis']:
                graph['metadata']['parserAdaptations'] = graph['metadata']['chunkAnalysis']['parserAdaptations']
            diagnostics = graph['metadata']['chunkAnalysis'].get('analysisDiagnostics')
            if diagnostics is not None:
                from atlas.analysis_diagnostics import attach_diagnostics
                if graph['metadata']['chunkAnalysis'].get('parseErrorIndices'):
                    from atlas.c_partial_declarations import recover_c_definitions
                    recover_c_definitions(graph, project_path)
                attach_diagnostics(graph, diagnostics)
        except (OSError, ValueError, TypeError) as error:
            raise GraphifyError('Не удалось проверить результат чанкового анализа Graphify.') from error
    return graph
