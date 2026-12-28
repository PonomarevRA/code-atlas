"""Stdio MCP для агентских видов через работающий Atlas; собственного ProjectStore нет."""

import argparse
import json
import logging
from typing import Annotated, Literal
from urllib.parse import quote

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .api_models import AgentSearchInput, ValueTraceInput
from .test_coverage_mcp import validate_coverage_query
from .node_comments import COMMENT_FIELDS
from .data_mcp import register_data_tools
from .reference_mcp import register_reference_tools
from .pattern_catalog_mcp import register_pattern_tools
from .module_analysis_mcp import register_module_analysis_tools
from .debug_feedback_mcp import register_debug_feedback_tools
from .checkout_maps_mcp import register_checkout_tools
from .change_review_mcp import register_change_review_tools
from .position_context_mcp import register_position_context_tools
from .report_layers.mcp import register_report_tools
from .module_proposal_mcp import register_module_proposal_tools
from .library_mcp import register_library_tools
from .code_health_mcp import register_health_tools
from .mcp_response_budget import bound_list_response, compact_description
from .checkout_compact import compact_checkout_search, first_page_limit
from .mcp_transport import LoopbackTransport
from .search_stream_mcp import register_search_stream_tool
from .code_health_record_mcp import register_health_record_tool
from .test_dataset_mcp import register_test_data_tools
from .html_mcp import register_html_tools
from .architecture_mcp import register_architecture_tools
from .browser_mcp import register_browser_tools
from .document_mcp import register_document_tools
from .document_search_mcp import register_document_search_tools
from .semantic_engine_mcp import register_semantic_engine_tools
from .release_update_mcp import register_release_update_tools
from .integration_shadow_mcp import register_integration_shadow_tools


