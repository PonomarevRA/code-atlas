"""Bounded source and package context shared by the Python and JavaScript mods."""

from hashlib import sha256
from pathlib import Path, PurePosixPath

from .project_scopes import _safe_captured_path
from .source_viewer import SourceError, _read_regular_file

MAX_PROJECTS = 128
MAX_MANIFEST_BYTES = 64 * 1024


def context_identity(language, strategy):
    """Distinguish these static facts from a build or installed runtime."""
    return {'language': language, 'strategy': strategy, 'evaluated': False}


def read_evidence(root, file, max_bytes):
    """Read a normalized regular file through the snapshot host's nofollow reader."""
    if not _safe_captured_path(file) or '\x00' in file:
        return None
    try:
        payload = _read_regular_file(Path(root), Path(file), max_bytes)
    except (OSError, SourceError):
        return None
    return payload, {'file': file, 'sourceHash': sha256(payload).hexdigest()}


def literal_text(value, max_length=160):
    """Keep only bounded printable declarations from an already parsed document."""
    if not isinstance(value, str) or not 1 <= len(value) <= max_length:
        return None
    value = value.strip()
    return value if value and value.isprintable() else None


def _capture_manifest(root, project, manifest_reader, identity):
    """Publish a declaration only when the discovered manifest hash still matches."""
    file = project['manifest']
    result = {**identity, 'manifest': file, 'status': 'partial', 'sources': []}
    captured = read_evidence(root, file, MAX_MANIFEST_BYTES)
    if captured is None:
        return {**result, 'reasons': ['manifest-unavailable']}
    payload, origin = captured
    if origin['sourceHash'] != project.get('sourceHash'):
        return {**result, 'reasons': ['project-manifest-changed']}
    result['sources'] = [origin]
    fields = manifest_reader(payload)
    if fields is None:
        return {**result, 'reasons': ['manifest-unparsed']}
    return {**result, 'status': 'declared', 'declarations': fields, 'reasons': []}


def capture_contexts(root, projects, rules, language, strategy, manifest_name,
                     manifest_reader, profile_reader):
    """Capture contexts for frozen active rules and compatible discovered manifests."""
    active = {(rule.get('modId'), rule.get('id'), rule.get('modFingerprint'))
              for rule in rules.get('projectRules', [])
              if rule.get('language') == language and rule.get('runtimeAnalysis') == strategy}
    if not active:
        return {}
    identity = context_identity(language, strategy)
    results = {}
    truncated = False
    for project in projects:
        owner = (project.get('modId'), project.get('ruleId'), project.get('modFingerprint'))
        file = project.get('manifest')
        if owner not in active or not _safe_captured_path(file):
            continue
        if PurePosixPath(file).name != manifest_name:
            continue
        if len(results) >= MAX_PROJECTS:
            truncated = True
            break
        results[project['id']] = _capture_manifest(root, project, manifest_reader, identity)
    profile = profile_reader(root)
    if not results and not profile:
        return {}
    captured = {'projects': results, 'sourceProfile': {**identity, **profile} if profile else None}
    if truncated:
        captured['truncated'] = True
    return captured


def match_role(path, areas):
    """Select the first matching area prefix with component-boundary matching."""
    for prefix, area_id, label in areas:
        if PurePosixPath(prefix) in path.parents:
            return prefix, area_id, label
    return None


def node_facts(node, captures, language, strategy, area_reader, package_extensions):
    """Project saved provenance onto one file without consulting the working tree."""
    if node.get('kind') == 'external':
        return None
    file = node.get('file') or node.get('source_file')
    if not _safe_captured_path(file) or '\x00' in file:
        return None
    path = PurePosixPath(file)
    facts = context_identity(language, strategy)
    if path.suffix.lower() in package_extensions:
        projects = captures.get('projects') or {}
        project = projects.get(node.get('codeProjectId'))
        if project is None:
            build_id = (node.get('codeProjectFacts') or {}).get('buildProjectId')
            project = projects.get(build_id)
        if project is not None:
            facts['project'] = project
    profile = captures.get('sourceProfile')
    area = area_reader(path) if profile else None
    if area is not None:
        prefix, area_id, label = area
        facts['sourceProfile'] = {
            **profile,
            'area': {'id': area_id, 'label': label, 'pathPrefix': prefix,
                     'file': file, 'evidence': 'snapshot-file-path'},
        }
    return facts if 'project' in facts or 'sourceProfile' in facts else None
