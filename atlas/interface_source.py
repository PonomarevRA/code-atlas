"""Ограниченная модель C# типов и receiver expressions; исходники никогда не изменяются."""
from collections import defaultdict
import hashlib
from pathlib import Path
import re

from .syntax_traversal import walk_named
from .enrichment_chunks import parse_tree
from .source_viewer import _source_path, _read_regular_file, SourceError
from .interface_scope import CSharpSourceScope
from .dispatch_declarations import DispatchDeclarations

MAX_BYTES = 32 * 1024 * 1024
MAX_FILE_BYTES = 1024 * 1024
MAX_AST_NODES = 1500000
MAX_PREFILTER_BYTES = 128 * 1024 * 1024
MAX_BUDGET_REJECTIONS = 32
MAX_PROJECT_BYTES = 64 * 1024
TYPE_KINDS = {"class_declaration", "interface_declaration", "struct_declaration", "record_declaration"}
METHOD_KINDS = {"method_declaration", "constructor_declaration"}
COLLECTIONS = {"IEnumerable", "IReadOnlyList", "IList", "ICollection", "IReadOnlyCollection", "List", "HashSet", "ImmutableArray"}
BUILTINS = {"int": "System.Int32", "string": "System.String", "bool": "System.Boolean", "object": "System.Object", "void": "System.Void", "long": "System.Int64", "double": "System.Double", "decimal": "System.Decimal", "byte": "System.Byte", "CancellationToken": "System.Threading.CancellationToken", "Task": "System.Threading.Tasks.Task", "ValueTask": "System.Threading.Tasks.ValueTask"}


def walk(root):
    """Итеративный обход AST в исходном порядке."""
    pending = [root]
    while pending:
        node = pending.pop()
        yield node
        pending.extend(reversed(node.named_children))


def text(node, source: bytes) -> str:
    """Читает только диапазон выбранного AST-узла."""
    return source[node.start_byte:node.end_byte].decode("utf-8") if node else ""


def name_of(label: str) -> str:
    """Имя метода без владельца и параметров; применяется только внутри доказанного владельца."""
    return str(label).split("(", 1)[0].rsplit(".", 1)[-1].split("<", 1)[0].lstrip("@")


def _roslyn_position(declaration, source: bytes, name: str):
    """Translate the identifier token from Tree-sitter bytes to Roslyn's one-based UTF-16 position."""
    identifier = declaration.child_by_field_name("name")
    if declaration.type == "field_declaration":
        # A single declaration can own several fields, each at a different column.
        for variable in declaration.named_children:
            if variable.type != "variable_declaration":
                continue
            for item in variable.named_children:
                token = item.child_by_field_name("name")
                if item.type == "variable_declarator" and text(token, source) == name:
                    identifier = token
                    break
    if identifier is None:
        return None
    row, column = identifier.start_point
    prefix = source[identifier.start_byte - column:identifier.start_byte].decode("utf-8-sig" if row == 0 else "utf-8")
    return row + 1, len(prefix.encode("utf-16-le")) // 2 + 1


def type_parts(value: str) -> tuple[str, list[str], bool]:
    """Разбирает вложенные generic arguments без разделения запятых внутреннего типа."""
    value = re.sub(r"\s+", "", value).replace("global::", "").removesuffix("?")
    array = value.endswith("[]")
    if array:
        value = value[:-2]
    if "<" not in value:
        return value, [], array
    base, rest = value.split("<", 1)
    if not rest.endswith(">"):
        return "", [], array
    arguments, start, depth = [], 0, 0
    for index, char in enumerate(rest[:-1]):
        if char == "<": depth += 1
        elif char == ">": depth -= 1
        elif char == "," and depth == 0:
            arguments.append(rest[start:index]); start = index + 1
    arguments.append(rest[start:-1])
    return base, arguments, array


def source_files(graph: dict) -> list[str]:
    """Только файлы уже существующих raw nodes входят в бюджет анализа."""
    return sorted({str(node.get("file") or node.get("source_file")) for node in graph.get("nodes", []) if str(node.get("file") or node.get("source_file") or "").lower().endswith(".cs")})


def interface_source_stamp(root: Path, graph: dict) -> list[list]:
    """Cover every candidate so additions outside the previous analysis window invalidate the stamp."""
    result = []
    projects = {file for file in graph.get("metadata", {}).get("sourceFileHashes") or ()
                if file.lower().endswith(".csproj")}
    for file in sorted(set(source_files(graph)) | projects):
        try:
            source_root, relative = _source_path(root, {"file": file})
            stat = (source_root / relative).stat()
            result.append([file, stat.st_mtime_ns, stat.st_size])
        except (OSError, SourceError):
            result.append([file, None, None])
    return result


