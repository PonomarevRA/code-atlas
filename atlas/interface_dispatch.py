"""Статические interface receiver calls и совместимые реализации, без выбора DI/runtime."""
from collections import defaultdict, deque
from datetime import datetime, timezone
from hashlib import sha256

from .interface_source import (
    MAX_AST_NODES, MAX_BYTES, MAX_PREFILTER_BYTES, METHOD_KINDS, TYPE_KINDS,
    SourceModel, name_of, text, type_parts, walk,
)
from .source_structure import enrich_source_structure

MODULE_VERSION = "csharp-interface-dispatch-v3"
MAX_DERIVED_EDGES = 12000
MAX_INHERITANCE_DEPTH = 48
MAX_SITE_IMPLEMENTATIONS = 256


def graph_dispatch_edges(graph: dict, nodes: dict | None = None) -> list[dict]:
    """Old snapshots: exact implements/inherits paths plus unambiguous owner-local method name.

    Enriched snapshots already contain signature-checked AST edges, so this fallback cannot
    reintroduce a candidate rejected by their overload/type checks.
    """
    if graph.get("metadata", {}).get("interfaceDispatch", {}).get("version") in {
        "csharp-interface-dispatch-v1", "csharp-interface-dispatch-v2", MODULE_VERSION,
    }:
        return []
    nodes = nodes or {node["id"]: node for node in graph.get("nodes", [])}
    methods, bases, implements = defaultdict(list), defaultdict(list), defaultdict(list)
    existing = {(edge.get("source"), edge.get("target")) for edge in graph.get("edges", []) if edge.get("relation") == "dispatches_to"}
    for edge in graph.get("edges", []):
        source, target = edge.get("source"), edge.get("target")
        if source not in nodes or target not in nodes: continue
        relation = edge.get("relation")
        if relation == "method": methods[source].append(target)
        elif relation in {"inherits", "inherits_from", "extends"}: bases[source].append(target)
        elif relation == "implements": implements[source].append(target)
    result = []
    for implementation in sorted(set(implements) | set(bases)):
        ancestry, pending = [], deque([(implementation, 0)])
        seen = set()
        interfaces = set()
        while pending:
            owner, depth = pending.popleft()
            if owner in seen or depth >= MAX_INHERITANCE_DEPTH: continue
            seen.add(owner); ancestry.append(owner)
            interfaces.update(implements.get(owner, []))
            pending.extend((base, depth + 1) for base in bases.get(owner, []))
        pending = deque(interfaces)
        while pending:
            interface = pending.popleft()
            for base in bases.get(interface, []):
                if base not in interfaces: interfaces.add(base); pending.append(base)
        for interface in sorted(interfaces):
            for method in methods.get(interface, []):
                name = name_of(nodes[method].get("label", ""))
                same_interface = [item for item in methods[interface] if name_of(nodes[item].get("label", "")) == name]
                if not name or len(same_interface) != 1: continue
                for owner in ancestry:
                    candidates = [item for item in methods.get(owner, []) if name_of(nodes[item].get("label", "")) == name]
                    if len(candidates) != 1:
                        if candidates: break
                        continue
                    candidate = candidates[0]
                    if candidate != method and (method, candidate) not in existing:
                        existing.add((method, candidate))
                        result.append({"source": method, "target": candidate, "relation": "dispatches_to", "confidence": "INFERRED", "_origin": "interface-dispatch", "lineKind": "snapshot", "evidence": {"kind": "owner-local-implements", "interfaceType": str(nodes[interface].get("label", ""))[:300], "implementationType": str(nodes[implementation].get("label", ""))[:300], "sourceKind": "snapshot", "signatureKnown": False}})
                    break
    return result[:MAX_DERIVED_EDGES]


def _scope(node, boundary):
    """Ближайший lexical scope не позволяет локальной переменной протечь в соседний блок."""
    while node and node != boundary:
        if node.type in {"block", "foreach_statement", "for_statement", "lambda_expression", "switch_section"}: return node
        node = node.parent
    return boundary


def _within(node, scope) -> bool:
    """Проверяет диапазон AST, включая scope самого foreach/for."""
    return scope.start_byte <= node.start_byte and node.end_byte <= scope.end_byte


