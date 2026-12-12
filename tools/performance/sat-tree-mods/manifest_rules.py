"""Translate Code Atlas source-mod compatibility to CNF with manifest provenance."""

from dataclasses import dataclass
from itertools import chain, combinations
from pathlib import Path
import json

from atlas.mod_analysis import SOURCE_CAPABILITIES, _validate_providers, active_analysis_rules
from atlas.mod_store import ModError


OVERLAYS = (
    ("bench-python-provider", "language-python", "projectRules"),
    ("bench-nunit-provider", "framework-nunit", "testFrameworks"),
)


@dataclass(frozen=True)
class Source:
    """An exact JSON pointer in a genuine or reproducibly generated manifest."""

    manifest: str
    pointer: str
    value: str
    copied_from: str | None = None


@dataclass(frozen=True)
class Rule:
    """One Boolean clause and its source evidence or request setting."""

    clause: tuple[int, ...]
    kind: str
    detail: str
    sources: tuple[Source, ...] = ()


@dataclass(frozen=True)
class Catalog:
    """Provide the production validation path a preloaded catalogue and activation state."""

    items: list[dict]
    settings: dict

    def catalog(self, *, internal=False):
        """Expose validated entries without re-reading files during the policy timing."""
        return {"mods": self.items}

    def state(self):
        """Return exact version pins and the global auto policy."""
        return self.settings


def write_overlays(root, genuine):
    """Write two temporary mods containing genuine provider declarations."""
    for identifier, original, family in OVERLAYS:
        source = genuine[original]["manifest"]
        declaration = source["analysis"][family][0]
        manifest = {
            "id": identifier, "name": identifier, "version": "1",
            "apiVersion": 1, "requires": source["requires"],
            "analysis": {"apiVersion": 1, family: [declaration]},
        }
        folder = root / "mods" / identifier
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "mod.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def read_catalog(store):
    """Load all packages through ModStore and return source-analysis packages by ID."""
    data = store.catalog(internal=True)
    errors = [item["id"] for item in data["mods"] if item["status"] == "error"]
    if data["truncated"] or errors:
        raise ValueError(f"Incomplete fixture catalogue: {errors}")
    source = {}
    for item in data["mods"]:
        analysis = item["manifest"].get("analysis", {})
        if any(analysis.get(key) for key in SOURCE_CAPABILITIES):
            source[item["id"]] = item
    return dict(sorted(source.items())), len(data["mods"])


def source_ref(item, pointer, value):
    """Record where a field came from, including the original of a temporary copy."""
    mod_id = item["id"]
    if item["origin"] == "bundled":
        return Source(f"mods/{mod_id}/mod.json", pointer, value)
    original = next(original for overlay, original, _ in OVERLAYS if overlay == mod_id)
    return Source(f"generated:{mod_id}/mod.json", pointer, value, f"mods/{original}/mod.json")


def check_sources(rule, items):
    """Check that each compiled source pointer reaches its claimed value."""
    for source in rule.sources:
        identifier = Path(source.manifest).parent.name.removeprefix("generated:")
        target = json.loads((items[identifier]["root"] / "mod.json").read_text(encoding="utf-8"))
        for token in source.pointer.lstrip("/").split("/"):
            target = target[int(token)] if isinstance(target, list) else target[token]
        if target != source.value:
            raise AssertionError(f"Stale source reference: {source}")


def native_claims(item):
    """Project one validated package in the format consumed by Atlas's provider validator."""
    analysis = item["manifest"]["analysis"]
    return {
        family: [dict(rule, modId=item["id"]) for rule in analysis.get(family, [])]
        for family in SOURCE_CAPABILITIES
    }


def declarations(item):
    """Index the exact source fields for the two conflict types exercised by the pilot."""
    claims = {}
    analysis = item["manifest"]["analysis"]
    for i, rule in enumerate(analysis.get("projectRules", [])):
        for j, extension in enumerate(rule["extensions"]):
            path = f"/analysis/projectRules/{i}/extensions/{j}"
            claims.setdefault(("project", extension), []).append(source_ref(item, path, extension))
    for i, framework in enumerate(analysis.get("testFrameworks", [])):
        for j, annotation in enumerate(framework["annotationRules"]):
            path = f"/analysis/testFrameworks/{i}/annotationRules/{j}/name"
            name = annotation["name"]
            key = "annotation", framework["language"], name
            claims.setdefault(key, []).append(source_ref(item, path, name))
    return claims


def provider_error(left, right, claims):
    """Ask the unchanged Atlas validator what enabling this pair would report."""
    combined = claims[left]
    if left != right:
        combined = {family: combined[family] + claims[right][family] for family in combined}
    try:
        _validate_providers(combined)
    except ModError as error:
        return str(error)
    return None


def conflict_sources(left, right, error, fields):
    """Resolve the validator's first project/annotation error to the precise field pair."""
    lhs, rhs = fields[left], fields[right]
    for key in lhs.keys() & rhs.keys():
        label, value = key[0], key[-1]
        if error != f"Conflicting analysis {label} providers for {value}":
            continue
        if left == right and len(lhs[key]) > 1:
            return tuple(lhs[key][:2])
        if left != right:
            return lhs[key][0], rhs[key][0]
    raise ValueError(f"Provider conflict has no implemented source mapping: {left}, {right}: {error}")


def compile_rules(items, numbers):
    """Compile dependency implications and exact pairwise provider exclusions."""
    rules = []
    for identifier, item in items.items():
        for index, dependency in enumerate(item["manifest"]["requires"]):
            origin = source_ref(item, f"/requires/{index}", dependency)
            rules.append(Rule((-numbers[identifier], numbers[dependency]), "dependency",
                              f"{identifier} requires {dependency}", (origin,)))
    claims = {identifier: native_claims(item) for identifier, item in items.items()}
    fields = {identifier: declarations(item) for identifier, item in items.items()}
    forbidden = set()
    # Atlas checks pairs of declarations. One rejection per package pair
    # is enough for feasibility and supplies a concrete witness.
    for left, right in chain(zip(items, items), combinations(items, 2)):
        if left in forbidden or right in forbidden:
            continue
        error = provider_error(left, right, claims)
        if error is None:
            continue
        clause = tuple(-numbers[identifier] for identifier in dict.fromkeys((left, right)))
        origins = conflict_sources(left, right, error, fields)
        rules.append(Rule(clause, "provider", error, origins))
        if left == right:
            forbidden.add(left)
    for rule in rules:
        check_sources(rule, items)
    return tuple(rules)


def pinned_catalog(items, requested):
    """Build a manual request that sets every in-scope package on or off."""
    settings = {"__autoAnalysisDisabled__": True}
    entries = []
    for identifier, item in items.items():
        enabled = identifier in requested
        settings[identifier] = item["fingerprint"] if enabled else False
        entries.append(dict(item, enabled=enabled))
    return Catalog(entries, settings)


def native_check(catalog, requested):
    """Run production source-build checks and compare the selected and requested sets."""
    try:
        active = active_analysis_rules(catalog)
    except ModError as error:
        return {"accepted": False, "diagnostic": str(error), "outcome": "rejected-provider"}
    selected = {item["id"] for item in active["mods"]}
    return {"accepted": selected == requested, "dropped": sorted(requested - selected),
            "outcome": "complete" if selected == requested else "dropped-dependency"}


def request_rules(numbers, requested):
    """Encode the exact request and retain a label for each on/off choice."""
    return tuple(
        Rule((number,), "request", f"{identifier}=on")
        if identifier in requested else Rule((-number,), "request", f"{identifier}=off")
        for identifier, number in numbers.items()
    )
