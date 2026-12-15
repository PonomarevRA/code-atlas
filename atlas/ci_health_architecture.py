"""Compare static dependencies in two immutable Git trees using one base policy."""

from hashlib import sha256

from . import ci_health_git as git
from .architecture_baseline import compare_baseline, create_baseline
from .architecture_engine import evaluate
from .architecture_facts import EXCLUDED, MAX_BYTES, MAX_FILES, extract_declarations, fingerprint, select_layers
from .architecture_rules import ANALYZER, Rules


_POLICY = "architecture-rules.json"
_POLICY_BYTES = 256 * 1024


def _policy(repo, base):
    """Only a regular file from the diff base may opt in or grant an exception."""
    item = next(git.tree_blobs(repo, base, _POLICY), None)
    if item is None:
        return None
    path, blob = item
    if path != _POLICY or blob is None or blob[1] > _POLICY_BYTES:
        raise ValueError("Invalid policy blob")
    return Rules.model_validate_json(git.read_blob(repo, blob[0]))


def _inventory(repo, revision, exclusions):
    """Use the same exclusions as working-tree capture without following links."""
    blobs, reasons = {}, set()
    exclusions = set(exclusions)
    for path, blob in git.tree_blobs(repo, revision):
        if path is None:
            reasons.add("unsupported-path")
            continue
        parts = path.split("/")
        if EXCLUDED.intersection(parts[:-1]) or any(
                "/".join(parts[:end]) in exclusions for end in range(1, len(parts) + 1)):
            continue
        if blob is None:
            reasons.add("non-regular-entry")
            continue
        if len(blobs) >= MAX_FILES:
            reasons.add("inventory-limit")
            break
        blobs[path] = blob
    return blobs, sorted(reasons)


def _sources(repo, blobs, layers):
    """Load only layer members. Keep every unreadable member visible to the engine."""
    selected = sorted(set().union(*layers.values()))
    accepted, sources, errors = {}, {}, {}
    remaining = MAX_BYTES
    for path in selected:
        _, size = blobs[path]
        if size > min(remaining, git.MAX_BLOB_BYTES):
            errors[path] = "source-byte-limit"
            continue
        accepted[path] = blobs[path]
        remaining -= size
    contents = git.read_batch(repo, accepted.values(), MAX_BYTES)
    for path, content in zip(accepted, contents, strict=True):
        try:
            text = content.decode("utf-8-sig")
        except UnicodeError:
            errors[path] = "invalid-utf8"
            continue
        sources[path] = {"text": text, "sourceByteHash": sha256(content).hexdigest()}
    return sources, errors


def _evaluate(repo, revision, config):
    """No mutable project ownership or snapshot data participates in a Git check."""
    blobs, reasons = _inventory(repo, revision, config.exclude)
    files = sorted(blobs)
    layers, layer_reasons = select_layers(config, files, None)
    sources, errors = _sources(repo, blobs, layers)
    edges, completeness = extract_declarations(files, sources, config, "git-blob")
    facts = {
        "snapshotId": revision, "sourceKind": "git-blob", "sourceFingerprint": fingerprint(blobs),
        "analyzerVersion": ANALYZER, "sourceHashes": {p: s["sourceByteHash"] for p, s in sources.items()},
        "layers": layers, "layerReasons": layer_reasons, "inventoryReasons": reasons,
        "edges": edges, "completeness": completeness, "errors": errors,
        "limits": {"files": MAX_FILES, "bytes": MAX_BYTES},
    }
    return evaluate(config, facts)


def _comparison(before, after):
    """Compare only rules with complete evidence on both sides, including SCC identity."""
    unknown = set()
    for run in (before, after):
        for rule in run["rules"]:
            if rule["coverage"] != "complete" or rule["findingsTruncated"]:
                unknown.add(rule["ruleId"])
    if unknown:
        # An unsupported snapshot-only rule must not mask unrelated declaration checks.
        existing = {row["id"] for row in before["findings"]}
        new_ids = {row["id"] for row in after["findings"]
                   if row["ruleId"] not in unknown and row["id"] not in existing}
    else:
        new_ids = set(compare_baseline(after, create_baseline(before))["new"])
    return [row for row in after["findings"] if row["id"] in new_ids], sorted(unknown)


def _annotation(finding, additions):
    """Annotate a changed HEAD witness only, even if a cycle starts in an old file."""
    for edge in finding["path"]:
        path, line = edge["source"], edge["line"]
        if any(start <= line <= end for start, end in additions.get(path, ())):
            return {
                "check_name": "atlas-health.architecture-" + finding["kind"],
                "description": f"New {finding['kind']} dependency under rule {finding['ruleId']} ({edge['relation']}).",
                "severity": "major", "fingerprint": finding["id"],
                "location": {"path": path, "lines": {"begin": line}},
            }
    return None


def _manifest_ranges(repo, findings, manifests):
    """Manifests have no method scores. Compute their diffs only for new evidence."""
    witnesses = {edge["source"] for item in findings for edge in item["path"]}
    ranges = {}
    for path in sorted(witnesses.intersection(manifests)):
        change = manifests[path]
        if not change.before_blob:
            ranges[path] = [(1, git.MAX_BLOB_BYTES)]
        elif git.blob_size(repo, change.before_blob) <= git.MAX_BLOB_BYTES:
            # Both sides exist, so line_ranges computes the patch from the object IDs.
            _, ranges[path] = git.line_ranges(repo, change, b"", b"")
    return ranges


def architecture_delta(repo, base, head, additions, manifests):
    """Return an additive report and advisories. Incomplete comparisons never pass."""
    try:
        config = _policy(repo, base)
        if config is None:
            return {"status": "not-configured"}, []
        before = _evaluate(repo, base, config)
        after = _evaluate(repo, head, config)
        findings, unknown = _comparison(before, after)
        additions = {**additions, **_manifest_ranges(repo, findings, manifests)}
    except git.GitInputError:
        return {"status": "unknown", "reason": "git-objects-unavailable-or-budget"}, []
    except ValueError:
        return {"status": "unknown", "reason": "invalid-base-policy-or-evidence"}, []

    violations, annotations = [], []
    for item in findings:
        notice = _annotation(item, additions)
        if notice:
            annotations.append(notice)
        violations.append({
            "id": item["id"], "ruleId": item["ruleId"], "kind": item["kind"],
            "witness": [{key: edge[key] for key in ("source", "target", "relation", "line")}
                        for edge in item["path"][:16]],
            "truncated": len(item["path"]) > 16,
        })
    return {
        "status": "partial" if unknown else "complete", "rulesFingerprint": after["rulesFingerprint"],
        "unknownRules": unknown, "new": violations, "newCount": len(violations),
        "appliedExceptions": sum(rule["appliedExceptions"] for rule in after["rules"]),
        "inlineCount": len(annotations),
    }, annotations
