"""Принадлежность узлов подпроектам по сохранённым путям манифестов."""

from collections import Counter, defaultdict
import hashlib
import json
from pathlib import PurePosixPath
import re


UNASSIGNED_PROJECT = "__unassigned__"
_DOTNET_SUFFIXES = {".csproj", ".fsproj", ".vbproj"}
_PACKAGE_MANIFESTS = {"package.json", "pyproject.toml", "Cargo.toml"}
_SOURCE_LANGUAGES = {
    '.erl': 'erlang', '.hrl': 'erlang', '.lua': 'lua', '.tf': 'hcl', '.hcl': 'hcl',
    '.py': 'python', '.js': 'javascript', '.jsx': 'javascript',
    '.mjs': 'javascript', '.cjs': 'javascript', '.ts': 'typescript', '.tsx': 'typescript',
    '.html': 'html', '.htm': 'html', '.cs': 'csharp', '.fs': 'fsharp', '.vb': 'vb',
    '.java': 'java', '.go': 'go', '.cpp': 'cpp', '.cc': 'cpp', '.cxx': 'cpp',
    '.hpp': 'cpp', '.kt': 'kotlin', '.php': 'php', '.rs': 'rust', '.swift': 'swift',
}
_LANGUAGE_MANIFESTS = {
    'python': frozenset({'pyproject.toml'}),
    'javascript': frozenset({'package.json'}),
    'typescript': frozenset({'package.json'}),
}
_NONCODE_KINDS = frozenset({'analysis-error', 'skill', 'memory'})
_MAX_VALIDATED_IDENTITIES = 32_768
_IDENTITY_FIELDS = ('kind', 'id', 'path', 'modId', 'ruleId', 'modFingerprint', 'label')
_BUILD_FIELDS = _IDENTITY_FIELDS + ('manifest', 'sourceHash')
_AREA_FIELDS = _IDENTITY_FIELDS + ('language', 'sourceRoot', 'buildManifest', 'buildProjectId')


def _source_path(node: dict) -> PurePosixPath | None:
    """Нормализует разделители пути без чтения диска; пути с выходом назад исключает."""
    filename = str(node.get("file") or node.get("source_file") or "")
    if not filename or node.get("kind") == "external":
        return None
    path = PurePosixPath(filename.replace("\\", "/"))
    if ".." in path.parts or str(path) == ".":
        return None
    return path


def _is_manifest(path: PurePosixPath) -> bool:
    """Распознаёт поддержанные файлы проектов, уже представленные в графе."""
    return path.suffix.lower() in _DOTNET_SUFFIXES or path.name in _PACKAGE_MANIFESTS


def _descriptor(manifest: PurePosixPath) -> dict:
    """Создаёт стабильный идентификатор и подпись проекта по пути манифеста."""
    digest = hashlib.sha256(str(manifest).encode("utf-8")).hexdigest()[:16]
    label = manifest.stem
    if manifest.name in _PACKAGE_MANIFESTS:
        label = manifest.parent.name or "Корневой проект"
    return {
        "id": "project-" + digest,
        "label": label,
        "path": str(manifest.parent),
        "manifest": str(manifest),
        "nodeCount": 0,
    }


def _captured_project(node: dict, path: PurePosixPath | None, validated: set | None = None) -> dict | None:
    """Return a fresh descriptor for node at path, or None for invalid or unrelated evidence.

    validated holds successful checks for this assignment only. Never reuse a
    descriptor: additional provenance, including conflicts, belongs to this row.
    """
    facts = node.get('codeProjectFacts')
    if path is None or not isinstance(facts, dict):
        return None
    if facts.get('discoveryVersion') != 'project-discovery-v1' or facts.get('sourceKind') != 'snapshot-captured-source':
        return None
    if facts.get('kind') not in ('build-project', 'logical-area'):
        return None
    if not _valid_project_scope(facts, path, validated):
        return None
    result = facts.copy()
    result.pop('buildProject', None)
    result['nodeCount'] = 0
    return result


