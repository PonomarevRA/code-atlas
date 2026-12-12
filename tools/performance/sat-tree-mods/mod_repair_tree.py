"""Exact tree projection and interface representations for mod repair."""

from dataclasses import dataclass
from itertools import combinations

from check_demand_rows import verify_row_proof
from demand_rows import Row, back_substitute, clause_mask, mask_clause, proof_rows
from resolution_frontier import FrontierSpace
from sat_group_merge import MergeWork, eliminate_one
from sat_tree_stage import primal_graph, remove_bag


def project_base(variables, clauses, protected):
    """Project budget-independent variables once, retaining the original proof roots."""
    graph = primal_graph(variables, clauses)
    space = FrontierSpace(variables, 50_000)
    work = MergeWork(float("inf"), 50_000, 4)
    history = []
    for index, clause in enumerate(clauses):
        space.insert(Row(clause_mask(clause), input_index=index))
    while space.active and 0 not in space.active.values():
        variable = projection_pivot(graph, space, protected, 50_000 - work.pairs)
        if variable is None:
            break
        remove_bag(graph, variable)
        step, _ = eliminate_one(space, variable, work)
        history.append(step)

    active = sorted(space.active)
    residual = tuple(mask_clause(space.rows[index].mask) for index in active)
    return space, history, active, residual


def projection_pivot(graph, space, protected, remaining_pairs):
    """Apply the tree's minimum-fill priorities only to unprotected pivots."""
    candidates = []
    for variable, neighbors in graph.items():
        if variable + 1 in protected or len(neighbors) > 4:
            continue
        pairs = len(space.incidence[2 * variable]) * len(space.incidence[2 * variable + 1])
        if pairs > remaining_pairs or len(space.rows) + pairs > space.row_limit:
            continue
        fill = sum(v not in graph[u] for u, v in combinations(neighbors, 2))
        candidates.append((fill, len(neighbors), pairs, variable))
    return min(candidates)[-1] if candidates else None


def recover_residual(space, history, enabled, clauses):
    """Seed the existing reverse projection with the residual Glucose model."""
    eliminated = {variable for variable, _ in history}
    steps = list(history)
    for variable in range(space.variables):
        if variable in eliminated:
            continue
        number = variable + 1
        literal = number if number in enabled else -number
        index = len(space.rows)
        space.rows.append(Row(clause_mask((literal,))))
        steps.append((variable, (index,)))
    assignment = back_substitute(space, steps, clauses)
    return [i for i, bit in enumerate(assignment, 1) if bit]


def lift_residual_core(space, roots, residual, original_count, budgets, core):
    """Lift residual assumption leaves to manifest rules while retaining the budget."""
    hard = [i for i in core if i < len(residual)]
    budget_offsets = [i - len(residual) for i in core if i >= len(residual)]
    traces = [proof_rows(space, roots[i])[0] for i in hard]
    leaves = {row["input_index"] for trace in traces for row in trace if "input_index" in row}
    leaves.update(original_count + offset for offset in budget_offsets)
    return {"core": sorted(leaves), "traces": traces,
            "residual_core": [residual[i] for i in hard],
            "residual_budget": [budgets[i] for i in budget_offsets]}


def check_lift(clauses, budgets, result, unit_conflict):
    """Check each lifted implication and prove the residual core contradictory."""
    for trace, residual in zip(result["traces"], result["residual_core"], strict=True):
        verify_row_proof(clauses, trace)
        if set(trace[-1]["clause"]) != set(residual):
            raise AssertionError("Projection trace ends at another clause")
    if result["residual_budget"] != list(budgets):
        raise AssertionError("Residual proof used a different budget")
    if not unit_conflict(result["residual_core"] + result["residual_budget"]):
        raise AssertionError("Expected a unit-refutable residual in this benchmark")


def project_mask(source_scope, target_scope, mask):
    """Remap a bit pattern from a scope to one of its subsets."""
    projected = 0
    for index, variable in enumerate(target_scope):
        if mask & (1 << source_scope.index(variable)):
            projected |= 1 << index
    return projected


def polynomial(values):
    """Recover exact integer multilinear coefficients by Möbius inversion."""
    coefficients = list(values)
    for axis in range((len(values) - 1).bit_length()):
        bit = 1 << axis
        for mask in range(len(coefficients)):
            if mask & bit:
                coefficients[mask] -= coefficients[mask ^ bit]
    return tuple((mask, value) for mask, value in enumerate(coefficients) if value)


