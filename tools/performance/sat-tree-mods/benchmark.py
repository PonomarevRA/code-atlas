"""Compare native Code Atlas policy, Glucose and the existing research SAT-tree."""

import argparse
from collections import Counter
from dataclasses import asdict
from hashlib import sha256
import json
from math import ceil
from pathlib import Path
import platform
from random import Random
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from types import SimpleNamespace

ATLAS = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ATLAS))

import pysat
from pysat.solvers import Glucose42

from atlas.mod_store import ModStore
from manifest_rules import (
    compile_rules, native_check, pinned_catalog, read_catalog, request_rules, write_overlays,
)


SCENARIOS = (
    ("all-bundled-source", False, None, (), True),
    ("python-stack", False, {"language-python", "framework-fastapi", "framework-fastmcp"}, (), True),
    ("fastapi-python-off", False, {"framework-fastapi"}, (), False),
    ("all-except-python", False, None, ("language-python",), False),
    ("nunit-csharp-off", False, {"framework-nunit"}, (), False),
    ("python-provider-collision", True, {"language-python", "bench-python-provider"}, (), False),
    ("nunit-provider-collision", True,
     {"language-csharp", "framework-nunit", "bench-nunit-provider"}, (), False),
    ("two-provider-collisions", True, None, (), False),
)


def measured(call):
    """Return the call result and elapsed wall time in nanoseconds."""
    start = perf_counter_ns()
    result = call()
    return result, perf_counter_ns() - start


def glucose(clauses):
    """Run one fresh conventional CDCL solve and extract its model when present."""
    with Glucose42(bootstrap_with=clauses) as solver:
        if solver.solve():
            return True, solver.get_model()
        return False, None


def gated_cnf(variables, clauses):
    """Add one assumption selector per clause for source-level Glucose explanations."""
    tags = tuple(range(variables + 1, variables + len(clauses) + 1))
    return tags, [(-tag, *clause) for tag, clause in zip(tags, clauses, strict=True)]


def glucose_explain(gated):
    """Solve with assumption selectors and translate the core to original row indices."""
    tags, clauses = gated
    with Glucose42(bootstrap_with=clauses) as solver:
        if solver.solve(assumptions=tags):
            return None
        first = tags[0]
        return sorted(tag - first for tag in solver.get_core())


def native_witness(catalogue, requested, rules, pins):
    """Run Atlas and enrich its first conflict with one directly violated source rule."""
    report = native_check(catalogue, requested)
    requests = {rule.clause[0]: index for index, rule in enumerate(pins, len(rules))}
    for index, rule in enumerate(rules):
        if "diagnostic" in report and rule.detail != report["diagnostic"]:
            continue
        if "dropped" in report and rule.kind != "dependency":
            continue
        if all(-literal in requests for literal in rule.clause):
            return sorted({index, *(requests[-literal] for literal in rule.clause)})
    raise AssertionError(f"No source witness for {report}")


def summary(samples):
    """Retain samples and compute the median and nearest-rank p95 in microseconds."""
    return {
        "samples_ns": samples,
        "median_us": median(samples) / 1000,
        "p95_us": sorted(samples)[ceil(len(samples) * .95) - 1] / 1000,
    }


def horn_conflict(clauses):
    """Check a source core independently by computing the least Horn model."""
    implications = []
    for clause in clauses:
        positive = [literal for literal in clause if literal > 0]
        if len(positive) > 1:
            raise ValueError("This independent verifier requires Horn clauses")
        premises = {-literal for literal in clause if literal < 0}
        conclusion = positive[0] if positive else None
        implications.append((premises, conclusion))
    enabled = set()
    while True:
        previous_size = len(enabled)
        for premises, conclusion in implications:
            if premises <= enabled:
                if conclusion is None:
                    return True
                enabled.add(conclusion)
        if len(enabled) == previous_size:
            return False