def _valid_project_scope(facts: dict, path: PurePosixPath, validated: set | None) -> bool:
    """Check facts against path, optionally retaining successful immutable inputs in validated.

    The key covers every field read here and by _valid_captured_identity.
    Only plain strings and absent optional fields are safe to compare and hash.
    A nested buildProject is checked independently against the same file.
    """
    key = None
    if validated is not None and type(facts) is dict:
        fields = _BUILD_FIELDS if facts['kind'] == 'build-project' else _AREA_FIELDS
        values = tuple(map(facts.get, fields))
        for value in values:
            if value is not None and type(value) is not str:
                break
        else:
            key = (path, values)
            if key in validated:
                return True
    identifier, directory = facts.get('id'), facts.get('path')
    if not isinstance(identifier, str) or not re.fullmatch(r'(?:project|logical)-[a-f0-9]{16}', identifier):
        return False
    if not isinstance(directory, str) or len(directory) > 2000:
        return False
    scope = PurePosixPath(directory)
    if not _safe_captured_path(directory, allow_root=True) or scope not in path.parents:
        return False
    if not _valid_captured_identity(facts, scope):
        return False
    if key is not None and len(validated) < _MAX_VALIDATED_IDENTITIES:
        validated.add(key)
    return True


def _safe_captured_path(value, *, allow_root=False) -> bool:
    """Validate normalized snapshot-relative evidence without resolving or reading its path."""
    if not isinstance(value, str) or not value or len(value) > 2000 or '\\' in value or ':' in value:
        return False
    path = PurePosixPath(value)
    if path.is_absolute() or '..' in path.parts or str(path) != value:
        return False
    return allow_root or value != '.'


def _valid_captured_identity(facts: dict, scope: PurePosixPath) -> bool:
    """Require fingerprints, relative evidence and IDs derived from their declared build/folder."""
    for key in ('modId', 'ruleId'):
        if not isinstance(facts.get(key), str) or not re.fullmatch(r'[a-z][a-z0-9-]{0,47}', facts[key]):
            return False
    if not isinstance(facts.get('modFingerprint'), str) or not re.fullmatch(r'[a-f0-9]{64}', facts['modFingerprint']):
        return False
    if not isinstance(facts.get('label'), str) or not 1 <= len(facts['label']) <= 300:
        return False
    if facts['kind'] == 'build-project':
        manifest = facts.get('manifest')
        if not _safe_captured_path(manifest) or PurePosixPath(manifest).parent != scope:
            return False
        if not isinstance(facts.get('sourceHash'), str) or not re.fullmatch(r'[a-f0-9]{64}', facts['sourceHash']):
            return False
        expected = 'project-' + hashlib.sha256(manifest.encode()).hexdigest()[:16]
        return facts['id'] == expected
    language = facts.get('language')
    if not isinstance(language, str) or not re.fullmatch(r'[a-z][a-z0-9-]{0,31}', language):
        return False
    source_root = facts.get('sourceRoot')
    if not _safe_captured_path(source_root, allow_root=True):
        return False
    if PurePosixPath(source_root) not in (scope, *scope.parents):
        return False
    expected = 'logical-' + hashlib.sha256(f'{language}:{scope}'.encode()).hexdigest()[:16]
    if facts['id'] != expected:
        return False
    manifest = facts.get('buildManifest')
    if manifest is not None:
        if not _safe_captured_path(manifest):
            return False
        if PurePosixPath(manifest).parent not in (scope, *scope.parents):
            return False
        expected_build = 'project-' + hashlib.sha256(manifest.encode()).hexdigest()[:16]
        if facts.get('buildProjectId') != expected_build:
            return False
    elif facts.get('buildProjectId') is not None:
        return False
    return True


def _nearest_saved_project(path, by_manifest: dict, by_directory: dict) -> str:
    """Return one saved owner or unassigned; nearest conflicting markers stop the ancestor search."""
    if path is None:
        return UNASSIGNED_PROJECT
    direct = by_manifest.get(str(path))
    if direct:
        return direct
    for parent in path.parents:
        candidates = by_directory.get(str(parent), [])
        if candidates:
            return candidates[0] if len(candidates) == 1 else UNASSIGNED_PROJECT
    return UNASSIGNED_PROJECT


def _file_language(node: dict, path: PurePosixPath | None) -> str | None:
    """Use a safe source suffix, rejecting explicit member-language disagreements."""
    return _member_language(node, _source_language(path))


