"""Plan bounded per-target C# syntax cohorts from declarations, without running MSBuild."""
from collections import defaultdict
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
from xml.etree import ElementTree

from .project_discovery_io import discovery_directory
from .source_viewer import SourceError, _read_regular_file

_MAX_CONFIGS = 8192
_MAX_DIRECTORIES = 20_000
_MAX_ENTRIES = 250_000
_MAX_TOTAL_BYTES = 64 * 1024 * 1024
_MAX_FRAMEWORKS = 16
_MAX_REFERENCES = 512
_SKIP = {'.git', '.venv', 'node_modules', 'bin', 'obj', 'vendor', '.atlas', '__pycache__'}
_BUILD_FILES = ('Directory.Build.props', 'Directory.Build.targets')
_TFM = re.compile(r'[A-Za-z0-9][A-Za-z0-9.+_-]{0,80}')
_CONDITION = re.compile(r"""['"]?\$\(TargetFramework\)['"]?\s*(==|!=)\s*['"]?([\w.+-]+)['"]?""", re.I)
_PROPERTIES = {'TargetFramework', 'TargetFrameworks', 'LangVersion', 'DefineConstants',
               'EnableDefaultCompileItems', 'EnableDefaultItems', 'DisableImplicitFrameworkDefines'}


def _discover(root, issues):
    """Enumerate local project and inherited build files once, without following links."""
    found = set()
    pending = [Path()]
    directories = entries = 0
    while pending:
        parent = pending.pop()
        directories += 1
        if directories > _MAX_DIRECTORIES:
            issues.add('project-discovery-budget')
            break
        try:
            with discovery_directory(root, parent) as directory, os.scandir(directory) as children:
                for entry in children:
                    entries += 1
                    if entries > _MAX_ENTRIES or len(found) >= _MAX_CONFIGS:
                        issues.add('project-discovery-budget')
                        return found
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name not in _SKIP:
                            pending.append(parent / entry.name)
                    elif entry.name.endswith('.csproj') or entry.name in _BUILD_FILES:
                        if entry.is_file(follow_symlinks=False):
                            found.add((parent / entry.name).as_posix())
                        else:
                            issues.add('build-file-unavailable')
        except OSError:
            issues.add('project-discovery-incomplete')
    return found


def _read_build_file(root, name, budget):
    """Hash original configuration bytes and parse safe XML under the shared input budget."""
    try:
        data = _read_regular_file(root, Path(name), min(256 * 1024, budget))
    except (OSError, SourceError):
        return None, 'unavailable', 0
    digest = sha256(data).hexdigest()
    document = None
    try:
        xml = data.decode('utf-8-sig')
        if not re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b', xml, re.I):
            candidate = ElementTree.fromstring(xml)
            namespace = '{http://schemas.microsoft.com/developer/msbuild/2003}'
            if candidate.tag == namespace + 'Project':
                for element in candidate.iter():
                    element.tag = element.tag.removeprefix(namespace)
            if candidate.tag == 'Project':
                document = candidate
    except (UnicodeError, ElementTree.ParseError):
        pass
    return document, digest, len(data)


def _inputs(project, configs):
    """Select nearest props, project and nearest targets in their declaration order."""
    props, targets = _BUILD_FILES
    inherited = {}
    for parent in PurePosixPath(project).parents:
        for name in (props, targets):
            candidate = (parent / name).as_posix()
            if name not in inherited and candidate in configs:
                inherited[name] = candidate
    return [p for p in (inherited.get(props), project, inherited.get(targets)) if p]


def _active(element, framework, issues):
    """Evaluate only simple target comparisons. Skip unsupported branches explicitly."""
    expression = element.get('Condition')
    if not expression:
        return True
    match = _CONDITION.fullmatch(expression.strip())
    if not match or not framework:
        issues.add('condition-not-evaluated')
        return False
    equal = framework.casefold() == match[2].casefold()
    return equal if match[1] == '==' else not equal


