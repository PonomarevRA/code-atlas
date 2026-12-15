"""Capture enabled language contexts and read them from immutable snapshots."""
from pathlib import Path, PurePosixPath

from .project_scopes import _file_language, _safe_captured_path


def capture_language_runtime_contexts(root: Path, projects: list[dict], rules: dict) -> dict:
    """Collect static facts once per build without invoking a project toolchain."""
    strategies = {rule.get('runtimeAnalysis') for rule in rules.get('projectRules', [])}
    captures = {}
    if 'jpms-context-v1' in strategies:
        from .java_project_context import capture_contexts
        captures['java'] = capture_contexts(root, projects, rules)
    if 'module-workspace-context-v1' in strategies:
        from .go_project_context import capture_contexts
        captures['go'] = capture_contexts(root, projects, rules)
    if 'cpython-source-v1' in strategies:
        from .python_runtime import capture_python_runtime
        captures['python'] = capture_python_runtime(root, projects, rules)
    if 'v8-source-v1' in strategies:
        from .javascript_runtime import capture_javascript_runtime
        captures['javascript'] = capture_javascript_runtime(root, projects, rules)
    return {language: value for language, value in captures.items()
            if value and (value.get('projects') or value.get('sourceProfile'))}


def _captured_file_scope(node: dict, discovery: dict) -> dict:
    """Recover the saved owner of a synthetic member only after same-file consensus."""
    facts = node.get('codeProjectFacts') or {}
    assignment = node.get('codeProjectAssignment') or {}
    if facts or assignment.get('basis') != 'same-file-captured-consensus':
        return facts
    project_id = assignment.get('projectId')
    for candidate in discovery.get('projects', []):
        if candidate['id'] == project_id and candidate.get('language') == assignment.get('language'):
            return candidate
    return {}


def language_runtime_context_for_node(graph: dict, node: dict) -> dict | None:
    """Resolve the node's captured build scope or runtime area without reading live source."""
    filename = node.get('file') or node.get('source_file')
    if node.get('kind') == 'external' or not _safe_captured_path(filename) or '\x00' in filename:
        return None
    metadata = graph.get('metadata') or {}
    captures = metadata.get('languageRuntimeContexts') or {}
    if not captures:
        return None
    language = _file_language(node, PurePosixPath(filename))
    file_capture = captures.get(language, {})
    if 'files' in file_capture:
        facts = file_capture['files'].get(filename)
        if not facts:
            return None
        return {**facts, 'file': filename, 'language': language, 'evaluated': False,
                'strategy': file_capture['strategy'], 'sourceKind': 'snapshot-captured-source',
                'modId': file_capture['modId'], 'modFingerprint': file_capture['modFingerprint']}
    project = _captured_file_scope(node, metadata.get('projectDiscovery') or {})
    scoped_node = node
    if project and not node.get('codeProjectFacts'):
        scoped_node = {**node, 'codeProjectFacts': project}

    for owner, context in captures.items():
        if owner == 'python':
            from .python_runtime import python_runtime_facts
            selected = python_runtime_facts(scoped_node, context)
        elif owner == 'javascript':
            from .javascript_runtime import javascript_runtime_facts
            selected = javascript_runtime_facts(scoped_node, context)
        elif owner in {'java', 'go'} and language == owner:
            projects = context.get('projects') or {}
            selected = projects.get(node.get('codeProjectId')) or projects.get(project.get('buildProjectId'))
        else:
            continue
        if selected:
            return selected
    return None
