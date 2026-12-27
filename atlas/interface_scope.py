"""Order C# source candidates by captured project boundaries and interface facts."""

from collections import Counter, defaultdict, deque
import re
from xml.etree import ElementTree


_INDEXED_MEMBER = re.compile(rb"\]\s*\.\s*([A-Za-z_][0-9A-Za-z_]*)\s*(?:\(|<)")
_LITERAL_ASSEMBLY = re.compile(r"[A-Za-z0-9_.+\-]{1,200}")
_XML_ENTITIES = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
MAX_COHORT_FILES = 256


def _assembly_name(path, source):
    """Accept a stable literal AssemblyName or the default project stem."""
    if source is None:
        return None
    try:
        xml = source.decode("utf-8-sig")
        if _XML_ENTITIES.search(xml):
            return None
        project = ElementTree.fromstring(xml)
    except (UnicodeError, ElementTree.ParseError):
        return None
    if project.tag != "Project" or "Condition" in project.attrib:
        return None
    declarations = list(project.iter("AssemblyName"))
    if not declarations:
        stem = path.rsplit("/", 1)[-1].rpartition(".")[0]
        return stem if _LITERAL_ASSEMBLY.fullmatch(stem) else None
    values = set()
    for group in project.findall("PropertyGroup"):
        for element in group.findall("AssemblyName"):
            value = (element.text or "").strip()
            if "Condition" in group.attrib or element.attrib or len(element) or not _LITERAL_ASSEMBLY.fullmatch(value):
                return None
            values.add(value)
    if len(values) == 1 and len(declarations) == 1:
        return next(iter(values))
    return None