def explain(rules, indexes):
    """Independently check that the source core is UNSAT and inclusion-minimal."""
    if not indexes or sorted(set(indexes)) != indexes or not 0 <= indexes[0] <= indexes[-1] < len(rules):
        raise AssertionError(f"Invalid core indices: {indexes}")
    clauses = [rules[index].clause for index in indexes]
    if not horn_conflict(clauses):
        raise AssertionError("Source explanation is SAT")
    minimal = all(not horn_conflict(clauses[:index] + clauses[index + 1:]) for index in range(len(clauses)))
    refs = {source for index in indexes for source in rules[index].sources}
    return {"rule_indexes": indexes, "constraints": len(indexes), "manifest_fields": len(refs),
            "inclusion_minimal": minimal}


def tree_leaves(tree):
    """Return the original clause indices that support the derived empty clause."""
    return sorted({row["input_index"] for row in tree["row_proof"] if "input_index" in row})


def verify_outputs(instance, rules, expected, outcomes, verify_proof, validate_model):
    """Check complete SAT models, the independent tree proof and all source explanations."""
    regular, tree = outcomes["glucose"], outcomes["sat-tree"]
    if regular[0] != expected:
        raise AssertionError("Glucose and the declared scenario disagree")
    if expected:
        model = {abs(literal): literal > 0 for literal in regular[1]}
        validate_model(instance.clauses, [int(model[i]) for i in range(1, instance.variables + 1)])
        if tree["status"] != "SAT_MODEL_VERIFIED" or len(tree["assignment"]) != instance.variables:
            raise AssertionError("SAT-tree did not recover a complete model")
        validate_model(instance.clauses, tree["assignment"])
        return {}
    if tree["status"] != "UNSAT_PROOF":
        raise AssertionError(f"SAT-tree failed to close the case: {tree['status']}")
    verify_proof(instance.variables, instance.clauses, tree)
    return {
        "native-linked": explain(rules, outcomes["native-linked"]),
        "glucose-core": explain(rules, outcomes["glucose-core"]),
        "sat-tree": {**explain(rules, tree_leaves(tree)), "proof_rows": len(tree["row_proof"])},
    }


def clause_order_check(instance, rules, solve_tree, verify_proof):
    """Test the two-provider result against 32 seeded shuffles of the same formula."""
    generator = Random(42)
    indexes = list(range(len(rules)))
    counts = {"glucose-core": Counter(), "sat-tree": Counter()}
    for _ in range(32):
        generator.shuffle(indexes)
        clauses = tuple(instance.clauses[index] for index in indexes)
        shuffled_rules = [rules[index] for index in indexes]
        tags = gated_cnf(instance.variables, clauses)
        core = glucose_explain(tags)
        tree = solve_tree(SimpleNamespace(variables=instance.variables, clauses=clauses), core_seconds=2)
        verify_proof(instance.variables, clauses, tree)
        for name, indices in (("glucose-core", core), ("sat-tree", tree_leaves(tree))):
            evidence = explain(shuffled_rules, indices)
            counts[name][evidence["constraints"]] += 1
    return {name: dict(sorted(count.items())) for name, count in counts.items()}


def time_calls(calls, repeats):
    """Warm once, then rotate calls reproducibly to reduce order effects."""
    outputs = {name: call() for name, call in calls.items()}
    samples = {name: [] for name in calls}
    order = list(calls)
    generator = Random(42)
    for _ in range(repeats):
        generator.shuffle(order)
        for name in order:
            outputs[name], elapsed = measured(calls[name])
            samples[name].append(elapsed)
    return outputs, {name: summary(times) for name, times in samples.items()}