def _frameworks(documents, issues):
    """Read unconditional target lists, preserving an unknown cohort for unresolved entries."""
    properties = {}
    for document in documents:
        for group in document.findall('PropertyGroup'):
            for item in group:
                if item.tag not in ('TargetFramework', 'TargetFrameworks'):
                    continue
                if group.get('Condition') or item.get('Condition'):
                    issues.add('conditional-target-framework')
                    continue
                properties[item.tag] = (item.text or '').strip()
    values = properties.get('TargetFrameworks') or properties.get('TargetFramework', '')
    targets = {}
    for token in values.split(';'):
        value = token.strip()
        if not _TFM.fullmatch(value):
            issues.add('target-framework-unknown')
            value = ''
        targets[value] = None
        if len(targets) > _MAX_FRAMEWORKS:
            issues.add('target-framework-budget')
            return list(targets)[:_MAX_FRAMEWORKS]
    return list(targets)


def _literal_path(project, raw, issues):
    """Resolve literal include/remove paths relative to their owning project inside root."""
    raw = raw.strip().replace('\\', '/')
    if not raw or len(raw) > 1024 or any(c in raw for c in '$@%*?[]:') or raw.startswith('/'):
        issues.add('nonliteral-item')
        return None
    path = posixpath.normpath(posixpath.join(posixpath.dirname(project), raw))
    if path == '..' or path.startswith('../'):
        issues.add('item-outside-root')
        return None
    return path


def _paths(project, value, issues):
    """Accept semicolon-separated literal item paths."""
    paths = set()
    for part in value.split(';'):
        if part.strip():
            path = _literal_path(project, part, issues)
            if path:
                paths.add(path)
    return paths


def _property(item, props, issues):
    """Apply literal properties in order, allowing DefineConstants to extend its earlier value."""
    value = (item.text or '').strip()
    if item.tag == 'DefineConstants' and value.count('$(DefineConstants)') == 1:
        value = value.replace('$(DefineConstants)', props.get(item.tag, ''))
    if len(value) > 4096 or '$(' in value or '@(' in value or '%(' in value:
        issues.add('nonliteral-property:' + item.tag)
        props.pop(item.tag, None)
    else:
        props[item.tag] = value


def _compilation(project, framework, documents, inherited):
    """Evaluate the supported project subset independently for one target framework."""
    issues = set(inherited)
    props, includes, removed, references = {}, set(), set(), set()
    for document in documents:
        for group in document:
            if group.tag in ('Choose', 'Import', 'ImportGroup', 'Target', 'UsingTask'):
                issues.add('msbuild-evaluation-required')
            if group.tag not in ('PropertyGroup', 'ItemGroup') or not _active(group, framework, issues):
                continue
            for item in group:
                if item.tag not in _PROPERTIES and item.tag not in ('Compile', 'ProjectReference'):
                    continue
                if not _active(item, framework, issues):
                    continue
                if group.tag == 'PropertyGroup':
                    _property(item, props, issues)
                    continue
                if item.tag not in ('Compile', 'ProjectReference'):
                    continue
                add = _paths(project, item.get('Include', ''), issues)
                add -= _paths(project, item.get('Exclude', ''), issues)
                remove = _paths(project, item.get('Remove', ''), issues)
                if item.tag == 'Compile':
                    includes.update(add)
                    removed.difference_update(add)
                    removed.update(remove)
                    includes.difference_update(remove)
                else:
                    references.update(add)
                    references.difference_update(remove)
    defines = _symbols(props, framework, issues)
    context = {'project': project, 'framework': framework, 'languageVersion': props.get('LangVersion', ''),
               'defines': defines, 'references': sorted(references), 'limitations': sorted(issues)}
    defaults = all(props.get(name, 'true').lower() != 'false'
                   for name in ('EnableDefaultCompileItems', 'EnableDefaultItems'))
    return context, defaults, includes, removed


def _symbols(props, framework, issues):
    """Keep literal constants and modern SDK framework symbols with known version bounds."""
    result = set()
    for token in re.split(r'[;,\s]+', props.get('DefineConstants', '')):
        if token.isidentifier():
            result.add(token)
        elif token:
            issues.add('define-not-evaluated')
    target = framework.lower().split('-')[0]
    if props.get('DisableImplicitFrameworkDefines', '').lower() != 'true' and target:
        match = re.fullmatch(r'net([5-9]|[1-9][0-9])\.0', target)
        if match:
            result.update(('NET', 'NETCOREAPP', 'NET' + match[1] + '_0'))
            for major in range(5, int(match[1]) + 1):
                result.add(f'NET{major}_0_OR_GREATER')
        elif re.fullmatch(r'netstandard\d\.\d', target):
            result.update(('NETSTANDARD', target.upper().replace('.', '_')))
        else:
            issues.add('implicit-defines-incomplete')
    return sorted(result)


