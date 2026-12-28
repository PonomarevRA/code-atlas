"""Score Atlas C++ events and graph candidates against a fixed, hand-labelled sample."""

import argparse
import asyncio
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re

from scripts.cpp_semantics_mcp import collect, require


DATA = Path(__file__).resolve().parents[1] / "docs/engineering/cpp-semantics"


def callee(position):
    """Extract the outer call name, excluding similarly named receivers and nested calls."""
    prefix = position["expression"].split("(", 1)[0]
    return re.split(r"::|->|\.", prefix)[-1].split("<", 1)[0]


def verify_sources(corpus, root):
    """Verify every byte hash, definition, labelled UTF-8 span and local destination."""
    sources = {}
    for file, digest in corpus["sha256"].items():
        data = (root / file).read_bytes()
        require(sha256(data).hexdigest() == digest, "Source changed: " + file)
        sources[file] = data.splitlines()
    for item in corpus["positions"]:
        lines = sources[item["file"]]
        require((item["name"] + "(").encode() in lines[item["definition"] - 1], item)
        start = item["column"] - 1
        require(lines[item["line"] - 1].startswith(item["expression"].encode(), start), item)
        if item["expect"] == "local":
            target = item["target"]
            declaration = sources[target["file"]][target["line"] - 1]
            require((callee(item) + "(").encode() in declaration, item)


def exact_event(item, event):
    """Require one full source call at the annotated 1-based byte position."""
    return (event["kind"] == "call" and event["sourceExpression"] == item["expression"]
            and event["line"] == item["line"] == event["endLine"] and event["column"] == item["column"]
            and event["endColumn"] == item["column"] + len(item["expression"].encode()))


def classify_targets(ids, expected, nodes):
    """Distinguish absent, unmapped, incorrect and exact sets of candidate node IDs."""
    if not ids:
        return "Missing"
    if any(node_id not in nodes for node_id in ids):
        return "Unknown"
    for node_id in ids:
        node = nodes[node_id]
        if not expected or (node["file"], node["line"]) != (expected["file"], expected["line"]):
            return "Wrong"
    return "Match"


def measure_site(item, row, nodes):
    """Count events and candidate destinations separately, including negative controls."""
    owner = nodes[row["nodeId"]]
    require(owner["file"] == item["file"] and owner["line"] == item["definition"]
            and owner["label"].lstrip(".") == item["name"] + "()", "Mismatched position")
    require(row["analyzerVersion"] == "cpp-method-flow-v1", "Unexpected C++ analyser")
    counts = Counter(positions=1)
    parsed = row["flow"] == "parsed" and row["sourceStatus"] == "parsed"
    counts["parsed" if parsed else "unavailable"] += 1
    events = row["events"]
    edges = set()
    for edge in row["edges"]:
        # Graph edges have line and label but no column. A nested call on this line
        # must not count against the outer call, e.g. update(...) beside wide(...).
        if edge["sourceLine"] == item["line"] and edge["targetLabel"].lstrip(".") == callee(item) + "()":
            edges.add(edge["target"])
    if item["expect"] not in ("local", "external"):
        counts["controls"] += 1
        counts["controlEvents"] += bool(events)
        counts["controlGraphCandidates"] += bool(edges)
        return counts
    counts["calls"] += 1
    counts[item["expect"]] += 1
    targets = set()
    if parsed and len(events) == 1 and exact_event(item, events[0]):
        counts["exactEvents"] += 1
        targets.update(events[0]["targetNodeIds"])
        counts["eventsWithoutTarget"] += not targets
    elif events:
        counts["wrongEvents"] += 1
    else:
        counts["missingEvents"] += 1
    for channel, ids in (("graph", edges), ("event", targets)):
        if item["expect"] == "external":
            counts[channel + "ExternalLinks"] += bool(ids)
        else:
            counts[channel + classify_targets(ids, item["target"], nodes)] += 1
    return counts


def score(corpus, evidence):
    """Report counts by declaration kind without extrapolating to the whole map."""
    require(corpus["version"] == 1 and corpus["sha256"] == evidence["sha256"], "Corpus identity mismatch")
    groups = {"all": Counter()}
    seen = set()
    for item, row in zip(corpus["positions"], evidence["rows"], strict=True):
        key = (item["file"], item["line"], item["column"])
        require(key not in seen, "Repeated position")
        seen.add(key)
        counts = measure_site(item, row, evidence["nodes"])
        groups["all"].update(counts)
        groups.setdefault(item["kind"], Counter()).update(counts)
    return groups


def main():
    """Replay the checked-in evidence or measure an explicitly selected local checkout."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, help="Verify the exact Code Tree checkout")
    parser.add_argument("--session", help="Read an existing temporary MCP session")
    parser.add_argument("--snapshot", help="Published snapshot ID for --session")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--save", type=Path, help="Write a new evidence file without overwriting")
    args = parser.parse_args()
    if bool(args.session) != bool(args.snapshot) or (args.save and not args.session):
        parser.error("Use --session and --snapshot together for a live read or --save")
    corpus = json.loads((DATA / "corpus-v1.json").read_text(encoding="utf-8"))
    if args.source:
        verify_sources(corpus, args.source)
    if args.session:
        evidence = asyncio.run(collect(corpus, args.session, args.snapshot, args.port))
    else:
        evidence = json.loads((DATA / "evidence-v1.json").read_text(encoding="utf-8"))
    result = score(corpus, evidence)
    if args.save:
        with args.save.open("x", encoding="utf-8") as out:
            print(json.dumps(evidence, indent=2, ensure_ascii=False), file=out)
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