class _ReceiverResolver:
    """Типизация только известных fields/parameters/locals/collection elements, без исполнения выражений."""

    def __init__(self, model, method):
        """Формирует lexical bindings метода; неоднозначный var initializer остаётся неизвестным."""
        self.model, self.method = model, method
        self.owner = method["owner"]
        self.source = model.files[self.owner["file"]]
        self.bindings = []
        generic = {name: f"!{index}" for index, name in enumerate(method["genericParameters"])}
        for parameter in method["parameters"]:
            self.bindings.append((parameter["name"], model.resolve(parameter["type"], self.owner, generic), method["ast"], -1))
        self.calls = []
        pending = [method["ast"]]
        while pending:
            node = pending.pop()
            if node != method["ast"] and node.type in TYPE_KINDS | METHOD_KINDS | {"local_function_statement", "lambda_expression", "anonymous_method_expression"}: continue
            if node.type == "variable_declaration":
                declared = text(node.child_by_field_name("type"), self.source)
                for variable in node.named_children:
                    if variable.type != "variable_declarator": continue
                    name = text(variable.child_by_field_name("name"), self.source)
                    initializer = next((child for child in variable.named_children if child != variable.child_by_field_name("name")), None)
                    value = self.infer(initializer, node) if declared == "var" else model.resolve(declared, self.owner, generic)
                    self.bindings.append((name, value, _scope(node.parent, method["ast"]), variable.end_byte))
            elif node.type == "foreach_statement":
                declared = text(node.child_by_field_name("type"), self.source)
                value = model.element_type(self.infer(node.child_by_field_name("right"), node)) if declared == "var" else model.resolve(declared, self.owner, generic)
                self.bindings.append((text(node.child_by_field_name("left"), self.source), value, node, node.start_byte))
            elif node.type == "invocation_expression": self.calls.append(node)
            pending.extend(reversed(node.named_children))

    def lookup(self, name, at):
        """Сначала ближайшая переменная, затем объявленное поле или свойство."""
        values = [binding for binding in self.bindings if binding[0] == name and binding[3] <= at.start_byte and _within(at, binding[2])]
        if values:
            return min(values, key=lambda value: (value[2].end_byte - value[2].start_byte, -value[3]))[1]
        return self.owner_member(name)

    def owner_member(self, name):
        """Read a declared property type only for an instance receiver."""
        spelling = self.owner["fields"].get(name)
        if spelling is None and "static" not in self.method["modifiers"]:
            spelling = self.owner["properties"].get(name)
        return self.model.resolve(spelling or "", self.owner)

    def infer(self, expression, at):
        """Локальные returns/aliases/array indexing/LINQ materializers имеют консервативные правила."""
        if expression is None: return None
        kind = expression.type
        if kind == "identifier": return self.lookup(text(expression, self.source), at)
        if kind == "element_access_expression": return self.model.element_type(self.infer(expression.child_by_field_name("expression"), at))
        if kind == "member_access_expression":
            receiver = expression.child_by_field_name("expression")
            if receiver and receiver.type in {"this_expression", "this"}:
                field = text(expression.child_by_field_name("name"), self.source)
                return self.owner_member(field)
            return None
        if kind == "parenthesized_expression" and expression.named_children: return self.infer(expression.named_children[0], at)
        if kind == "cast_expression": return self.model.resolve(text(expression.child_by_field_name("type"), self.source), self.owner)
        if kind == "object_creation_expression": return self.model.resolve(text(expression.child_by_field_name("type"), self.source), self.owner)
        if kind == "integer_literal": return "System.Int32"
        if kind in {"string_literal", "verbatim_string_literal", "interpolated_string_expression"}: return "System.String"
        if kind == "boolean_literal": return "System.Boolean"
        if kind != "invocation_expression": return None
        function = expression.child_by_field_name("function")
        if function is None: return None
        name = name_of(text(function.child_by_field_name("name") or function, self.source))
        if function.type == "member_access_expression":
            receiver = function.child_by_field_name("expression")
            if receiver and receiver.type in {"this_expression", "this"}:
                arguments = expression.child_by_field_name("arguments")
                count = len(arguments.named_children) if arguments else 0
                returns = {self.model.resolve(method["returns"], self.owner) for method in self.owner["methods"] if method["name"] == name and len(method["parameters"]) == count}
                return returns.pop() if len(returns) == 1 else None
            receiver_type = self.infer(receiver, at)
            element = self.model.element_type(receiver_type)
            if element and name in {"ToArray", "ToList", "Where", "OrderBy", "OrderByDescending", "Distinct"}:
                return element + "[]" if name == "ToArray" else "collection:List<" + element + ">"
            return None
        arguments = expression.child_by_field_name("arguments")
        count = len(arguments.named_children) if arguments else 0
        candidates = [method for method in self.owner["methods"] if method["name"] == name and len(method["parameters"]) == count]
        returns = {self.model.resolve(method["returns"], self.owner) for method in candidates}
        return returns.pop() if len(returns) == 1 else None

    def interface_calls(self):
        """Связывает invocation только с единственным подходящим overload доказанного interface receiver."""
        for invocation in self.calls:
            function = invocation.child_by_field_name("function")
            if not function or function.type != "member_access_expression": continue
            receiver = self.infer(function.child_by_field_name("expression"), invocation)
            definition = self.model.definition(receiver, self.owner) if receiver else None
            if not definition or definition["kind"] != "interface": continue
            name_node = function.child_by_field_name("name")
            name = name_of(text(name_node, self.source))
            generic_arguments = next((child for child in name_node.named_children if child.type == "type_argument_list"), None) if name_node else None
            arity = len(generic_arguments.named_children) if generic_arguments else 0
            arguments = invocation.child_by_field_name("arguments")
            argument_nodes = arguments.named_children if arguments else []
            candidates = []
            for interface, substitution in _interface_tree(self.model, definition, receiver):
                for method in interface["methods"]:
                    if method["name"] != name or len(method["genericParameters"]) != arity or len(method["parameters"]) != len(argument_nodes) or not method["id"]: continue
                    signature = self.model.signature(method, substitution)
                    if signature is None: continue
                    compatible = True
                    for argument, (modifier, expected) in zip(argument_nodes, signature[2]):
                        argument_text = text(argument, self.source).lstrip()
                        actual_modifier = next((value for value in ("ref", "out", "in") if argument_text.startswith(value + " ")), "")
                        expression = argument.named_children[-1] if argument.named_children else argument
                        actual = self.infer(expression, invocation)
                        if actual_modifier != modifier or (actual is not None and actual != expected and not expected.startswith("!")): compatible = False; break
                    if compatible: candidates.append((method, signature, _contract_key(interface, substitution)))
            if len(candidates) == 1: yield invocation, receiver, *candidates[0]