def _source_language(path: PurePosixPath | None) -> str | None:
    """Return the language of a safe snapshot path, independent of member metadata."""
    if path is None or not _safe_captured_path(str(path)):
        return None
    return _SOURCE_LANGUAGES.get(path.suffix.lower())


def _member_language(node: dict, language: str | None) -> str | None:
    """Return the file language only for a compatible code node."""
    if language is None or node.get('kind') in _NONCODE_KINDS:
        return None
    member = node.get('memberFacts')
    explicit = member.get('language') if isinstance(member, dict) else None
    if explicit is not None and explicit != language:
        return None
    return language


def _file_scope_consensus(prepared: list, captured_by_node: dict, validated: set) -> tuple[dict, set]:
    """Index complete, equal captured descriptors for exact files; conflicts never vote.

    This is request-local navigation evidence. It does not activate providers,
    copy SDK facts to new nodes, read source files, or infer ownership from links.
    """
    consensus, blocked = {}, set()
    for node, path, source_language in prepared:
        language = _member_language(node, source_language)
        if language is None:
            continue
        key = (path, language)
        facts = node.get('codeProjectFacts')
        if facts is None:
            continue
        project_id = captured_by_node.get(node.get('id'))
        languages = facts.get('languages') if isinstance(facts, dict) else None
        compatible = (isinstance(facts, dict) and
                      (facts.get('language') == language or
                       (facts.get('language') is None and isinstance(languages, list)
                        and language in languages)))
        if project_id is None or not compatible:
            blocked.add(key)
            continue
        if facts.get('buildManifest') is not None:
            build = facts.get('buildProject')
            parent = _captured_project({'codeProjectFacts': build}, path, validated)
            if parent is None or parent['id'] != facts.get('buildProjectId'):
                blocked.add(key)
                continue
        previous = consensus.get(key)
        if previous is not None and previous['facts'] != facts:
            blocked.add(key)
        else:
            consensus[key] = {'projectId': project_id, 'facts': facts}
    return consensus, blocked


def _compatible_manifest_owner(path: PurePosixPath, language: str, by_directory: dict,
                               saved_manifests: set, conflicting_projects: set,
                               boundary_validity: dict) -> tuple[str, str | None]:
    """Choose one compatible saved build marker at the nearest known boundary.

    Folder scopes can stop ancestor traversal but cannot become build markers.
    The result is a navigation hypothesis from saved paths, not SDK evidence.
    """
    accepted = _LANGUAGE_MANIFESTS[language]
    for parent in path.parents:
        candidates = by_directory.get(str(parent), [])
        if not candidates:
            continue
        directory = str(parent)
        if directory not in boundary_validity:
            boundary_validity[directory] = _boundary_allows_refinement(candidates, saved_manifests, directory)
        if not boundary_validity[directory]:
            return UNASSIGNED_PROJECT, None
        selected = None
        for project in candidates:
            manifest = project.get('manifest')
            if manifest in saved_manifests and PurePosixPath(manifest).name in accepted:
                if selected is not None:
                    return UNASSIGNED_PROJECT, None
                selected = project
        if selected is None:
            return UNASSIGNED_PROJECT, None
        if selected['id'] in conflicting_projects:
            return UNASSIGNED_PROJECT, None
        return selected['id'], selected['manifest']
    return UNASSIGNED_PROJECT, None


