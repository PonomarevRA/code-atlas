# Integration shadow pilot

Atlas can attach optional **model candidates** to a newly built snapshot. They are
separate from canonical nodes, edges and static facts. No score proves a production
connection, an operation, a declaration owner or a configuration binding.

The pilot contains a public-source collector, a portable sparse multilabel classifier,
and read-only HTTP/MCP pages. No training or download runs inside the installed app.
The model is disabled unless the host explicitly selects a JSON artifact through
`CODE_ATLAS_INTEGRATION_MODEL`. Do not distribute the experimental weights as a
default model before independent quality acceptance. The checked-in experimental
[pilot bundle](../../models/integrations/pilot-v1/README.md) contains reviewed weights,
training/evaluation reports and public-source notices. Its presence does not enable it.

## Collect, fit and evaluate

The collector instructions and license/provenance limits are in
[tools/integration_pilot/README.md](../../tools/integration_pilot/README.md).
Use a reviewed manifest of pinned public commits and a new output directory.
Private workspaces do not belong in the public training corpus.

```sh
python -m tools.integration_pilot.ingest manifest.json /tmp/atlas-public-corpus
python -m tools.integration_pilot.train \
  --corpus /tmp/atlas-public-corpus/corpus.jsonl --output /tmp/atlas-integration-model.json
python -m tools.integration_pilot.evaluate \
  --corpus /tmp/atlas-public-corpus/corpus.jsonl --model /tmp/atlas-integration-model.json \
  --output /tmp/atlas-integration-evaluation.json
```

Training streams rows and rejects family/exact-content split leakage. The baseline
uses bounded lexical API/name features, not a learned AST/data-flow encoder.
Static AST/source facts remain in the independent Atlas pipeline.
The optional `--balanced` recipe uses only training class support; it does not
calibrate scores. Partial manual labels use `unknown_labels`; unknowns must not be
encoded as negative examples. Weak-label agreement and manual-gold evaluation are
reported separately. Template-family/semantic near-duplicate review is still required.

The first corpus used heuristic labels and an empty calibration split. Its independent
five-file audit failed. See the dated result report before interpreting any artifact
as useful integration detection. The infrastructure passing tests does not establish
model quality. A consumed test becomes a regression set, not a tuning/validation set.

## Use in a source host

Set `CODE_ATLAS_INTEGRATION_MODEL` to an absolute, reviewed model JSON path before
starting an **isolated** Atlas host with its own data directory and an available port.
Rebuild only the explicitly selected map. Existing snapshots are not reinterpreted
automatically, and read requests never enable or rerun inference.

New snapshots contain `metadata.integrationShadow` with status, model hash/version,
coverage and bounded candidates. Missing/invalid model files fail closed as unavailable;
the canonical build remains usable. No model selection means disabled.
The enrichment pipeline version is `atlas-features-v8`.

Current input scope is the first 768 tokens of a bounded file prefix (up to 16,384
characters); metadata exposes this limitation. A candidate span describes its containing
context, not an exact proved operation. Its `sourceHash` covers the source bytes read
at build time. Current working-tree freshness is not silently assumed.
Scores remain uncalibrated (`calibratedProbability=null`) until independent calibration
is implemented and validated. Redis/S3 library presence does not settle resource role
or distinguish R2 from other S3-compatible providers.

## Read from HTTP or MCP

Read-only POST routes accept `{snapshotId, offset, limit}`; `limit` is 1–20:

- `/api/projects/{project_id}/integration-candidates`
- `/api/checkout-sessions/{session_id}/integration-candidates`

MCP names are `read_integration_candidates` and
`read_checkout_integration_candidates`. The private tool requires the explicit
`sessionId`; it never falls back to a permanent project. A client bound to a permanent
project cannot read another project through the permanent tool.

The response includes `total`, `nextOffset`, model/source scope and
`freshness=captured-not-rechecked`. Follow the existing source reader with the returned
file/hash/span before relying on a candidate. Unknown/partial coverage and model
failures stay visible. A stale snapshot returns 409. Oversized responses return 413;
reduce the page size. Old monolithic maps require rebuilding to a manifest snapshot
before this metadata-only reader can serve them.

The reader verifies the snapshot header without loading graph-node chunks or weights.
Cold reads are coalesced outside the store registry lock. A bounded 2 MiB / 16-entry
cache retains only shadow metadata; each response is detached from cache ownership.
Header/manifest replacement invalidates the cache. Reading candidates does not change
the map scene, selected path or canonical graph identities.

## Continue infrastructure analysis beyond 1200 files

`read_system_architecture` / `read_checkout_architecture` accept `codeOffset` and
`expectedCodeRevision`. Start with `discovery="full"`, `codeOffset=0`.
Read the primary repository's code coverage under
`discovery.perRepository[].code`: `nextFileOffset` and `sourceRevision`.
If the next offset exists, use it as `codeOffset` and the revision as
`expectedCodeRevision`. Restart collection pagination (`offset=0`) and do not reuse
the previous page's `expectedRevision` for a different source page.

The per-page file/byte/AST/time budgets remain bounded. Source changes reject a
continuation with 409. HTTP clients use `/architecture-overview` for these extended
arguments; the older `/system-architecture` DTO remains compatible.
`crossPageBindingsComplete=false` explicitly prevents the union of file pages from
being mistaken for complete global dependency resolution. File coverage and relation
completeness are separate measures.

## Reproduce the isolated smoke

```sh
python -m tools.integration_pilot.shadow_smoke \
  --root /path/to/public/checkout --model /path/to/model.json \
  --output /tmp/atlas-shadow-result
```

The smoke performs a real Graphify extraction into its own temporary directory,
preserves raw graph identities, captures candidates, writes an isolated snapshot,
and dispatches real FastMCP calls to production HTTP ASGI routes. It measures eight
parallel cold/warm reads, CPU and peak RSS and rejects full-graph hydration in readers.
It is an in-process transport measurement, not a native-window, network or stdio-client
benchmark. It never replaces an installed app or changes registered user maps.
