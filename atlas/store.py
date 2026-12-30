"""Хранение проектов и последовательная фоновая сборка неизменяемых снимков."""

from concurrent.futures import Future, ThreadPoolExecutor
from collections import OrderedDict
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from pathlib import Path
from threading import Lock, RLock
from uuid import uuid4

from .desktop_activity import user_initiated_activity
from .code_tree_adapter import build_graph, has_code_inputs
from .code_tree_compact import CompactContext
from .enrichment_chunks import EnrichmentTrees
from .build_progress import BuildProgress, inventory_outline, track_build
from .map_readiness import build_readiness
from . import early_declarations
from .language_analysis.build import preview
from .language_analysis.runtime import AnalysisCache
from .enrichment_pipeline import enrich_snapshot
from .source_viewer import pin_source_reads
from .mod_analysis import active_analysis_rules, assert_analysis_rules_current
from .project_file_inventory import project_file_inventory
from .health_snapshot_overlay import apply_overlay, overlay_stamp
from .mod_store import ModStore, ModError
from .mod_grouping import resolve as mod_grouping_provider
from .grouping import GROUPING_VERSION, enrich_graph
from .grouping_reuse import GroupingReuse
from .snapshot_object_store import VerifiedSnapshotObjects
from .grouping_providers import DEFAULT_ALGORITHM, get_provider
from .graphistry_provider import GraphistryError
from .grouping_cache import cache_path, read_cached_graph, source_stamp
from .health_payload_codec import encode_health_payloads, decode_health_payloads
from .health_snapshot_overlay import rebase_health
from .mcp_graph import build_mcp_graph
from .graph_context import read_graph_node, read_graph_neighbors
from .project_storage import historical_graph, published_snapshots, snapshot_directory, temporary_extraction_cache
from .semantic_overlay import SemanticOverlayReader, semantic_stamp
from .search_pages import SearchPages
from .interactive_snapshot import InteractiveSnapshot, MAX_RETAINED_SOURCE_BYTES
from .snapshot_objects import write_snapshot, read_snapshot
from .progressive_map import publish_progressive_map, read_orientation
from .preview_refresh import PreviewRefresh
from .map_maintenance import MapMaintenance, guard_executor, map_operation


MAX_PUBLISHED_PROJECTS = 8
# Бюджет измеряется размером JSON на диске, а не RSS Python-процесса.
MAX_PUBLISHED_SOURCE_BYTES = 128 * 1024 * 1024
MAX_OVERVIEW_CONTEXTS = 8
# Account serialized bounded evidence, never full graphs or process RSS.
MAX_OVERVIEW_CACHE_BYTES = 4 * 1024 * 1024