def _validated_boundary(evidence, directory: str, saved_manifests: set) -> bool:
    """Require a complete, self-consistent bounded proof for the explicit provider conflict."""
    keys = {'version', 'directory', 'complete', 'truncated', 'claims', 'manifests', 'fingerprint'}
    if not isinstance(evidence, dict) or set(evidence) != keys:
        return False
    if (evidence['version'] != 'saved-build-boundary-v1' or evidence['directory'] != directory
            or evidence['complete'] is not True or evidence['truncated'] is not False):
        return False
    claims, markers = evidence['claims'], evidence['manifests']
    if not isinstance(claims, list) or not 2 <= len(claims) <= 64:
        return False
    if not isinstance(markers, list) or not 1 <= len(markers) <= 64:
        return False
    by_manifest, providers = {}, defaultdict(set)
    for marker in markers:
        if not isinstance(marker, dict) or set(marker) != {'path', 'sourceHash'}:
            return False
        path, digest = marker['path'], marker['sourceHash']
        if (not _safe_captured_path(path) or str(PurePosixPath(path).parent) != directory
                or not isinstance(digest, str) or re.fullmatch(r'[a-f0-9]{64}', digest) is None
                or path in by_manifest):
            return False
        by_manifest[path] = digest
    claim_paths = set()
    for claim in claims:
        if not isinstance(claim, dict) or set(claim) != {'manifest', 'sourceHash', 'modId', 'ruleId', 'modFingerprint', 'languages'}:
            return False
        manifest = claim['manifest']
        if not isinstance(manifest, str) or manifest not in by_manifest or claim['sourceHash'] != by_manifest[manifest]:
            return False
        for key in ('modId', 'ruleId'):
            if not isinstance(claim[key], str) or re.fullmatch(r'[a-z][a-z0-9-]{0,47}', claim[key]) is None:
                return False
        if not isinstance(claim['modFingerprint'], str) or re.fullmatch(r'[a-f0-9]{64}', claim['modFingerprint']) is None:
            return False
        languages = claim['languages']
        if (not isinstance(languages, list) or not 1 <= len(languages) <= 11
                or any(not isinstance(value, str) or re.fullmatch(r'[a-z][a-z0-9-]{0,31}', value) is None for value in languages)):
            return False
        providers[manifest].add((claim['modId'], claim['ruleId'], claim['modFingerprint']))
        claim_paths.add(manifest)
    expected_paths = {path for path in saved_manifests if str(PurePosixPath(path).parent) == directory} | claim_paths
    if set(by_manifest) != expected_paths or not any(len(values) > 1 for values in providers.values()):
        return False
    payload = {key: value for key, value in evidence.items() if key != 'fingerprint'}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return evidence['fingerprint'] == digest


def _boundary_allows_refinement(candidates: list, saved_manifests: set, directory: str) -> bool:
    """Opaque ambiguity blocks navigation; complete proof can refine paths without resolving SDK ownership."""
    agreed = None
    for project in candidates:
        status = project.get('boundaryStatus')
        if status is None:
            continue
        evidence = project.get('boundaryEvidence')
        if status != 'ambiguous-build-providers' or not _validated_boundary(evidence, directory, saved_manifests):
            return False
        if agreed is not None and agreed != evidence:
            return False
        matches = [claim for claim in evidence['claims'] if
                   all(project.get(key) == claim[key] for key in ('modId', 'ruleId', 'modFingerprint'))
                   and project.get('language') in claim['languages']]
        if not matches:
            return False
        agreed = evidence
    return True


