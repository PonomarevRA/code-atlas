"""Capture literal Go module and workspace declarations without invoking Go tooling."""
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re

from .project_discovery_io import discovery_directory
from .project_scopes import _safe_captured_path
from .source_viewer import SourceError, _read_regular_file

STRATEGY = 'module-workspace-context-v1'
MAX_PROJECTS = 256
MAX_BYTES = 64 * 1024
MAX_USES = 48
_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|//.*|[()]|(?:(?!//)[^\s()"])+|\S')
_MODULE = re.compile(r'[A-Za-z0-9._~+\-/]{1,256}')
_VERSION = re.compile(r'[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:(?:beta|rc)[0-9]+)?')
_TOOLCHAIN = re.compile(r'(?:default|go[0-9]+\.[0-9]+(?:\.[0-9]+)?[A-Za-z0-9._-]{0,40})')
_MODULE_DIRECTIVES = {'module': _MODULE, 'go': _VERSION, 'toolchain': _TOOLCHAIN}


def _literal(token: str) -> str | None:
    """Decode the common quoted subset and decline unknown escapes."""
    if token.startswith('"'):
        try:
            token = json.loads(token)
        except (TypeError, ValueError):
            return None
    if len(token) > 400 or not token or any(
            ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in token):
        return None
    return token


def _directives(text: str, reasons: set[str]):
    """Read line-oriented declarations and skip unrelated directive blocks."""
    block = None
    for line, row in enumerate(text.splitlines(), 1):
        tokens = [match[0] for match in _TOKEN.finditer(row) if not match[0].startswith('//')]
        if not tokens:
            continue
        if block is not None:
            if tokens == [')']:
                block = None
            elif block == 'use':
                yield line, 'use', tokens
        elif len(tokens) == 2 and tokens[1] == '(':
            block = tokens[0]
        else:
            yield line, tokens[0], tokens[1:]
    if block is not None:
        reasons.add('unterminated-directive-block')


def _declaration(context: dict, name: str, arguments: list[str], line: int,
                 pattern: re.Pattern, reasons: set[str]) -> None:
    """Reject ambiguous declarations rather than selecting a duplicate by order."""
    value = _literal(arguments[0]) if len(arguments) == 1 else None
    if value is None or not pattern.fullmatch(value):
        reasons.add('unsupported-' + name)
        return
    if name in context or 'duplicate-' + name in reasons:
        context.pop(name, None)
        reasons.add('duplicate-' + name)
        return
    context[name] = {'value': value, 'line': line}


def _use_path(work: PurePosixPath, token: str) -> str | None:
    """Normalize a relative workspace use target without opening the target."""
    value = _literal(token)
    if not value or value.startswith('/') or '\\' in value or ':' in value:
        return None
    target = PurePosixPath(posixpath.normpath(str(work.parent / value)))
    if target.is_absolute() or '..' in target.parts:
        return None
    return target.as_posix()


def _workspace_path(root: Path, manifest: PurePosixPath) -> PurePosixPath | None:
    """Check source ancestors only; a found invalid workspace stops the search."""
    for directory in manifest.parents:
        candidate = directory / 'go.work'
        try:
            with discovery_directory(root, directory) as location:
                if isinstance(location, int):
                    os.stat(candidate.name, dir_fd=location, follow_symlinks=False)
                else:
                    (location / candidate.name).lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return candidate
        return candidate
    return None


def _capture_workspace(work: PurePosixPath, text: str, reasons: set[str]) -> dict:
    """Expose declarations, not the workspace selected by GOWORK or the build list."""
    workspace = {'file': work.as_posix(), 'uses': []}
    for line, kind, arguments in _directives(text, reasons):
        if kind == 'go':
            _declaration(workspace, 'go', arguments, line, _VERSION, reasons)
        elif kind == 'toolchain':
            _declaration(workspace, 'toolchain', arguments, line, _TOOLCHAIN, reasons)
        elif kind == 'use':
            target = _use_path(work, arguments[0]) if len(arguments) == 1 else None
            if target is None:
                reasons.add('workspace-use-not-captured')
            elif len(workspace['uses']) >= MAX_USES:
                reasons.add('workspace-use-budget')
            else:
                workspace['uses'].append({'path': target, 'line': line})
    return workspace


class _Reader:
    """Reuse bounded workspace bytes across modules in the same graph build."""

    def __init__(self, root: Path):
        """Keep per-snapshot state only."""
        self.root = root
        self.workspaces: dict[PurePosixPath, tuple[dict | None, list, set[str]]] = {}

    def _workspace(self, path: PurePosixPath) -> tuple[dict | None, list, set[str]]:
        """Read a workspace once and keep its source fingerprint together with its declarations."""
        if path not in self.workspaces:
            reasons: set[str] = set()
            sources = []
            workspace = None
            try:
                data = _read_regular_file(self.root, Path(path), MAX_BYTES)
                sources.append({'file': path.as_posix(), 'sourceHash': sha256(data).hexdigest()})
                workspace = _capture_workspace(path, data.decode('utf-8-sig'), reasons)
            except (OSError, SourceError, UnicodeError):
                reasons.add('workspace-unavailable')
            self.workspaces[path] = (workspace, sources, reasons)
        return self.workspaces[path]

    def capture(self, project: dict) -> dict:
        """Read the captured go.mod revision and nearest in-root workspace declaration."""
        manifest = PurePosixPath(project['manifest'])
        context = {'language': 'go', 'strategy': STRATEGY, 'evaluated': False,
                   'manifest': manifest.as_posix(), 'sources': []}
        reasons: set[str] = set()
        try:
            data = _read_regular_file(self.root, Path(manifest), MAX_BYTES)
            digest = sha256(data).hexdigest()
            if digest != project.get('sourceHash'):
                reasons.add('project-manifest-changed')
            else:
                context['sources'].append({'file': manifest.as_posix(), 'sourceHash': digest})
                for line, name, arguments in _directives(data.decode('utf-8-sig'), reasons):
                    pattern = _MODULE_DIRECTIVES.get(name)
                    if pattern is not None:
                        _declaration(context, name, arguments, line, pattern, reasons)
        except (OSError, SourceError, UnicodeError):
            reasons.add('go-mod-unavailable')
        if 'module' not in context:
            reasons.add('module-unknown')
        work = _workspace_path(self.root, manifest)
        if work is not None:
            workspace, sources, work_reasons = self._workspace(work)
            if workspace is not None:
                context['workspace'] = workspace
                context['inDeclaredWorkspace'] = any(use['path'] == manifest.parent.as_posix()
                                                      for use in workspace['uses']) or (
                    None if work_reasons else False)
            context['sources'].extend(sources)
            reasons.update(work_reasons)
        context.update(status='partial' if reasons else 'declared', reasons=sorted(reasons))
        return context


def capture_contexts(root: Path, projects: list[dict], rules: dict) -> dict:
    """Publish bounded Go context for go.mod projects from the active language profile."""
    active = {(rule['modId'], rule['id'], rule['modFingerprint']) for rule in rules.get('projectRules', [])
              if rule.get('runtimeAnalysis') == STRATEGY and rule.get('language') == 'go'}
    result = {}
    if active:
        reader = _Reader(root)
        for project in projects:
            owner = (project.get('modId'), project.get('ruleId'), project.get('modFingerprint'))
            manifest = project.get('manifest')
            if (owner not in active or not _safe_captured_path(manifest)
                    or PurePosixPath(manifest).name != 'go.mod'):
                continue
            if len(result) >= MAX_PROJECTS:
                break
            result[project['id']] = reader.capture(project)
    return {'projects': result, 'sourceProfile': None}
