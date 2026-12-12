# Compact position dependencies

Pass `view: "compact"` to `get_position_dependencies` or
`get_checkout_position_dependencies` over MCP, or to the corresponding
`position-dependencies` HTTP route. The default, `"full"`, preserves the
existing response. The compact response identifies itself as
`atlas-position-dependencies/compact-v1`.

Use a one-based line in the saved file and pin `snapshotId`. An optional
`expectedSourceHash` rejects a changed input file with HTTP 409. Graph
publication races also return 409. A successful compact request returns
position, anchor or candidate IDs, source provenance, graph coverage,
truncation and static dependency nodes and edges. It omits detailed AST,
control-flow, and walk metadata. Edges require a captured call-site line.

A compact result publishes dependency nodes and edges only when both
`status="resolved"` and `dependencyFreshness.status="match"`. Atlas verifies
the anchor and retained endpoints against snapshot hashes. It reads up to
four additional files under a combined 1 MiB byte budget. The file attributed
to an edge must agree with the verified source endpoint, when present.
An ambiguous position, changed or missing source, missing trusted hash,
or exceeded verification budget withholds the entire returned subgraph.
Each retained call also requires a matching current lexical occurrence.
Atlas withholds unverified dispatch edges. Even for a matched call site,
`bindingStatus="snapshot-candidate"` identifies the target as a candidate
from the snapshot. Current overload resolution is outside this contract.
Inspect `dependencyFreshness.reason` and rebuild if the source changed.
An empty list does not establish absence of dependencies outside the
reported coverage. This mode provides static evidence and never proves
runtime dispatch.

Gateway forwards the same read-only tool, schema and result under its
configured Atlas backend prefix. Use the Atlas upstream with this version
and refresh the Gateway connection/catalog. Use the existing checkout
session for a local diff; no Gateway projection or additional module is
required. Example arguments for `code-atlas.get_checkout_position_dependencies`:

```json
{"sessionId":"<private session>","snapshotId":"<published snapshot>","file":"src/Sample.cs","line":42,"depth":1,"view":"compact"}
```
