"""Транспорт ограниченного анализа тестов; исходники и опубликованный граф не меняются."""

from threading import BoundedSemaphore
from typing import Annotated

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from .coverage_view import CoverageViewInput, project_coverage_view
from .store import ProjectStore, StoreError
from .test_coverage import LIMITS, TestCoverageError, analyze_test_coverage, build_test_coverage
from .test_coverage_mcp import project_test_coverage, validate_coverage_query


class CoverageInput(BaseModel):
    """Ревизия карты, необязательный корень вызовов и пути отчётов внутри репозитория."""

    view: CoverageViewInput | None = None
    page: dict | None = None
    pageBase: str = Field(default="http://127.0.0.1", max_length=512)
    snapshotId: str = Field(min_length=1, max_length=128)
    nodeId: str | None = Field(default=None, min_length=1, max_length=1024)
    reportPaths: list[Annotated[str, Field(min_length=1, max_length=1024)]] = Field(
        default_factory=list, max_length=8,
    )
    model_config = {"extra": "forbid"}

    @model_validator(mode="after")
    def validate_projection(self):
        """Each request has exactly one output format."""
        if self.view is not None:
            if self.page is not None:
                raise ValueError("Choose either page or view.")
            self.view.filters("conditions")
        return self

    @field_validator("page")
    @classmethod
    def validate_page(cls, value):
        """Reject invalid filter fields before reading a snapshot or scanning sources."""
        if value is not None:
            if "reportPaths" in value:
                raise ValueError("reportPaths belongs at the top level.")
            try:
                validate_coverage_query(**value)
            except TypeError as error:
                raise ValueError("Unknown coverage filter.") from error
        return value


def register_coverage_routes(app: FastAPI, store: ProjectStore) -> None:
    """Регистрирует read-only анализ с проверкой снимка до и после работы.

    Два параллельных анализа не занимают всю очередь HTTP рабочих потоков.
    Повторный анализ читает текущие файлы, поэтому не использует кэш старого отчёта.
    """
    slots = BoundedSemaphore(2)

    @app.post("/api/projects/{project_id}/test-coverage")
    def test_coverage(project_id: str, body: CoverageInput) -> JSONResponse:
        """Возвращает отдельные факты условий, связей с тестами и данных Cobertura."""
        if not slots.acquire(blocking=False):
            raise StoreError("Два анализа тестов уже выполняются. Повторите запрос позже.", 429)
        try:
            def read(project_path, graph):
                """Only detached page records cross the pinned read boundary."""
                if body.page is None and body.view is None:
                    return build_test_coverage(project_path, graph, body.snapshotId,
                                               body.nodeId, body.reportPaths)
                data = analyze_test_coverage(project_path, graph, body.snapshotId, body.nodeId, body.reportPaths)
                data["projectId"] = project_id
                try:
                    if body.view is not None:
                        return project_coverage_view(data, graph, body.view)
                    filters = {**body.page, "reportPaths": body.reportPaths}
                    return project_test_coverage(data, filters, body.pageBase)
                except ValueError as error:
                    raise StoreError(str(error), 409) from error

            try:
                result = store._read_snapshot_analysis(project_id, body.snapshotId, read)
            except TestCoverageError as error:
                raise StoreError(str(error), error.status) from error
            response = JSONResponse({**result, "projectId": project_id})
            if len(response.body) > LIMITS["maxResponseBytes"]:
                raise StoreError("Ответ превышает лимит. Используйте page для постраничного чтения.", 413)
            return response
        finally:
            slots.release()
