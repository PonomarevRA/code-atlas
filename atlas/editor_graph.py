"""Opt-in VS Code views over native indexes, separate from published project maps."""
from contextlib import contextmanager
from threading import Lock

from fastapi import Request
from fastapi.responses import JSONResponse

from .api_models import ValueTraceInput
from .code_tree_adapter import CodeTreeError
from .code_tree_flow import FlowSession
from .editor_index import EditorIndex, EditorUpdate, RebuildRequired
from .mcp_response_budget import json_bytes
from .position_context import PositionContextError, build_position_context
from .position_context.native import NativePositionGraph
from .source_viewer import SourceError
from .store import StoreError
from .value_trace import trace_response

_MAX_ACTIVE_PROJECTS = 4


def editor_request(request):
    """Browser requests cannot create a private editor revision or select it by accident."""
    return (request.headers.get('x-atlas-editor') == 'vscode'
            and 'origin' not in request.headers and 'sec-fetch-site' not in request.headers)


class EditorGraphs:
    """Serialize native mapping lifetimes independently of ordinary Atlas readers."""

    def __init__(self, store, traces):
        """Do not open an index or create files until the first editor operation."""
        self.store, self.traces = store, traces
        self.lock = Lock()
        self.writer = Lock()
        self.entries = {}
        self.closed = False

    def close(self):
        """Drain editor work and dispose private artifacts on normal server shutdown."""
        with self.writer, self.lock:
            self.closed = True
            for entry in self.entries.values():
                entry.close()
            self.entries.clear()

    def projects(self, request):
        """Expose editor revision IDs only to clients that can read them."""
        if not editor_request(request):
            return self.store.list_projects()
        with self.lock:
            listing = self.store.list_projects()
            for project in listing['projects']:
                entry = self.entries.get(project['id'])
                if entry and entry.base == project['snapshotId']:
                    project['snapshotId'] = entry.revision
            return listing

    def _retire(self, project, current, writing):
        """Free superseded or clean maps only when no writer can be using their files."""
        if not writing and self.writer.locked():
            return
        entry = self.entries.get(project)
        if entry and entry.base != current:
            self.entries.pop(project).close()
        if project in self.entries or len(self.entries) < _MAX_ACTIVE_PROJECTS:
            return
        published = {p['id']: p['snapshotId'] for p in self.store.list_projects()['projects']}
        for key, candidate in self.entries.items():
            if not candidate.changed or candidate.base != published.get(key):
                self.entries.pop(key).close()
                break

    def _entry(self, project, snapshot, *, writing=False):
        """Reject late requests rather than rolling an editor revision back to its base."""
        with self.store.lock:
            current = self.store._public(self.store._project(project))
        self._retire(project, current['snapshotId'], writing)
        entry = self.entries.get(project)
        if entry and entry.base != current['snapshotId']:
            raise StoreError('Карта обновилась. Откройте актуальную версию.', 409)
        if not current['snapshotAvailable'] or current['status'] != 'completed':
            raise StoreError('Карта ещё не готова.', 409)
        if snapshot != (entry.revision if entry else current['snapshotId']):
            raise StoreError('Версия редактора изменилась. Обновите список карт.', 409)
        if entry is None:
            if len(self.entries) >= _MAX_ACTIVE_PROJECTS:
                raise StoreError('Достигнут лимит активных карт редактора.', 429)
            entry = self.entries[project] = EditorIndex(self.store, project, snapshot)
        else:
            entry.check_current()
        return entry

    @contextmanager
    def _access(self, project, snapshot, *, writing=False):
        """Hold the native lease until the last borrowed row has been copied."""
        with self.lock:
            if self.closed:
                raise StoreError('Atlas завершает работу.', 503)
            try:
                entry = self._entry(project, snapshot, writing=writing)
                yield entry
                entry.check_current()
            except (StoreError, PositionContextError):
                raise
            except (CodeTreeError, OSError, ValueError, SourceError, AttributeError) as error:
                raise StoreError('Не удалось проверить индекс Code Tree или исходный файл.', 409) from error

    def update(self, project_id: str, body: EditorUpdate, request: Request):
        """Apply a checked single-file delta. Never start a project rebuild from an editor."""
        if not editor_request(request):
            raise StoreError('Запрос доступен только локальному редактору.', 403)
        try:
            # A structural edit can require global binding. Do not hold the read
            # lock during that work or let a second writer delete our base.
            with self.writer:
                with self._access(project_id, body.snapshotId, writing=True) as entry:
                    revision = entry.revision
                with entry.prepare(body) as (candidate, stats):
                    with self._access(project_id, revision) as active:
                        status = active.commit(body, candidate)
                        return dict(projectId=project_id, snapshotId=active.revision,
                                    previousSnapshotId=revision, status=status,
                                    scope='editor-session', **stats)
        except RebuildRequired as error:
            return JSONResponse({'error': str(error), 'code': 'editor_rebuild_required'}, status_code=409)
        except (CodeTreeError, OSError, ValueError, SourceError) as error:
            raise StoreError('Не удалось обновить индекс Code Tree.', 409) from error

    def _assert_editor_base(self, project, snapshot):
        """A new caller in another file can invalidate the graph even if the anchor matches."""
        with self.lock:
            entry = self.entries.get(project)
            if entry and snapshot == entry.base and snapshot != entry.revision:
                raise StoreError('Версия редактора изменилась. Обновите список карт.', 409)

    @contextmanager
    def published_read(self, project, snapshot):
        """Fence both sides of a public-map read without holding a lock across analysis."""
        self._assert_editor_base(project, snapshot)
        try:
            yield
        finally:
            self._assert_editor_base(project, snapshot)

    def position(self, project, body):
        """Use the same AST, neighbor freshness checks and output limits as permanent views."""
        if body.view != 'compact':
            raise StoreError('Для версии редактора требуется компактный ответ.', 400)
        with self._access(project, body.snapshotId) as entry:
            if body.file not in entry.hashes:
                raise StoreError('Файла нет в индексе.', 404)
            graph = NativePositionGraph(entry.index, entry.revision, entry.hashes)
            response = build_position_context(entry.root, graph, body)
            response['projectId'] = project
            if graph.limited:
                response['truncated'] = response['coverage']['scanLimitReached'] = True
            if json_bytes(response) > 64_000:
                raise StoreError('Уменьшите глубину обхода.', 413)
            return response

    def trace(self, project_id: str, body: ValueTraceInput, request: Request):
        """Never substitute a published value-flow handle for a private editor revision."""
        if not editor_request(request):
            return self.traces.run(project_id, body)
        if not body.snapshotId.startswith('editor-'):
            with self.published_read(project_id, body.snapshotId):
                return self.traces.run(project_id, body)
        with self._access(project_id, body.snapshotId) as entry:
            session = FlowSession(entry.root, entry.directory)
            try:
                return trace_response(project_id, body.snapshotId, session.query(body))
            finally:
                session.close()
