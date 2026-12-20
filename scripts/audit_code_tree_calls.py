"""Audit directed call keys against independent, conservative source controls.

Run python -m scripts.audit_code_tree_calls ../research /path/to/scopes
with paired outputs from benchmark_code_tree_pilot.py. This reads source and
saved hashes only. It does not invoke either provider or execute project code.
"""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re

from tree_sitter import Language, Parser, Query, QueryCursor
import tree_sitter_c_sharp
import tree_sitter_go
import tree_sitter_java
import tree_sitter_typescript

from scripts.benchmark_code_tree_pilot import digest, fingerprint


SCOPES = {
    "nats": ("nats-server", ".go", tree_sitter_go.language),
    "efcore": ("efcore/src/EFCore", ".cs", tree_sitter_c_sharp.language),
    "vscode": ("vscode/src/vs/base", ".ts", tree_sitter_typescript.language_typescript),
    "kafka": ("kafka/clients/src/main/java/org/apache/kafka/common", ".java", tree_sitter_java.language),
}
DECLARATIONS = {
    ".go": "function_declaration method_declaration",
    ".cs": "method_declaration local_function_statement",
    ".java": "method_declaration",
    ".ts": "function_declaration function_signature method_definition method_signature abstract_method_signature",
}
NESTED = {
    "function_expression", "arrow_function", "function_declaration", "generator_function",
    "generator_function_declaration", "func_literal", "method_definition", "method_declaration",
    "lambda_expression", "anonymous_method_expression", "local_function_statement", "class_body",
}
PROVIDERS = ("graphify", "code-tree")


def _static(method):
    """
    Check declared Java or C# static modifiers, excluding lookalikes inside bodies.
    """
    for child in method.named_children:
        if child.type == "modifier" and child.text == b"static":
            return True
        if child.type == "modifiers" and any(token.type == "static" for token in child.children):
            return True
    return False


def _eligible(caller, target, suffix):
    """
    Require same-class static calls or a file-scope free function for this source suffix.

    Ignore incomplete declarations, recursion, inherited and partial C# classes
    and Java classes with explicit inheritance. No receiver inference is used.
    """
    if caller == target or not target.child_by_field_name("body"):
        return False
    if suffix == ".ts":
        # A nested caller may refer to a variable bound by its enclosing
        # function, outside the declaration text checked for shadowing.
        scope = caller.parent
        if caller.type == "method_definition":
            if scope.type != "class_body" or scope.parent.type not in {"class_declaration", "abstract_class_declaration"}:
                return False
            scope = scope.parent.parent
        if scope.type == "export_statement":
            scope = scope.parent
        if scope.type != "program":
            return False
    if suffix in {".go", ".ts"}:
        if target.type != "function_declaration":
            return False
        parent = target.parent
        if parent.type == "export_statement":
            parent = parent.parent
        return parent.type in {"source_file", "program"}
    if caller.parent != target.parent or not _static(target):
        return False
    owner = target.parent.parent
    if owner.type not in {"class_declaration", "struct_declaration"}:
        return False
    for child in owner.named_children:
        if child.type in {"base_list", "superclass", "super_interfaces"}:
            return False
        if child.type == "modifier" and child.text == b"partial":
            return False
    return True


def _arity_matches(call, target):
    """
    Match the written argument count to declared slots, including grouped Go names.
    """
    parameters = target.child_by_field_name("parameters")
    arguments = call.child_by_field_name("arguments")
    if not parameters or not arguments:
        return False
    arity = 0
    for parameter in parameters.named_children:
        if parameter.type not in {"parameter_declaration", "formal_parameter", "parameter",
                                  "required_parameter", "optional_parameter"}:
            return False
        arity += max(1, len(parameter.children_by_field_name("name")))
    return len(arguments.named_children) == arity


def _direct_calls(body, query):
    """
    Group unqualified invocations under body by name, skipping nested callable scopes.
    """
    groups = defaultdict(list)
    for identifier in QueryCursor(query).captures(body).get("callee", []):
        call = identifier.parent
        if call.child_by_field_name("object") or call.child_by_field_name("type_arguments"):
            continue
        parent = call
        while parent != body and parent.type not in NESTED:
            parent = parent.parent
        if parent == body:
            groups[identifier.text].append(call)
    return groups