def _source_bytes(root, file, max_bytes=MAX_FILE_BYTES):
    """Read one safe project source with the same limit used by the syntax model."""
    source_root, relative = _source_path(root, {"file": file})
    return _read_regular_file(source_root, relative, max_bytes)


def _hash_source(digest, file, source):
    """Bind both the file's path and bytes to the enrichment fingerprint."""
    content_hash = hashlib.sha256(source)
    digest.update(file.encode())
    digest.update(b"\0")
    digest.update(content_hash.digest())
    return content_hash.hexdigest()


def _indexed_receiver_priority(root, scope, digest):
    """Scan known contract participants and prioritize manageable groups with receiver hints."""
    bytes_read = files_read = 0
    incomplete = False
    cohorts = set()
    for file in sorted(scope.contracts):
        remaining = MAX_PREFILTER_BYTES - bytes_read
        if remaining <= 0:
            incomplete = True
            break
        try:
            source = _source_bytes(root, file, min(remaining, MAX_FILE_BYTES))
        except (OSError, SourceError):
            incomplete = True
            continue
        files_read += 1
        bytes_read += len(source)
        _hash_source(digest, file, source)
        for cohort in scope.indexed_receiver_cohorts(file, source):
            cohorts.add((len(cohort), file, cohort))
    preferred = {}
    seen_cohorts = set()
    for _, file, cohort in sorted(cohorts):
        preferred[file] = None
        if cohort not in seen_cohorts:
            preferred.update(dict.fromkeys(cohort))
            seen_cohorts.add(cohort)
    return preferred, files_read, bytes_read, incomplete


