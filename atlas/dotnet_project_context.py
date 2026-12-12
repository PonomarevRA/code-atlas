"""Capture literal dotnet project context without evaluating MSBuild."""
from hashlib import sha256
from pathlib import Path, PurePosixPath
import posixpath
import re
from xml.etree import ElementTree

from .source_viewer import SourceError, _read_regular_file

STRATEGY = 'project-context-di-v1'
MAX_FILES = 512
MAX_FILE_BYTES = 64 * 1024
MAX_PROJECTS = 256
_PROPERTIES = {'TargetFramework', 'TargetFrameworks', 'LangVersion', 'DefineConstants',
               'ImplicitUsings', 'Nullable'}
_LITERAL = re.compile(r'[A-Za-z0-9._; +\-]{1,256}')


def enabled_rules(rules):
    """Select the strategy through the active manifest and its frozen fingerprint."""
    return {(rule['modId'], rule['id']) for rule in rules.get('projectRules', [])
            if rule.get('dotnetAnalysis') == STRATEGY}


def _reference(project, value):
    """Normalize a literal local ProjectReference inside the snapshot root."""
    if not value or len(value) > 400:
        return None
    if any(char in value for char in '$@%*?[]:;'):
        return None
    path = PurePosixPath(value.replace('\\', '/'))
    if path.is_absolute():
        return None
    candidate = PurePosixPath(posixpath.normpath(str(project.parent / path)))
    if '..' in candidate.parts or candidate.suffix.lower() not in {'.csproj', '.fsproj', '.vbproj'}:
        return None
    return candidate.as_posix()


class ProjectContexts:
    """Share a bounded set of read-only XML captures across a single graph build."""

    def __init__(self, root):
        """Keep per-build content identities and safe parse results only."""
        self.root = root
        self.files = {}

    def _read(self, path):
        """Hash a bounded regular XML file and reject DTDs or unsupported root shapes."""
        if path in self.files:
            return self.files[path]
        if len(self.files) >= MAX_FILES:
            return None
        self.files[path] = None
        try:
            content = _read_regular_file(self.root, Path(path), MAX_FILE_BYTES)
            xml = content.decode('utf-8-sig')
            if re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b', xml, re.IGNORECASE):
                return None
            root = ElementTree.fromstring(xml)
            if root.tag != 'Project':
                return None
        except (OSError, SourceError, UnicodeError, ElementTree.ParseError):
            return None
        self.files[path] = (root, sha256(content).hexdigest())
        return self.files[path]

    def _nearest(self, project, name):
        """Find the nearest declaration file without descending into unrelated directories."""
        for parent in project.parents:
            candidate = parent / name
            try:
                (self.root / candidate).lstat()
            except FileNotFoundError:
                continue
            except OSError:
                return candidate
            return candidate
        return None

    def capture(self, descriptor):
        """Read the nearest props and csproj in order and expose unresolved evaluation."""
        project = PurePosixPath(descriptor['manifest'])
        reasons, sources, properties, refs = set(), [], {}, []
        props = self._nearest(project, 'Directory.Build.props')
        if self._nearest(project, 'Directory.Build.targets'):
            reasons.add('directory-build-targets-not-evaluated')
        for path in (props, project):
            if path is None:
                continue
            parsed = self._read(path)
            if not parsed:
                reasons.add('build-file-unavailable')
                continue
            root, digest = parsed
            if path == project and digest != descriptor['sourceHash']:
                reasons.add('project-manifest-changed')
                continue
            sources.append({'file': path.as_posix(), 'sourceHash': digest})
            self._capture_file(root, path, digest, project, properties, refs, reasons)
        framework = properties.get('TargetFramework') or properties.get('TargetFrameworks') or {}
        if not framework:
            reasons.add('target-framework-unknown')
        return {'strategy': STRATEGY, 'manifest': project.as_posix(), 'status': 'partial' if reasons else 'declared',
                'evaluated': False, 'sources': sources, 'properties': properties,
                'targetFrameworks': [part.strip() for part in framework['value'].split(';') if part.strip()] if framework else [],
                'projectReferences': refs, 'reasons': sorted(reasons)}

    def _capture_file(self, root, path, digest, project, properties, refs, reasons):
        """Track literal declarations and invalidate fields with unresolved overrides."""
        if root.get('Sdk', 'Microsoft.NET.Sdk') not in {'Microsoft.NET.Sdk', 'Microsoft.NET.Sdk.Web'}:
            reasons.add('project-sdk-not-modeled')
        for group in root:
            if group.tag in {'Import', 'ImportGroup', 'Choose', 'Target', 'Sdk'}:
                reasons.add('msbuild-evaluation-required')
                # A nonliteral imports/condition tree may override any captured property.
                properties.clear()
            for item in group:
                conditional = any('Condition' in element.attrib for element in (root, group, item))
                if group.tag == 'PropertyGroup':
                    self._capture_property(item, conditional, path, digest, properties, reasons)
                if group.tag == 'ItemGroup' and item.tag == 'ProjectReference':
                    include = item.get('Include', '')
                    target = _reference(project, include)
                    if conditional or target is None:
                        reasons.add('project-reference-not-evaluated')
                    elif len(refs) >= 64:
                        reasons.add('project-reference-budget')
                    else:
                        refs.append({'manifest': target, 'file': path.as_posix(), 'sourceHash': digest})

    @staticmethod
    def _capture_property(item, conditional, path, digest, properties, reasons):
        """Retain the origin of a supported literal and mark unknown overrides."""
        if item.tag not in _PROPERTIES:
            return
        value = (item.text or '').strip()
        if conditional or len(item) or not _LITERAL.fullmatch(value):
            properties.pop(item.tag, None)
            reasons.add('property-not-evaluated:' + item.tag)
        else:
            properties[item.tag] = {'value': value, 'file': path.as_posix(), 'sourceHash': digest}


def capture_contexts(root, projects, rules):
    """Publish bounded contexts for C# project descriptors owned by the active rule."""
    active = enabled_rules(rules)
    if not active:
        return {}
    reader = ProjectContexts(root)
    result = {}
    for project in projects:
        if ((project.get('modId'), project.get('ruleId')) not in active
                or not project.get('manifest', '').lower().endswith('.csproj')):
            continue
        if len(result) >= MAX_PROJECTS:
            break
        result[project['id']] = reader.capture(project)
    return result