@dataclass(frozen=True)
class Factor:
    """Dense costs or two sparse polynomials for finite cost and infeasibility."""

    scope: tuple
    dense: tuple | None
    coordinates: tuple | None = None

    def cost(self, mask):
        """Return an exact nonnegative cost or None for infeasibility."""
        if self.dense is not None:
            return self.dense[mask]
        a, b = self.coordinates
        violation = sum(value for term, value in b if term & mask == term)
        if violation:
            return None
        return sum(value for term, value in a if term & mask == term)

    def slots(self):
        """Count table values or explicit pairs of monomial mask and coefficient."""
        if self.dense is not None:
            return len(self.dense)
        return 2 * sum(len(terms) for terms in self.coordinates)


def message(scope, values, algebraic):
    """Retain exact sparse polynomials only when their stored payload is smaller."""
    dense = Factor(scope, tuple(values))
    if not algebraic:
        return dense
    cost = polynomial([value if value is not None else 0 for value in values])
    violation = polynomial([int(value is None) for value in values])
    compressed = Factor(scope, None, (cost, violation))
    return compressed if compressed.slots() < dense.slots() else dense


def make_factors(clauses, preferred):
    """Build hard compatibility and unit switch-cost factors on their own scopes."""
    factors = []
    for clause in clauses:
        scope = tuple(sorted({abs(literal) for literal in clause}))
        values = []
        for mask in range(1 << len(scope)):
            valid = any(bool(mask & (1 << scope.index(abs(lit)))) == (lit > 0) for lit in clause)
            values.append(0 if valid else None)
        factors.append(Factor(scope, tuple(values)))
    for variable, bit in sorted(preferred.items()):
        factors.append(Factor((variable,), (int(bit), int(not bit))))
    return factors


def merge_bag(variable, bucket, algebraic):
    """Send minimum compatible cost per interface state and retain choices for recovery."""
    interface = tuple(sorted({v for factor in bucket for v in factor.scope} - {variable}))
    bag = (*interface, variable)
    values, choices = [], []
    for boundary in range(1 << len(interface)):
        best = None
        choice = 0
        for bit in (0, 1):
            pattern = boundary | (bit << len(interface))
            total = 0
            for factor in bucket:
                cost = factor.cost(project_mask(bag, factor.scope, pattern))
                if cost is None:
                    break
                total += cost
            else:
                if best is None or total < best:
                    best, choice = total, bit
        values.append(best)
        choices.append(choice)
    return message(interface, values, algebraic), choices


def min_fill(variables, factors):
    """Compute one shared order from hard/cost factor scopes for both representations."""
    graph = {variable: set() for variable in variables}
    for factor in factors:
        for left, right in combinations(factor.scope, 2):
            graph[left].add(right)
            graph[right].add(left)
    order = []
    while graph:
        def score(variable):
            """Prefer fewer fill edges, then a smaller interface and stable ID."""
            neighbors = graph[variable]
            fill = sum(v not in graph[u] for u, v in combinations(neighbors, 2))
            return fill, len(neighbors), variable
        variable = min(graph, key=score)
        remove_bag(graph, variable)
        order.append(variable)
    return order


def optimize_messages(factors, order, algebraic):
    """Solve by exact min-cost elimination over local interfaces and recover one optimum."""
    active = list(factors)
    steps, records = [], []
    for variable in order:
        bucket = [factor for factor in active if variable in factor.scope]
        active = [factor for factor in active if variable not in factor.scope]
        outgoing, choices = merge_bag(variable, bucket, algebraic)
        active.append(outgoing)
        steps.append((variable, outgoing.scope, choices))
        records.append({"variable": variable, "scope": outgoing.scope, "dense_cells": len(choices),
                        "slots": outgoing.slots(), "factor": outgoing})
    costs = [factor.cost(0) for factor in active]
    if None in costs:
        raise AssertionError("The repair instance has no compatible model")
    assignment = {}
    for variable, scope, choices in reversed(steps):
        mask = sum(1 << index for index, sibling in enumerate(scope) if assignment[sibling])
        assignment[variable] = choices[mask]
    return {"optimum": sum(costs), "active": sorted(v for v, bit in assignment.items() if bit),
            "messages": records}


def check_messages(dense, algebraic, maximum_budget):
    """Check all local cells and the norm-zero predicate at every tested budget."""
    for left, right in zip(dense["messages"], algebraic["messages"], strict=True):
        keys = ("variable", "scope", "dense_cells")
        if any(left[key] != right[key] for key in keys):
            raise AssertionError("The two representations produced different messages")
        original, factor = left["factor"], right["factor"]
        for mask in range(left["dense_cells"]):
            value = original.cost(mask)
            translated = factor.cost(mask)
            if translated != value:
                raise AssertionError("Algebraic factor changed a local cost")
            for budget in range(maximum_budget + 1):
                a = max(0, translated - budget) if translated is not None else 0
                b = int(translated is None)
                if (a * a + b * b == 0) != (value is not None and value <= budget):
                    raise AssertionError("The sum of squares changed budget feasibility")