class SourceModel:
    """Сохраняет AST объявления и связывает их только с подтверждёнными raw IDs снимка."""

    def __init__(self, root: Path, graph: dict, *, focus_indexed_receivers=False, trees=None,
                 declarations: DispatchDeclarations | None = None):
        """
        Загружает объявления C# в пределах бюджетов файлов, байтов и узлов AST.

        Args:
            root: Корень рабочей копии для чтения исходников.
            graph: Неизменяемый снимок с файлами и идентификаторами объявлений.
            focus_indexed_receivers: Prioritize incomplete collection dispatch when enriching call sites.
            trees: Общий кеш синтаксиса. Выбор файлов, лимиты и привязка к graph остаются у этой модели.
            declarations: Передача проверенных объявлений от прохода интерфейсов к делегатам.
        Raises:
            ImportError: Недоступна грамматика C# или Tree-sitter.
        """
        from tree_sitter import Language, Parser
        import tree_sitter_c_sharp
        self.parser = Parser(Language(tree_sitter_c_sharp.language()))
        self.types, self.methods = [], []
        self.type_index = defaultdict(list)
        self.files = {}; self.bytes = 0; self.ast_nodes = 0; self.truncated = False; self.warnings = []
        self.manifest_files = self.manifest_bytes = 0
        digest = hashlib.sha256()
        hashes = graph.get("metadata", {}).get("sourceFileHashes") or {}

        def read_manifest(file):
            """Authorize a manifest only when its content still matches the snapshot."""
            expected = hashes.get(file)
            if not expected:
                return None
            try:
                content = _source_bytes(root, file, MAX_PROJECT_BYTES)
            except (OSError, SourceError):
                return None
            self.manifest_files += 1
            self.manifest_bytes += len(content)
            return content if _hash_source(digest, file, content) == expected else None

        self.scope = CSharpSourceScope(graph, read_manifest, include_receiver_cohorts=focus_indexed_receivers)
        self.candidate_files = len(self.scope.files)
        self.scanned_files = 0
        self.nodes_by_name = defaultdict(list)
        self.method_owners = defaultdict(set)
        for edge in graph.get("edges", []):
            if edge.get("relation") == "method": self.method_owners[edge.get("target")].add(edge.get("source"))
        preferred, self.prefilter_files, self.prefilter_bytes, incomplete = _indexed_receiver_priority(root, self.scope, digest)
        self.truncated |= incomplete
        unretained = 0
        for file in self.scope.ordered_files(preferred):
            if self.bytes >= MAX_BYTES or self.ast_nodes >= MAX_AST_NODES:
                self.truncated = True
                break
            try:
                source = _source_bytes(root, file)
            except (OSError, SourceError):
                self.truncated = True; continue
            self.scanned_files += 1
            _hash_source(digest, file, source)
            if self.bytes + len(source) > MAX_BYTES:
                self.truncated = True
                unretained += 1
                if unretained >= MAX_BUDGET_REJECTIONS:
                    break
                continue
            try:
                source.decode("utf-8-sig")
            except UnicodeDecodeError:
                self.truncated = True
                self.warnings.append(f"Файл {file} не является UTF-8 C# исходником.")
                continue
            tree = parse_tree(trees, file, 'csharp', source, self.parser)
            if tree.root_node.has_error:
                self.truncated = True
                if len(self.warnings) < 10: self.warnings.append(f"Файл содержит AST-ошибки; повреждённые объявления пропущены: {file}.")
            remaining = MAX_AST_NODES - self.ast_nodes
            cached = None
            if declarations is not None and not focus_indexed_receivers:
                cached = declarations.take(file, source, tree.root_node, remaining)
            if cached is None:
                count, definitions = self._scan(file, source, tree.root_node, remaining)
            else:
                count, definitions = cached
            if count > remaining:
                self.truncated = True
                unretained += 1
                if unretained >= MAX_BUDGET_REJECTIONS:
                    break
                continue
            self.bytes += len(source)
            self.ast_nodes += count
            self.files[file] = source
            for node in self.scope.files[file]:
                self.nodes_by_name[file, name_of(node.get("label", ""))].append(node)
            # Повреждённые файлы анализируем заново с локальным порядком предупреждений.
            if declarations is not None and focus_indexed_receivers and not tree.root_node.has_error:
                declarations.remember(file, source, count, definitions)
            self._bind(file, definitions)
        self.fingerprint = digest.hexdigest()
        for definition in self.types:
            self.type_index[(definition["qualifiedName"], len(definition["typeParameters"]))].append(definition)

    def capture_stats(self):
        """Expose separate counts for capture attempts, retained AST and the receiver prefilter."""
        return {"files": len(self.files), "candidateFiles": self.candidate_files,
                "scannedFiles": self.scanned_files, "bytes": self.bytes, "astNodes": self.ast_nodes,
                "prefilterFiles": self.prefilter_files, "prefilterBytes": self.prefilter_bytes,
                "facetManifestFiles": self.manifest_files, "facetManifestBytes": self.manifest_bytes}

    def _raw_id(self, file, declaration, name, *, is_type=False, owner_id=None):
        """Use exact Roslyn token coordinates and retain line-range matching for legacy snapshots."""
        candidates = []
        position = None
        for node in self.nodes_by_name.get((file, name.lstrip("@")), ()):
            label = str(node.get("label", ""))
            if label.endswith(".cs"):
                continue
            if is_type and (label.startswith(".") or "(" in label):
                continue
            if owner_id and self.method_owners.get(node["id"]) and owner_id not in self.method_owners[node["id"]]:
                continue
            line = node.get("line")
            if line is None:
                match = re.match(r"L(\d+)", str(node.get("source_location", "")))
                line = int(match[1]) if match else None
            if not isinstance(line, int) or not declaration.start_point.row + 1 <= line <= declaration.end_point.row + 1:
                continue
            roslyn = (node.get("metadata") or {}).get("roslyn")
            if roslyn is not None:
                if node.get("kind") != declaration.type.removesuffix("_declaration"):
                    continue
                if position is None:
                    position = _roslyn_position(declaration, self.files[file], name)
                if position != (line, roslyn.get("column")):
                    continue
            candidates.append(node["id"])
        return candidates[0] if len(set(candidates)) == 1 else None

    def _scan(self, file, source, ast, remaining):
        """
        Считает узлы ast файла file и извлекает объявления из байтов source.

        При превышении remaining возвращает первую недопустимую стоимость
        и пустой список, чтобы не публиковать часть файла.
        """
        declarations = []
        count = 0
        for node in walk_named(ast):
            count += 1
            if count > remaining:
                return count, []
            if node.type in TYPE_KINDS:
                declarations.append(node)
        return count, self._collect(file, source, ast, declarations)

    def _bind(self, file, definitions):
        """
        Привязывает объявления definitions файла file к узлам и владельцам текущего графа.

        Первый проход может создать отсутствующие методы и конструкторы.
        Повторный поиск по текущим координатам сохраняет неоднозначные ID пустыми.
        """
        for definition in definitions:
            owner_id = self._raw_id(file, definition["ast"], definition["name"], is_type=True)
            definition["id"] = owner_id
            self.types.append(definition)
            for method in definition["methods"]:
                method["id"] = self._raw_id(file, method["ast"], method["name"], owner_id=owner_id)
                method["owner"] = definition
                self.methods.append(method)

    def _collect(self, file, source, ast, declarations):
        """
        Возвращает типы и их члены без привязки к узлам графа.

        Args:
            file: Путь из снимка для привязки к идентификаторам.
            source: Исходные байты, определяющие позиции токенов.
            ast: Корень дерева для чтения импортов и пространства имён.
            declarations: Объявления типов в порядке обхода дерева, включая вложенные.
        """
        usings = [text(node, source).removeprefix("global ").removeprefix("using ").removesuffix(";").strip() for node in ast.named_children if node.type == "using_directive"]
        file_namespace = next((text(node.child_by_field_name("name"), source) for node in ast.named_children if node.type == "file_scoped_namespace_declaration"), "")
        definitions = []
        for declaration in declarations:
            if declaration.has_error:
                self.truncated = True
                if len(self.warnings) < 10: self.warnings.append(f"Объявление с AST-ошибкой не разрешено: {file}:{declaration.start_point.row + 1}.")
                continue
            namespaces, parents = [], []
            ancestor = declaration.parent
            while ancestor:
                if ancestor.type == "namespace_declaration": namespaces.append(text(ancestor.child_by_field_name("name"), source))
                if ancestor.type in TYPE_KINDS: parents.append(text(ancestor.child_by_field_name("name"), source))
                ancestor = ancestor.parent
            namespace = ".".join([file_namespace, *reversed(namespaces)]).strip(".")
            name = text(declaration.child_by_field_name("name"), source)
            parameters = next((child for child in declaration.named_children if child.type == "type_parameter_list"), None)
            type_parameters = [text(child.child_by_field_name("name") or child, source).strip() for child in parameters.named_children] if parameters else []
            base_list = next((child for child in declaration.named_children if child.type == "base_list"), None)
            definition = {
                "name": name, "qualifiedName": ".".join([namespace, *reversed(parents), name]).strip("."),
                "namespace": namespace, "usings": usings, "typeParameters": type_parameters,
                "baseTypes": [text(child, source) for child in base_list.named_children] if base_list else [],
                "kind": "interface" if declaration.type == "interface_declaration" else "class",
                "file": file, "ast": declaration, "fields": {}, "properties": {}, "methods": [],
            }
            definitions.append(definition)
            body = declaration.child_by_field_name("body")
            for child in body.named_children if body else []:
                if child.type == "field_declaration":
                    variable = next((item for item in child.named_children if item.type == "variable_declaration"), None)
                    if variable:
                        field_type = text(variable.child_by_field_name("type"), source)
                        for item in variable.named_children:
                            if item.type == "variable_declarator": definition["fields"][text(item.child_by_field_name("name"), source)] = field_type
                if child.type == "property_declaration" and not any(
                    part.type == "explicit_interface_specifier"
                    or (part.type == "modifier" and text(part, source) == "static")
                    for part in child.named_children
                ):
                    property_name = text(child.child_by_field_name("name"), source)
                    definition["properties"][property_name] = text(child.child_by_field_name("type"), source)
                if child.type in METHOD_KINDS:
                    definition["methods"].append(self._method(child, source))
            # C# primary-constructor parameters are lexically accessible in instance members.
            primary = declaration.child_by_field_name("parameters") or next((child for child in declaration.named_children if child.type == "parameter_list"), None)
            for parameter in primary.named_children if primary else []:
                if parameter.type == "parameter": definition["fields"][text(parameter.child_by_field_name("name"), source)] = text(parameter.child_by_field_name("type"), source)

        return definitions

    def _method(self, declaration, source):
        """
        Извлекает сигнатуру и модификаторы declaration из байтов source без ID и владельца.
        """
        name = text(declaration.child_by_field_name("name"), source)
        type_parameters = next((child for child in declaration.named_children if child.type == "type_parameter_list"), None)
        generic = [text(child.child_by_field_name("name") or child, source) for child in type_parameters.named_children] if type_parameters else []
        parameters = declaration.child_by_field_name("parameters")
        values = []
        for parameter in parameters.named_children if parameters else []:
            if parameter.type != "parameter": continue
            modifiers = [text(child, source) for child in parameter.named_children if child.type == "modifier"]
            values.append({"name": text(parameter.child_by_field_name("name"), source), "type": text(parameter.child_by_field_name("type"), source), "modifier": next((value for value in modifiers if value in {"ref", "out", "in"}), ""), "optional": any(child.type == "equals_value_clause" for child in parameter.named_children)})
        explicit = next((child for child in declaration.named_children if child.type == "explicit_interface_specifier"), None)
        method_modifiers = [text(child, source) for child in declaration.named_children if child.type == "modifier"]
        return {
            "name": name, "parameters": values, "genericParameters": generic,
            "returns": text(declaration.child_by_field_name("returns"), source),
            "explicitInterface": text(explicit, source).rstrip("."), "modifiers": method_modifiers,
            "ast": declaration, "constructor": declaration.type == "constructor_declaration",
        }

    def resolve(self, value: str, owner: dict, substitution=None) -> str | None:
        """Разрешает квалифицированный тип по лексическому namespace/import; неоднозначность остаётся None."""
        substitution = substitution or {}
        base, arguments, array = type_parts(value)
        if base in substitution:
            resolved = substitution[base]
        elif base in owner["typeParameters"]:
            resolved = "$" + base
        elif base in BUILTINS and base[0].islower():
            resolved = BUILTINS[base]
        else:
            if "." in base:
                groups = [[base]]
            else:
                # C# сначала ищет текущий и родительские namespace, затем imports.
                namespaces = owner["namespace"].split(".") if owner["namespace"] else []
                groups = [[owner["qualifiedName"] + "." + base]]
                for depth in range(len(namespaces), -1, -1):
                    groups.append([".".join([*namespaces[:depth], base])])
                groups.append([using + "." + base for using in owner["usings"] if "=" not in using and not using.startswith("static ")])
            resolved = None
            for names in groups:
                matches = list(dict.fromkeys(name for name in names if (name, len(arguments)) in self.type_index))
                if len(matches) > 1: return None
                if matches:
                    resolved = matches[0]; break
            if resolved is None:
                if base in BUILTINS: resolved = BUILTINS[base]
                elif base in BUILTINS.values(): resolved = base
                elif base in COLLECTIONS or (base.startswith("System.Collections.Generic.") and base.rsplit(".", 1)[-1] in COLLECTIONS): resolved = "collection:" + base.rsplit(".", 1)[-1]
                elif base == "System.Action" or (base == "Action" and "System" in owner["usings"]
                    and not any("=" in item and item.split("=", 1)[0].strip() == base for item in owner["usings"])):
                    # Project definitions have already taken precedence over framework delegates.
                    resolved = "System.Action"
                else: return None
        if arguments:
            resolved_arguments = [self.resolve(argument, owner, substitution) for argument in arguments]
            if any(argument is None for argument in resolved_arguments): return None
            resolved += "<" + ",".join(resolved_arguments) + ">"
        return resolved + ("[]" if array else "")

    def definition(self, resolved: str, owner=None) -> dict | None:
        """Use a unique declaration or the appropriate facet of a proven ref/src pair."""
        base, arguments, array = type_parts(resolved)
        if array:
            return None
        matches = self.type_index.get((base, len(arguments)), ())
        if len(matches) == 1:
            return matches[0]
        if len(matches) != 2:
            return None
        if matches[0]["ast"].type != matches[1]["ast"].type:
            return None
        facets = [self.scope.facet(match["file"]) for match in matches]
        if not all(facets) or facets[0][0] != facets[1][0] or facets[0][1] == facets[1][1]:
            return None
        reference = 0 if facets[0][1] == "ref" else 1
        if not self.scope.is_reference_facade(matches[reference]["file"], facets[reference]):
            return None
        owner_facet = self.scope.facet(owner["file"]) if owner else None
        preferred = "ref" if owner_facet == (facets[0][0], "ref") else "src"
        return matches[0] if facets[0][1] == preferred else matches[1]

    def signature(self, method: dict, substitution=None):
        """Каноническая сигнатура включает типы и модификаторы; неизвестный тип не угадывается."""
        substitutions = {name: f"!{index}" for index, name in enumerate(method["genericParameters"])}
        substitutions.update(substitution or {})
        parameters = []
        for parameter in method["parameters"]:
            value = self.resolve(parameter["type"], method["owner"], substitutions)
            if value is None: return None
            parameters.append((parameter["modifier"], value))
        return (method["name"], len(method["genericParameters"]), tuple(parameters))

    def element_type(self, value):
        """Только известные collection/array формы имеют извлекаемый тип элемента."""
        if not value: return None
        base, arguments, array = type_parts(value)
        if array: return value[:-2]
        return arguments[0] if base.startswith("collection:") and len(arguments) == 1 else None