def _base_tree(model, definition, resolved=None):
    """Обходит exact type hierarchy с generic substitutions, циклами и бюджетом глубины."""
    initial = resolved or definition["qualifiedName"] + ("<" + ",".join("$" + name for name in definition["typeParameters"]) + ">" if definition["typeParameters"] else "")
    pending = deque([(definition, initial, 0)])
    seen = set()
    while pending:
        current, value, depth = pending.popleft()
        if value in seen or depth >= MAX_INHERITANCE_DEPTH: continue
        seen.add(value)
        _, arguments, _ = type_parts(value)
        substitutions = dict(zip(current["typeParameters"], arguments))
        yield current, substitutions
        for base in current["baseTypes"]:
            canonical = model.resolve(base, current, substitutions)
            target = model.definition(canonical, current) if canonical else None
            if target: pending.append((target, canonical, depth + 1))


def _interface_tree(model, definition, resolved=None):
    """Выбирает только интерфейсы в exact inheritance hierarchy."""
    for current, substitution in _base_tree(model, definition, resolved):
        if current["kind"] == "interface": yield current, substitution


def _signature_text(signature):
    """Компактное текстовое свидетельство сохраняет arity/ref/type без AST объектов в JSON."""
    return (signature[0] + f"`{signature[1]}(" + ",".join((modifier + " " if modifier else "") + value for modifier, value in signature[2]) + ")")[:700]


def _contract_key(definition, substitution):
    """Identify a constructed interface, including its type arguments."""
    parameters = definition["typeParameters"]
    return definition["qualifiedName"], tuple(substitution.get(name) for name in parameters)