class CSharpSourceScope:
    """Index the snapshot's C# files without reading source contents."""

    def __init__(self, graph, read_manifest, *, include_receiver_cohorts=False):
        self.files = defaultdict(list)
        self.projects = defaultdict(set)
        self.manifests = defaultdict(set)
        interfaces, methods = {}, {}
        for file in graph.get("metadata", {}).get("sourceFileHashes") or ():
            self._add_manifest(file)
        for node in graph.get("nodes", ()):
            file = node.get("file") or node.get("source_file") or ""
            if not isinstance(file, str):
                continue
            if not file.lower().endswith(".cs"):
                self._add_manifest(file)
                continue
            self.files[file].append(node)
            project = node.get("codeProjectAssignment") or {}
            if (project.get("manifest") or "").lower().endswith(".csproj"):
                self.projects[file].add(project["manifest"])
            kind = node.get("kind")
            if kind == "interface":
                interfaces[node["id"]] = file
            elif kind == "method":
                name = str(node.get("label", "")).split("(", 1)[0].rsplit(".", 1)[-1].split("<", 1)[0]
                if name:
                    methods[node["id"]] = (file, name)
        self.project_by_file = {file: self._project(file) for file in self.files}
        self.facets = self._paired_facets(read_manifest)
        self.priorities, self.contracts = self._index_contracts(graph, interfaces, methods, include_receiver_cohorts)

    def _add_manifest(self, file):
        """Keep path and manifest name for unambiguous scope and facet grouping."""
        if file.lower().endswith(".csproj"):
            directory, _, name = file.rpartition("/")
            self.manifests[directory].add(name)

    def _paired_facets(self, read_manifest):
        """Require paired manifests that agree on a literal assembly identity."""
        facets = {}
        for path in sorted(self.manifests):
            names = self.manifests[path]
            parent, _, kind = path.rpartition("/")
            if kind != "src" or len(names) != 1:
                continue
            reference = f"{parent}/ref" if parent else "ref"
            if self.manifests.get(reference) == names:
                manifest = next(iter(names))
                source_path, reference_path = f"{path}/{manifest}", f"{reference}/{manifest}"
                source_assembly = _assembly_name(source_path, read_manifest(source_path))
                reference_assembly = _assembly_name(reference_path, read_manifest(reference_path))
                if not source_assembly or source_assembly != reference_assembly:
                    continue
                module = f"{parent}/{manifest}"
                facets[path] = module, "src"
                facets[reference] = module, "ref"
        return facets

    def _project(self, file):
        """Prefer captured assignments, otherwise use the nearest recorded manifest."""
        captured = self.projects.get(file)
        if captured and len(captured) == 1:
            return next(iter(captured)).rpartition("/")[0]
        directory = file.rpartition("/")[0]
        parent = directory
        while parent not in self.manifests and parent:
            parent = parent.rpartition("/")[0]
        return parent if parent in self.manifests else directory

    def facet(self, file):
        """Return the module and facet only for a matched source/reference project pair."""
        return self.facets.get(self.project_by_file.get(file))

    def is_reference_facade(self, file, facet):
        """Recognize the assembly-named reference surface in its reference project."""
        directory, _, manifest = facet[0].rpartition("/")
        name = manifest.rpartition(".")[0]
        return facet[1] == "ref" and file == f"{directory}/ref/{name}.cs".lstrip("/")

    def _index_contracts(self, graph, interfaces, methods, include_receiver_cohorts):
        """Rank files with interface declarations, bindings and contract member evidence."""
        implementations, interface_methods = defaultdict(set), {}
        types = {node["id"]: file for file, rows in self.files.items()
                 for node in rows if node.get("kind") in {"class", "struct", "record", "type"}}
        for edge in graph.get("edges", ()):
            src, dst = edge.get("source"), edge.get("target")
            if src in interfaces and edge.get("relation") == "method" and dst in methods:
                interface_methods[dst] = src
            if dst in interfaces and edge.get("relation") == "implements":
                file = types.get(src)
                if file:
                    implementations[dst].add(file)
        names = {methods[identifier][1] for identifier in interface_methods}
        frequency = Counter(name for _, name in methods.values() if name in names)
        matches = defaultdict(set)
        for file, name in methods.values():
            if name in frequency:
                matches[file].add(name)
        callers = defaultdict(set)
        for edge in graph.get("edges", ()):
            src, dst = edge.get("source"), edge.get("target")
            if edge.get("relation") == "calls" and dst in interface_methods and src in methods:
                callers[interface_methods[dst]].add(methods[src][0])
        implemented = {file for files in implementations.values() for file in files}
        known_callers = {file for files in callers.values() for file in files}
        contracts = {}
        if include_receiver_cohorts:
            contracts = self._receiver_contracts(interfaces, interface_methods, methods, implementations, callers)
        declared_interfaces = set(interfaces.values())
        priorities = {}
        for file in self.files:
            pair = self.facet(file)
            weights = sum(1 / frequency[name] for name in sorted(matches.get(file, ())))
            priorities[file] = (bool(pair and pair[1] == "ref"), file not in declared_interfaces,
                                file not in implemented, file not in known_callers, -weights, file)
        return priorities, contracts

    def _receiver_contracts(self, interfaces, interface_methods, methods, implementations, callers):
        """Index bounded sender/contract/implementation cohorts without copying each cohort."""
        names = defaultdict(set)
        for method, interface in interface_methods.items():
            names[interface].add(methods[method][1].encode())
        contracts = defaultdict(dict)
        for interface, files in implementations.items():
            if not names[interface] or not 1 <= len(files) <= MAX_COHORT_FILES:
                continue
            # Reference facades can supply a signature, but they are not runtime bodies.
            concrete = sorted(file for file in files if (self.facet(file) or ("", "src"))[1] != "ref")
            if not concrete:
                continue
            cohort = (interfaces[interface], *concrete)
            for file in files | callers.get(interface, set()):
                contracts[file][interface] = (names[interface], cohort)
        return contracts

    def indexed_receiver_cohorts(self, file, source):
        """Find lexical receiver hints. The AST pass still proves every emitted edge."""
        members = set(_INDEXED_MEMBER.findall(source))
        for names, cohort in self.contracts.get(file, {}).values():
            if not members.isdisjoint(names):
                yield cohort

    def ordered_files(self, preferred=()):
        """Give each project a turn before taking more files from any one project."""
        first = set()
        for file in preferred:
            if file not in first:
                first.add(file)
                yield file
        groups = defaultdict(list)
        for file in self.files:
            if file not in first:
                groups[self.project_by_file[file]].append(file)
        queues = []
        for key in sorted(groups):
            queues.append(deque(sorted(groups[key], key=self.priorities.__getitem__)))
        while queues:
            pending = []
            for queue in queues:
                yield queue.popleft()
                if queue:
                    pending.append(queue)
            queues = pending