def create_mcp(port: int = 8765, project_id: str | None = None, data_map_id: str | None = None) -> FastMCP:
    """
    Создаёт инструменты строго loopback HTTP-прокси без чтения файлов индекса.

    Args:
        port: Loopback-порт Atlas от 1024 до 65535.
        project_id: Необязательная привязка инструментов к одной регистрации.
        data_map_id: Необязательная привязка инструментов к одной карте данных.
    Returns:
        Сервер с HTTP-прокси инструментами без собственного хранилища.
    Raises:
        ValueError: Порт или привязанные идентификаторы некорректны.
    """
    if not 1024 <= port <= 65535:
        raise ValueError("Порт должен быть от 1024 до 65535")
    if project_id is not None and (not project_id.strip() or len(project_id) > 128 or any(ord(char) < 32 for char in project_id)):
        raise ValueError("Некорректный ID выбранного проекта")
    if data_map_id is not None and (not data_map_id.strip() or len(data_map_id) > 128 or any(ord(char) < 32 for char in data_map_id)):
        raise ValueError("Некорректный ID карты данных")
    base = f"http://127.0.0.1:{port}"
    transport = LoopbackTransport(port)
    server = FastMCP("Code Atlas · сохранённые виды", instructions=(
        "Для связей при mapState=building вызовите search_checkout_nodes с запросом и waitMs=10000 "
        "без snapshotId. Atlas дождётся публикации в пределах этого интервала и закрепит снимок. "
        "При wait.action=wait продолжайте по nextCalls без дополнительной паузы. "
        "При check-progress проверьте этап и время без изменений. Не перезапускайте сборку. "
        "Для процентов карты, индексов и анализа вызовите get_map_progress с sessionId или projectId. "
        "Поиск по файлам и хеши помогают с навигацией, но не подтверждают связи. "
        "При ошибке или закрытии сессии остановите ожидание. "
        "При таймауте MCP проверьте GET /api/checkout-sessions/{sessionId} на том же локальном Atlas. "
        "При state=permanent используйте только чтение постоянной карты с указанными projectId и snapshotId. "
        "Сверьте исходники перед правками. У этой карты нет временной сессии. "
        "При state=capacity карта ещё не создана. Следуйте nextCalls с тем же ownerKey и retryAfterMs. "
        "Вытеснение требует разрешения удалить одну простаивающую временную карту. "
        "Для первого знакомства с готовой временной картой используйте get_checkout_brief. "
        "Для долгого поиска используйте search_stream с action=start, затем next с cursor или cancel, если данных достаточно. "
        "Для зависимостей используйте kind=position, для оценки влияния kind=impact с file и line, "
        "для статического пути kind=execution с nodeId. Сверяйте предварительные данные с исходниками. "
        "Для вопроса о задаче используйте search_task с snapshotId, именем или маршрутом. "
        "Начинайте поиск search_checkout_nodes и search_nodes с compact=true (первые 5). "
        "При неоднозначности уточните запрос или limit. Сверьте raw-ID и исходники. "
        "Учитывайте partial/truncated; отсутствие ребра не доказывает отсутствие зависимости. "
        "Для события журнала на временной карте используйте trace_checkout_log с именем события "
        "или очищенным JSON с event и reason. Сверьте matchLine и возможные причины по read_checkout_source. "
        "Если упали тесты, передайте отчёт JUnit или TRX в prepare_test_feedback либо "
        "prepare_checkout_test_feedback с contextLines=1. Проверьте navigation.focus и nextCall. "
        "При анализе кода проверяйте readabilityRecommendations в describe_node. "
        "Это рекомендации для улучшения дерева, а не ошибки. При разрешённом изменении кода "
        "рассмотрите выделение сложного return в result с последующим return result;, сохраняя семантику. "
        "При запросе только схемы помечайте рекомендацию заметкой, не изменяя исходники. "
        "Полные правила доступны в skill Code Atlas (/api/agent-setup/skill). "
        "Для декомпозиции, конфликтов MR и обработки потоков вызовите recommend_code_patterns, "
        "затем get_code_pattern. Сохраняйте читаемость. Zero-allocation требует замера узкого места "
        "или прямой просьбы пользователя. "
        "Before authorized changes inspect incoming impact and capture working-tree health. "
        "In a temporary session use plan_checkout_code_changes and get_checkout_code_health_record. "
        "Pass beforeAssessmentId on remeasurement and follow compare_checkout_code_health. "
        "For a permanent project use plan_code_changes and compare_code_health. "
        "Health forecasts are estimates and documentation presence is not semantic accuracy or behavioral proof."
    ), lifespan=transport.lifespan)

    def selected_project(requested: str | None) -> str:
        """Подставляет привязанный проект и отклоняет чужой до обращения к HTTP API."""
        selected = requested if requested is not None else project_id
        if not selected:
            raise ValueError("Укажите projectId из list_projects.")
        if project_id is not None and selected != project_id:
            raise ValueError("Этот MCP подключён к другому проекту. Используйте выбранный проект.")
        return selected

    request = transport.request
    register_search_stream_tool(server, request, selected_project, project_id, data_map_id)
    register_architecture_tools(server, request, selected_project)
    register_integration_shadow_tools(server, request, selected_project, project_id, data_map_id)
    register_semantic_engine_tools(server, request, selected_project, project_id)
    register_release_update_tools(server, request)

    def summary(view: dict) -> dict:
        """Возвращает ссылки и компактные факты, не заполняя MCP-контекст полным raw-графом."""
        result = {key: view[key] for key in ("id", "title", "projectId", "snapshotId", "createdAt")}
        result["metadata"] = {key: view["metadata"].get(key) for key in ("sourceSnapshotId", "truncated", "kindFilterWarning", "schemaVersion")}
        result.update({"url": base + view["url"], "pngUrl": base + view["pngUrl"],
                       "nodeCount": len(view["nodes"]), "edgeCount": len(view["edges"]),
                       "annotationCount": len(view["annotations"])})
        return result

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def list_projects() -> dict:
        """
        Список зарегистрированных репозиториев; search_nodes возвращает актуальный snapshotId.

        Returns:
            До 100 регистраций; analysisStatus=unknown не подтверждает полноту старой карты.
        """
        result = await request("GET", "/api/projects")
        fields = ('id', 'name', 'status', 'nodeCount', 'edgeCount', 'snapshotId',
                  'analysisStatus', 'errorCount', 'programNodeCount', 'diagnosticNodeCount',
                  'failedFileCount', 'excludedDataCount')
        projects = []
        for project in result['projects']:
            if project_id is None or project.get('id') == project_id:
                projects.append({key: project.get(key) for key in fields})
        return {"projects": projects[:100], "truncated": len(projects) > 100}

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    async def get_map_progress(
        projectId: Annotated[str, Field(min_length=1, max_length=128)] | None = None,
        sessionId: Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')] | None = None,
    ) -> dict:
        """Read immediate map, indexes and analysis percentages. No build, lease renewal or waiting.

        Pass a temporary sessionId OR permanent projectId (optional on a project-bound connection).
        map.percent estimates stage progress. Only map.status=ready with snapshotId permits
        graph reads of the new revision. analysis.coverage.percent measures processed files.
        During builds wait.eta estimates remaining seconds. idleMs measures time since
        a counter or stage changed, not a worker heartbeat. Null means unknown.
        For temporary builds wait via get_checkout_map or search_checkout_nodes with waitMs.
        """
        if data_map_id is not None:
            raise ValueError('Use a code-map connection for build progress.')
        if sessionId is not None:
            if projectId is not None or project_id is not None:
                raise ValueError('Pass sessionId alone on an unbound connection.')
            return await request('GET', f'/api/checkout-sessions/{sessionId}/progress')
        selected = selected_project(projectId)
        return await request('GET', f"/api/projects/{quote(selected, safe='')}/progress")

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    async def search_task(
        question: Annotated[str, Field(min_length=1, max_length=500)],
        snapshotId: Annotated[str, Field(min_length=1, max_length=128)],
        projectId: Annotated[str, Field(min_length=1, max_length=128)] | None = None,
        sessionId: Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')] | None = None,
        limit: Annotated[int, Field(strict=True, ge=1, le=10)] = 5,
        mode: Literal['auto', 'context', 'locate'] = 'auto',
    ) -> dict:
        """Find code, callers, tests and config candidates for one RU/EN task on a pinned map.

        Include a symbol, route or keyword and select projectId OR temporary sessionId.
        Auto uses locate for simple declaration questions. Use context for raw IDs and neighbors.
        Limit applies per group. Only reason=edge reports a captured one-hop relation.
        Incoming points to anchorId. Name and location hints do not prove execution,
        active settings or test coverage. Verify relevant coordinates in source.
        """
        if data_map_id is not None:
            raise ValueError('Use a code-map connection for task search.')
        if sessionId is not None:
            if projectId is not None or project_id is not None:
                raise ValueError('Use sessionId alone on an unbound connection.')
            path = f'/api/checkout-sessions/{sessionId}/search-task'
        else:
            selected = selected_project(projectId)
            path = f"/api/projects/{quote(selected, safe='')}/search-task"
        body = dict(question=question, snapshotId=snapshotId, limit=limit, mode=mode)
        return await transport.search_nodes(path, body)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def search_nodes(query: str, projectId: str | None = None, snapshotId: str | None = None,
                           limit: Annotated[int, Field(strict=True, ge=1, le=120)] | None = None,
                           excludeKinds: list[str] | None = None, compact: bool = False,
                           explore: bool = False, codeProjectId: str | None = None,
                           file: str | None = None) -> dict:
        """
        Найти raw-ID по имени/пути; comment и implementationComment показывают захваченные пояснения, если они есть.

        Исходники не загружаются; commentScope различает объявление и окружающий тип.
        commentSource содержит provenance; snapshotId нужен для продолжения чтения.
        complexity exposes captured local nesting/branching scores, version and analysis status.
        Ищет также захваченные названия тестов, метки, аннотации и ссылки на провайдеры данных.
        analysisFacts.entrypoints показывает HTTP-маршруты и MCP-операции из включённых библиотечных модов.
        analysisFacts содержит краткие сведения языковых/библиотечных модов; get_node даёт детали.
        analysisContext фиксирует провайдеры снимка. Это не выполнение тестов и не перечень текущих модов.

        Args:
            query: Подстрока имени, пути или raw-ID.
            projectId: Явная регистрация либо привязка текущего MCP.
            snapshotId: Ожидаемая ревизия либо текущая карта.
            limit: До 120 результатов. По умолчанию 5 при compact=true, 10 при explore=true, иначе 120.
            excludeKinds: Исключаемые типы узлов при обычном поиске.
            compact: Только координаты и границы охвата; подробные факты через get_node/describe_node.
            explore: При true ищет по сходству имён и путей. Обязателен snapshotId. Сходство не доказывает связь.
            codeProjectId: Из results уровня projects. Укажите для поиска файлов, запрос можно изменить.
            file: Из results уровня files. Вместе с codeProjectId открывает символы и их raw-ID.
        Returns:
            Ограниченная страница с независимыми от обрезки счётчиками неполноты.
        """
        projectId = selected_project(projectId)
        limit = first_page_limit(limit, compact, explore)
        body = AgentSearchInput.request_body(query=query, snapshotId=snapshotId, limit=limit,
                                             excludeKinds=excludeKinds or [], explore=explore,
                                             codeProjectId=codeProjectId, file=file)
        if compact and not explore:
            body['compact'] = True
        else:
            body.pop('compact', None)
        if snapshotId is None:
            body.pop("snapshotId", None)
        result = await transport.search_nodes(f"/api/projects/{quote(projectId, safe='')}/search-nodes", body)
        if explore:
            bounded = bound_list_response(result, ("results",))
            if bounded is None:
                raise ValueError("Similarity metadata exceeds the MCP response budget")
            return bounded
        if compact:
            result = compact_checkout_search(result, detail_tool="describe_node")
        bounded = bound_list_response(result, ("nodes",))
        if bounded is None:
            return {"snapshotId": result.get("snapshotId"), "total": result.get("total"), "nodes": [],
                    **{key: result[key] for key in ('analysisStatus', 'errorCount', 'coverage', 'failedFileCount', 'excludedDataCount', 'processedFileCount', 'sourceFileCount') if key in result},
                    "truncated": True, "warning": "Narrow the query; response metadata exceeds the MCP budget."}
        return bounded

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def get_node(snapshotId: str, nodeId: str, projectId: str | None = None) -> dict:
        """Прочитать захваченные факты узла и attributeGraph из выбранного снимка.

        memberFacts показывает язык, private/public и объявление владельца; fieldFacts,
        dataFacts/staticData содержат поля, константы и исходные пары словарей.
        complexity contains local AST nesting, branching, loops and a versioned structural score.
        Check status and sourceHash before comparisons; this is not execution cost or callee depth.
        Исходники повторно не читаются. Большие attributeFacts сокращаются с truncated,
        attributeNodeIds позволяют продолжить чтение атрибутов через get_neighbors.
        comment и implementationComment сразу содержат пояснения из снимка, если они есть.
        """
        projectId = selected_project(projectId)
        return await request("POST", f"/api/projects/{quote(projectId, safe='')}/graph-node",
                             {"snapshotId": snapshotId, "nodeId": nodeId})

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def get_neighbors(snapshotId: str, nodeId: str, projectId: str | None = None,
                            direction: str = "both", limit: int = 40, cursor: str | None = None) -> dict:
        """Прочитать входящие/исходящие связи снимка и компактные соседние узлы.

        direction: incoming/outgoing/both; limit: 1..120 рёбер. Это одно соседство,
        без исполнения кода, нового анализа или трактовки атрибутов как вызовов.
        reads/writes — обращения к данным; method/field — принадлежность, а не вызов.
        Компактные узлы включают memberFacts, первые пары dataFacts и comment и назначение реализации, если они захвачены.
        nextRef продолжает чтение через cursor; другой snapshot/node/direction отклоняется.
        """
        projectId = selected_project(projectId)
        body = {"snapshotId": snapshotId, "nodeId": nodeId, "direction": direction, "limit": limit}
        if cursor is not None:
            body['cursor'] = cursor
        return await request("POST", f"/api/projects/{quote(projectId, safe='')}/graph-neighbors", body)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def trace_value(snapshotId: str, points: Annotated[list[str], Field(min_length=1, max_length=64)],
                          projectId: str | None = None,
                          direction: Literal["backward", "forward", "both"] = "backward",
                          budget: Annotated[int, Field(strict=True, ge=1, le=2000)] = 250) -> dict:
        """Trace C# values and null guards in a published Code Tree snapshot.

        Use 1–64 project-relative file.cs:line:column positions (one-based UTF-16).
        backward finds sources, forward follows uses. Inspect trace.status and
        trace.roots[].coverage. Only resolved calls are covered, even for guarded paths.
        """
        if data_map_id is not None:
            raise ValueError("Трассировка значений доступна только для карты кода.")
        selected = selected_project(projectId)
        body = ValueTraceInput(snapshotId=snapshotId, points=points, direction=direction, budget=budget)
        return await request('POST', f'/api/projects/{quote(selected, safe="")}/trace-value', body.model_dump())

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def open_analysis_context(snapshotId: str, projectId: str | None = None) -> dict:
        """Open a RAM-only task scope; useful reads renew 20-minute idle expiry, close releases it."""
        selected = selected_project(projectId)
        return await request('POST', f'/api/projects/{quote(selected, safe="")}/analysis-contexts',
                             {'snapshotId': snapshotId})

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def close_analysis_context(snapshotId: str, contextId: str, projectId: str | None = None) -> dict:
        """Release this explicit analysis scope, preserving all published snapshots and other tasks."""
        selected = selected_project(projectId)
        return await request('POST', f'/api/projects/{quote(selected, safe="")}/analysis-contexts/{quote(contextId, safe="")}/close',
                             {'snapshotId': snapshotId})

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def get_analysis_section(
        snapshotId: str, nodeId: str, contextId: str, projectId: str | None = None,
        section: Literal['methodFlow', 'documentation', 'calls', 'controlFlow', 'parameterFacts'] = 'methodFlow',
        sectionRef: str | None = None, limit: int = 40,
    ) -> dict:
        """Read description details omitted by MCP budgets as bounded JSON-tree pages.

        Open a context first. items[].ref expands that child; nextRef continues
        this page through sectionRef. Coverage retains analyzer truncation and
        UNKNOWN facts; pagination does not compute unsupported semantic flow.
        """
        selected = selected_project(projectId)
        body = {'snapshotId': snapshotId, 'nodeId': nodeId, 'contextId': contextId,
                'section': section, 'limit': limit}
        if sectionRef is not None:
            body['sectionRef'] = sectionRef
        return await request('POST', f'/api/projects/{quote(selected, safe="")}/analysis-section', body)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def describe_node(snapshotId: str, nodeId: str, projectId: str | None = None) -> dict:
        """Получить факты, документацию, ветви и readabilityRecommendations для сложных return.

        Рекомендации не являются ошибками. В разрешённой задаче изменения кода рассмотрите
        result = выражение; return result; с корректным типом и сохранением поведения.
        При построении схемы без изменения кода добавьте заметку с файлом и строкой.
        complexity contains versioned local AST metrics: score, maximum/average nesting,
        branching and loops. Check status/provenance; partial scores are lower bounds.
        Callees and deferred bodies are excluded; the score is not runtime cost.
        testFacts, codeProjectFacts и analysisFacts дополняют описание захваченными данными модов.
        Их snapshot sourceKind отделён от текущего sourceProvenance тела метода; runtimeStatus остаётся unknown.
        """
        projectId = selected_project(projectId)
        result = await request("POST", f"/api/projects/{quote(projectId, safe='')}/node-description",
                               {"snapshotId": snapshotId, "nodeId": nodeId})
        if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > 64_000:
            return compact_description(result, snapshotId, nodeId, COMMENT_FIELDS)
        return result

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def get_semantic_engine_status(
        snapshotId: Annotated[str, Field(min_length=1, max_length=128)],
        projectId: str | None = None,
    ) -> dict:
        """Прочитать доступность локальных движков и статус уточнения конкретной карты.

        При активном использовании приложение само проверяет среду обычно раз
        в сутки. Агент не обязателен; эти же состояния доступны в интерфейсе.
        available означает совместимый движок, а не полноту анализа или PASS.
        """
        selected = selected_project(projectId)
        return await request('GET', f'/api/projects/{quote(selected, safe="")}/semantic-enrichment?snapshotId={quote(snapshotId, safe="")}')

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def get_method_flow_chunk(
        snapshotId: Annotated[str, Field(min_length=1, max_length=128)],
        nodeId: Annotated[str, Field(min_length=1, max_length=4096)],
        projectId: str | None = None,
        chunkRef: Annotated[str, Field(min_length=1, max_length=8192)] | None = None,
        limit: Annotated[int, Field(strict=True, ge=1, le=64)] = 40,
        contextId: str | None = None,
    ) -> dict:
        """Узнать, есть ли глубже синтаксис выбранного узла, и открыть его по ссылке.

        Первый запрос без chunkRef открывает объявление. children[].ref открывает
        поддерево; nextRef продолжает страницу. Ссылки закреплены за nodeId,
        snapshotId и байтами исходника: после изменения файла начните заново.
        Это syntax-outline, не полный method-flow и не доказательство исполнения.
        Лимиты method-flow и статус недоступных рекомендаций остаются прежними.
        Для серии чтений откройте open_analysis_context и передавайте contextId:
        неизменившийся файл переиспользует разбор до20 минут неактивности.
        """
        selected = selected_project(projectId)
        body = {'snapshotId': snapshotId, 'nodeId': nodeId, 'limit': limit}
        if chunkRef is not None:
            body['chunkRef'] = chunkRef
        if contextId is not None:
            body['contextId'] = contextId
        return await request('POST', f'/api/projects/{quote(selected, safe="")}/method-flow-chunk', body)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def get_test_coverage(
        snapshotId: Annotated[str, Field(min_length=1, max_length=128)],
        projectId: str | None = None,
        nodeId: Annotated[str, Field(min_length=1, max_length=1024)] | None = None,
        section: Literal["summary", "conditions", "tests"] = "summary",
        query: Annotated[str, Field(max_length=500)] = "",
        kind: Literal["all", "if", "switch", "loop"] = "all",
        runtimeStatus: Literal["all", "unknown", "partial", "uncovered", "covered"] = "all",
        testKind: Literal["all", "unit", "gherkin"] = "all",
        offset: Annotated[int, Field(strict=True, ge=0, le=100000)] = 0,
        limit: Annotated[int, Field(strict=True, ge=1, le=40)] = 20,
        conditionId: str | None = None,
        testId: str | None = None,
        analysisId: str | None = None,
        reportPaths: list[str] | None = None,
    ) -> dict:
        """Прочитать сводку покрытия, страницу условий или unit/Gherkin-тестов.

        summary.tests считает только объявления C# и Gherkin. summary.staticCandidates
        отдельно считает цели test_case по поставщику и фреймворку. Проверьте mapStatus,
        truncation и summary.runtime. nodeId ограничивает только условия цепочкой
        вызовов raw метода. section=conditions/tests возвращает
        страницы, conditionId/testId — детали. Для продолжения передавайте
        analysisId из первого ответа и pagination.nextOffset: изменение текущих
        исходников отклонит продолжение. Без Cobertura выполнение неизвестно;
        статические связи и цели true/false не доказывают покрытие.
        Отчёты reportPaths читаются внутри репозитория; тесты не запускаются.
        Каждый запрос повторяет ограниченный анализ; ответ компактнее страницы UI.
        """
        selected = selected_project(projectId)
        filters = validate_coverage_query(section, query, kind, runtimeStatus, testKind,
                                          offset, limit, conditionId, testId, analysisId, reportPaths)
        body = {"snapshotId": snapshotId, "reportPaths": filters.pop("reportPaths"),
                "page": filters, "pageBase": base}
        if nodeId is not None:
            body["nodeId"] = nodeId
        result = await request("POST", f"/api/projects/{quote(selected, safe='')}/test-coverage", body, timeout=120)
        if result.get("projectId") != selected or result.get("snapshotId") != snapshotId or (result.get("scope") or {}).get("nodeId") != nodeId:
            raise ValueError("Ответ покрытия относится к другому проекту, снимку или цепочке. Повторите запрос.")
        if "pagination" not in result or not result.get("analysisId"):
            raise ValueError("Обновите сервер Atlas для получения полных страниц покрытия.")
        return result

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def search_documentation(snapshotId: str, query: str, projectId: str | None = None,
                                   limit: int = 8, kind: str = "all") -> dict:
        """Найти выдержки комментариев/документов в локальном LanceDB и связанные raw-ID.

        Индекс должен быть подготовлен index_documentation. Результат содержит
        расстояние, точные источники и подтверждённые связи; это не ответ LLM.
        """
        projectId = selected_project(projectId)
        result = await request("POST", f"/api/projects/{quote(projectId, safe='')}/semantic-search",
                               {"snapshotId": snapshotId, "query": query, "limit": limit, "kind": kind}, timeout=60)
        bounded = bound_list_response(result, ("hits",))
        if bounded is None:
            return {"snapshotId": snapshotId, "truncated": True, "hits": [],
                    "warning": "Ответ превышает MCP-бюджет. Уменьшите limit."}
        return bounded

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
    async def index_documentation(snapshotId: str, projectId: str | None = None, force: bool = False) -> dict:
        """Снять комментарии/документы для карты и поставить локальную индексацию в фон.

        Модель должна быть подготовлена заранее. Исходный репозиторий не изменяется.
        Возвращает job.id для get_documentation_index; данные не отправляются в сеть.
        """
        projectId = selected_project(projectId)
        return await request("POST", f"/api/projects/{quote(projectId, safe='')}/documentation-index",
                             {"snapshotId": snapshotId, "force": force})

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def get_documentation_index(snapshotId: str, projectId: str | None = None) -> dict:
        """Проверить готовность производного индекса и активный job без загрузки модели."""
        projectId = selected_project(projectId)
        return await request("GET", f"/api/projects/{quote(projectId, safe='')}/documentation-index?snapshotId={quote(snapshotId, safe='')}")

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
    async def create_view(snapshotId: str, title: str, projectId: str | None = None, nodeIds: list[str] | None = None,
                          search: str = "", query: str = "", excludeKinds: list[str] | None = None,
                          maxNodes: int = 120, depth: int = 1, annotations: list[dict] | None = None,
                          excludeNodeIds: list[str] | None = None) -> dict:
        """Создать неизменяемый вид: выбирайте raw-ID; заметки {id,title,text,nodeIds} авторские.

        Сначала найдите символы. Размеченные поля убирает excludeKinds=['field'];
        для неразмеченных symbol используйте describe_node и точные excludeNodeIds. Соседство
        depth идёт в обе стороны и не является порядком исполнения. До 120 узлов,
        30 заметок с текстом до 1200 символов. Все ссылки заметок должны попасть
        в выборку. Полученные URL открывают сохранённый вид и его PNG.
        """
        projectId = selected_project(projectId)
        view = await request("POST", "/api/views", {"projectId": projectId, "snapshotId": snapshotId,
            "title": title, "nodeIds": nodeIds or [], "search": search, "query": query,
            "excludeKinds": excludeKinds or [], "excludeNodeIds": excludeNodeIds or [], "maxNodes": maxNodes, "depth": depth, "annotations": annotations or []})
        return summary(view)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def get_view(viewId: str) -> dict:
        """Прочитать вид, захваченные комментарии узлов и авторские заметки; полная модель доступна по HTTP API."""
        view = await request("GET", f"/api/views/{quote(viewId, safe='')}")
        if project_id is not None and view.get("projectId") != project_id:
            raise ValueError("Сохранённый вид относится к другому проекту.")
        result = {**summary(view), "nodes": [{key: node.get(key) for key in ("id", "label", "kind", "codeProjectId", "complexity", "health", "documentationHealth", "healthIdentity", *COMMENT_FIELDS) if key in node} for node in view["nodes"]],
                  "annotations": view["annotations"]}
        if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > 64_000:
            result = {**summary(view), "truncated": True, "apiUrl": base + f"/api/views/{view['id']}"}
        return result
    register_data_tools(server, request, selected_project, project_id, data_map_id)
    register_reference_tools(server, request)
    register_pattern_tools(server, request)
    register_module_analysis_tools(server, request, selected_project)
    register_debug_feedback_tools(server, request, selected_project, project_id, data_map_id)
    register_checkout_tools(server, request, project_id, data_map_id, search=transport.search_nodes)
    register_change_review_tools(server, request, base, project_id, data_map_id)
    register_position_context_tools(server, request, selected_project, project_id, data_map_id)
    register_report_tools(server, request, selected_project, data_map_id)
    from .artifacts.mcp import register_artifact_tools
    register_artifact_tools(server, request, selected_project, project_id, data_map_id)
    register_module_proposal_tools(server, request, selected_project)
    register_library_tools(server, request, selected_project)
    register_health_tools(server, request, selected_project)
    register_test_data_tools(server, request, selected_project)
    register_html_tools(server, request, selected_project)
    register_browser_tools(server, request, project_id, data_map_id)
    if data_map_id is None:
        from .desktop_automation_mcp import register_desktop_tools
        register_desktop_tools(server, request, selected_project, project_id)
    register_document_tools(server, request, selected_project, project_id, data_map_id)
    register_document_search_tools(server, request, selected_project, project_id, data_map_id)
    register_health_record_tool(server, request, selected_project, base)
    return server


def main() -> None:
    """Запускает только stdio-прокси; HTTP сервер и индексация остаются в Atlas."""
    parser = argparse.ArgumentParser(description="Code Atlas agent MCP")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--project-id", help="Привязать инструменты к одному зарегистрированному проекту")
    parser.add_argument("--data-map-id", help="Привязать инструменты данных к одной самостоятельной карте")
    args = parser.parse_args()
    import anyio
    from .mcp_stdio import run_stdio
    # Cursor treats stderr as an error stream, including routine SDK and HTTP logs.
    logging.getLogger("mcp.server.lowlevel.server").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    server = create_mcp(args.port, args.project_id, args.data_map_id)
    anyio.run(run_stdio, server)


if __name__ == "__main__":
    main()