def _interface_boundaries(model, classes):
    """Find the nearest class declaration that maps or remaps each interface."""
    boundaries = {}
    for index, (owner, substitution) in enumerate(classes):
        for spelling in owner["baseTypes"]:
            resolved = model.resolve(spelling, owner, substitution)
            target = model.definition(resolved, owner) if resolved else None
            if not target or target["kind"] != "interface":
                continue
            for interface, arguments in _interface_tree(model, target, resolved):
                boundaries.setdefault(_contract_key(interface, arguments), index)
    return boundaries


def _implementation_method(model, classes, boundary, interface_key, expected, static):
    """Map a contract at its declaration boundary and follow its existing virtual slot."""
    for index in range(boundary, len(classes)):
        owner, substitution = classes[index]
        explicit, implicit = [], []
        for candidate in owner["methods"]:
            if candidate["constructor"] or model.signature(candidate, substitution) != expected:
                continue
            modifiers = candidate["modifiers"]
            if static != ("static" in modifiers):
                continue
            spelling = candidate["explicitInterface"]
            if spelling:
                resolved = model.resolve(spelling, owner, substitution)
                if resolved:
                    name, arguments, _ = type_parts(resolved)
                    if (name, tuple(arguments)) == interface_key:
                        explicit.append(candidate)
            elif "public" in modifiers:
                implicit.append(candidate)
        candidates = explicit or implicit
        if not candidates:
            continue
        if len(candidates) != 1 or not candidates[0]["id"]:
            return None
        selected = candidates[0]
        if explicit or static:
            return selected
        return _override_slot(model, classes[:index], selected, expected)
    return None


def _override_slot(model, derived_classes, selected, signature):
    """Follow true overrides from the base towards the receiver class."""
    if not {"virtual", "abstract", "override"}.intersection(selected["modifiers"]):
        return selected
    for owner, substitution in reversed(derived_classes):
        if "sealed" in selected["modifiers"]:
            break
        candidates = [
            method for method in owner["methods"]
            if not (method["constructor"] or method["explicitInterface"] or "static" in method["modifiers"])
            and model.signature(method, substitution) == signature
        ]
        if not candidates:
            continue
        if len(candidates) != 1:
            return None
        candidate = candidates[0]
        modifiers = candidate["modifiers"]
        if "override" in modifiers:
            if not candidate["id"]:
                return None
            selected = candidate
        elif {"virtual", "abstract"}.intersection(modifiers):
            # A new slot can have overrides of its own, outside the interface mapping.
            break
    return selected


def _captured_sources(graph, files):
    """Limit call-site recovery to the exact source bytes used by Code Tree."""
    metadata = graph.get("metadata", {})
    if metadata.get("provider") != "Code Tree":
        return set()
    hashes = metadata.get("sourceFileHashes", {})
    return {name for name, source in files.items() if hashes.get(name) == sha256(source).hexdigest()}


def _closed_receiver(definition, captured_files):
    """Require a captured concrete class with no unbound class type parameters."""
    ast = definition["ast"]
    return (definition["file"] in captured_files and not definition["typeParameters"]
            and ast.type in {"class_declaration", "record_declaration"}
            and all(part.text not in {b"abstract", b"static"} for part in ast.named_children
                    if part.type == "modifier"))


def _site_candidates(choices, receiver, contract_id):
    """Select mapped bodies for the static interface type within the captured source set."""
    name, arguments, _ = type_parts(receiver)
    key = name, tuple(arguments)
    return sorted({target for types, target in choices if key in types and target != contract_id})


def _dispatch_metadata(model, additions, ambiguous_ids, truncated):
    """Describe observed C# coverage, unresolved domains and known work budgets."""
    warnings = []
    if truncated:
        warnings.append("Достигнут бюджет AST/derived edges, исходник содержит ошибки или часть файлов недоступна.")
    if ambiguous_ids:
        warnings.append("Merged raw IDs разных generic types не разрешены по догадке.")
    return {
        "version": MODULE_VERSION, "sourceKind": "working-tree-ast",
        "capturedAt": datetime.now(timezone.utc).isoformat(), "sourceFingerprint": model.fingerprint,
        **model.capture_stats(),
        "derivedCalls": sum(edge["relation"] == "calls" for edge in additions),
        "derivedDispatch": sum(edge["relation"] == "dispatches_to" for edge in additions),
        "ambiguousTypeIds": len(ambiguous_ids), "truncated": truncated,
        "warnings": (warnings + model.warnings)[:10],
        "limits": {"maxBytes": MAX_BYTES, "maxAstNodes": MAX_AST_NODES,
                   "maxPrefilterBytes": MAX_PREFILTER_BYTES, "maxDerivedEdges": MAX_DERIVED_EDGES},
    }


