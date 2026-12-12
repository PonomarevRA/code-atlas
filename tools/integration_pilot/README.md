# Public integration corpus pilot

The collector reads selected files from explicitly pinned public GitHub commits. It never
runs repository code, installs dependencies or renders Helm templates. Use only reviewed
source manifests and review cleaned records before distribution.

```sh
python -m tools.integration_pilot.ingest \
  tools/integration_pilot/manifests/frozen-public-pilot.json /tmp/atlas-public-corpus
```

Optional offline reads use immutable Git objects, **not the dirty checkout tree**:

```sh
python -m tools.integration_pilot.ingest manifest.json /tmp/atlas-corpus \
  --local ahmedkhaleel2004/gitdiagram=/path/to/public/clone
```

The clone origin must match the public GitHub repository declared in the manifest.
Only raw.githubusercontent.com HTTPS is used for online source reads; redirects are
rejected. The original source license must be declared and its characteristic text
verified. This check is a guard against missing/mismatched evidence, not legal certification.

Default budgets: 256 KiB per source/license blob, 2 MiB per repository, 16 MiB total,
2,000 files, 20-second timeout. Worst-case byte reservations include failed downloads;
`bytes` separately counts successful payloads. Reduce Limits explicitly in tests/automation.
Each failure produces an unavailable issue, never an empty negative training sample.

A cleaned row contains sample_id, family, repository, pinned commit, relative path,
original SHA-256, license evidence, language, <=16,000-character context, weak labels,
deterministic family split and redaction counts. The context retains an import prefix
and operation windows; it is explicitly marked truncated when not a whole file.

Secret assignments, URI credentials, emails and private-key blocks are heuristically
redacted without renaming SDK/API identifiers. Arbitrary names, custom secret formats
and sensitive business literals are not comprehensively detected. Every row remains
`cleaning_status=heuristic-needs-review`; it is unsuitable for automatic public release.

Each row is an atomic JSONL shard; checkpoint.json acknowledges only published shards.
Restart with the same manifest skips acknowledged inputs and verifies shard hashes.
A changed manifest requires a new output directory. Output must initially be empty;
no pre-existing user directory is cleaned. Raw source is never staged by the collector;
only bounded in-memory source buffers exist. Atomic temporary files contain cleaned data
and are removed on write errors. License evidence remains for attribution.

Splits are assigned by the declared family, so forks/templates must use a shared family.
Exact normalized-whitespace duplicates are removed; cross-family duplicate cases are
reported. This is **not** semantic near-deduplication; audit template families before
calling a holdout independent. Labels are intentionally weak pattern votes. Empty votes
mean no rule fired, not a manually reviewed negative. Gold labels and calibration need
separate review; no model promotion is authorized by the collector output.

## Run of 11 December 2026

`outputs/integration-pilot-20261211/corpus-expanded/corpus.jsonl` contains 58 source files
from 16 public repository families, selected from 66 planned files / 17 pinned sources.
Eight files were isolated as unavailable, including all jmespath files because license
retrieval failed. Successful raw payloads totalled 1,632,829 bytes including licenses.
Deterministic splits: train42, dev11, test5, calibration0. No calibration claim is possible.

Direct HTTPS failed in this environment (DNS in sandbox; TLS EOF outside). The run used
the available GitHub connector, fetched base64 file blobs at exact commits, verified their
Git blob SHA-1 against content, then called the same collector with a bounded reader.
The temporary connector cache was deleted after collection. Original license blobs are
retained in third-party-license-blobs.json. This transport fallback is run evidence,
not a claim that the direct HTTP route passed a live download test.

The run's frozen corpus used the initial cleaner (context windows used 16,000 content
characters plus separators, maximum16,050; the hardened collector includes separators
in the16,000-character cap). Subsequent contract tests hardened
unquoted/escaped secret and private-key handling; frozen model inputs were not silently
rewritten. Repeat collection in a new directory when using the hardened cleaner.
Public source provenance and immutable hashes are retained for audit.
