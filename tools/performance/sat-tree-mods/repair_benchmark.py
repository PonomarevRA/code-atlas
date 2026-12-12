"""Benchmark minimum-switch repair, tree/CDCL hybrid and exact polynomial messages."""

import argparse
from dataclasses import asdict
from itertools import combinations
import json
from pathlib import Path
import platform
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pysat
from pysat.solvers import Glucose42

from benchmark import ATLAS, gated_cnf, measured, time_calls
from manifest_rules import (
    Rule, compile_rules, native_check, read_catalog, write_overlays,
)
from atlas.mod_store import ModStore


PYTHON = {"language-python", "bench-python-provider"}
NUNIT = {"framework-nunit", "bench-nunit-provider"}
CASES = (("python", PYTHON, 1), ("nunit", NUNIT, 1), ("both", PYTHON | NUNIT, 2))


def make_request(items, policy, numbers, flexible):
    """Start all genuine source mods on, add requested providers, and pin the rest."""
    initial = {key for key in items if items[key]["origin"] == "bundled"} | flexible
    fixed = []
    for name, variable in numbers.items():
        if name not in flexible:
            on = name in initial
            fixed.append(Rule((variable if on else -variable,), "pinned", f"{name}={'on' if on else 'off'}"))
    preferred = {numbers[name]: name in initial for name in sorted(flexible)}
    return initial, tuple(policy) + tuple(fixed), preferred


def encode_budgets(preferred):
    """Encode each small switch budget by forbidding all sets of k+1 simultaneous changes."""
    unchanged = tuple(variable if on else -variable for variable, on in preferred.items())
    return [tuple(combinations(unchanged, budget + 1)) for budget in range(len(unchanged) + 1)]


def unit_conflict(clauses):
    """Independently recognize a contradiction by unit propagation alone."""
    remaining = [set(clause) for clause in clauses]
    while remaining:
        if any(not clause for clause in remaining):
            return True
        unit = next((next(iter(clause)) for clause in remaining if len(clause) == 1), None)
        if unit is None:
            return False
        remaining = [clause - {-unit} for clause in remaining if unit not in clause]
    return False


def glucose_incremental(variables, clauses, budgets):
    """Use one CDCL instance for every bound and return the last rejected source core."""
    tags, gated = gated_cnf(variables, clauses)
    first_control = variables + len(clauses) + 1
    controls = tuple(range(first_control, first_control + len(budgets)))
    for control, bounds in zip(controls, budgets, strict=True):
        gated.extend((-control, *clause) for clause in bounds)
    lower = None
    history = []
    with Glucose42(bootstrap_with=gated) as solver:
        for bound, control in enumerate(controls):
            if solver.solve(assumptions=(*tags, control)):
                model = [literal for literal in solver.get_model() if 0 < literal <= variables]
                return {"optimum": bound, "active": model, "lower": lower, "calls": history}
            core = set(solver.get_core())
            if control not in core:
                raise AssertionError("The base instance must admit a repair")
            # Glucose gates the whole budget as a group. Preserve it as one source fact.
            indexes = [i for i, tag in enumerate(tags) if tag in core]
            indexes.extend(range(len(clauses), len(clauses) + len(budgets[bound])))
            lower = {"core": indexes}
            history.append({"budget": bound, "unsat": True})
    raise AssertionError("Glucose did not return a repair")


def solve_hybrid(tree, variables, clauses, budgets, protected):
    """Project once, then reuse one Glucose instance across all switch budgets."""
    space, history, roots, residual = tree.project_base(variables, clauses, protected)
    result = glucose_incremental(variables, residual, budgets)
    if result["lower"] is not None:
        last = budgets[result["optimum"] - 1]
        result["lower"] = tree.lift_residual_core(
            space, roots, residual, len(clauses), last, result["lower"]["core"],
        )
    result["active"] = tree.recover_residual(space, history, set(result["active"]), clauses)
    result["projection"] = {"projected": len(history), "residual_clauses": len(residual),
                            "residual_variables": len({abs(lit) for clause in residual for lit in clause}),
                            "glucose_calls": result["optimum"] + 1}
    return result