def enrich_interface_dispatch(graph: dict, project_root, *, dotnet_projects=None, consume=False, trees=None,
                              declarations=None) -> dict:
    """
    Связывает интерфейсы graph по исходникам project_root и контексту dotnet_projects.

    Возвращает граф с исходными ID, при consume=True может менять переданные
    данные. trees разделяет синтаксис, но не выбор файлов и не выводы о DI.
    В declarations помещает объявления без ID для соседнего прохода делегатов.
    """
    model = SourceModel(project_root, graph, focus_indexed_receivers=True, trees=trees, declarations=declarations)
    captured = _captured_sources(graph, model.files)
    native = graph.get("metadata", {}).get("provider") == "Code Tree"
    implementations = defaultdict(list)
    nodes, existing, seen_dispatch = {}, set(), set()
    additions = []
    calls = []
    site_dispatch = []
    site_limited = False
    if model.types or model.methods:
        nodes = {node["id"]: node for node in graph.get("nodes", [])}
        for edge in graph.get("edges", []):
            relation = edge.get("relation")
            if relation == "calls":
                existing.add((edge.get("source"), edge.get("target"), relation, edge.get("source_location")))
            elif relation == "dispatches_to":
                seen_dispatch.add((edge.get("source"), edge.get("target")))
    signatures = defaultdict(set)
    for definition in model.types:
        if definition["id"]:
            signatures[definition["id"]].add((definition["qualifiedName"], len(definition["typeParameters"])))
    ambiguous_ids = {key for key, values in signatures.items() if len(values) > 1}
    di_pairs = defaultdict(set) if dotnet_projects else None
    if di_pairs is not None:
        from .dotnet_di import captured_file_matcher, enrich_dotnet_di
        matching_hash = captured_file_matcher(graph, model)
    collapsed_types = defaultdict(list)
    for definition in model.types:
        collapsed_types[(definition["file"], definition["qualifiedName"])].append(definition)
    for definitions in collapsed_types.values():
        if len({len(definition["typeParameters"]) for definition in definitions}) > 1 and len({definition["id"] for definition in definitions if definition["id"]}) < len(definitions):
            ambiguous_ids.update(definition["id"] for definition in definitions if definition["id"])
    for implementation in model.types:
        if implementation["kind"] != "class" or not implementation["id"] or implementation["id"] in ambiguous_ids: continue
        hierarchy = list(_base_tree(model, implementation))
        classes = [entry for entry in hierarchy if entry[0]["kind"] == "class"]
        boundaries = _interface_boundaries(model, classes)
        receiver_types = None
        facet = model.scope.facet(implementation["file"])
        if ((not facet or facet[1] != "ref") and _closed_receiver(implementation, captured)
                and all(owner["file"] in captured for owner, _ in hierarchy)):
            receiver_types = boundaries.keys()
        for interface, substitution in hierarchy:
            if interface["kind"] != "interface" or not interface["id"] or interface["id"] in ambiguous_ids: continue
            interface_key = _contract_key(interface, substitution)
            boundary = boundaries.get(interface_key)
            if boundary is None: continue
            for method in interface["methods"]:
                expected = model.signature(method, substitution)
                if not expected or not method["id"]: continue
                contract_modifiers = method.get("modifiers", [])
                # Concrete static helpers are not interface implementation contracts.
                if "static" in contract_modifiers and not {"abstract", "virtual"}.intersection(contract_modifiers): continue
                selected = _implementation_method(model, classes, boundary, interface_key, expected,
                                                  "static" in contract_modifiers)
                if not selected or selected["id"] == method["id"]:
                    continue
                pair = (method["id"], selected["id"])
                if (receiver_types and "static" not in contract_modifiers
                        and interface["file"] in captured and selected["owner"]["file"] in captured
                        and "abstract" not in selected["modifiers"]):
                    choices = implementations[method["id"], interface_key]
                    if len(choices) <= MAX_SITE_IMPLEMENTATIONS:
                        choices.append((receiver_types, selected["id"]))
                if di_pairs is not None and all(matching_hash(file) for file in (
                        interface['file'], implementation['file'], selected['owner']['file'])):
                    di_pairs[pair].add((interface["qualifiedName"], implementation["qualifiedName"]))
                if pair in seen_dispatch:
                    continue
                seen_dispatch.add(pair)
                additions.append({"source": method["id"], "target": selected["id"], "relation": "dispatches_to", "confidence": "INFERRED", "_origin": "interface-dispatch", "source_file": interface["file"], "source_location": f"L{method['ast'].start_point.row + 1}", "lineKind": "working-tree-ast", "evidence": {"kind": "interface-implementation", "interfaceType": interface["qualifiedName"], "implementationType": implementation["qualifiedName"], "signature": _signature_text(expected), "sourceKind": "working-tree-ast", "file": selected["owner"]["file"], "line": selected["ast"].start_point.row + 1, "implementationProjectId": nodes.get(implementation["id"], {}).get("codeProjectId"), "runtimeSelectionKnown": False}})
    for method in model.methods:
        if not method["id"] or method["constructor"]: continue
        resolver = _ReceiverResolver(model, method)
        for invocation, receiver, target, signature, contract_key in resolver.interface_calls():
            if target["owner"]["id"] in ambiguous_ids: continue
            sources_match = method["owner"]["file"] in captured and target["owner"]["file"] in captured
            if native and not sources_match:
                continue
            function = invocation.child_by_field_name("function")
            site = function.child_by_field_name("name") or invocation
            line = site.start_point.row + 1
            key = (method["id"], target["id"], "calls", f"L{line}")
            if key in existing: continue
            existing.add(key)
            calls.append({"source": method["id"], "target": target["id"], "relation": "calls", "confidence": "INFERRED", "_origin": "interface-dispatch", "source_file": method["owner"]["file"], "source_location": f"L{line}", "lineKind": "working-tree-ast", "evidence": {"kind": "typed-interface-call", "receiverType": receiver, "interfaceType": target["owner"]["qualifiedName"], "signature": _signature_text(signature), "sourceKind": "working-tree-ast", "file": method["owner"]["file"], "line": line, "runtimeSelectionKnown": False}})
            if not sources_match:
                continue
            choices = implementations.get((target["id"], contract_key), [])
            if len(choices) > MAX_SITE_IMPLEMENTATIONS:
                site_limited = True
                continue
            for candidate in _site_candidates(choices, receiver, target["id"]):
                if len(site_dispatch) >= MAX_DERIVED_EDGES:
                    site_limited = True
                    break
                site_dispatch.append({
                    "source": method["id"], "target": candidate, "relation": "dispatches_to",
                    "confidence": "INFERRED", "_origin": "interface-call-dispatch",
                    "source_file": method["owner"]["file"], "source_location": f"L{line}",
                    "column": site.start_point.column + 1, "lineKind": "snapshot",
                    "evidence": {"kind": "typed-interface-dispatch", "receiverType": receiver,
                                 "signature": _signature_text(signature), "runtimeSelectionKnown": False,
                                 "sourceKind": "snapshot-captured-source",
                                 "file": method["owner"]["file"], "line": line},
                })
    truncated = model.truncated or site_limited or len(calls) + len(additions) + len(site_dispatch) > MAX_DERIVED_EDGES
    # Keep a recovered call before any optional edges derived from it.
    additions = (calls + site_dispatch + additions)[:MAX_DERIVED_EDGES]
    metadata = {**graph.get("metadata", {}),
                "interfaceDispatch": _dispatch_metadata(model, additions, ambiguous_ids, truncated)}
    result = {**graph, "nodes": list(graph.get("nodes", [])), "edges": [*graph.get("edges", []), *additions], "metadata": metadata}
    # Release dispatch-only lookups before building the source structure indexes.
    del existing, nodes, seen_dispatch, signatures
    result = enrich_source_structure(result, model, ambiguous_ids, consume=consume)
    if di_pairs is not None:
        result = enrich_dotnet_di(result, model, dotnet_projects, di_pairs, matching_hash)
    return result