def run_case(store, items, common, scenario, repeats, solve_tree, verify_proof, validate_model):
    """Time one fixed activation request and save enough inputs to replay its proof."""
    name, augmented, explicit, excluded, expected = scenario
    numbers, policy = common
    requested = set(items if explicit is None else explicit).difference(excluded)
    if not requested <= items.keys() or not set(excluded) <= items.keys():
        raise ValueError(f"Scenario {name} references a missing package")
    catalogue = pinned_catalog(items, requested)
    store.state_path.write_text(json.dumps(catalogue.settings), encoding="utf-8")
    pins = request_rules(numbers, requested)
    rules = policy + pins
    clauses = tuple(rule.clause for rule in rules)
    instance = SimpleNamespace(variables=len(numbers), clauses=clauses)
    gated, gate_ns = measured(lambda: gated_cnf(len(numbers), clauses))

    reference = native_check(store, requested)
    cached = native_check(catalogue, requested)
    if reference != cached or cached["accepted"] != expected:
        raise AssertionError(f"Disk and preloaded Atlas validation disagree for {name}: {reference}, {cached}")
    calls = {
        "native-policy": lambda: native_check(catalogue, requested),
        "native-warm-store": lambda: native_check(store, requested),
        "glucose": lambda: glucose(clauses),
        "sat-tree": lambda: solve_tree(instance, core_seconds=2),
    }
    if not expected:
        calls["glucose-core"] = lambda: glucose_explain(gated)
        calls["native-linked"] = lambda: native_witness(catalogue, requested, policy, pins)
    outputs, timings = time_calls(calls, repeats)
    if any(outputs[key] != cached for key in ("native-policy", "native-warm-store")):
        raise AssertionError(f"Native result changed during {name}")
    details = verify_outputs(instance, rules, expected, outputs, verify_proof, validate_model)
    result = {
        "case": name, "augmented": augmented, "variables": numbers,
        "requested": sorted(requested), "rules": [asdict(rule) for rule in rules],
        "native": cached, "status": "SAT" if expected else "UNSAT",
        "timings": timings, "glucose_gate_setup_ns": gate_ns,
        "explanations": details, "tree": outputs["sat-tree"],
    }
    if name == "two-provider-collisions":
        result["clause_order_check"] = clause_order_check(instance, rules, solve_tree, verify_proof)
    return result


def run(research, repeats):
    """Use the existing research solver and load real manifests through the host."""
    sys.path.insert(0, str(research / "experiments"))
    from check_resolution_frontier import verify_resolution_frontier
    from recover_sat_solutions import validate_model
    from sat_tree_stage import solve_sat_tree

    results, data = [], {}
    with TemporaryDirectory(prefix="atlas-sat-tree-") as temporary:
        root = Path(temporary)
        for augmented in (False, True):
            store = ModStore(root, ATLAS / "mods")
            if augmented:
                store.state_path.unlink()
                write_overlays(root, items)
            inventory, load_ns = measured(lambda: read_catalog(store))
            items, total = inventory
            numbers = {identifier: index for index, identifier in enumerate(items, 1)}
            rules, compile_ns = measured(lambda: compile_rules(items, numbers))
            data["augmented" if augmented else "bundled"] = {
                "catalog_count": total, "source_count": len(items), "policy_clauses": len(rules),
                "cold_manifest_load_ns": load_ns, "cnf_policy_compile_ns": compile_ns,
                "manifest_sha256": {
                    identifier: sha256((item["root"] / "mod.json").read_bytes()).hexdigest()
                    for identifier, item in items.items()
                },
            }
            for scenario in SCENARIOS:
                if scenario[1] != augmented:
                    continue
                results.append(run_case(store, items, (numbers, rules), scenario, repeats,
                                        solve_sat_tree, verify_resolution_frontier, validate_model))
    sources = [ATLAS / "atlas" / f"{name}.py" for name in
               ("mod_analysis", "mod_auto_activation", "mod_store")]
    sources.extend(research / "experiments" / f"{name}.py" for name in
                   ("sat_tree_stage", "check_resolution_frontier", "resolution_frontier"))
    return {
        "python": platform.python_version(), "machine": platform.machine(),
        "platform": platform.platform(), "pysat": pysat.__version__, "repeats": repeats,
        "implementation_sha256": {path.name: sha256(path.read_bytes()).hexdigest() for path in sources},
        "catalogs": data, "results": results,
    }


def main():
    """Write the complete benchmark protocol to the requested JSON path."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--research", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=80)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    report = run(args.research.resolve(), args.repeats)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