def bounded_tree(variables, clauses, budgets, solve_bound):
    """Search increasing budgets and retain the proof of the last rejected bound."""
    lower = None
    for budget, encoded in enumerate(budgets):
        result = solve_bound(variables, clauses + encoded)
        if "active" in result:
            return {"optimum": budget, "active": result["active"], "lower": lower}
        lower = result
    raise AssertionError("Tree solver did not return a repair")


def native_tree(variables, clauses, solve):
    """Adapt the existing SAT-tree solver and keep the proof's original leaf IDs."""
    result = solve(SimpleNamespace(variables=variables, clauses=clauses), core_seconds=2)
    if result["status"] == "SAT_MODEL_VERIFIED":
        return {"active": [i for i, bit in enumerate(result["assignment"], 1) if bit]}
    if result["status"] != "UNSAT_PROOF":
        raise AssertionError(f"Unclosed SAT-tree query: {result['status']}")
    leaves = {row["input_index"] for row in result["row_proof"] if "input_index" in row}
    return {"core": sorted(leaves), "proof": result}


def explain_lower(rules, bounds, result):
    """Verify the core and count the source-level rules plus one budget condition."""
    clauses = tuple(rule.clause for rule in rules) + bounds
    indexes = result["core"]
    if sorted(set(indexes)) != indexes or any(not 0 <= index < len(clauses) for index in indexes):
        raise AssertionError("Invalid lower-bound source indices")
    if not unit_conflict([clauses[index] for index in indexes]):
        raise AssertionError("Independent unit replay did not refute the selected core")
    originals = [index for index in indexes if index < len(rules)]
    trimmed = list(originals)
    for index in originals:
        trial = [other for other in trimmed if other != index]
        if unit_conflict([rules[i].clause for i in trial] + list(bounds)):
            trimmed = trial
    raw = evidence(rules, originals)
    raw["budget_clauses_in_core"] = sum(index >= len(rules) for index in indexes)
    return {**raw, "grouped_trimmed": evidence(rules, trimmed), "unit_replay": "PASS"}


def evidence(rules, indexes):
    """Report the number of manifest fields and conditions with the budget grouped as one."""
    fields = {ref for index in indexes for ref in rules[index].sources}
    return {"conditions": len(indexes) + 1, "hard_rule_indexes": indexes,
            "manifest_fields": sorted((asdict(ref) for ref in fields), key=lambda ref: (ref["manifest"], ref["pointer"]))}


def disjoint_witness(rules, initial, movable):
    """Certify a lower bound from violated rules with disjoint movable variables."""
    used, indexes, groups = set(), [], []
    for index, rule in enumerate(rules):
        if any((abs(lit) in initial) == (lit > 0) for lit in rule.clause):
            continue
        support = {abs(lit) for lit in rule.clause} & movable
        if support and not used & support:
            used.update(support)
            indexes.append(index)
            groups.append(sorted(support))
    return {**evidence(rules, indexes), "lower_bound": len(groups), "disjoint_movable_groups": groups}


def message_stats(result):
    """Count interface cells, payload slots and maximum width without timing JSON conversion."""
    messages = result.pop("messages")
    interfaces = [message for message in messages if message["scope"]]
    return {"messages": len(messages), "nonempty_interfaces": len(interfaces),
            "max_width": max(len(message["scope"]) for message in messages),
            "interface_dense_cells": sum(message["dense_cells"] for message in interfaces),
            "interface_payload_slots": sum(message["slots"] for message in interfaces),
            "compressed_interfaces": sum(message["factor"].coordinates is not None for message in interfaces),
            "compressed_nonzero_interfaces": sum(message["factor"].coordinates is not None
                                                 and message["slots"] > 0 for message in interfaces)}