class StoreError(Exception):
    """Ошибка пользовательского запроса с HTTP-статусом."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def write_json(path: Path, value: dict):
    """Атомарно заменяет JSON: незавершённая запись не портит прошлый снимок."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # CLI exports may derive the same MCP file while the server also requests it.
    # Each writer needs its own staging file before the atomic replacement.
    temporary = path.with_name(f'.{path.name}.{uuid4().hex}.tmp')
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, separators=(',', ':')), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class ProjectStore:
    """Один процесс приложения владеет каталогом данных и одной очередью сборки."""

    def __init__(self, data_dir: Path):
        """
        Create the registered project store and its queue-tracked maintenance boundary.

        Args:
            data_dir: Explicit owned application storage root; source repositories remain outside it.
        """
        self.data_dir = data_dir.resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.registry = self.data_dir / "projects.json"
        self.lock = RLock()
        self.maintenance = MapMaintenance()
        self.grouping_lock = Lock()
        self.jobs = {}
        self.active_job = None
        self._progress = None
        from .usage_metrics import UsageMetrics
        self.usage = UsageMetrics()
        self.mods = ModStore(self.data_dir, usage=self.usage)
        self.graph_provider = 'code-tree'
        self.executor = guard_executor(ThreadPoolExecutor(max_workers=1, thread_name_prefix=self.graph_provider), self.maintenance)
        self.projects = self._load_projects()
        self.preview_refresh = PreviewRefresh(self.maintenance)
        # Один разобранный опубликованный снимок на проект. Ключ включает stamp файла,
        # чтобы перезапись той же ревизии не отдавала старый разбор.
        self._published_graph: OrderedDict[str, tuple[str, list[int], dict]] = OrderedDict()
        self._code_tree_context = CompactContext()
        self._enrichment_trees = EnrichmentTrees()
        self._grouping_reuse = GroupingReuse()
        self._verified_objects = VerifiedSnapshotObjects()
        self.language_cache = AnalysisCache()
        self._search_pages = SearchPages()
        self._search_facts_key = None
        self._search_facts = None
        self.overview_lock = Lock()
        self._overview_pending = {}
        self._overview_cache = OrderedDict()
        self._overview_cache_bytes = 0
        self.capture_build_provenance = None
        self._search_file_ids = None
        self._worktree_search_pages = OrderedDict()
        self.on_snapshot_published = None
        self.semantic_overlay = SemanticOverlayReader()

    def _load_projects(self) -> dict:
        """Восстанавливает реестр; прерванные сборки отмечает как ошибочные."""
        if not self.registry.exists():
            return {}
        try:
            projects = json.loads(self.registry.read_text(encoding="utf-8"))
            if not isinstance(projects, dict):
                raise ValueError("ожидается объект")
            for project_id, project in projects.items():
                if not isinstance(project, dict) or project.get("id") != project_id:
                    raise ValueError("неверная запись проекта")
                if project.get("status") in {"queued", "running"}:
                    project["status"] = "failed"
                    project["error"] = "Приложение остановилось во время сборки. Запустите её снова."
            return projects
        except (ValueError, OSError) as error:
            raise RuntimeError(f"Не удалось прочитать реестр {self.registry}: {error}") from error

    def _public(self, project: dict) -> dict:
        """
        Исключает внутренние пути к снимкам и добавляет id опубликованной ревизии.

        Args:
            project: Внутренняя регистрация; наружу не выходят поля с префиксом _.
        Returns:
            Независимый словарь публичных скалярных полей и доступности снимка.
        """
        public = {key: value for key, value in project.items() if not key.startswith("_")}
        graph_path = project.get("_graph")
        public["snapshotId"] = Path(graph_path).parent.name if graph_path else None
        public["snapshotAvailable"] = bool(graph_path and Path(graph_path).is_file())
        public.setdefault('analysisStatus', 'unknown')
        return public

    def list_projects(self) -> dict:
        """Возвращает согласованный снимок списка проектов и текущей сборки."""
        with self.lock:
            projects = [self._public(item) for item in self.projects.values()]
            active = self.get_job(self.active_job) if self.active_job else None
            return deepcopy({"projects": projects, "activeJob": active})

    def _project(self, project_id: str) -> dict:
        """Находит проект по ID, никогда не используя ID как файловый путь."""
        if project_id not in self.projects:
            raise StoreError("Проект не найден", 404)
        return self.projects[project_id]

    def build_progress(self, job_id):
        """Return a detached outline for this exact active job without opening a snapshot."""
        with self.lock:
            if self._progress is not None and job_id == self.active_job:
                return deepcopy(self._progress.snapshot())
        return None

    @map_operation
    def add(self, path_text: str, *, include_excel: bool | None = None) -> dict:
        """Queue a folder. Omitted Excel preference reuses the last successful selection."""
        path = Path(path_text).expanduser()
        if not path.is_absolute():
            raise StoreError("Укажите абсолютный путь к каталогу проекта")
        if not path.is_dir():
            raise StoreError("Каталог проекта не существует или недоступен")
        path = path.resolve()
        if path == self.data_dir or self.data_dir in path.parents:
            raise StoreError("Каталог данных приложения нельзя анализировать как проект")
        project_id = sha256(str(path).encode()).hexdigest()[:16]
        with self.lock:
            if self.active_job:
                raise StoreError("Дождитесь завершения текущей сборки", 409)
            if project_id not in self.projects:
                self.projects[project_id] = {
                    "id": project_id, "name": path.name, "path": str(path),
                    "status": "queued", "nodeCount": 0, "edgeCount": 0,
                }
            job = self._submit(project_id, include_excel=include_excel)
            public = self._public(self.projects[project_id])
            if include_excel is not None:
                public['includeExcel'] = include_excel
            return {"project": public, "job": job}

    @map_operation
    def rebuild(self, project_id: str, *, engine_update: bool = False) -> dict:
        """Keep the published map available and bypass old facts for an engine upgrade."""
        with self.lock:
            self._project(project_id)
            if self.active_job:
                raise StoreError("Дождитесь завершения текущей сборки", 409)
            return {"job": self._submit(project_id, engine_update=engine_update)}

    def _persist_update(self, project: dict, **changes) -> None:
        """Under the store lock, persist a candidate revision before exposing it to readers."""
        candidate = {**project, **changes}
        write_json(self.registry, {**self.projects, project['id']: candidate})
        project.update(changes)

    def _submit(self, project_id: str, *, include_excel: bool | None = None, engine_update=False) -> dict:
        """Pin the input choice and reason on the job until its snapshot has been published."""
        job_id = uuid4().hex
        job = {"id": job_id, "projectId": project_id, "status": "queued"}
        if engine_update:
            job['engineUpdate'] = True
        project = self.projects[project_id]
        if include_excel is not None or 'includeExcel' in project:
            job['includeExcel'] = project.get('includeExcel', False) if include_excel is None else include_excel
        self._persist_update(project, status="queued", error=None)
        self.jobs[job_id] = job
        self.active_job = job_id
        self._progress = BuildProgress(project_id)
        self.executor.submit(self._build, job_id)
        return self.get_job(job_id)

    def _build(self, job_id: str):
        """Защищает сборку от App Nap до публикации, затем запускает фоновые индексы."""
        with user_initiated_activity('Code Atlas map build'):
            job = self._build_snapshot(job_id)
        if job["status"] == "completed" and self.on_snapshot_published:
            try:
                self.on_snapshot_published(job["projectId"], job_id)
            except Exception:
                # Производный поиск не должен отменять успешную публикацию карты.
                pass
            finally:
                with self.lock:
                    job['followupsPending'] = False

    def _build_snapshot(self, job_id: str) -> dict:
        """
        Собирает ревизию и одной записью реестра меняет текущий снимок и историю.

        Счётчики публикации относятся к job_id. Удаляемая временная карта
        останавливается на границе этапов до атомарной записи реестра.

        Args:
            job_id: ID уже зарегистрированной задачи текущего worker.
        Returns:
            Итоговое задание. Частичная карта публикуется с analysisStatus=partial;
            исключение сохраняет прежнюю карту и переводит задачу в failed.
        """
        with self.lock:
            job = self.jobs[job_id]
            project = self.projects[job["projectId"]]
            job["status"] = project["status"] = "running"
            self._progress.stage = 'inventory'
            project_path = Path(project["path"])
        output = None
        try:
            self._progress.check_cancelled()
            capture = self.capture_build_provenance
            provenance = capture(project_path) if capture else None
            output = snapshot_directory(self.data_dir, project['id'], job_id)
            snapshot_started = datetime.now(timezone.utc).isoformat()
            inventory = project_file_inventory(project_path, large=True)
            outline = inventory_outline(inventory)
            with self.lock:
                self._progress.outline = outline
                self._progress.check_cancelled()
                self._progress.stage = 'extraction'
            analysis_rules = active_analysis_rules(self.mods, inventory=inventory)
            with (track_build(self._progress), temporary_extraction_cache(output),
                  preview(project_path, output, inventory, analysis_rules, self.language_cache,
                          progress=self._progress) as local):
                if job.get('includeExcel') and not has_code_inputs(inventory, project_path):
                    if output.is_relative_to(project_path):
                        raise StoreError('Каталог снимков должен находиться вне проекта.')
                    output.mkdir(parents=True, exist_ok=True)
                    from .excel_map import workbook_graph
                    graph = workbook_graph(inventory)
                else:
                    graph = build_graph(project_path, output, inventory=inventory,
                                        previous_raw=None if job.get('engineUpdate') else project.get('_rawGraph'))
            if job.get('includeExcel'):
                from .excel_map import add_workbooks
                add_workbooks(graph, project_path, inventory)
            with self.lock:
                self._progress.check_cancelled()
                self._progress.stage = 'enrichment'
            if local is not None:
                local.attach(graph)
            from .usage_metrics import observe
            for mod in analysis_rules.get('mods', []):
                observe(self.usage, 'rule_pass', mod['id'])
            self._enrichment_trees.start(project_path)
            # A standalone provider may report partial results for stale inputs.
            # Publication must reject any read that crossed the extracted revision.
            with pin_source_reads(project_path, graph['metadata'].get('sourceFileHashes')):
                graph = enrich_snapshot(graph, project_path, analysis_rules=analysis_rules,
                                        file_inventory=inventory, progress=self._progress,
                                        consume=True, trees=self._enrichment_trees)
            graph = enrich_graph(graph, reuse=self._grouping_reuse)
            if capture:
                if capture(project_path) != provenance:
                    raise StoreError("Shared base source changed during the build.", 409)
                graph["metadata"]["worktreeBase"] = provenance
            graph["metadata"]["snapshotId"] = job_id
            with self.lock:
                self._progress.analysis = ('completed', 8, 8)
                self._progress.stage = 'publication'
            graph_path = output / "atlas-graph.json"
            mcp_path = output / "mcp-graph.json"
            self._progress.publication('encode')
            payload = encode_health_payloads(graph)
            from .code_tree_topology_storage import publish_topology
            self._verified_objects.start()
            self._progress.publication('objects')
            with track_build(self._progress):
                manifest = write_snapshot(graph_path, payload, verified=self._verified_objects)
            self._progress.publication('topology')
            publish_topology(graph_path, payload, manifest, budget=MAX_PUBLISHED_SOURCE_BYTES)
            job['snapshotObjects'] = {'reused': self._verified_objects.hits,
                                      'verified': self._verified_objects.checked,
                                      'written': self._verified_objects.written}
            del payload
            self._progress.publication('preview')
            publish_progressive_map(self.data_dir, graph_path, graph)
            from .position_context.storage import publish_position_index
            publish_position_index(graph_path, project_path, graph, manifest)
            with self.lock:
                # Отмена и выбор новой ревизии упорядочены одной блокировкой.
                self._progress.publication('registry')
                # Неуспешная сборка сюда не попадает и не сбрасывает прошлый разбор.
                assert_analysis_rules_current(self.mods, analysis_rules, inventory=inventory)
                self._persist_update(
                    project, status="completed", error=None,
                    **({'includeExcel': job['includeExcel']} if 'includeExcel' in job else {}),
                    **{key: graph.get('metadata', {}).get('analysisDiagnostics', {}).get(key, default)
                       for key, default in (('analysisStatus', 'unknown'), ('errorCount', 0),
                                            ('failedFileCount', None), ('excludedDataCount', None),
                                            ('sourceFileCount', None), ('processedFileCount', None))},
                    programNodeCount=len(graph['nodes']) - graph.get('metadata', {}).get('diagnosticNodeCount', 0),
                    diagnosticNodeCount=graph.get('metadata', {}).get('diagnosticNodeCount', 0),
                    nodeCount=len(graph["nodes"]), edgeCount=len(graph["edges"]),
                    snapshotStartedAt=snapshot_started, updatedAt=datetime.now(timezone.utc).isoformat(),
                    _publishedSnapshots=published_snapshots(self.data_dir, project, graph_path),
                    _graph=str(graph_path), _rawGraph=graph["metadata"]["rawGraphPath"],
                    _codeTreeFingerprint=graph["metadata"].get("integration", {}).get("engineFingerprint"),
                    _mcpGraph=str(mcp_path), _mcpGraphLazy=True,
                )
                self._published_graph.pop(project["id"], None)
                job["status"] = "completed"
                job['analysisStatus'] = project['analysisStatus']
                job['errorCount'] = project['errorCount']
                job['followupsPending'] = bool(self.on_snapshot_published)
        except Exception as error:
            with self.lock:
                message = str(error)[-4000:] or type(error).__name__
                project.update(status="failed", error=message)
                job.update(status="failed", error=message)
        finally:
            if output is not None:
                early_declarations.cleanup(output)
            with self.lock:
                try:
                    if job["status"] != "completed":
                        write_json(self.registry, self.projects)
                except OSError as error:
                    message = f"Не удалось сохранить реестр: {error}"
                    project.update(status="failed", error=message)
                    job.update(status="failed", error=message)
                if job["status"] == "completed":
                    self._progress.complete()
                job['progress'] = self._progress.finish(self._public(project))
                self._progress = None
                self.active_job = None
                # История текущей сессии ограничена; снимки на диске сохраняются.
                while len(self.jobs) > 100:
                    self.jobs.pop(next(iter(self.jobs)))
        return job

    def cancel_retired_build(self):
        """
        Запрашивает остановку сборки при закрытии отдельного временного хранилища.

        Уже опубликованный снимок остаётся доступен текущим читателям.
        Владелец удалит каталог после выхода worker и всех читателей.
        """
        with self.lock:
            if self.active_job and self.jobs[self.active_job]['status'] in ('queued', 'running'):
                self._progress.request_cancel()

    def get_job(self, job_id: str) -> dict:
        """Возвращает прогресс конкретной сборки текущей сессии."""
        with self.lock:
            if job_id not in self.jobs:
                raise StoreError("Сборка не найдена. Обновите список проектов.", 404)
            job = deepcopy(self.jobs[job_id])
            if job_id == self.active_job and self._progress is not None:
                project = self._project(job['projectId'])
                if job['status'] in {'completed', 'failed'}:
                    job['progress'] = self._progress.finish(self._public(project))
                else:
                    job['progress'] = deepcopy(self._progress.snapshot())
            return job

    def map_progress(self, project_id):
        """Read only one registry entry and the matching job, never the serialized graph."""
        with self.lock:
            project = self._public(self._project(project_id))
            active = self.jobs.get(self.active_job)
            job = self.get_job(self.active_job) if active and active['projectId'] == project_id else None
            return build_readiness(project, job)

    def _snapshot_path(self, project_id: str, field: str) -> Path:
        """
        Select a registry pointer under lock and verify its file after releasing the lock.

        Args:
            project_id: Registered project.
            field: Registry field for the requested snapshot artifact.
        Returns:
            A resolved file within the Atlas data directory.
        Raises:
            StoreError: The project is unknown or its artifact is unavailable.
        """
        with self.lock:
            value = self._project(project_id).get(field)
        return self._resolve_snapshot_path(value)

    def _resolve_snapshot_path(self, value) -> Path:
        """
        Validate the exact pointer selected by the caller without consulting the registry.

        Args:
            value: Snapshot artifact path recorded when the caller selected the project.
        Returns:
            The canonical path to the registered file.
        Raises:
            StoreError: The pointer is empty, missing or outside the data directory.
        """
        if not value:
            raise StoreError("Карта ещё не построена", 409)
        path = Path(value).resolve()
        if not path.is_relative_to(self.data_dir) or not path.is_file():
            raise StoreError("Снимок карты отсутствует. Перестройте проект.", 409)
        return path

    @map_operation
    def get_graph(self, project_id: str, algorithm: str = DEFAULT_ALGORITHM) -> dict:
        """
        Возвращает группировку существующей карты или запускает восстановление потерянного снимка.

        Args:
            project_id: Явно открываемый текущий проект.
            algorithm: Зарегистрированная группировка опубликованного графа.
        Returns:
            Граф существующего снимка; намеренно очищенная карта требует ручной сборки.
        Raises:
            SnapshotRecoveryPending: Одна попытка восстановления поставлена в очередь,
                выполняется или уже завершилась ошибкой; HTTP409 содержит code и jobId.
            StoreError: Неизвестный проект/алгоритм, небезопасный путь или отсутствие карты.
        """
        try:
            mod_grouping_provider(self.mods, algorithm) if algorithm.startswith("mod.") else get_provider(algorithm)
        except ValueError as error:
            raise StoreError(str(error), 400) from error
        from .snapshot_recovery import ensure_current_snapshot
        ensure_current_snapshot(self, project_id)
        path = self._snapshot_path(project_id, "_graph")
        # Готовая производная уже содержит исходные узлы и связи: повторно
        # разбирать большой raw JSON на каждом тёплом запросе не требуется.
        health_stamp = overlay_stamp(path)
        graph = read_cached_graph(path, algorithm)
        from_cache = graph is not None
        if not from_cache:
            with self.lock:
                path = self._snapshot_path(project_id, "_graph")
                health_stamp = overlay_stamp(path)
                graph = self._base_snapshot(project_id, path)
                # Пока держим lock, отсутствие записи означает, что прочитанный
                # граф превысил лимит и принадлежит только этому запросу.
                shared = project_id in self._published_graph
            if shared:
                # Снимок кэша неизменяем. Копируем вне блокировки реестра.
                graph = deepcopy(graph)
        # Группировка меняет владельцев файлов. Движкам нужны исходные
        # проекты, поэтому готовую производную не передаём для их обнаружения.
        callback = getattr(self, 'on_map_used', None)
        status = None
        if callback is not None:
            try:
                status = callback(project_id, path.parent.name, discovery_graph=None if from_cache else graph)
            except (StoreError, ValueError):
                # Optional discovery cannot prevent opening an existing map.
                pass
        if not from_cache and (graph["metadata"].get("groupingVersion") != GROUPING_VERSION
                               or graph["metadata"].get("groupingProvider") != algorithm):
            graph = self._grouped_graph(path, graph, algorithm, health_stamp)
        graph["metadata"]["snapshotId"] = path.parent.name
        graph["metadata"].pop("rawGraphPath", None)
        with self.lock:
            if overlay_stamp(path) != health_stamp:
                # A grouped cache can contain an earlier overlay. A delta is
                # relative to captured bytes, so it must never patch that stale base.
                captured = self._published_snapshot(project_id, path)
                graph = rebase_health(graph, captured)
            else:
                graph = apply_overlay(graph, path)
            graph = self.semantic_overlay.project(graph, path, self.mods)
        if status is not None:
            graph = {**graph, 'metadata': {**graph['metadata'], 'semanticEngines': status}}
        return graph

    def _grouped_graph(self, path: Path, graph: dict, algorithm: str, health_stamp=None) -> dict:
        """Кэширует производную раскладку отдельно от неизменяемого исходного снимка.

        Отдельная блокировка предотвращает дублирующие расчёты, не задерживая
        чтение реестра, публикацию другой ревизии и запросы к MCP.
        """
        with self.grouping_lock:
            # Другой запрос мог завершить расчёт, пока этот ожидал блокировку.
            cached = read_cached_graph(path, algorithm)
            if cached is not None:
                return cached
            stamp = source_stamp(path)
            acquired_health = tuple(health_stamp) if health_stamp is not None else overlay_stamp(path)
            try:
                if algorithm.startswith("mod."):
                    result = enrich_graph(graph, algorithm, provider_override=mod_grouping_provider(self.mods, algorithm))
                else:
                    result = enrich_graph(graph, algorithm)
            except (GraphistryError, ModError) as error:
                raise StoreError(str(error), 503) from error
            with self.lock:
                publish = source_stamp(path) == stamp and overlay_stamp(path) == acquired_health
            if publish:
                # Serialize outside the global lock. A later refresh may make
                # this old-stamped cache obsolete, but readers will reject it.
                write_json(cache_path(path, algorithm), {"sourceStamp": stamp, 'overlayStamp': list(acquired_health), "graph": result})
            return result

    def _remember_graph(self, project_id: str, snapshot_path: Path) -> dict:
        """Возвращает копию опубликованного снимка той же ревизии без повторного чтения файла.

        Вызывающий уже держит `self.lock`. Копия нужна, потому что маршруты дописывают
        metadata. Битый JSON не запоминается: следующий вызов снова читает диск и снова
        отвечает 409. Это не кэш группировки и не кэш рабочей копии.
        """
        return deepcopy(self._published_snapshot(project_id, snapshot_path))

    def _published_snapshot(self, project_id: str, snapshot_path: Path) -> dict:
        """Return the same optional semantic projection to every pinned graph consumer."""
        graph = self._base_snapshot(project_id, snapshot_path)
        return self.semantic_overlay.project(graph, snapshot_path, self.mods)

    def _base_snapshot(self, project_id: str, snapshot_path: Path) -> dict:
        """Закрепляет внутренний снимок без копирования; вызывающий держит `self.lock`.

        Возвращённый граф принадлежит хранилищу и не должен изменяться или выходить
        наружу. Точечные читатели копируют только выбранные факты; читатели полного
        графа используют `_remember_graph`, сохраняя изоляцию своих изменений.
        """
        snapshot_id = snapshot_path.parent.name
        try:
            stamp = [*source_stamp(snapshot_path), *overlay_stamp(snapshot_path)]
        except (OSError, ValueError, TypeError) as error:
            raise StoreError('Не удалось прочитать карту. Перестройте проект.', 409) from error
        cached = self._published_graph.get(project_id)
        if cached is not None and cached[0] == snapshot_id and cached[1] == stamp:
            self._published_graph.move_to_end(project_id)
            return cached[2]
        self._published_graph.pop(project_id, None)
        graph = self._read_graph(snapshot_path)
        graph["metadata"]["snapshotId"] = snapshot_id
        apply_overlay(graph, snapshot_path)
        self._retain_published(project_id, snapshot_id, stamp, graph)
        return graph

    def _retain_published(self, project_id: str, snapshot_id: str, stamp: list[int], graph: dict) -> None:
        """Удерживает недавние снимки в пределах числа проектов и суммарного размера JSON.

        Вызывающий держит `self.lock`. Крупный одиночный снимок остаётся доступным
        текущему запросу, но не вытесняет все остальные и не сохраняется в памяти.
        Вытеснение не удаляет опубликованные файлы; следующий запрос читает их снова.
        """
        size = stamp[1] + (stamp[3] if len(stamp) > 3 else 0)
        if size > MAX_PUBLISHED_SOURCE_BYTES:
            return
        retained_size = sum(entry[1][1] + (entry[1][3] if len(entry[1]) > 3 else 0) for entry in self._published_graph.values())
        while self._published_graph and (len(self._published_graph) >= MAX_PUBLISHED_PROJECTS
                                         or retained_size + size > MAX_PUBLISHED_SOURCE_BYTES):
            _, removed = self._published_graph.popitem(last=False)
            retained_size -= removed[1][1] + (removed[1][3] if len(removed[1]) > 3 else 0)
        self._published_graph[project_id] = (snapshot_id, stamp, graph)

    def _read_graph(self, path: Path, *, projection=None) -> dict:
        """
        Читает legacy JSON или manifest и проверяет полный исходный граф.

        Manifest-объекты проверяются по хэшу и бюджетам до восстановления DTO;
        повреждение, недоступный объект или неверная схема дают StoreError(409).
        Алгоритмы представления и анализ исходников здесь не запускаются.
        """
        try:
            if projection is None:
                graph = decode_health_payloads(read_snapshot(path))
            else:
                graph = decode_health_payloads(read_snapshot(path, projection=projection), read_only=True)
            if not isinstance(graph, dict) or not isinstance(graph.get("nodes"), list) or not isinstance(graph.get("edges"), list):
                raise ValueError("неверный формат графа")
            if not isinstance(graph.get("metadata"), dict):
                raise ValueError("неверный формат метаданных")
            for node in graph["nodes"]:
                if not isinstance(node, dict) or not isinstance(node.get("id"), str):
                    raise ValueError("неверный формат узла")
            for edge in graph["edges"]:
                if not isinstance(edge, dict) or not isinstance(edge.get("source"), str) or not isinstance(edge.get("target"), str):
                    raise ValueError("неверный формат связи")
            return graph
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise StoreError("Не удалось прочитать карту. Перестройте проект.", 409) from error

    @map_operation
    def raw_graph(self, project_id: str) -> Path:
        """Возвращает неизменённый исходный результат извлечения кода."""
        return self._snapshot_path(project_id, "_rawGraph")

    @map_operation
    def published_mcp_graph(self, project_id: str) -> Path:
        """Закрепляет последнюю общую карту для экспортируемой stdio-конфигурации."""
        with self.lock:
            snapshot_path = self._snapshot_path(project_id, "_graph")
            return self._mcp_graph_path(project_id, snapshot_path)

    @map_operation
    def project_overview(self, project_id: str, snapshot_id: str | None = None) -> dict:
        """
        Читает холодный обзор вне registry lock и переиспользует ограниченное свидетельство ревизии.

        Args:
            project_id: Существующая регистрация проекта.
            snapshot_id: Необязательная ожидаемая ревизия; другая ревизия отвергается.
        Returns:
            Независимый DTO; состояние задачи актуально, health overlay не меняет статический обзор.
            Вызывающий не должен удерживать self.lock: ожидание overview_lock всегда идёт вне неё.
        Raises:
            StoreError: Неизвестная регистрация (404), смена ревизии/источника (409) или слишком большой DTO (413).
        """
        from .project_overview import compose_project_overview
        project, path, job = self._overview_scope(project_id, snapshot_id)
        if path is None:
            return compose_project_overview(project, None, job)
        # Share only overlapping reads. Each caller still gets current job state
        # and a detached result, and later requests must validate the object stamp.
        revision = project['snapshotId']
        key = project_id, revision, path
        with self.lock:
            pending = self._overview_pending.get(key)
            owner = pending is None
            if owner:
                pending = self._overview_pending[key] = Future()
        if owner:
            try:
                pending.set_result(self._overview_evidence(project_id, revision, path))
            except BaseException as error:
                pending.set_exception(error)
                raise
            finally:
                with self.lock:
                    self._overview_pending.pop(key, None)
        captured = pending.result()
        current, current_path, job = self._overview_scope(project_id, revision)
        if current_path != path:
            raise StoreError('Путь снимка изменился во время чтения обзора.', 409)
        return deepcopy(compose_project_overview(current, captured, job))

    def _overview_evidence(self, project_id, snapshot_id, path):
        """Share immutable evidence after checking the registry and object versions outside its lock."""
        from .project_overview import snapshot_overview
        # No caller waits for this lock while holding the registry lock. The
        # separate serial cold path prevents duplicate hydrations without
        # delaying list_projects/get_job or pinning a full graph in their LRU.
        with self.overview_lock:
            before = self._overview_source_stamp(path)
            key = project_id, str(path), tuple(before)
            cached = self._overview_cache.get(key)
            size = 0
            if cached is not None:
                self._overview_cache.move_to_end(key)
                captured = cached[0]
            else:
                captured = read_orientation(self.data_dir, path, before)
                if captured is None:
                    try:
                        graph = self._read_graph(path)
                    except StoreError:
                        captured = None
                    else:
                        captured = deepcopy(snapshot_overview(graph, snapshot_id))
                        del graph
                if captured is not None:
                    size = len(json.dumps(captured, ensure_ascii=False).encode('utf-8'))
                    if size > MAX_OVERVIEW_CACHE_BYTES:
                        raise StoreError('Обзор превышает бюджет сохранённых свидетельств.', 413)
            if self._overview_source_stamp(path) != before:
                raise StoreError('Снимок изменился во время чтения обзора. Загрузите его заново.', 409)
            current, current_path, job = self._overview_scope(project_id, snapshot_id)
            if current_path != path:
                raise StoreError('Путь снимка изменился во время чтения обзора.', 409)
            if self._overview_source_stamp(path) != before:
                raise StoreError('Источник изменился во время закрепления обзора.', 409)
            if cached is None and captured is not None:
                while self._overview_cache and (len(self._overview_cache) >= MAX_OVERVIEW_CONTEXTS
                        or self._overview_cache_bytes + size > MAX_OVERVIEW_CACHE_BYTES):
                    _, (_, retired_bytes) = self._overview_cache.popitem(last=False)
                    self._overview_cache_bytes -= retired_bytes
                self._overview_cache[key] = captured, size
                self._overview_cache_bytes += size
            return captured

    def _overview_source_stamp(self, path: Path) -> list[int]:
        """
        Проверяет идентичность канонического источника без чтения тела графа или health overlay.

        Args:
            path: Ранее закреплённый безопасный путь к снимку.
        Returns:
            Stamp manifest и его объектов либо legacy mtime/size.
        Raises:
            StoreError: Источник исчез, повреждён или стал недоступен (409).
        """
        try:
            return source_stamp(path)
        except (OSError, ValueError, TypeError) as error:
            raise StoreError('Источник обзора недоступен или изменился.', 409) from error

    def _overview_scope(self, project_id: str, snapshot_id: str | None) -> tuple[dict, Path | None, dict | None]:
        """
        Закрепляет только небольшие поля регистрации и задачи под короткой registry lock.

        Args:
            project_id: Существующая регистрация проекта.
            snapshot_id: Ожидаемая ревизия либо None при первом текущем запросе.
        Returns:
            Публичная регистрация, безопасный доступный путь либо None и независимые поля задачи.
        Raises:
            StoreError: Регистрация неизвестна (404) или ревизия сменилась (409).
        """
        with self.lock:
            project = self._public(self._project(project_id))
            if snapshot_id is not None and project.get('snapshotId') != snapshot_id:
                raise StoreError('Карта обновилась. Загрузите актуальный обзор.', 409)
            path = None
            if project.get('snapshotAvailable'):
                try:
                    path = self._snapshot_path(project_id, '_graph')
                except StoreError:
                    project['snapshotAvailable'] = False
            job = next((item for item in reversed(list(self.jobs.values()))
                        if item.get('projectId') == project_id), None)
            return project, path, deepcopy(job)

    @map_operation
    def captured_entrypoint_snapshot(self, project_id: str, snapshot_id: str) -> dict:
        """Read a pinned entry catalogue without cloning the full graph or scanning source.

        Only the small returned DTO is copied. Neither the cached graph nor its
        nested metadata may escape the pinned reader into a mutable API response.
        """
        from .captured_entrypoints import captured_entrypoint_catalog
        return self._read_snapshot_analysis(
            project_id, snapshot_id,
            lambda _root, graph: captured_entrypoint_catalog(graph, snapshot_id),
            catalog='captured',
        )

    @map_operation
    def test_dataset_snapshot(self, project_id: str, snapshot_id: str, node_id: str,
                              source_id: str | None = None, cursor: str | None = None, limit: int = 20) -> dict:
        """Copy one bounded dataset page under the snapshot lock without cloning a full map."""
        from .test_dataset_page import read_test_dataset_page
        with self.lock:
            path = self._snapshot_path(project_id, '_graph')
            if path.parent.name != snapshot_id:
                raise StoreError('Карта обновилась. Загрузите актуальный снимок.', 409)
            graph = self._published_snapshot(project_id, path)
            return read_test_dataset_page(graph, node_id, snapshot_id, source_id, cursor, limit)

    @map_operation
    def source_scope(self, project_id: str, snapshot_id: str) -> Path:
        """
        Return the pinned checkout root without loading or copying any graph.

        Missing projects/snapshots use existing StoreError responses; a newer
        published revision raises 409 before allocating an analysis context.
        The caller rechecks the snapshot after acquiring its own resources.
        """
        with self.lock:
            project = self._project(project_id)
            snapshot_path = self._snapshot_path(project_id, '_graph')
            if snapshot_path.parent.name != snapshot_id:
                raise StoreError('Карта обновилась. Откройте контекст актуального снимка.', 409)
            return Path(project['path'])

    @map_operation
    def integration_candidates(self, project_id: str, snapshot_id: str,
                               offset: int = 0, limit: int = 20) -> dict:
        """Read optional shadow metadata without loading graph nodes or running inference."""
        from .integration_shadow_reader import read_shadow_page
        return read_shadow_page(self, project_id, snapshot_id, offset, limit)

    @map_operation
    def comparison_snapshot(self, project_id: str) -> tuple[Path, dict]:
        """Возвращает путь репозитория и один снимок для сравнения без группировки.

        Блокировка не позволяет публикации индекса разделить выбор метаданных
        и чтение карты. Git-команды выполняются уже после освобождения блокировки.
        """
        with self.lock:
            project_path = Path(self._project(project_id)["path"])
            snapshot_path = self._snapshot_path(project_id, "_graph")
            graph = self._remember_graph(project_id, snapshot_path)
            # Analysis receives the registry date while the cached immutable graph stays intact.
            metadata = {**graph.get("metadata", {}), "graphUpdatedAt": self._project(project_id).get("updatedAt")}
            return project_path, {**graph, "metadata": metadata}

    def _interactive_view(self, identity, *, catalog_only=False, position_only=False):
        """Pin one immutable view. Narrow position rows must never feed description readers."""
        _, path, stamp = identity

        def load():
            """Validate all objects and apply the same overlays as ordinary graph readers."""
            view = InteractiveSnapshot(path, catalog_only=catalog_only)
            try:
                with path.open('rb') as stream:
                    manifest = b'"_snapshotManifest"' in stream.read(80)
            except OSError as error:
                raise StoreError('Не удалось прочитать карту. Перестройте проект.', 409) from error
            graph = self._read_graph(path, projection=view) if manifest else self._read_graph(path)
            graph['metadata']['snapshotId'] = path.parent.name
            apply_overlay(graph, path)
            if view.collection is not None:
                # A non-delta overlay can reintroduce a full health profile for every row.
                for node in graph['nodes']:
                    node.pop('documentationHealth', None)
                    health = node.get('health')
                    if isinstance(health, dict):
                        node['health'] = {key: health[key] for key in ('sourceKind', 'sourceHash') if key in health}
            # Enrichment must see original declarations, never its own inferred edges.
            view.base_graph = graph
            view.graph = self.semantic_overlay.project(graph, path, self.mods)
            if self._search_stamp(path) != stamp:
                raise StoreError('Карта изменилась во время загрузки. Повторите запрос.', 409)
            return view

        pages = self._search_pages
        return pages.share(('topology', identity, catalog_only, position_only),
                           lambda: pages.interactive.get(identity, load, position_only=position_only))

    def semantic_input_snapshot(self, project_id, path):
        """Pin original ownership, hashes and calls for read-only engine discovery.

        Large sources share the interactive reader with the description that
        requested enrichment. Verify the stamp even on a hit and reject a switch
        of the registered path while reading, before exposing any declarations.
        """
        stamp = self._search_pages.share(('semantic-input', project_id, path), lambda: self._search_stamp(path))
        if stamp[1] + stamp[3] <= MAX_PUBLISHED_SOURCE_BYTES:
            with self.lock:
                if self._snapshot_path(project_id, '_graph') != path:
                    raise StoreError('Карта обновилась. Повторите уточнение.', 409)
                return self._base_snapshot(project_id, path)
        view = self._interactive_view((project_id, path, stamp))
        with self.lock:
            if self._snapshot_path(project_id, '_graph') != path:
                raise StoreError('Карта обновилась. Повторите уточнение.', 409)
        return view.base_graph

    def _interactive_analysis(self, project_id, path, root, updated, reader, node_id, position_index=False, catalog=None):
        """Use reduced graphs for audited position, description, block and entry catalogue readers."""
        result = None
        if position_index:
            from .position_context.cache import verified_revision
            from .position_context.storage import try_position_index
            key = ('position-revision', project_id, path)
            stamp = self._search_pages.share(key, lambda: self._search_stamp(path))
            result = try_position_index(path, root, stamp, updated, reader)
        else:
            stamp = self._search_stamp(path)
        if result is None:
            envelope = self._analysis_projection((project_id, path, stamp), root, updated,
                                                 node_id, position_index, catalog)
            result = reader(root, envelope)
        if position_index:
            current = verified_revision(key, self._search_pages.share, lambda: self._search_stamp(path))
        else:
            current = self._search_stamp(path)
        if current != stamp:
            raise StoreError('Карта изменилась во время анализа. Повторите запрос.', 409)
        return result

    def _analysis_projection(self, identity, root, updated, node_id, position_index, catalog):
        """Load the verified fallback for missing indexes and non-position analyses."""
        project_id, path, stamp = identity
        view = None
        if stamp[1] + stamp[3] > MAX_PUBLISHED_SOURCE_BYTES:
            # Never mix a reduced paged catalogue with node or dependency readers.
            catalog_only = catalog is not None and stamp[1] > MAX_RETAINED_SOURCE_BYTES
            position_only = position_index and stamp[1] + stamp[3] > MAX_RETAINED_SOURCE_BYTES
            view = self._interactive_view(identity, catalog_only=catalog_only,
                                          position_only=position_only)
            try:
                graph = view.graph if node_id is None else view.for_description(node_id)
            except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
                raise StoreError('Не удалось прочитать карту. Перестройте проект.', 409) from error
        else:
            with self.lock:
                graph = self._published_snapshot(project_id, path)
        metadata = {**graph['metadata'], 'graphUpdatedAt': updated}
        envelope = {**graph, 'metadata': metadata}
        if position_index and view is not None:
            from .position_context.cache import indexed_graph
            envelope = indexed_graph(root, envelope, view, self._search_pages.share)
        return envelope

    @map_operation
    def _read_snapshot_analysis(self, project_id: str, snapshot_id: str, reader, *,
                                description=None, position_key=None, position_index=False, catalog=None) -> dict:
        """Run an audited read-only analysis against a pinned internally owned graph.

        The reader MUST NOT mutate the graph or expose it to mutable consumers.
        Internal analysis caches may retain only read-only references. The reader
        receives the source root and a shallow graph envelope, and must return
        bounded analysis facts.
        Published base/semantic graphs are replaced, never mutated, so the pinned
        reference survives cache eviction and concurrent publication. Only the
        returned facts are copied, outside the registry lock, to detach nested
        aliases before any route or response consumer can change them.

        A stale or replaced snapshot raises StoreError(409) before publication.
        Mutable/custom builders must keep using comparison_snapshot instead.
        """
        with self.lock:
            project_path = Path(self._project(project_id)["path"])
            snapshot_path = self._snapshot_path(project_id, "_graph")
            if snapshot_path.parent.name != snapshot_id:
                raise StoreError("Карта обновилась. Загрузите её перед анализом узла.", 409)
            updated = self._project(project_id).get("updatedAt")
            interactive = description is not None or position_key is not None or catalog is not None
            if not interactive:
                graph = self._published_snapshot(project_id, snapshot_path)
                metadata = {**graph.get("metadata", {}), "graphUpdatedAt": updated}
                pinned = {**graph, "metadata": metadata}

        if interactive:
            # Only overlapping calls share a result. A later call must reread the working tree.
            key = ('analysis', project_id, snapshot_path, project_path, updated, description, position_key, position_index, catalog)
            node_id = description[1] if description is not None else None
            result = deepcopy(self._search_pages.share(key, lambda: self._interactive_analysis(
                project_id, snapshot_path, project_path, updated, reader, node_id, position_index, catalog)))
        else:
            result = deepcopy(reader(project_path, pinned))
        self.assert_snapshot(project_id, snapshot_id)
        return result

    @map_operation
    def module_block_page(self, project_id, snapshot_id, scope, reader, cancelled, slots):
        """Share only overlapping pinned reads; a cancelled owner cannot cancel another caller."""
        from .module_analysis import ModuleAnalysisError

        key = ('module-blocks', project_id, snapshot_id, scope)

        def read():
            """Admit before loading. Large snapshots need topology, not full health profiles."""
            if cancelled.is_set():
                raise ModuleAnalysisError('Module request cancelled', code='module_analysis_cancelled', status=499)
            if not slots.acquire(blocking=False):
                raise ModuleAnalysisError('Module analysis busy', code='module_analysis_busy', status=429)
            try:
                with self.lock:
                    path = self._snapshot_path(project_id, '_graph')
                    if path.parent.name != snapshot_id:
                        raise StoreError('Карта обновилась. Загрузите новый снимок.', 409)
                    project = self._project(project_id)
                    root, updated = Path(project['path']), project.get('updatedAt')
                return self._interactive_analysis(project_id, path, root, updated, reader, None)
            finally:
                slots.release()

        try:
            page = self._search_pages.share(key, read)
        except ModuleAnalysisError as error:
            if error.status != 499 or cancelled.is_set():
                raise
            # A remaining subscriber can take ownership after the original request left.
            page = self._search_pages.share(key, read)
        self.assert_snapshot(project_id, snapshot_id)
        return deepcopy(page)

    @map_operation
    def health_snapshot(self, project_id: str, snapshot_id: str | None = None,
                        node_ids: list[str] | None = None, files: list[str] | None = None,
                        limit: int = 120, offset: int = 0, order: str | None = None) -> tuple[Path, dict]:
        """
        Копирует структуру графа и выбранные показатели качества кода.

        Исторические ревизии доступны только по записи о публикации в реестре.
        Запрос не проверяет текущие исходники и не перестраивает карту.

        Args:
            project_id: Зарегистрированный проект.
            snapshot_id: Опубликованная ревизия или None для текущего снимка.
            node_ids: Узлы, определяющие область оценки вместе со своими файлами.
            files: Дополнительные файлы проекта.
            limit: Максимум методов с подробными показателями на странице.
            offset: Число пропускаемых методов после сортировки.
            order: Сортировка по документации, общей оценке или None для порядка графа.
        Returns:
            Путь проекта и копия данных для отчёта или сравнительной оценки.
        Raises:
            StoreError: Некорректный ID, неизвестная ревизия, недоступный граф
                или отсутствующий в выбранной ревизии узел.
        """
        with self.lock:
            project = self._project(project_id)
            current = self._snapshot_path(project_id, "_graph")
            path = current
            if snapshot_id and snapshot_id != current.parent.name:
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", snapshot_id):
                    raise StoreError("Invalid snapshot ID", 400)
                path = historical_graph(self.data_dir, project, snapshot_id)
                if path is None:
                    raise StoreError("Saved snapshot not found", 404)
            graph = self._published_snapshot(project_id, path) if path == current else self._read_graph(path)
            requested, selected_files = set(node_ids or []), set(files or [])
            all_ids = {node["id"] for node in graph["nodes"]}
            if requested - all_ids:
                raise StoreError("Health node not found in selected snapshot", 404)
            if requested:
                selected_files.update(node.get("file", "") for node in graph["nodes"] if node["id"] in requested)
            candidates = [node for node in graph["nodes"] if (node.get("complexity") or node.get("documentationHealth"))
                          and (not requested and not selected_files or node["id"] in requested or node.get("file") in selected_files)]
            if order:
                key = "documentationScore" if order == "documentation" else "score"
                candidates.sort(key=lambda n: ((n.get("health") or {}).get(key) is None,
                    (n.get("health") or {}).get(key) or 0, n.get("label", "")))
            selected = candidates[offset:offset + limit]
            selected_ids = {node["id"] for node in selected}
            keys = ("id", "label", "file", "line", "kind", "memberFacts", "healthIdentity", "healthSourceStamp", "healthParameterList", "_callable", "_callable_class")
            nodes = [{**{key: deepcopy(node[key]) for key in keys if key in node},
                      **({key: deepcopy(node[key]) for key in ("complexity", "documentationHealth", "health", "callableFacts", "healthCallFacts", "semanticFacts") if key in node} if node["id"] in selected_ids else {})}
                     for node in graph["nodes"]]
            edges = [{key: edge[key] for key in ("source", "target", "relation", "confidence", "line", "source_location", "evidence", "sourceHash", "callSite", "semanticEvidence", "runtimeSelectionKnown") if key in edge}
                     for edge in graph.get("edges", []) if edge.get("relation") in {"calls", "dispatches_to", "writes", "method", "inherits", "implements", "extends", "inherits_from"}]
            return Path(project["path"]), {"nodes": nodes, "edges": edges, "selected": deepcopy(selected),
                "metadata": {**deepcopy(graph.get("metadata", {})), "snapshotId": path.parent.name,
                             "graphUpdatedAt": project.get("updatedAt") if path == current else None},
                "totalMethods": len(candidates), "truncated": offset + limit < len(candidates),
                "scopeFiles": sorted(selected_files), "requestedNodeIds": sorted(requested)}

    @map_operation
    def federation_snapshots(self, primary_id: str, snapshot_id: str, related_ids: list[str], *,
                             architecture_only: bool = False) -> list[dict]:
        """
        Закрепляет выбранные ревизии для одного запроса федерации.

        Args:
            primary_id: Основной зарегистрированный проект.
            snapshot_id: Ожидаемая ревизия основного проекта.
            related_ids: До восьми различных дополнительных проектов.
            architecture_only: Разрешает внутреннему анализатору читать общую проекцию без изменений.
        Returns:
            Основной проект и отсортированные дополнительные проекты с закреплёнными графами.
            Обычный запрос получает независимые полные копии.
        Raises:
            StoreError: Неверный набор проектов, отсутствующая или изменившаяся карта.
        """
        if len(related_ids) > 8 or len(set(related_ids)) != len(related_ids) or primary_id in related_ids:
            raise StoreError("Выберите до восьми различных дополнительных репозиториев.", 400)
        with self.lock:
            snapshots, paths = [], []
            for project_id in [primary_id, *sorted(related_ids)]:
                project = self._project(project_id)
                path = self._snapshot_path(project_id, "_graph")
                if project_id == primary_id and path.parent.name != snapshot_id:
                    raise StoreError("Карта обновилась. Загрузите актуальный снимок.", 409)
                paths.append(path)
                snapshots.append({"id": project_id, "name": project["name"], "path": Path(project["path"]),
                                  "snapshotId": path.parent.name})
            if not architecture_only:
                for item, path in zip(snapshots, paths):
                    item["graph"] = self._remember_graph(item["id"], path)
                return snapshots
            if not hasattr(self, '_architecture_snapshots'):
                from .architecture_snapshot import ArchitectureSnapshotCache
                self._architecture_snapshots = ArchitectureSnapshotCache()
            cache = self._architecture_snapshots

        # Проверки объектов манифеста и чтение страниц не должны задерживать запросы других проектов.
        keys = [cache.key(self, item["id"], path) for item, path in zip(snapshots, paths)]
        for item, key in zip(snapshots, keys):
            item["graph"] = cache.read(self, key)
        for key in keys:
            if cache.key(self, key[0], key[1]) != key:
                raise StoreError("Состав карты изменился. Повторите запрос.", 409)
        with self.lock:
            for item, path in zip(snapshots, paths):
                project = self._project(item["id"])
                if (self._snapshot_path(item["id"], "_graph") != path
                        or Path(project["path"]) != item["path"] or project["name"] != item["name"]):
                    raise StoreError("Один из репозиториев обновился. Загрузите общую карту заново.", 409)
        return snapshots

    @map_operation
    def assert_snapshots(self, snapshots: dict[str, str]) -> None:
        """Проверяет все ревизии под одной блокировкой перед выдачей общей карты."""
        with self.lock:
            for project_id, snapshot_id in snapshots.items():
                if self._snapshot_path(project_id, "_graph").parent.name != snapshot_id:
                    raise StoreError("Один из репозиториев обновился. Загрузите общую карту заново.", 409)

    @map_operation
    def assert_snapshot(self, project_id: str, snapshot_id: str) -> None:
        """Проверяет актуальность ревизии под блокировкой без повторного чтения JSON."""
        with self.lock:
            snapshot_path = self._snapshot_path(project_id, "_graph")
            if snapshot_path.parent.name != snapshot_id:
                raise StoreError("Карта обновилась во время поиска входов. Загрузите её заново.", 409)

    @map_operation
    def source_snapshot(self, project_id: str, node_id: str, snapshot_id: str) -> tuple[Path, dict]:
        """Атомарно закрепляет проект и узел текущего снимка для просмотра исходника."""
        with self.lock:
            project_path = Path(self._project(project_id)["path"])
            snapshot_path = self._snapshot_path(project_id, "_graph")
            if snapshot_path.parent.name != snapshot_id:
                raise StoreError("Карта обновилась. Загрузите актуальный снимок перед просмотром кода.", 409)
            graph = self._published_snapshot(project_id, snapshot_path)
            for node in graph["nodes"]:
                if node["id"] == node_id:
                    return project_path, deepcopy(node)
            raise StoreError("Узел не найден в выбранном снимке карты.", 404)

    @map_operation
    def search_project_nodes(self, project_id: str, snapshot_id: str | None, query: str,
                             limit: int = 120, exclude_kinds: list[str] | None = None,
                             compact: bool = False) -> dict:
        """
        Ищет по рабочему снимку и возвращает независимую страницу с причинами совпадений.

        Совпадающие запросы одной ревизии делят вычисление страницы. Декодирование
        проходит вне блокировки реестра. Только незакреплённый поиск может
        запросить восстановление утраченной карты.

        Args:
            project_id: Зарегистрированный проект.
            snapshot_id: Ожидаемая ревизия или None для текущей карты.
            query: Текст для поиска по узлам и захваченным фактам.
            limit: Максимальное число результатов.
            exclude_kinds: Типы узлов, исключаемые до ранжирования.
            compact: Вернуть сокращённые сведения о найденных узлах.
        Returns:
            Страница, которую вызывающий код может изменять независимо от кэша.
        Raises:
            StoreError: Проект отсутствует, граф недоступен или ревизия изменилась.
        """
        from .search_activity import interactive_search

        try:
            path = self._snapshot_path(project_id, '_graph')
        except StoreError as error:
            if snapshot_id is not None or error.status != 409:
                raise
            # Проверка права на восстановление требует блокировки реестра.
            # Выполняем её только при недоступности текущего снимка.
            from .snapshot_recovery import ensure_current_snapshot
            ensure_current_snapshot(self, project_id)
            path = self._snapshot_path(project_id, '_graph')
        if snapshot_id and path.parent.name != snapshot_id:
            raise StoreError('Карта обновилась во время поиска. Загрузите её заново.', 409)
        pages = self._search_pages
        with interactive_search():
            key = pages.key(project_id, path, compact, query, limit, exclude_kinds)
            # A hit already carries the revision checked at publication. Revalidate it
            # after detaching the page instead of walking every object twice on a hit.
            page = pages.read(key)
            stamp = self._search_stamp(path)
            identity = (project_id, path, stamp)
            revision = pages.revision(stamp)
            if page is not None and page['revision'] == revision:
                result = page['result']
            else:
                shared = pages.share((key, revision), lambda: self._search_page(
                    key, revision, identity, query, limit, exclude_kinds, compact))
                result = deepcopy(shared)
        with self._search_registration(project_id, path):
            return result

    @contextmanager
    def _search_registration(self, project_id, path):
        """
        Validate a search path outside the registry lock, then pin its registration.

        Args:
            project_id: Project selected for this search.
            path: Resolved graph used to produce the result.
        Yields:
            A short registry critical section for cache insertion or result delivery.
        Raises:
            StoreError: The graph disappeared or publication switched the registered pointer.
        """
        with self.lock:
            pointer = self._project(project_id).get('_graph')
        current = self._resolve_snapshot_path(pointer)
        with self.lock:
            if current != path or self._project(project_id).get('_graph') != pointer:
                raise StoreError('Карта обновилась во время поиска. Загрузите её заново.', 409)
            yield

    def _check_search_revision(self, identity):
        """
        Recheck the manifest and both overlays before returning a page or caching a derivative.

        Args:
            identity: Pinned project ID, graph path and initial revision.
        Raises:
            StoreError: A source or overlay changed or could no longer be verified (409).
        """
        _, path, stamp = identity
        if self._search_stamp(path) != stamp:
            raise StoreError('Источник изменился во время поиска. Повторите запрос.', 409)

    def _search_page(self, key, revision, identity, query, limit, exclude_kinds, compact):
        """
        Select a detached page or rank one immutable revision, including warm-hit validation.

        Args:
            key: Query and projection key for this project and snapshot path.
            revision: Fingerprint of the source and overlay stamps stored with the page.
            identity: Project ID, graph path and pinned source and overlay stamps.
            query: User search text.
            limit: Maximum number of previews.
            exclude_kinds: Node kinds filtered before ranking.
            compact: Restrict returned fields to the compact projection.
        Returns:
            A page for this revision only. The caller makes an independent copy per request.
        Raises:
            StoreError: The graph changed or cannot be read (409).
        """
        from .agent_views import search_nodes
        from .checkout_compact import compact_checkout_search
        from .compact_search_storage import MIN_SOURCE_BYTES

        pages = self._search_pages
        # A previous owner may have filled the page while this caller checked the stamp.
        page = pages.read(key)
        if page is not None and page['revision'] == revision:
            self._check_search_revision(identity)
            return page['result']

        stamp = identity[2]
        size = stamp[1] + stamp[3]
        # Even a retained compact index inflates blocks for every new query.
        # Only a complete, validated page can skip admission.
        with pages.cold_slots:
            if size > MAX_PUBLISHED_SOURCE_BYTES or (compact and size >= MIN_SOURCE_BYTES):
                result = self._large_search(identity, query, limit, exclude_kinds, compact)
            else:
                graph = pages.share(('search-graph', identity), lambda: self._search_graph(identity))
                result = search_nodes(graph, query, limit, exclude_kinds,
                                      load_fact_index=lambda: self._fact_index(identity, graph))
        if compact:
            result = compact_checkout_search(result)
        self._check_search_revision(identity)
        pages.publish(key, {'revision': revision, 'result': result})
        return result

    def _search_graph(self, identity):
        """
        Load a small search graph outside the registry lock and retain only a verified revision.

        Args:
            identity: Project, registered file and complete search stamp. The final stamp
                element describes the semantic projection, separate from the base graph.
        Returns:
            A read-only graph with the same overlays as other published graph consumers.
        Raises:
            StoreError: The pinned graph became unavailable or changed during loading.
        """
        project_id, path, stamp = identity
        base_stamp = list(stamp[:-1])
        graph = None
        with self.lock:
            cached = self._published_graph.get(project_id)
            if cached is not None and cached[0] == path.parent.name and cached[1] == base_stamp:
                self._published_graph.move_to_end(project_id)
                graph = cached[2]

        if graph is None:
            graph = self._read_graph(path)
            graph['metadata']['snapshotId'] = path.parent.name
            apply_overlay(graph, path)
            self._check_search_revision(identity)
            with self._search_registration(project_id, path):
                self._published_graph.pop(project_id, None)
                self._retain_published(project_id, path.parent.name, base_stamp, graph)
        return self.semantic_overlay.project(graph, path, self.mods)

    def _build_search_index(self, identity):
        """
        Build at most one compact projection per concurrent revision under cold admission.

        Args:
            identity: Project, path and revision including both overlays.
        Returns:
            An index or, if it exceeds its budget, the graph for exact uncached ranking.
        Raises:
            StoreError: The source changed or failed integrity checks.
        """
        from .compact_search_index import build_compact_index
        from .compact_search_storage import save_index

        # A waiter may acquire a decode slot after the preceding build has finished.
        pages = self._search_pages
        index = pages.index_for(identity)
        if index is not None:
            return index, None
        stamp = identity[2]
        if stamp[1] + stamp[3] <= MAX_PUBLISHED_SOURCE_BYTES:
            graph = pages.share(('search-graph', identity), lambda: self._search_graph(identity))
        else:
            graph = self._interactive_view(identity).graph
        index = build_compact_index(identity, graph)
        if index is None:
            return None, graph
        self._check_search_revision(identity)
        save_index(self.data_dir, index)
        pages.remember_index(index)
        return index, None

    def _cached_index_search(self, identity, query, limit, exclude_kinds):
        """
        Rank a retained or on-disk index while the caller owns a cold slot.

        Args:
            identity: Project, path and verified revision.
            query: Search text.
            limit: Maximum preview count.
            exclude_kinds: Kinds omitted from results.
        Returns:
            The ranked page or None when an index is missing or malformed.
        """
        from .compact_search_storage import load_index

        pages = self._search_pages
        index = pages.index_for(identity)
        if index is None:
            index = pages.share(('search-index', identity), lambda: load_index(self.data_dir, identity))
        if index is None:
            return None
        try:
            result = index.search(query, limit, exclude_kinds)
        except (ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError):
            # A malformed lazy block is a cache miss, never a partial search result.
            pages.discard_index(index)
            return None
        pages.remember_index(index)
        return result

    def _large_search(self, identity, query, limit, exclude_kinds, compact):
        """
        Rank compact blocks or a full graph inside the caller's cold admission slot.

        Args:
            identity: Project, path and source and overlay stamps.
            query: Text to rank.
            limit: Preview count.
            exclude_kinds: Kinds omitted from results.
            compact: Permit the reduced search projection only for compact responses.
        Returns:
            A ranked page, subject to the caller's final revision check.
        Raises:
            StoreError: An authoritative graph cannot be read or changed during loading.
        """
        from .agent_views import search_nodes
        pages = self._search_pages
        if compact:
            result = self._cached_index_search(identity, query, limit, exclude_kinds)
            if result is not None:
                return result
            index, graph = pages.share(('build-index', identity), lambda: self._build_search_index(identity))
            if index is not None:
                return index.search(query, limit, exclude_kinds)
        else:
            _, path, _ = identity
            graph = self._read_graph(path)
            graph['metadata']['snapshotId'] = path.parent.name
            apply_overlay(graph, path)
            graph = self.semantic_overlay.project(graph, path, self.mods)
        return search_nodes(graph, query, limit, exclude_kinds)

    def _search_stamp(self, path, *, strong=False):
        """Include every manifest object plus health, semantic and provider inputs in cache identity."""
        try:
            canonical = source_stamp(path, strong=True) if strong else source_stamp(path)
            return (*canonical, *overlay_stamp(path), semantic_stamp(path, self.mods))
        except (OSError, ValueError, TypeError) as error:
            raise StoreError('Не удалось прочитать карту. Перестройте проект.', 409) from error

    @map_operation
    def search_worktree_nodes(self, project_id, snapshot_id, query, limit, exclude_files):
        """Search a pinned base, omitting changed files before ranking and caching the page."""
        from .agent_views import search_nodes
        with self.lock:
            snapshot_path = self._snapshot_path(project_id, "_graph")
            if snapshot_id and snapshot_path.parent.name != snapshot_id:
                raise StoreError("Карта обновилась во время поиска входов. Загрузите её заново.", 409)
            graph = self._published_snapshot(project_id, snapshot_path)
            key = None
            from .mcp_response_budget import json_bytes
            cached_graph = self._published_graph.get(project_id)
            if cached_graph is not None and cached_graph[2] is graph:
                key = (project_id, cached_graph[0], tuple(cached_graph[1]), query, limit,
                       graph.get('metadata', {}).get('semanticEnrichment', {}).get('revision'),
                       frozenset(exclude_files))
                page = self._worktree_search_pages.get(key)
                if page is not None:
                    self._worktree_search_pages.move_to_end(key)
                    return deepcopy(page)
            excluded_ids = None
            if exclude_files:
                file_ids = self._snapshot_file_ids(project_id, graph, snapshot_path)
                excluded_ids = {node_id for name in exclude_files for node_id in file_ids.get(name, ())}
            # Only a pinned, retained base has a reusable index. Otherwise search directly.
            load_facts = None
            if key is not None:
                from functools import partial
                identity = (project_id, snapshot_path, tuple(cached_graph[1]))
                load_facts = partial(self._fact_index, identity, graph)
            page = search_nodes(graph, query, limit, exclude_ids=excluded_ids,
                                load_fact_index=load_facts)
            if key is not None and json_bytes(page) <= 64_000:
                self._worktree_search_pages[key] = page
                if len(self._worktree_search_pages) > 32:
                    self._worktree_search_pages.popitem(last=False)
            return deepcopy(page)

    def _snapshot_file_ids(self, project_id, graph, snapshot_path):
        """Retain the file-to-node index for the last pinned graph with no graph references."""
        from .git_compare import _node_files
        root = Path(self._project(project_id)['path'])
        cached_graph = self._published_graph.get(project_id)
        stamp = cached_graph[1] if cached_graph else source_stamp(snapshot_path)
        key = (project_id, snapshot_path, tuple(stamp),
               graph.get('metadata', {}).get('semanticEnrichment', {}).get('revision'))
        cached = self._search_file_ids
        if cached is None or cached[0] != key:
            cached = (key, _node_files(root, root, graph))
            self._search_file_ids = cached
        return cached[1]

    def _fact_index(self, identity, graph: dict):
        """
        Lazily share fact rows aligned with this pinned graph outside the registry lock.

        Args:
            identity: Project, path and source and overlay stamps.
            graph: Read-only graph used by this search.
        Returns:
            Immutable rows or None to fall back to a complete uncached traversal.
        """
        from .fact_search_index import build_fact_index

        with self.lock:
            if self._search_facts_key == identity:
                return self._search_facts
        facts = self._search_pages.share(('search-facts', identity), lambda: build_fact_index(graph))
        with self.lock:
            self._search_facts_key = identity
            self._search_facts = facts
        return facts

    @map_operation
    def graph_context_snapshot(self, project_id: str, node_id: str, snapshot_id: str,
                               direction: str | None = None, limit: int = 40,
                               cursor: str | None = None) -> dict:
        """Выбирает ограниченные факты узла из одной ревизии без копии всей карты.

        Читатели копируют только возвращаемые факты и не меняют внутренний снимок.
        Для Code Tree один индекс номеров строк ускоряет повторное чтение соседей.
        Блокировка закрепляет ревизию на время выборки; HTTP-слой дополнительно
        проверяет публикацию новой карты после получения результата.
        """
        with self.lock:
            snapshot_path = self._snapshot_path(project_id, "_graph")
            if snapshot_path.parent.name != snapshot_id:
                raise StoreError("Карта обновилась. Загрузите её перед чтением узла.", 409)
            graph = self._context_graph(project_id, snapshot_path, node_id, neighbors=direction is not None)
            if direction is None:
                return read_graph_node(graph, node_id)
            if cursor is not None:
                return read_graph_neighbors(graph, node_id, direction, limit, cursor)
            return read_graph_neighbors(graph, node_id, direction, limit)

    def _context_graph(self, project_id, path, node_id, *, neighbors):
        """Select context rows under the registry lock without retaining oversized graphs."""
        raw_path = self._project(project_id).get('_rawGraph')
        if project_id not in self._published_graph and str(raw_path).endswith('.ctg'):
            try:
                def context_stamp(snapshot):
                    """Bind saved ordinals to the strong identity of every referenced page."""
                    return self._search_stamp(snapshot, strong=True)

                page = self._code_tree_context.paged(
                    path, node_id, neighbors=neighbors, stamp=context_stamp,
                    budget=MAX_PUBLISHED_SOURCE_BYTES)
            except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
                raise StoreError('Не удалось прочитать карту. Перестройте проект.', 409) from error
            if page is not None:
                return page
        graph = self._published_snapshot(project_id, path)
        if graph['metadata'].get('provider') != 'Code Tree':
            return graph
        return self._code_tree_context.select(
            path, self._published_graph.get(project_id), graph, node_id, neighbors=neighbors)

    @map_operation
    def source_node_snapshot(self, project_id: str, node_id: str, snapshot_id: str) -> tuple[Path, dict]:
        """
        Copy one source-owned node and scalar provenance without cloning its full graph.

        The source reader only needs captured byte hashes and snapshot dates.
        Return response-owned facts under the exact revision lock; unsupported or
        absent node IDs raise StoreError(404), and a changed snapshot raises 409.
        This does not replace full context for semantic description builders.
        """
        with self.lock:
            path = self._snapshot_path(project_id, '_graph')
            if path.parent.name != snapshot_id:
                raise StoreError('Карта обновилась. Загрузите её перед чтением исходника.', 409)
            graph = self._published_snapshot(project_id, path)
            selected = next((node for node in reversed(graph['nodes']) if node['id'] == node_id), None)
            if selected is None:
                raise StoreError('Узел не найден в текущей карте.', 404)
            enrichment = graph.get('metadata', {}).get('semanticEnrichment')
            revision = enrichment.get('revision') if isinstance(enrichment, dict) else None
            metadata = {'snapshotId': snapshot_id, 'semanticRevision': revision if isinstance(revision, str) else ''}
            for key in ('snapshotCreatedAt', 'graphUpdatedAt', 'createdAt'):
                value = graph.get('metadata', {}).get(key)
                if isinstance(value, str):
                    metadata[key] = value
            result = {'nodes': [deepcopy(selected)], 'edges': [], 'metadata': metadata}
            return Path(self._project(project_id)['path']), result

    @map_operation
    def mcp_snapshot(self, project_id: str, snapshot_id: str, node_id: str | None = None) -> Path:
        """Закрепляет общий граф MCP в ревизии клиента до запуска отдельного процесса.

        Публикация новой карты не может вклиниться между проверкой token, узла
        и выбором MCP-пути. Уже закреплённый файл старой ревизии не изменяется.
        """
        with self.lock:
            snapshot_path = self._snapshot_path(project_id, "_graph")
            if snapshot_path.parent.name != snapshot_id:
                raise StoreError("Карта обновилась. Загрузите её заново перед запросом MCP.", 409)
            if node_id is not None:
                return self.description_snapshot(project_id, node_id)
            return self._mcp_graph_path(project_id, snapshot_path)

    def _mcp_graph_path(self, project_id: str, snapshot_path: Path) -> Path:
        """Выбирает обогащённый файл этой ревизии; старые снимки используют raw.

        Явно отложенная проекция создаётся из канонического снимка по запросу.
        У старых ревизий missing-файл остаётся ошибкой без отката к raw;
        вызывается под общей блокировкой выбора снимка.
        """
        if not self._project(project_id).get("_mcpGraph"):
            canonical = self._published_snapshot(project_id, snapshot_path)
            if not canonical.get('metadata', {}).get('semanticEnrichment'):
                return self.raw_graph(project_id)
        else:
            canonical = self._published_snapshot(project_id, snapshot_path)
        revision = canonical.get('metadata', {}).get('semanticEnrichment', {}).get('revision')
        if revision:
            # New derivative names leave previously handed-out MCP snapshots immutable.
            expected = snapshot_path.with_name(f'mcp-semantic-{revision}.json')
            if not expected.exists():
                write_json(expected, build_mcp_graph(canonical))
                retired = sorted(snapshot_path.parent.glob('mcp-semantic-*.json'),
                                 key=lambda item: item.stat().st_mtime_ns, reverse=True)
                for item in retired[2:]:
                    item.unlink(missing_ok=True)
            return expected
        project = self._project(project_id)
        if project.get('_mcpGraphLazy'):
            expected = snapshot_path.with_name('mcp-graph.json')
            if Path(project['_mcpGraph']).resolve() != expected:
                raise StoreError('MCP-граф относится к другой ревизии. Перестройте проект.', 409)
            if not expected.exists():
                canonical = self._published_snapshot(project_id, snapshot_path)
                try:
                    write_json(expected, build_mcp_graph(canonical))
                except Exception as error:
                    raise StoreError('Не удалось создать производный MCP-граф. Карта сохранена; повторите запрос.', 503) from error
        path = self._snapshot_path(project_id, "_mcpGraph")
        if path.parent != snapshot_path.parent:
            raise StoreError("MCP-граф относится к другой ревизии. Перестройте проект.", 409)
        return path

    @map_operation
    def description_snapshot(self, project_id: str, node_id: str) -> Path:
        """Проверяет узел и выбирает MCP-файл одной ревизии под общей блокировкой."""
        with self.lock:
            snapshot_path = self._snapshot_path(project_id, "_graph")
            graph = self._published_snapshot(project_id, snapshot_path)
            if not any(node["id"] == node_id for node in graph["nodes"]):
                raise StoreError("Узел не найден в текущей карте", 404)
            return self._mcp_graph_path(project_id, snapshot_path)

    def close(self):
        """Завершает уже начатую сборку до закрытия хранилища."""
        self.executor.shutdown(wait=True, cancel_futures=True)
        self.preview_refresh.close()
        self._search_pages.interactive.clear()
        with self.lock:
            self._code_tree_context.clear()
            self._enrichment_trees.start(None)
            self._grouping_reuse.clear()
            self._verified_objects.revisions.clear()
