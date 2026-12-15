"""Summarize measured changes for both CI providers without copying source excerpts."""

from collections import Counter
import re


def finding_priority(finding):
    """Use the first ten GitHub slots for regressions and major issues before minor hints."""
    rule = finding["check_name"]
    location = finding["location"]
    return (not rule.endswith("-regression"), finding["severity"] != "major",
            location["path"], location["lines"]["begin"], rule)


def summarize(files, methods, supported, analyzed, findings, threshold):
    """Count only measured pairs in score comparisons and keep incomplete coverage explicit."""
    reasons = Counter(row["reason"] for row in files if row["reason"])
    reasons["ambiguous-identity"] = sum(row["analysis"] == "partial" for row in files)
    kinds = Counter(item["kind"] for item in methods)
    statuses = Counter(item["afterReadabilityStatus"] for item in methods)
    result = {
        "changedFiles": len(files), "supportedFiles": supported, "analyzedFiles": analyzed,
        "skippedFiles": len(files) - analyzed, "changedMethods": len(methods),
        "comparedMethods": kinds["modified"], "addedMethods": kinds["added"],
        "removedMethods": kinds["removed"], "notApplicableMethods": statuses["not-applicable"],
        "unknownMethods": statuses["unavailable"], "findingCount": len(findings),
        "fileReasons": {key: count for key, count in sorted(reasons.items()) if count},
    }
    for metric in ("readability", "documentation"):
        deltas = [row["delta"][metric] for row in methods if row["delta"][metric] is not None]
        result[metric + "Compared"] = len(deltas)
        result[metric + "Regressions"] = sum(delta <= -threshold for delta in deltas)
        result[metric + "Improvements"] = sum(delta >= threshold for delta in deltas)
    return result


def _score_pair(method, metric):
    """Display before/after points only when both sides were scored."""
    if method["delta"][metric] is None:
        return "—"
    return f"{method['before'][metric]:g} → {method['after'][metric]:g}"


def _regressions(methods, threshold):
    """Show up to ten largest drops at HEAD declarations, independent of inline eligibility."""
    ranked = []
    for index, method in enumerate(methods):
        delta = method["delta"]
        worst = min(delta["readability"] or 0, delta["documentation"] or 0)
        if worst <= -threshold:
            ranked.append((worst, index))
    if not ranked:
        return []
    lines = ["", "### Largest score drops", "",
             "| HEAD declaration | Readability | Documentation |",
             "| --- | ---: | ---: |"]
    for _, index in sorted(ranked)[:10]:
        method = methods[index]
        # Never pass Markdown syntax, mentions or HTML supplied by a PR to the job summary.
        path = method["file"]
        if not re.fullmatch(r"[\w./ -]{1,180}", path):
            path = "path in JSON"
        where = f"{path}:{method['afterLine']}"
        lines.append(f"| `{where}` | {_score_pair(method, 'readability')} | {_score_pair(method, 'documentation')} |")
    if len(ranked) > 10:
        lines.append(f"\nSee `atlas-health.json` for all {len(ranked)} affected methods.")
    return lines


def markdown(report):
    """Render a bounded GFM summary with revision, coverage, metric denominators and evidence."""
    counts = report["summary"]
    threshold = report["minScoreDrop"]
    lines = [
        "## Atlas Health · advisory", "",
        f"Compared `{report['base'][:12]}` → `{report['head'][:12]}` using `{report['analyzerVersion']}`.",
        f"Coverage **{report['status']}** · {counts['analyzedFiles']} of {counts['supportedFiles']} supported "
        f"files analyzed ({counts['changedFiles']} changed).",
        "", f"Methods · {counts['addedMethods']} added, {counts['comparedMethods']} paired, "
        f"{counts['removedMethods']} removed. Findings · **{counts['findingCount']}**.",
    ]
    architecture = report.get("architecture", {})
    if architecture.get("status") in {"complete", "partial"}:
        lines += ["", f"Architecture coverage **{architecture['status']}** · "
                  f"**{architecture['newCount']}** new violations, "
                  f"{architecture['appliedExceptions']} applied exceptions, "
                  f"{len(architecture['unknownRules'])} unconfirmed rules."]
        for item in architecture["new"][:10]:
            lines.append(f"- `{item['ruleId']}` · {item['kind']} · see the witness in `atlas-health.json`")
    elif architecture.get("status") == "unknown":
        lines += ["", f"Architecture coverage **unknown** · `{architecture['reason']}`."]
    if not counts["supportedFiles"]:
        lines += ["", "**No supported files to assess in this diff.**"]
    elif not counts["changedMethods"]:
        lines += ["", "**No changed methods could be scored.**"]
    if counts["fileReasons"]:
        lines += ["", "Partial or skipped files", ""]
        for reason, count in counts["fileReasons"].items():
            lines.append(f"- `{reason}` · {count}")
    lines += ["", f"### Paired methods · threshold {threshold} points", "",
              "| Metric | Measured | Improved | Regressed |", "| --- | ---: | ---: | ---: |"]
    for metric in ("readability", "documentation"):
        lines.append(f"| {metric.title()} | {counts[metric+'Compared']} | "
                     f"{counts[metric+'Improvements']} | {counts[metric+'Regressions']} |")
    lines.extend(_regressions(report["methods"], threshold))
    lines += ["", f"Unknown readability on HEAD · {counts['unknownMethods']}. "
              "Graph-dependent H/O/T are unavailable. See `atlas-health.json` for per-file coverage."]
    return "\n".join(lines) + "\n"