class Controls:
    """Share one parser and two grammar queries across the source files of a scope."""

    def __init__(self, suffix, grammar):
        """
        Compile queries for a source suffix and the corresponding grammar factory.
        """
        language = Language(grammar())
        self.suffix = suffix
        self.parser = Parser(language)
        kinds = " ".join(f"({kind})" for kind in DECLARATIONS[suffix].split())
        self.methods = Query(language, f"[{kinds}] @method")
        call = {".java": "method_invocation name", ".cs": "invocation_expression function"}
        selector = call.get(suffix, "call_expression function")
        self.calls = Query(language, f"({selector}: (identifier) @callee)")

    def scan(self, path, data):
        """
        Return unique declaration pairs with all explicit site lines in file data.

        Use one-based identifier lines and the relative path for benchmark keys.
        Reject parse errors, duplicate names and any non-call use of the callee
        spelling inside its caller, including possible parameter or local shadowing.
        """
        root = self.parser.parse(data).root_node
        if root.has_error:
            return None
        by_name = {}
        for method in QueryCursor(self.methods).captures(root).get("method", []):
            identifier = method.child_by_field_name("name")
            if identifier:
                name = identifier.text
                by_name[name] = None if name in by_name else method
        pairs = {}
        for name, caller in by_name.items():
            if not caller or caller.type == "local_function_statement":
                continue
            body = caller.child_by_field_name("body")
            if not body:
                continue
            counts = None
            for callee, calls in _direct_calls(body, self.calls).items():
                target = by_name.get(callee)
                if not target or not _eligible(caller, target, self.suffix):
                    continue
                if counts is None:
                    # Counting the whole declaration also rejects some harmless
                    # references in comments or strings. Prefer a smaller sample.
                    counts = Counter(re.findall(rb"[a-zA-Z_$][a-zA-Z_0-9$]*", caller.text))
                if counts[callee] != len(calls) or not all(_arity_matches(c, target) for c in calls):
                    continue
                source = path, caller.child_by_field_name("name").start_point.row + 1, name.decode()
                dest = path, target.child_by_field_name("name").start_point.row + 1, callee.decode()
                pairs[source, dest] = sorted(c.start_point.row + 1 for c in calls)
        return pairs


def _match(keys, pair):
    """
    Classify exact pair presence separately from unique-name or missing anchor evidence.
    """
    if digest(pair) in keys["calls"]:
        return "exact"
    names = [(path, name) for path, _, name in pair]
    if digest(names) in keys["uniqueNameCalls"]:
        return "nameOnly"
    if all(digest(endpoint) in keys["anchors"] for endpoint in pair):
        return "absentWithBothAnchors"
    return "absentWithAnchorGap"


def summarize(keys, pairs):
    """
    Compare provider keys for each directed pair once. Retain bounded mismatch samples.
    """
    counts = {p: Counter() for p in PROVIDERS}
    parity = Counter()
    examples = defaultdict(list)
    sampled = Counter()
    for pair, lines in sorted(pairs.items()):
        status = {}
        for provider in PROVIDERS:
            status[provider] = _match(keys[provider], pair)
            counts[provider][status[provider]] += 1
        left, right = (status[p] in {"exact", "nameOnly"} for p in PROVIDERS)
        label = {(True, True): "both", (True, False): "onlyGraphify",
                 (False, True): "onlyCodeTree", (False, False): "neither"}[left, right]
        parity[label] += 1
        signature = tuple(status.values())
        if len(set(signature)) > 1 or label == "neither":
            if sampled[signature] >= 5:
                continue
            sampled[signature] += 1
            examples[label].append({"pair": pair, "siteLines": lines[:5], **status})
    return {"sourceSites": sum(map(len, pairs.values())), "directedPairs": len(pairs),
            "providers": counts, "exactOrUniqueName": parity, "examples": examples}


def audit(source, evidence, scanner):
    """
    Verify the input fingerprint and audit only files with byte hashes in both exports.

    Raise ValueError for stale source, incomplete paired output or a changed key count.
    """
    report = json.loads((evidence / "report.json").read_bytes())
    if fingerprint(source) != report["input"]:
        raise ValueError(f"Input changed in {source}")
    keys = {}
    for provider in PROVIDERS:
        raw = json.loads((evidence / f"{provider}.keys.json").read_bytes())
        keys[provider] = {k: set(v) for k, v in raw.items()}
        for field, count in (("calls", "anchoredCallPairs"), ("anchors", "anchors"), ("files", "sourceFiles")):
            if len(keys[provider][field]) != report[provider][count]:
                raise ValueError(f"Inconsistent {provider} {field} keys")
    common = keys["graphify"]["files"] & keys["code-tree"]["files"]
    pairs = {}
    coverage = Counter()
    for file in sorted(source.rglob("*" + scanner.suffix)):
        if file.is_symlink() or not file.is_file():
            continue
        path = file.relative_to(source).as_posix()
        data = file.read_bytes()
        if digest((path, sha256(data).hexdigest())) not in common:
            coverage["outsideSharedInput"] += 1
            continue
        found = scanner.scan(path, data)
        if found is None:
            coverage["parseErrors"] += 1
            continue
        coverage["parsedFiles"] += 1
        coverage["filesWithPairs"] += bool(found)
        pairs.update(found)
    return {"input": report["input"], "coverage": coverage, **summarize(keys, pairs)}


def main():
    """
    Print a JSON audit for four benchmark scopes, excluding repository source text.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("research", type=Path)
    parser.add_argument("scopes", type=Path)
    args = parser.parse_args()
    result = {}
    for alias, (folder, suffix, grammar) in SCOPES.items():
        result[alias] = audit(args.research / folder, args.scopes / alias, Controls(suffix, grammar))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