def verify_repairs(outputs, store, items, numbers, initial, preferred, rules, budgets, expected, tree):
    """Validate all plans with Atlas and replay every last-rejected-bound certificate."""
    from check_resolution_frontier import verify_resolution_frontier

    names = {variable: name for name, variable in numbers.items()}
    clauses = tuple(rule.clause for rule in rules)
    last = budgets[expected - 1]
    for method, result in outputs.items():
        model = set(result["active"])
        count = sum((variable in model) != on for variable, on in preferred.items())
        if result["optimum"] != expected or count != expected:
            raise AssertionError(f"{method} returned the wrong switch count")
        if any(not any((abs(lit) in model) == (lit > 0) for lit in clause) for clause in clauses):
            raise AssertionError(f"{method} returned a model violating the original clauses")
        selected = {names[variable] for variable in model}
        pins = {name: item["fingerprint"] if name in selected else False for name, item in items.items()}
        pins["__autoAnalysisDisabled__"] = True
        store.state_path.write_text(json.dumps(pins), encoding="utf-8")
        if not native_check(store, selected)["accepted"]:
            raise AssertionError(f"Atlas rejected the {method} repair")
        result["changes"] = sorted(initial ^ selected)
        if "lower" in result:
            lower = result["lower"]
            result["explanation"] = explain_lower(rules, last, lower)
        if method == "sat-tree":
            verify_resolution_frontier(len(numbers), clauses + last, lower["proof"])
        elif method == "hybrid":
            tree.check_lift(clauses, last, lower, unit_conflict)


def run_case(store, items, numbers, policy, scenario, solvers, repeats):
    """Compare five exact variants on one predeclared activation repair request."""
    name, flexible, expected = scenario
    solve_sat_tree, tree = solvers
    initial, rules, preferred = make_request(items, policy, numbers, flexible)
    clauses = tuple(rule.clause for rule in rules)
    count = len(numbers)
    budgets, budget_ns = measured(lambda: encode_budgets(preferred))
    factors, factor_ns = measured(lambda: tree.make_factors(clauses, preferred))
    order, order_ns = measured(lambda: tree.min_fill(numbers.values(), factors))

    calls = {
        "glucose": lambda: glucose_incremental(count, clauses, budgets),
        "sat-tree": lambda: bounded_tree(count, clauses, budgets,
                                        lambda nvars, cnf: native_tree(nvars, cnf, solve_sat_tree)),
        "hybrid": lambda: solve_hybrid(tree, count, clauses, budgets, preferred),
        "dense": lambda: tree.optimize_messages(factors, order, False),
        "squares": lambda: tree.optimize_messages(factors, order, True),
    }
    outputs, timings = time_calls(calls, repeats)
    verify_repairs(outputs, store, items, numbers, initial, preferred, rules, budgets, expected, tree)
    tree.check_messages(outputs["dense"], outputs["squares"], len(preferred))
    for method in ("dense", "squares"):
        outputs[method]["comparison"] = message_stats(outputs[method])
    direct = disjoint_witness(rules, {numbers[mod] for mod in initial}, set(preferred))
    if direct["lower_bound"] != expected:
        raise AssertionError("The disjoint-conflict witness did not certify the expected optimum")
    return {"case": name, "variables": numbers, "candidate_switches": sorted(flexible),
            "initial_on": sorted(initial), "rules": [asdict(rule) for rule in rules],
            "budget_clauses": budgets, "order": order,
            "setup_ns": {"budgets": budget_ns, "factors": factor_ns, "order": order_ns},
            "disjoint_lower_bound": direct, "results": outputs, "timings": timings}


def run(research, repeats):
    """Load the reference checkout manifests and run the repair comparison."""
    sys.path.insert(0, str(research / "experiments"))
    import mod_repair_tree
    from sat_tree_stage import solve_sat_tree

    with TemporaryDirectory(prefix="atlas-sat-tree-repair-") as directory:
        root = Path(directory)
        store = ModStore(root, ATLAS / "mods")
        genuine, total = read_catalog(store)
        write_overlays(root, genuine)
        items, _ = read_catalog(store)
        numbers = {identifier: i for i, identifier in enumerate(items, 1)}
        policy = compile_rules(items, numbers)
        cases = [run_case(store, items, numbers, policy, scenario, (solve_sat_tree, mod_repair_tree), repeats)
                 for scenario in CASES]
    return {"bundled_manifests": total, "pysat": pysat.__version__, "python": platform.python_version(),
            "repeats": repeats, "cases": cases}


def main():
    """Write an inspectable protocol for all repair scenarios."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--research", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=120)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    results = run(args.research.resolve(), args.repeats)
    args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