def _dependency_key(context, graph, hashes):
    """Capture transitive configuration changes and cycles without recursive traversal."""
    todo = list(context['references'])
    dependencies = set()
    queued = set(todo)
    issues = set(context['limitations'])
    while todo:
        current = todo.pop()
        if current == context['project']:
            issues.add('project-reference-cycle')
            continue
        if current in dependencies:
            continue
        if len(dependencies) >= _MAX_REFERENCES:
            issues.add('project-reference-budget')
            break
        dependencies.add(current)
        if current not in graph:
            issues.add('project-reference-unavailable')
            continue
        unseen = sorted(graph[current] - queued)
        todo.extend(unseen)
        queued.update(unseen)
    context['transitiveReferences'] = sorted(dependencies)
    context['limitations'] = sorted(issues)
    revisions = [(name, hashes.get(name)) for name in [context['project'], *context['transitiveReferences']]]
    context['fingerprint'] = sha256(json.dumps([context, revisions], sort_keys=True).encode()).hexdigest()


def _source_owners(files, projects):
    """Index unambiguous default owners in one pass over source ancestors."""
    by_directory = defaultdict(list)
    for project in projects:
        by_directory[posixpath.dirname(project)].append(project)
    candidates = defaultdict(set)
    ambiguous = set()
    for path in files:
        source = PurePosixPath(path)
        if source.is_absolute() or '..' in source.parts or '\\' in path or ':' in path:
            raise ValueError('Expected a relative POSIX C# file path')
        directory = posixpath.dirname(path)
        while directory and directory not in by_directory:
            directory = posixpath.dirname(directory)
        owners = by_directory.get(directory, ())
        if len(owners) == 1:
            candidates[owners[0]].add(path)
        elif owners:
            # Some test directories contain hundreds of adjacent project files.
            # Only explicit includes disambiguate their source membership.
            ambiguous.add(path)
    return candidates, ambiguous


def build_plan(root: Path, files: list[str]) -> dict[str, list[dict]]:
    """Map eligible relative POSIX C# paths to read-only contexts shared by project and target.

    Explicit linked sources can belong to multiple projects. Implicit ownership stops at
    the nearest manifest directory. Excluded and unowned files retain a loose syntax
    cohort. Unknown conditions, imports and budgets are visible in limitations.
    """
    if not files:
        return {}
    issues = set()
    configs = _discover(root, issues)
    projects = sorted(p for p in configs if p.endswith('.csproj'))
    candidates, ambiguous = _source_owners(files, projects)
    budget = _MAX_TOTAL_BYTES
    shared, hashes, graph = {}, {}, {}
    result = {name: [] for name in files}
    contexts = []
    uncertain = set()
    for project in projects:
        local_issues = set(issues)
        documents, hashes[project], graph[project] = [], [], set()
        for name in _inputs(project, configs):
            if name in shared:
                document, digest = shared[name]
            else:
                document, digest, size = _read_build_file(root, name, budget)
                budget -= size
                if name != project:
                    shared[name] = document, digest
            hashes[project].append((name, digest))
            if document is None:
                local_issues.add('build-file-unavailable')
            else:
                documents.append(document)
        for framework in _frameworks(documents, local_issues):
            context, defaults, linked, removed = _compilation(project, framework, documents, local_issues)
            graph[project].update(context['references'])
            if not defaults and set(context['limitations']) & {
                    'nonliteral-item', 'condition-not-evaluated', 'msbuild-evaluation-required'}:
                uncertain.update(candidates[project] - removed)
            selected = linked | candidates[project] if defaults else linked
            for name in selected - removed:
                if name in result:
                    result[name].append(context)
            contexts.append(context)
    for context in contexts:
        _dependency_key(context, graph, hashes)
    excluded = set().union(*candidates.values()) if candidates else set()
    loose = {}
    for name in files:
        if result[name]:
            continue
        reason = 'compile-excluded' if name in excluded else 'project-not-found'
        if name in ambiguous or name in uncertain:
            reason = 'project-ownership-ambiguous'
        if reason not in loose:
            context, *_ = _compilation('', '', [], issues | {reason})
            _dependency_key(context, graph, hashes)
            loose[reason] = context
        result[name].append(loose[reason])
    return result