def assign_code_projects(nodes: list[dict]) -> list[dict]:
    """Добавляет codeProjectId к переданным копиям узлов и возвращает каталог проектов.

    Источником служат захваченные codeProjectFacts или манифесты сохранённого
    графа; файловая система не читается. Выбирается ближайший каталог
    манифеста, а не совпадение подстроки. Если в одном каталоге несколько
    манифестов, принадлежность остальных файлов неоднозначна: они остаются
    нераспределёнными. Сам манифест принадлежит соответствующему проекту.
    Поздние объявления переиспользуют согласованное свидетельство того же
    файла и языка. Только Python/JS/TS имеют узкий совместимый fallback по
    сохранённым манифестам; его основание навигации хранится отдельно от SDK facts.
    """
    manifests = set()
    path_cache = {}
    prepared = []
    for node in nodes:
        filename = str(node.get("file") or node.get("source_file") or "")
        key = (filename, node.get("kind") == "external")
        if key not in path_cache:
            path = _source_path(node)
            path_cache[key] = (path, _source_language(path))
            if path is not None and _is_manifest(path):
                manifests.add(path)
        path, language = path_cache[key]
        prepared.append((node, path, language))
    del path_cache
    projects = [_descriptor(path) for path in sorted(manifests, key=str)]
    captured = {}
    captured_by_node = {}
    conflicting_projects = set()
    validated = set()
    for node, path, _ in prepared:
        project = _captured_project(node, path, validated)
        if project is None:
            continue
        if project['id'] in captured and captured[project['id']] != project:
            conflicting_projects.add(project['id'])
        captured[project['id']] = project
        captured_by_node[node['id']] = project['id']
        build = (node.get('codeProjectFacts') or {}).get('buildProject')
        if isinstance(build, dict):
            build_node = {'codeProjectFacts': build}
            parent = _captured_project(build_node, path, validated)
            if parent and parent['kind'] == 'build-project':
                if parent['id'] in captured and captured[parent['id']] != parent:
                    conflicting_projects.add(parent['id'])
                captured[parent['id']] = parent
    file_scopes, blocked_files = _file_scope_consensus(prepared, captured_by_node, validated)
    del validated
    existing = {project['id']: project for project in projects}
    existing.update(captured)
    projects = sorted(existing.values(), key=lambda value: value['id'])
    by_manifest = {project["manifest"]: project["id"] for project in projects if project.get('manifest')}
    by_directory = defaultdict(list)
    descriptors_by_directory = defaultdict(list)
    boundary_fingerprints = {}
    for project in projects:
        by_directory[project["path"]].append(project["id"])
        descriptors_by_directory[project['path']].append(project)
        evidence = project.get('boundaryEvidence')
        if project.get('boundaryStatus') == 'ambiguous-build-providers' and isinstance(evidence, dict):
            boundary_fingerprints[project['path']] = evidence.get('fingerprint')
    counts = Counter()
    owner_by_path = {}
    compatible_by_file = {}
    boundary_validity = {}
    saved_manifests = {str(value) for value in manifests}
    for node, path, source_language in prepared:
        node.pop('codeProjectAssignment', None)
        if path not in owner_by_path:
            owner_by_path[path] = _nearest_saved_project(path, by_manifest, by_directory)
        project_id = captured_by_node.get(node.get('id'))
        language = _member_language(node, source_language)
        key = (path, language)
        member_facts = node.get('memberFacts')
        explicit_language = member_facts.get('language') if isinstance(member_facts, dict) else None
        language_conflict = (source_language is not None and explicit_language is not None and language is None)
        if project_id is None and node.get('kind') in _NONCODE_KINDS:
            project_id = UNASSIGNED_PROJECT
            node['codeProjectAssignment'] = {'basis': 'noncode-node', 'confidence': 'unknown',
                'file': str(path) if path is not None else '', 'projectId': project_id}
        elif project_id is None and (key in blocked_files or language_conflict):
            project_id = UNASSIGNED_PROJECT
            node['codeProjectAssignment'] = {'basis': 'conflicting-file-captured-scope',
                'confidence': 'unknown', 'file': str(path), 'language': language,
                'projectId': project_id}
        elif project_id is None and key in file_scopes:
            project_id = file_scopes[key]['projectId']
            node['codeProjectAssignment'] = {'basis': 'same-file-captured-consensus',
                'confidence': 'captured-file-membership', 'file': str(path), 'language': language,
                'projectId': project_id}
        elif project_id is None and language in _LANGUAGE_MANIFESTS:
            if key not in compatible_by_file:
                compatible_by_file[key] = _compatible_manifest_owner(
                    path, language, descriptors_by_directory, saved_manifests, conflicting_projects, boundary_validity)
            project_id, manifest = compatible_by_file[key]
            node['codeProjectAssignment'] = {
                'basis': 'saved-manifest-language-compatibility' if manifest else 'no-compatible-saved-manifest',
                'confidence': 'path-heuristic' if manifest else 'unknown',
                'file': str(path), 'language': language, 'projectId': project_id}
            if manifest:
                node['codeProjectAssignment']['manifest'] = manifest
                boundary = str(PurePosixPath(manifest).parent)
                if boundary in boundary_fingerprints:
                    node['codeProjectAssignment']['boundaryRefinement'] = {
                        'basis': 'typed-physical-manifest-only', 'providerAmbiguityResolved': False,
                        'evidenceFingerprint': boundary_fingerprints[boundary]}
        elif project_id is None:
            project_id = owner_by_path[path]
        node["codeProjectId"] = project_id
        counts[project_id] += 1
    for project in projects:
        project["nodeCount"] = counts[project["id"]]
    projects.append({
        "id": UNASSIGNED_PROJECT,
        "label": "Вне подпроектов",
        "path": "",
        "nodeCount": counts[UNASSIGNED_PROJECT],
    })
    return projects
