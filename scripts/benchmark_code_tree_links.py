"""Replay reviewed overload and receiver choices on seven pinned research files.

Set ATLAS_CODE_TREE_BIN, then run
python -m scripts.benchmark_code_tree_links ../research

Only exact directed declaration pairs count. A collapsed overload can produce a
self-edge, so the report also flags missing declarations. These cases are not a
random sample and cannot establish repository-wide precision or recall.
"""

import argparse
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

from atlas import code_tree_adapter
from tools.graphify_comparison import adapter as graphify_adapter
from scripts.benchmark_code_tree_pilot import fingerprint, source_keys


class Choice(NamedTuple):
    """A source-reviewed call and one same-name target excluded by the source."""

    caller: tuple[str, int, str]
    site_line: int
    target: tuple[str, int, str]
    excluded_line: int


# A corpus hash covers both the relative file names and the original bytes.
CORPORA = {
    "csharp": (
        "efcore/src/EFCore", ["DbContext.cs"],
        "c25481011d2dfdfe7ccd5d59b7a5becd9623c2983ce9bdd6f7f9299fca82e855",
        [Choice(("DbContext.cs", 604, "SaveChanges"), 605, ("DbContext.cs", 642, "SaveChanges"), 604)],
    ),
    "java": (
        "kafka/clients/src/main/java/org/apache/kafka/common", ["utils/Timer.java", "utils/Utils.java"],
        "577c3395307d3750e8cdc068a43b5a16bc9c895d21a345f8fbebd89f1f9733c9",
        [
            Choice(("utils/Timer.java", 142, "update"), 143, ("utils/Timer.java", 155, "update"), 142),
            # toArray(ByteBuffer, int, int) returns byte[], not ByteBuffer.
            Choice(("utils/Utils.java", 169, "utf8"), 173, ("utils/Utils.java", 133, "utf8"), 156),
        ],
    ),
    "typescript": (
        "vscode/src/vs/base", ["common/arrays.ts", "common/strings.ts"],
        "50fc41367040b89f7273ac72edc328c0aed460f417b4c18ae31e5e1e54bae810",
        [
            # The first receiver is CodePointIterator, the second GraphemeIterator.
            Choice(("common/strings.ts", 632, "nextGraphemeLength"), 638, ("common/strings.ts", 615, "eol"), 670),
            Choice(("common/strings.ts", 694, "charCount"), 697, ("common/strings.ts", 670, "eol"), 615),
        ],
    ),
    "go": (
        "nats-server", ["server/server.go", "server/opts.go"],
        "7eb26b00dc74ceb32fd40c6ec97cfa08a1277c93d48e3059df8a618988097b58",
        [Choice(("server/server.go", 743, "NewServerFromConfig"), 745, ("server/opts.go", 1119, "ProcessConfigFile"), 1013)],
    ),
}


def evaluate(graph, choices):
    """
    Return exact calls and declaration availability in the order of choices.

    Validate graph endpoints via the pilot benchmark. A missing excluded
    declaration is not evidence that a provider disambiguated a call.
    """
    anchors, calls, relations = source_keys(graph)
    results = []
    for choice in choices:
        path, _, name = choice.target
        excluded = path, choice.excluded_line, name
        results.append({
            "callerPresent": choice.caller in anchors,
            "targetPresent": choice.target in anchors,
            "excludedPresent": excluded in anchors,
            "expectedCall": (choice.caller, choice.target) in calls,
            "excludedCall": (choice.caller, excluded) in calls,
        })
    return {"anchoredCallPairs": len(calls), "relations": dict(relations), "results": results}


def compare(research, corpus):
    """
    Copy the pinned corpus from research to private temporary storage and test both providers.

    Return the controls and both reports. Raise ValueError if the input fingerprint
    has drifted or a provider reports different bytes or incomplete extraction.
    """
    folder, files, expected, choices = corpus
    with TemporaryDirectory(prefix="atlas-links-") as work:
        source = Path(work, "src")
        hashes = {}
        for name in files:
            data = (research / folder / name).read_bytes()
            hashes[name] = sha256(data).hexdigest()
            target = source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        inputs = fingerprint(source)
        if inputs["sha256"] != expected:
            raise ValueError(f"Review call controls for changed files in {folder}")
        report = {"folder": folder, "input": inputs, "controls": [c._asdict() for c in choices]}
        for provider, adapter in (("graphify", graphify_adapter), ("code-tree", code_tree_adapter)):
            graph = adapter.build_graph(source, Path(work, provider))
            meta = graph["metadata"]
            if hashes != meta["sourceFileHashes"] or meta["analysisDiagnostics"]["analysisStatus"] != "complete":
                raise ValueError(f"Unverified source coverage for {provider} in {folder}")
            report[provider] = evaluate(graph, choices)
            report[provider]["version"] = meta["integration"]["version"]
            if "javaOverloads" in meta:
                report[provider]["javaOverloads"] = meta["javaOverloads"]
        return report


def main():
    """
    Print a single JSON report only after every source and provider check succeeds.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("research", type=Path, help="Parent of the four checked-out research projects")
    args = parser.parse_args()
    results = {name: compare(args.research, corpus) for name, corpus in CORPORA.items()}
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
